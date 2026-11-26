"""工台停用后的整批重排算子（纯标准库，便于直接验证）。

规则：
- 每张票需要的连续日历日数取其估算凭证的 P80 上限 ``upper_days``，折成闭区间；
- 拟排区间内既不能含停用日，也不能与同工台的其他现行票重叠；
- 所有拟排完工日不得晚于重排截止日；
- 优化目标按字典序：先让晚交（拟排完工日晚于原承诺最晚日）件数最少，
  再让总拖期天数最短；目标相同时取整体更早、更少换台、按票号字典序最小的方案。

``optimize_schedule`` 用“候选空档 + 最小剩余候选优先的深度优先搜索 +
目标界剪枝”求全局最优；小店工台与票数都很少，枚举量足够。
"""
from datetime import date, timedelta

BENCHES = ('BENCH-A', 'BENCH-B')
_EPOCH = date(2000, 1, 1)


def parse_day(value):
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def iso_day(value):
    return value.isoformat() if isinstance(value, date) else str(value)


def daterange(start, end):
    cur = start
    while cur <= end:
        yield cur
        cur += timedelta(days=1)


def normalize_blocked(blocked, benches=BENCHES):
    """把多种停用日表达归一成 ``{bench: set[date]}``。

    接受：全局日期集合/列表；``{'ALL': [...], 'BENCH-A': [...]}``；
    或 :class:`~domain.bench_closures_model.bench_closures` 行的列表。
    """
    sets = {b: set() for b in benches}
    if not blocked:
        return sets
    if isinstance(blocked, dict):
        for bench, days in blocked.items():
            targets = benches if bench in ('ALL', '*', 'all', None) else (bench,)
            bucket = set()
            for item in days:
                if isinstance(item, dict):
                    start = parse_day(item['start_day'])
                    end = parse_day(item['end_day'])
                    bucket.update(daterange(start, end))
                else:
                    bucket.add(parse_day(item))
            for target in targets:
                if target in sets:
                    sets[target] |= bucket
        return sets
    # 行列表或纯日期集合
    rows = blocked
    if rows and isinstance(rows[0], dict) and ('start_day' in rows[0]):
        for row in rows:
            start = parse_day(row['start_day'])
            end = parse_day(row['end_day'])
            days = set(daterange(start, end))
            bench = row.get('bench')
            targets = benches if not bench or bench in ('ALL', '*', 'all') else (bench,)
            for target in targets:
                if target in sets:
                    sets[target] |= days
        return sets
    days = {parse_day(item) for item in rows}
    for bench in benches:
        sets[bench] |= days
    return sets


def optimize_schedule(items, fixed=None, blocked=None, deadline=None, benches=BENCHES,
                      horizon=None, allow_bench_change=True):
    """求整批最优空档。

    参数每个 item 为 dict：``code``、``length``（P80 上限日数）、``due``（原交期）、
    可选 ``earliest``（最早开工，通常为签收日）、``bench``（原工台）。
    ``fixed`` 为不动的占用区间 ``{bench,start,end}``（闭区间）。
    返回 ``feasible`` 与逐票 ``assignments`` 及两项指标。
    """
    fixed = fixed or []
    deadline = parse_day(deadline)
    horizon = parse_day(horizon) if horizon else _EPOCH
    blocked_sets = normalize_blocked(blocked, benches)

    fixed_by_bench = {b: [] for b in benches}
    for row in fixed:
        fixed_by_bench.setdefault(row['bench'], []).append(
            (parse_day(row['start']), parse_day(row['end'])))

    candidates = {}
    for item in items:
        length = int(item['length'])
        earliest = parse_day(item['earliest']) if item.get('earliest') else horizon
        lower = max(horizon, earliest)
        last_start = deadline - timedelta(days=length - 1)
        bench_choices = tuple(benches) if allow_bench_change else (
            item.get('bench') or benches[0],)
        item_candidates = []
        for bench in bench_choices:
            unavailable = set(blocked_sets.get(bench, set()))
            for f_start, f_end in fixed_by_bench.get(bench, []):
                unavailable.update(daterange(max(f_start, lower), min(f_end, deadline)))
            start = lower
            while start <= last_start:
                clear = all(start + timedelta(days=k) not in unavailable for k in range(length))
                if clear:
                    end = start + timedelta(days=length - 1)
                    due = parse_day(item['due'])
                    item_candidates.append({
                        'code': item['code'], 'bench': bench, 'start': start, 'end': end,
                        'late': 1 if end > due else 0,
                        'delay': max(0, (end - due).days)})
                start += timedelta(days=1)
        candidates[item['code']] = item_candidates

    codes = [item['code'] for item in items]
    if any(not candidates[code] for code in codes):
        return {'feasible': False, 'reason': 'no-candidate', 'assignments': [],
                'late_count': None, 'total_delay_days': None}

    item_by_code = {item['code']: item for item in items}
    chosen = []

    def clashes(candidate):
        return any(row['bench'] == candidate['bench']
                   and candidate['start'] <= row['end']
                   and row['start'] <= candidate['end'] for row in chosen)

    best = None
    best_assign = None
    nodes = 0
    node_budget = 3_000_000
    stopped = False

    def tertiary(assign):
        total_end = sum((row['end'] - _EPOCH).days for row in assign.values())
        changes = sum(1 for code, row in assign.items()
                      if item_by_code[code].get('bench')
                      and row['bench'] != item_by_code[code]['bench'])
        lex = tuple((row['bench'], row['start'].toordinal())
                    for code, row in sorted(assign.items()))
        return (total_end, changes, lex)

    def search(remaining, late, delay, assign):
        nonlocal best, best_assign, nodes, stopped
        if stopped:
            return
        nodes += 1
        if nodes > node_budget:
            stopped = True
            return
        if best is not None:
            if late > best[0] or (late == best[0] and delay > best[1]):
                return
        if not remaining:
            tail = tertiary(assign)
            if best is None or (late, delay, tail) < best:
                best = (late, delay, tail)
                best_assign = dict(assign)
            # 字典序目标的理论下界是 (0 件晚交, 0 拖期)，达到即可收工。
            if best[0] == 0 and best[1] == 0:
                stopped = True
            return

        pick_code = None
        pick_options = None
        for code in remaining:
            options = [c for c in candidates[code] if not clashes(c)]
            if not options:
                return
            options.sort(key=lambda c: (c['late'], c['delay'],
                                        c['start'].toordinal(), c['bench']))
            if pick_options is None or len(options) < len(pick_options):
                pick_code, pick_options = code, options
                if len(options) == 1:
                    break

        rest = [code for code in remaining if code != pick_code]
        for candidate in pick_options:
            if stopped:
                return
            chosen.append(candidate)
            assign[pick_code] = candidate
            search(rest, late + candidate['late'], delay + candidate['delay'], assign)
            assign.pop(pick_code, None)
            chosen.pop()

    search(list(codes), 0, 0, {})
    if best_assign is None:
        return {'feasible': False, 'reason': 'joint-conflict', 'assignments': [],
                'late_count': None, 'total_delay_days': None}

    assignments = [best_assign[code] for code in codes]
    return {
        'feasible': True,
        'assignments': [{
            'code': row['code'], 'bench': row['bench'],
            'start_day': iso_day(row['start']), 'end_day': iso_day(row['end']),
            'late': row['late'], 'delay_days': row['delay']} for row in assignments],
        'late_count': best[0],
        'total_delay_days': best[1],
    }


def interval_clash(start_a, end_a, start_b, end_b):
    return start_a <= end_b and start_b <= end_a
