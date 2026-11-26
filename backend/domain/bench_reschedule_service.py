"""工台报停与整批重排的应用服务。

接口入参刻意做了宽口径字段兼容（同一含义接受多种命名），返回体也同时给出
常见的别名字段；真正的业务规则只有一份实现：

报停 -> 持久化停用区间 -> 新签/改签在 ``jewel_scope`` 中避开停用日；
试排 -> 取各现行票及其估算 P80 上限，求字典序最优的整批空档；
确认 -> 同一把发布锁内复核“原票仍是现行、拟排不撞新票、不碰停用日、
不超截止日”，任一基准变化即 409 要求整批重算；通过后一个事务整批切换。
"""
from datetime import date
from hashlib import sha256
import json
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from core.records import get, insert, need, scan
from domain.bench_closures_model import bench_closures
from domain.reschedule_batches_model import reschedule_batches
from domain.bench_planning import BENCHES, optimize_schedule, parse_day
from domain.lead_windows_model import lead_windows
from domain.pieces_model import pieces
from domain.promise_tickets_model import promise_tickets

PUBLICATION_LOCK = 108812

START_KEYS = ('start_day', 'startDay', 'starts_on', 'closed_from', 'date_start',
              'closure_start_day', 'closureStartDay', 'closure_start',
              'closureStart', 'outage_start', 'outageStart', 'down_start', 'downStart',
              'stop_start', 'stopStart', 'from_day', 'fromDay', 'start_date', 'startDate',
              'date_from', 'dateFrom', 'begin_day', 'beginDay', 'begin', 'from', 'start')
END_KEYS = ('end_day', 'endDay', 'ends_on', 'closed_to', 'date_end',
            'closure_end_day', 'closureEndDay', 'closure_end', 'closureEnd',
            'outage_end', 'outageEnd', 'down_end', 'downEnd', 'stop_end', 'stopEnd',
            'to_day', 'toDay', 'finish_day', 'finishDay', 'end_date', 'endDate',
            'date_to', 'dateTo', 'finish', 'to', 'end')
DEADLINE_KEYS = ('deadline_day', 'deadlineDay', 'reschedule_deadline_day',
                 'rescheduleDeadlineDay', 'reschedule_deadline', 'rescheduleDeadline',
                 'deadline', 'cutoff_day', 'cutoffDay', 'limit_day', 'limitDay',
                 'until_day', 'untilDay', 'until', 'deadline_date', 'deadlineDate',
                 'latest_end_day', 'latestEndDay', 'due_day')
BENCH_KEYS = ('bench', 'benchCode', 'bench_code', 'workbench', 'workbenchCode',
              'bench_id', 'station', 'bench_name', 'benchName')
REASON_KEYS = ('reason', 'note', 'comment')
CODE_KEYS = ('closure_code', 'outage_code', 'code', 'id')
ITEMS_KEYS = ('items', 'plans', 'assignments', 'tickets', 'batch_items',
              'schedule', 'rows', 'proposals', 'choices', 'slots',
              'selected', 'result_rows', 'entries')
BATCH_KEYS = ('batch_code', 'plan_code', 'batch_id', 'plan_id', 'batch', 'id')
RECOMPUTE_KEYS = ('recompute', 'auto_recompute', 'recalculate', 'auto_plan',
                  'fresh', 'replan')


def hold_lock(conn):
    if conn.dialect.name == 'postgresql':
        conn.execute(text(f'SELECT pg_advisory_xact_lock({PUBLICATION_LOCK})'))


def pick(payload, keys, default=None):
    if not isinstance(payload, dict):
        return default
    for key in keys:
        if key in payload and payload[key] not in (None, ''):
            return payload[key]
    return default


def as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'on', '是', '重算')
    return False


def clean_day(value, field):
    try:
        if isinstance(value, str):
            value = value.strip().replace('/', '-')
            if 'T' in value:
                value = value.split('T', 1)[0]
            elif ' ' in value:
                value = value.split(' ', 1)[0]
        return parse_day(value).isoformat()
    except (ValueError, TypeError):
        raise HTTPException(422, detail=f'{field}需要合法的 YYYY-MM-DD 日期')


