from sqlalchemy import CheckConstraint, Column, String, Table

from core.db import metadata

# 工台报停记录。bench 为空或 'ALL' 表示两座工台在停用起止日内都封住。
bench_closures = Table('bench_closures', metadata,
    Column('code', String(64), primary_key=True),
    Column('bench', String(64), nullable=True),
    Column('start_day', String(160), nullable=False),
    Column('end_day', String(160), nullable=False),
    Column('deadline_day', String(160), nullable=False),
    Column('reason', String(160), nullable=True),
    Column('state', String(160), nullable=False, default='生效'),
    CheckConstraint("state in ('生效','已撤销')"),
    CheckConstraint('end_day >= start_day'),
    CheckConstraint('deadline_day >= start_day'),
)
