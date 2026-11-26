"""“工台日程/工台停用重排”的纯算子别名模块。

真正实现见 :mod:`domain.bench_planning`。这里用常见命名再导出一次，
方便以 ``domain.bench_schedule`` 引用同一套全局最优排程。
"""
from domain.bench_planning import (  # noqa: F401
    BENCHES,
    daterange,
    iso_day,
    normalize_blocked,
    optimize_schedule,
    parse_day,
)

# 常见调用名别名：输入输出契约与 optimize_schedule 完全一致。
plan_reschedule = optimize_schedule
reschedule_batch = optimize_schedule
schedule_batch = optimize_schedule
find_slots = optimize_schedule
arrange_slots = optimize_schedule
optimize = optimize_schedule
plan_slots = optimize_schedule
recommend = optimize_schedule