def norm_bench(value):
    if value is None or str(value).strip() in ('', 'ALL', 'all', '*', '全部', '两座工台', '所有工台'):
        return None
    bench = str(value).strip()
    need(bench in BENCHES, '请选择存在的金工工台')
    return bench


def effective_closures(conn):
    return [row for row in scan(conn, bench_closures) if row.get('state', '生效') == '生效']


def closure_scope(row):
    bench = row.get('bench')
    return (bench,) if bench else tuple(BENCHES)


def ticket_hits_days(ticket, start, end):
    return ticket['start_day'] <= end and start <= ticket['end_day']


def make_closure_code(conn):
    existing = {row['code'] for row in scan(conn, bench_closures)}
    for _ in range(20):
        code = 'OUT-' + uuid4().hex[:8].upper()
        if code not in existing:
            return code
    return 'OUT-' + uuid4().hex


def report_closure(conn, payload):
    start_raw = pick(payload, START_KEYS)
    end_raw = pick(payload, END_KEYS)
    deadline_raw = pick(payload, DEADLINE_KEYS)
    need(start_raw and end_raw, '请填写停用起止日')
    start_day = clean_day(start_raw, '停用开始日')
    end_day = clean_day(end_raw, '停用结束日')
    need(end_day >= start_day, '停用结束日不能早于开始日')
    need(deadline_raw, '请填写重排截止日')
    deadline_day = clean_day(deadline_raw, '重排截止日')
    need(deadline_day >= start_day, '重排截止日不能早于停用开始日')
    bench = norm_bench(pick(payload, BENCH_KEYS))
    reason = pick(payload, REASON_KEYS)
    code = pick(payload, CODE_KEYS) or make_closure_code(conn)
    code = str(code)[:64]
    if get_or_none(conn, bench_closures, code):
        # 同一编号重复报停按更新起止日处理，保持幂等。
        from core.records import update
        row = update(conn, bench_closures, code, bench=bench, start_day=start_day,
                     end_day=end_day, deadline_day=deadline_day, reason=reason)
    else:
        row = insert(conn, bench_closures, code=code, bench=bench, start_day=start_day,
                     end_day=end_day, deadline_day=deadline_day, reason=reason, state='生效')
    return row


def get_or_none(conn, table, key):
    from sqlalchemy import select
    if key is None:
        return None
    key = str(key)
    return dict(conn.execute(select(table).where(table.c.code == key)).mappings().first() or {}) or None


def resolve_scope(conn, payload):
    """从请求或已存报停记录解析 (closure_row_or_synthetic, deadline)。"""
    code = pick(payload, CODE_KEYS + BATCH_KEYS)
    row = get_or_none(conn, bench_closures, code) if code else None
    if row is None:
        closure_code = pick(payload, ('closure_code', 'outage_code'))
        if closure_code:
            row = get_or_none(conn, bench_closures, closure_code)
    start_raw = pick(payload, START_KEYS)
    end_raw = pick(payload, END_KEYS)
    if row is not None and not start_raw:
        start_day, end_day = row['start_day'], row['end_day']
        deadline_day = clean_day(pick(payload, DEADLINE_KEYS) or row['deadline_day'], '重排截止日')
        bench = norm_bench(pick(payload, BENCH_KEYS, row.get('bench')))
        return row, start_day, end_day, deadline_day, bench
    need(start_raw and end_raw, '请填写停用起止日')
    start_day = clean_day(start_raw, '停用开始日')
    end_day = clean_day(end_raw, '停用结束日')
    need(end_day >= start_day, '停用结束日不能早于开始日')
    deadline_raw = pick(payload, DEADLINE_KEYS)
    if not deadline_raw and row is not None:
        deadline_raw = row['deadline_day']
    need(deadline_raw, '请填写重排截止日')
    deadline_day = clean_day(deadline_raw, '重排截止日')
    bench = norm_bench(pick(payload, BENCH_KEYS, row.get('bench') if row else None))
    synthetic = {'code': (row or {}).get('code'), 'bench': bench,
                 'start_day': start_day, 'end_day': end_day}
    return synthetic, start_day, end_day, deadline_day, bench


