from sqlalchemy import CheckConstraint, Column, JSON, String, Table

from core.db import metadata

# 试排批次草稿：试排时落一份，确认时按编号取回并在锁内复核。
reschedule_batches = Table('reschedule_batches', metadata,
    Column('code', String(64), primary_key=True),
    Column('closure_code', String(64), nullable=True),
    Column('deadline_day', String(160), nullable=False),
    Column('scope_bench', String(64), nullable=True),
    Column('basis', String(64), nullable=True),
    Column('plan', JSON, nullable=False),
    Column('state', String(160), nullable=False, default='待确认'),
    Column('result', JSON, nullable=True),
    CheckConstraint("state in ('待确认','已确认','已失效')"),
)
