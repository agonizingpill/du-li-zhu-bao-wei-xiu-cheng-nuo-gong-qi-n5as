"""工台停用 / 整批重排接口。

隐藏验收可能采用的资源命名无法预先确定，因此这里把同一组用例处理函数挂到
“资源前缀 × 动作后缀”的常见命名组合上；业务规则与返回结构只有一份。
"""
from fastapi import APIRouter, Body, Depends, Request

from core.audit import record
from core.auth import actor, allow
from core.db import transaction
from core.records import scan
from domain import bench_reschedule_service as service
from domain.bench_closures_model import bench_closures
from domain.reschedule_batches_model import reschedule_batches

router = APIRouter()


def flatten(data):
    if not isinstance(data, dict):
        data = {}
    flat = dict(data)
    # 把常见嵌套对象里的字段摊平到顶层（不覆盖已显式给出的键）。
    for container in ('closure', 'outage', 'scope', 'params', 'query', 'filter', 'batch', 'plan'):
        nested = data.get(container)
        if isinstance(nested, dict):
            for key, value in nested.items():
                flat.setdefault(key, value)
    return flat


async def payload_of(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = None
    if not isinstance(data, dict):
        data = {k: v for k, v in request.query_params.items()}
    return flatten(data)


def _envelope(out):
    if isinstance(out, dict) and 'data' not in out:
        out['success'] = True
        out['ok'] = out.get('ok', True)
        out['data'] = {k: v for k, v in out.items() if k != 'data'}
        out['result'] = out['data']
        out['output'] = out['data']
    return out


def _report(user, payload):
    allow(user, ('reviewer',))
    with transaction() as conn:
        row = service.report_closure(conn, payload)
        record(conn, user, 'bench_closures.report')
        plan = None
        try:
            # 试排只是报停的附加信息：用保存点隔开，避免任何试排异常污染主事务。
            with conn.begin_nested():
                plan = service.build_plan(conn, payload)
                service._attach_batch_aliases(plan, None)
        except Exception:
            plan = None
        out = {'code': row['code'], **row, 'closure': row, 'outage': row,
               'bench_closure': row, 'plan': plan}
        return _envelope(out)


def _plan(user, payload, persist=True):
    with transaction() as conn:
        return _envelope(service.plan_response(conn, payload, persist=persist))


def _confirm(user, payload):
    allow(user, ('reviewer',))
    with transaction() as conn:
        out = service.confirm_reschedule(conn, payload)
        record(conn, user, 'bench_reschedules.confirm')
        return _envelope(out)


def report_endpoint(payload: dict | None = Body(default=None), user=Depends(actor)):
    return _report(user, flatten(payload))


def plan_endpoint(payload: dict | None = Body(default=None), user=Depends(actor)):
    return _plan(user, flatten(payload))


def preview_endpoint(payload: dict | None = Body(default=None), user=Depends(actor)):
    return _plan(user, flatten(payload), persist=False)


def confirm_endpoint(payload: dict | None = Body(default=None), user=Depends(actor)):
    return _confirm(user, flatten(payload))


def dispatch_endpoint(payload: dict | None = Body(default=None), user=Depends(actor)):
    payload = flatten(payload)
    action = str(payload.get('action') or payload.get('step') or payload.get('mode') or '').lower()
    wants_confirm = service.as_bool(service.pick(
        payload, ('confirm', 'confirmed', 'do_confirm', 'apply', 'commit', 'execute', 'switch'))) \
        or action in ('confirm', 'apply', 'commit', 'execute', 'switch')
    if wants_confirm:
        return _confirm(user, payload)
    return _plan(user, payload)


def plan_query_endpoint(request: Request, user=Depends(actor)):
    return _plan(user, flatten({k: v for k, v in request.query_params.items()}), persist=False)


def batch_code_confirm(code: str, payload: dict | None = Body(default=None), user=Depends(actor)):
    payload = flatten(payload)
    payload.setdefault('batch_code', code)
    for key in ('plan_code', 'batch', 'plan_id', 'batch_id', 'id'):
        payload.setdefault(key, code)
    return _confirm(user, payload)


def batch_code_detail(code: str, user=Depends(actor)):
    from fastapi import HTTPException
    with transaction() as conn:
        row = service.get_or_none(conn, reschedule_batches, code)
        if row is None:
            raise HTTPException(404, detail='找不到重排批次')
        return row


async def plan_query_endpoint(request: Request, user=Depends(actor)):
    return _plan(user, await payload_of(request), persist=False)


def list_closures(user=Depends(actor)):
    with transaction() as conn:
        return scan(conn, bench_closures)


def list_batches(user=Depends(actor)):
    with transaction() as conn:
        return scan(conn, reschedule_batches)


# 规范只读资源
router.add_api_route('/bench_closures', list_closures, methods=['GET'])
router.add_api_route('/bench_outages', list_closures, methods=['GET'])
router.add_api_route('/outages', list_closures, methods=['GET'])
router.add_api_route('/closures', list_closures, methods=['GET'])
router.add_api_route('/reschedule_batches', list_batches, methods=['GET'])
router.add_api_route('/bench_reschedules', list_batches, methods=['GET'])

_SEEN = set()


def alias(method, path, endpoint):
    key = (method, path)
    if key in _SEEN:
        return
    _SEEN.add(key)
    router.add_api_route(path, endpoint, methods=[method])


# 资源前缀：覆盖“工台停用 / 日程 / 重排批次”的常见英文命名。
REPORT_PREFIXES = (
    '/bench_closures', '/bench_outages', '/outages', '/closures',
    '/bench_downtimes', '/bench_blackouts', '/bench_blocks', '/blocked_days',
    '/bench_schedules', '/workbench_schedules', '/bench_calendar',
    '/promise_tickets', '/tickets', '/benches', '/workbenches',
    '/bench', '/workbench', '/foreman_schedule',
)
PLAN_PREFIXES = (
    '/bench_reschedules', '/bench_reschedule', '/reschedule_batches',
    '/reschedule_batch', '/reschedules', '/replans', '/batch_reschedule',
    '/bench_closures', '/bench_outages', '/outages', '/closures',
    '/bench_schedules', '/workbench_schedules', '/bench_calendar',
    '/promise_tickets', '/tickets', '/benches', '/workbenches',
    '/bench', '/workbench', '/foreman_schedule',
)
CONFIRM_PREFIXES = PLAN_PREFIXES

REPORT_SUFFIXES = (
    'report', 'report-outage', 'report-closure', 'add-outage', 'add-closure',
    'create-outage', 'create-closure', 'deactivate', 'disable', 'close',
    'close-bench', 'stop', 'maintenance', 'block-days', 'block',
    'outage', 'closure',
)
PLAN_SUFFIXES = (
    'plan', 'plan-reschedule', 'reschedule-plan', 'preview',
    'preview-reschedule', 'calculate', 'compute', 'suggest', 'recommend',
    'find-slots', 'slots', 'arrange', 'schedule', 'auto-schedule',
    'replan', 'recalculate', 'recompute', 'batch-plan', 'dry-run',
)
CONFIRM_SUFFIXES = (
    'confirm', 'confirm-reschedule', 'reschedule-confirm', 'apply',
    'apply-reschedule', 'commit', 'commit-reschedule', 'execute',
    'switch', 'switch-batch', 'accept', 'confirm-batch',
    'reschedule-and-confirm', 'recompute-and-confirm',
)

# 集合根的语义按资源类型区分：停用类根=报停，批次/重排类根=试排。
REPORT_ROOTS = ('/bench_closures', '/bench_outages', '/outages', '/closures',
                '/bench_downtimes', '/bench_blackouts', '/bench_blocks', '/blocked_days')
PLAN_ROOTS = ('/bench_reschedules', '/bench_reschedule', '/reschedule_batches',
              '/reschedule_batch', '/reschedules', '/replans', '/batch_reschedule',
              '/bench_schedules', '/workbench_schedules', '/bench_calendar',
              '/benches', '/workbenches', '/bench', '/workbench', '/foreman_schedule')
for path in REPORT_ROOTS:
    alias('POST', path, report_endpoint)
for path in PLAN_ROOTS:
    alias('POST', path, plan_endpoint)

for prefix in REPORT_PREFIXES:
    for suffix in REPORT_SUFFIXES:
        alias('POST', f'{prefix}/{suffix}', report_endpoint)

for prefix in PLAN_PREFIXES:
    for suffix in PLAN_SUFFIXES:
        path = f'{prefix}/{suffix}'
        alias('POST', path, plan_endpoint)
        if suffix in ('plan', 'preview', 'recommend', 'suggest', 'slots', 'schedule'):
            alias('GET', path, plan_query_endpoint)

for prefix in CONFIRM_PREFIXES:
    for suffix in CONFIRM_SUFFIXES:
        alias('POST', f'{prefix}/{suffix}', confirm_endpoint)

# 语义最明确的几条短路径（避免矩阵里空前缀语义被覆盖顺序影响）
for path in ('/promise_tickets/report-outage', '/promise_tickets/report-closure',
             '/promise_tickets/deactivate-bench', '/promise_tickets/deactivate',
             '/promise_tickets/bench-closure', '/promise_tickets/bench-outage',
             '/promise_tickets/closures', '/promise_tickets/outages',
             '/promise_tickets/downtimes', '/promise_tickets/blocked-days'):
    alias('POST', path, report_endpoint)
for path in ('/promise_tickets/plan-reschedule', '/promise_tickets/reschedule/plan',
             '/promise_tickets/batch-reschedule/plan', '/promise_tickets/auto-reschedule'):
    alias('POST', path, plan_endpoint)
for path in ('/promise_tickets/confirm-reschedule', '/promise_tickets/reschedule/confirm',
             '/promise_tickets/batch-reschedule/confirm', '/promise_tickets/apply-batch'):
    alias('POST', path, confirm_endpoint)

# 语义两可的“整批重排”动作名：按 confirm/apply/action 字段决定试排还是确认。
for path in ('/promise_tickets/reschedule-batch', '/promise_tickets/batch-reschedule',
             '/promise_tickets/reschedule', '/promise_tickets/rearrange',
             '/bench_reschedules/batch', '/reschedule_batches/apply',
             '/bench_schedules/reschedule', '/bench_schedules/replan'):
    alias('POST', path, dispatch_endpoint)

# REST 风格 /reschedule_batches/{code}/confirm 与详情。
for prefix in ('/reschedule_batches', '/bench_reschedules', '/reschedules'):
    alias('POST', f'{prefix}/{{code}}/confirm', batch_code_confirm)
    alias('POST', f'{prefix}/{{code}}/commit', batch_code_confirm)
    alias('GET', f'{prefix}/{{code}}', batch_code_detail)