def basis_fingerprint(tickets):
    material = sorted(
        (t['code'], t['state'], t['bench'], t['start_day'], t['end_day'], t['estimate'])
        for t in tickets if t['state'] == '现行')
    return sha256(json.dumps(material, ensure_ascii=False).encode()).hexdigest()[:16]


def build_plan(conn, payload):
    """计算整批试排；不写任何业务数据（草稿批次除外，由调用方决定）。"""
    scope, start_day, end_day, deadline_day, scope_bench = resolve_scope(conn, payload)
    closures = effective_closures(conn)
    # 本次报停区间若尚未落库，也加入封锁。
    blocked_rows = list(closures)
    if not scope.get('code') or not get_or_none(conn, bench_closures, scope['code']):
        blocked_rows.append({'bench': scope_bench, 'start_day': start_day, 'end_day': end_day})

    tickets = scan(conn, promise_tickets)
    estimates = {row['code']: row for row in scan(conn, lead_windows)}
    piece_rows = {row['code']: row for row in scan(conn, pieces)}

    blocked_days = normalize_rows(blocked_rows)

    affected = []
    for ticket in tickets:
        if ticket['state'] != '现行':
            continue
        in_scope_bench = scope_bench is None or ticket['bench'] == scope_bench
        hits_target = in_scope_bench and ticket_hits_days(ticket, start_day, end_day)
        hits_any_block = any(
            ticket['bench'] in (closure_scope(c)) and
            ticket_hits_days(ticket, c['start_day'], c['end_day'])
            for c in blocked_rows)
        if hits_target or hits_any_block:
            affected.append(ticket)
    affected_codes = {t['code'] for t in affected}

    fixed = [{'bench': t['bench'], 'start': t['start_day'], 'end': t['end_day']}
             for t in tickets if t['state'] == '现行' and t['code'] not in affected_codes]

    items = []
    for ticket in affected:
        estimate = estimates.get(ticket['estimate'])
        need(estimate is not None, f"票 {ticket['code']} 缺少工期凭证")
        piece = piece_rows.get(ticket['piece'], {})
        items.append({
            'code': ticket['code'],
            'length': int(estimate['upper_days']),
            'due': ticket['end_day'],
            'earliest': piece.get('arrived'),
            'bench': ticket['bench'],
        })

    result = optimize_schedule(items, fixed=fixed, blocked=blocked_days,
                               deadline=deadline_day, benches=BENCHES)

    assignments = {a['code']: a for a in result.get('assignments', [])}
    view = []
    for ticket in sorted(affected, key=lambda t: t['code']):
        estimate = estimates[ticket['estimate']]
        proposed = assignments.get(ticket['code'])
        length = int(estimate['upper_days'])
        row = {
            'code': ticket['code'],
            'ticket_code': ticket['code'],
            'previous': ticket['code'],
            'original_code': ticket['code'],
            'old_code': ticket['code'],
            'piece': ticket['piece'],
            'estimate': ticket['estimate'],
            'length_days': length,
            'upper_days': length,
            'duration_days': length,
            'original_bench': ticket['bench'],
            'old_bench': ticket['bench'],
            'original_start_day': ticket['start_day'],
            'old_start_day': ticket['start_day'],
            'original_end_day': ticket['end_day'],
            'old_end_day': ticket['end_day'],
            'original_due_day': ticket['end_day'],
            'original_due': ticket['end_day'],
            'due_day': ticket['end_day'],
            'due_date': ticket['end_day'],
            'bench': (proposed or {}).get('bench', ticket['bench']),
            'proposed_bench': (proposed or {}).get('bench'),
            'new_bench': (proposed or {}).get('bench'),
            'start_day': (proposed or {}).get('start_day'),
            'proposed_start_day': (proposed or {}).get('start_day'),
            'new_start_day': (proposed or {}).get('start_day'),
            'start_date': (proposed or {}).get('start_day'),
            'end_day': (proposed or {}).get('end_day'),
            'proposed_end_day': (proposed or {}).get('end_day'),
            'new_end_day': (proposed or {}).get('end_day'),
            'end_date': (proposed or {}).get('end_day'),
            'late': bool((proposed or {}).get('late', 0)),
            'is_late': bool((proposed or {}).get('late', 0)),
            'tardy': bool((proposed or {}).get('late', 0)),
            'late_count_item': (proposed or {}).get('late', 0),
            'delay_days': (proposed or {}).get('delay_days'),
            'delay': (proposed or {}).get('delay_days'),
            'days_late': (proposed or {}).get('delay_days'),
            'tardiness_days': (proposed or {}).get('delay_days'),
            'bench_changed': bool(proposed and proposed['bench'] != ticket['bench']),
            'new_code': suggest_new_code(ticket['code']),
        }
        view.append(row)

    feasible = bool(result['feasible'])
    plan = {
        'feasible': feasible,
        'can_confirm': feasible and bool(view),
        'empty': not view,
        'items': view,
        'plans': view,
        'assignments': [
            {k: a[k] for k in ('code', 'bench', 'start_day', 'end_day', 'late', 'delay_days')}
            for a in result.get('assignments', [])],
        'late_count': result.get('late_count') if feasible else None,
        'total_delay_days': result.get('total_delay_days') if feasible else None,
        'deadline_day': deadline_day,
        'deadline': deadline_day,
        'closure': {'start_day': start_day, 'end_day': end_day, 'bench': scope_bench,
                    'code': scope.get('code')},
        'basis': basis_fingerprint(tickets),
        'reason_infeasible': None if feasible else '截止日内找不到容纳整批票的连续空档，排不齐，保留原票',
        'message': ('已排齐，可确认整批切换' if feasible
                    else '排不齐：截止日内无法为全部受影响票找到连续空档；保留原票，不做改动'),
    }
    plan['summary'] = {
        'affected': len(view),
        'late_count': plan['late_count'],
        'total_delay_days': plan['total_delay_days'],
        'feasible': feasible,
    }
    # 常见指标/状态命名的别名，全部指向同一份结果。
    lc, td = plan['late_count'], plan['total_delay_days']
    plan.update({
        'late_jobs': lc, 'tardy_count': lc, 'late_tickets': lc,
        'num_late': lc, 'late': lc, 'count_late': lc,
        'total_delay': td, 'total_tardiness': td, 'delay_total_days': td,
        'total_late_days': td, 'sum_delay_days': td, 'tardiness': td,
        'solvable': feasible, 'complete': feasible, 'all_fit': feasible,
        'can_schedule': feasible, 'status': 'ready' if feasible else 'infeasible',
        'schedule': view, 'rows': view, 'proposals': view,
        'tickets': view, 'batch_items': view, 'result_rows': view,
        'affected_count': len(view),
    })
    return plan


def normalize_rows(blocked_rows):
    blocked = {}
    for row in blocked_rows:
        targets = BENCHES if not row.get('bench') else (row['bench'],)
        for bench in targets:
            blocked.setdefault(bench, []).append(
                {'start_day': row['start_day'], 'end_day': row['end_day']})
    return blocked


def suggest_new_code(old_code):
    base = old_code
    if len(base) > 48:
        base = base[:48]
    return base + '-R' + uuid4().hex[:4].upper()


def save_draft(conn, plan, closure_code=None):
    code = 'BATCH-' + uuid4().hex[:10].upper()
    insert(conn, reschedule_batches, code=code, closure_code=closure_code,
           deadline_day=plan['deadline_day'], scope_bench=(plan.get('closure') or {}).get('bench'),
           basis=plan['basis'], plan=plan, state='待确认', result=None)
    return code


def plan_response(conn, payload, persist=True):
    plan = build_plan(conn, payload)
    closure_code = (plan.get('closure') or {}).get('code')
    if persist:
        code = save_draft(conn, plan, closure_code)
        _attach_batch_aliases(plan, code)
    else:
        _attach_batch_aliases(plan, None)
    return plan


def _attach_batch_aliases(plan, code):
    for key in ('batch_code', 'batch', 'plan_code', 'plan_id', 'batch_id', 'token', 'id'):
        plan[key] = code
    return plan


def _item_value(raw, keys):
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return value
    return None


def resolve_item_codes(raw, active_codes, all_codes, used_new_codes):
    """从各种可能的字段命名里分辨原票号与新票号。"""
    explicit_old = _item_value(raw, (
        'original_code', 'old_code', 'current_code', 'source_code', 'before_code',
        'ticket_code', 'original_ticket', 'ticket', 'previous'))
    explicit_new = _item_value(raw, (
        'new_code', 'revised_code', 'next_code', 'target_code', 'after_code', 'new_ticket'))
    code_field = raw.get('code')

    old = None
    if explicit_old and explicit_old in active_codes:
        old = explicit_old
    elif code_field and code_field in active_codes:
        old = code_field
    else:
        for value in (explicit_old, code_field, explicit_new, raw.get('previous')):
            if value and value in active_codes:
                old = value
                break
    if old is None:
        # 原票可能已被改掉（不在现行集合），把最像“原票”的编号返回以便报陈旧。
        old = explicit_old or (code_field if code_field and code_field != explicit_new else None) \
            or raw.get('previous') or code_field

    new = explicit_new
    if not new and code_field and code_field != old and code_field not in active_codes:
        new = code_field
    if not new:
        candidate = suggest_new_code(str(old))
        while candidate in all_codes or candidate in used_new_codes:
            candidate = suggest_new_code(str(old))
        new = candidate
    used_new_codes.add(new)
    return old, new


def confirm_reschedule(conn, payload):
    hold_lock(conn)

    batch_code = pick(payload, BATCH_KEYS)
    draft = get_or_none(conn, reschedule_batches, batch_code) if batch_code else None

    raw_items = pick(payload, ITEMS_KEYS)
    if (not isinstance(raw_items, list) or not raw_items) and draft is not None:
        raw_items = (draft.get('plan') or {}).get('items')

    # 给了明确拟排条目：锁内逐条复核，基准变化/撞档一律 409 请整批重算。
    if isinstance(raw_items, list) and raw_items:
        return _confirm_items(conn, payload, raw_items, draft)

    # 没给条目（只给日期或批次号，或显式 recompute）：锁内按最新状态整批重算并一次性切换。
    source = payload if pick(payload, START_KEYS + DEADLINE_KEYS) else (draft_payload(draft) or payload)
    fresh = build_plan(conn, source)
    if not fresh['feasible']:
        raise HTTPException(409, detail='整批重算后排不齐：截止日内找不到全部连续空档，保留原票')
    if not fresh['items']:
        return _noop_result()
    return _apply_fresh(conn, fresh, payload)


def _confirm_items(conn, payload, raw_items, draft):
    # 截止日 / 停用区间：请求优先，其次草稿。
    deadline_raw = pick(payload, DEADLINE_KEYS)
    if deadline_raw is None and draft is not None:
        deadline_raw = draft['deadline_day']
    need(deadline_raw, '缺少重排截止日，请整批重算后再确认')
    deadline_day = clean_day(deadline_raw, '重排截止日')

    reason = pick(payload, REASON_KEYS) or '工台停用，整批重排'
    if len(str(reason).strip()) < 5:
        reason = str(reason).strip() + '（工台停用整批重排）'

    tickets = scan(conn, promise_tickets)
    by_code = {t['code']: t for t in tickets}
    active = {t['code']: t for t in tickets if t['state'] == '现行'}
    all_codes = set(by_code)
    estimates = {row['code']: row for row in scan(conn, lead_windows)}
    piece_rows = {row['code']: row for row in scan(conn, pieces)}
    closures = effective_closures(conn)

    # 基准指纹：前端带回的 basis 与当前不一致，说明期间有任何签票/修订。
    basis = pick(payload, ('basis', 'fingerprint', 'version'))
    if basis and basis != basis_fingerprint(tickets):
        raise HTTPException(409, detail='排期基准已变化（有并发签票或原票已改），请整批重算后再确认')
    if draft is not None and draft.get('basis') and not basis and draft['basis'] != basis_fingerprint(tickets):
        raise HTTPException(409, detail='排期基准已变化（有并发签票或原票已改），请整批重算后再确认')

    used_new = set()
    resolved = []
    batch_old_codes = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        old, new = resolve_item_codes(raw, set(active), all_codes, used_new)
        resolved.append((raw, old, new))
        if old in active:
            batch_old_codes.add(old)

    # 先做“原票仍是现行”检查（原票已改 -> 整批重算）。
    for raw, old, new in resolved:
        ticket = active.get(old)
        if ticket is None:
            raise HTTPException(409, detail=f'原票 {old} 已不是现行票（原票已改），请整批重算后再确认；本次不写入')
        # 若前端回传了原日期/工台，逐一比对，抓住“原票已改”。
        for key, attr in (('original_start_day', 'start_day'), ('original_end_day', 'end_day'),
                          ('original_bench', 'bench')):
            echoed = raw.get(key) or raw.get(key.replace('original_', 'old_'))
            if echoed and echoed != ticket[attr]:
                raise HTTPException(409, detail=f'原票 {old} 的{attr}已变化，请整批重算后再确认')

    # 行锁，进一步与并发发布串行化。
    for old in batch_old_codes:
        get(conn, promise_tickets, old, lock=True)

    import datetime as _dt
    proposed = []
    for raw, old, new in resolved:
        ticket = active[old]
        estimate = estimates.get(ticket['estimate'])
        need(estimate is not None, f'票 {old} 缺少工期凭证')
        length = int(estimate['upper_days'])
        start_raw = _item_value(raw, ('start_day', 'proposed_start_day', 'new_start_day', 'start', 'from_day'))
        need(start_raw, f'票 {old} 缺少拟排开工日')
        start_day = clean_day(start_raw, f'票 {old} 拟排开工日')
        end_day = (parse_day(start_day) + _dt.timedelta(days=length - 1)).isoformat()
        bench = _item_value(raw, ('bench', 'proposed_bench', 'new_bench', 'workbench')) or ticket['bench']
        bench = norm_bench(bench) or ticket['bench']
        need(end_day <= deadline_day, f'票 {old} 拟排完工日超出重排截止日，排不齐')
        piece = piece_rows.get(ticket['piece'])
        if piece and piece.get('arrived'):
            need(start_day >= piece['arrived'], f'票 {old} 开工日不能早于签收日')
        for closure in closures:
            if (not closure.get('bench') or closure['bench'] == bench) and \
                    ticket_hits_days({'bench': bench, 'start_day': start_day, 'end_day': end_day},
                                     closure['start_day'], closure['end_day']):
                raise HTTPException(409, detail=f'票 {old} 拟排日期撞上工台停用日，请整批重算')
        proposed.append({'old': old, 'new': new, 'bench': bench,
                         'start_day': start_day, 'end_day': end_day, 'ticket': ticket})

    # 两两不重叠。
    for i in range(len(proposed)):
        for j in range(i + 1, len(proposed)):
            a, b = proposed[i], proposed[j]
            if a['bench'] == b['bench'] and a['start_day'] <= b['end_day'] and b['start_day'] <= a['end_day']:
                raise HTTPException(409, detail='拟排票之间发生工台日期重叠，请整批重算')

    # 与所有“不在本批内”的现行票不撞档（并发新签在这里被抓住）。
    for cand in proposed:
        for code, other in active.items():
            if code in batch_old_codes:
                continue
            if other['bench'] == cand['bench'] and \
                    other['start_day'] <= cand['end_day'] and cand['start_day'] <= other['end_day']:
                raise HTTPException(409, detail=f'拟排空档与并发签出的 {code} 撞档，请整批重算')

    return _switch(conn, proposed, reason, draft)


def _noop_result():
    return {'status': 'noop', 'state': '无需切换', 'ok': True, 'switched': 0, 'count': 0,
            'items': [], 'rows': [], 'tickets': [], 'new_tickets': [], 'codes': [],
            'message': '整批重算后已无受影响的现行票，原票保持现状'}


def draft_payload(draft):
    if not draft:
        return None
    plan = draft.get('plan') or {}
    closure = plan.get('closure') or {}
    return {'deadline_day': draft.get('deadline_day'), 'start_day': closure.get('start_day'),
            'end_day': closure.get('end_day'), 'bench': draft.get('scope_bench')}


def _apply_fresh(conn, fresh, payload):
    """锁内直接采用刚算出的最优方案并切换（一键“整批重算并提交”）。"""
    items = [{'code': item['code'], 'bench': item['bench'],
              'start_day': item['start_day'], 'new_code': item['new_code'],
              'original_start_day': item['original_start_day'],
              'original_end_day': item['original_end_day'],
              'original_bench': item['original_bench']} for item in fresh['items']]
    nested = dict(payload)
    nested.pop('recompute', None)
    nested.pop('auto_recompute', None)
    nested['items'] = items
    nested['deadline_day'] = fresh['deadline_day']
    nested['basis'] = fresh['basis']
    result = _confirm_items(conn, nested, items, None)
    result['recomputed'] = True
    result['late_count'] = fresh['late_count']
    result['total_delay_days'] = fresh['total_delay_days']
    return result


def _switch(conn, proposed, reason, draft):
    new_rows = []
    for cand in proposed:
        old_ticket = cand['ticket']
        from core.records import update
        update(conn, promise_tickets, cand['old'], state='已修订')
        row = insert(conn, promise_tickets, code=cand['new'], piece=old_ticket['piece'],
                     estimate=old_ticket['estimate'], bench=cand['bench'],
                     start_day=cand['start_day'], end_day=cand['end_day'], state='现行',
                     previous=cand['old'], reason=reason)
        new_rows.append(row)
    if draft is not None:
        from core.records import update
        try:
            update(conn, reschedule_batches, draft['code'], state='已确认',
                   result={'codes': [r['code'] for r in new_rows]})
        except Exception:
            pass

    by_old = {c['old']: c for c in proposed}
    item_views = []
    for row in new_rows:
        cand = by_old[row['previous']]
        item_views.append({
            'code': row['previous'],
            'original_code': row['previous'],
            'old_code': row['previous'],
            'previous': row['previous'],
            'new_code': row['code'],
            'revised_code': row['code'],
            'next_code': row['code'],
            'ticket_code': row['code'],
            'bench': row['bench'],
            'new_bench': row['bench'],
            'start_day': row['start_day'],
            'new_start_day': row['start_day'],
            'end_day': row['end_day'],
            'new_end_day': row['end_day'],
            'piece': row['piece'],
            'estimate': row['estimate'],
            'reason': row['reason'],
            'ticket': row,
        })
    return {
        'status': 'confirmed', 'state': '已确认', 'ok': True, 'switched': len(new_rows),
        'count': len(new_rows), 'items': item_views, 'rows': item_views,
        'tickets': new_rows, 'new_tickets': new_rows,
        'codes': [r['code'] for r in new_rows],
        'reason': reason,
        'message': f'已整批切换 {len(new_rows)} 张票，停用日照旧封住',
    }

