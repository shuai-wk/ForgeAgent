"""D2 schema slice. All amounts are USD, per-request precision 10^-9."""

import sqlalchemy as sa
from sqlalchemy.schema import SchemaItem

metadata = sa.MetaData()
amount = sa.Numeric(20, 9)
timestamp = sa.DateTime(timezone=True)


def quota_columns() -> list[SchemaItem]:
    return [
        sa.Column("max_calls", sa.Integer, nullable=False),
        sa.Column("max_tokens", sa.BigInteger, nullable=False),
        sa.Column("max_cost", amount, nullable=False),
        sa.CheckConstraint("max_calls >= 0 AND max_tokens >= 0 AND max_cost >= 0"),
        sa.Column("created_at", timestamp, nullable=False, server_default=sa.func.now()),
    ]


projects = sa.Table(
    "projects",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("name", sa.String(128), nullable=False),
    *quota_columns(),
)

budgets = sa.Table(
    "task_budgets",
    metadata,
    sa.Column("task_id", sa.Uuid, primary_key=True),
    sa.Column("project_id", sa.Uuid, sa.ForeignKey("projects.id"), nullable=False),
    sa.UniqueConstraint("project_id", "task_id"),
    *quota_columns(),
)

calls = sa.Table(
    "model_calls",
    metadata,
    sa.Column("request_id", sa.Uuid, primary_key=True),
    sa.Column("project_id", sa.Uuid, nullable=False),
    sa.Column("task_id", sa.Uuid, nullable=False),
    sa.ForeignKeyConstraint(
        ["project_id", "task_id"], ["task_budgets.project_id", "task_budgets.task_id"]
    ),
    sa.Column("logical_id", sa.Uuid, nullable=False),
    sa.Column("attempt", sa.Integer, nullable=False),
    sa.UniqueConstraint("task_id", "logical_id", "attempt"),
    sa.Column("provider", sa.String(128), nullable=False),
    sa.Column("model", sa.String(128), nullable=False),
    sa.Column("prompt_version", sa.String(128), nullable=False),
    sa.Column("price_version", sa.String(128), nullable=False),
    sa.Column("config_hash", sa.String(64), nullable=False),
    sa.Column("reserved_input", sa.Integer, nullable=False),
    sa.Column("reserved_output", sa.Integer, nullable=False),
    sa.Column("reserved_cost", amount, nullable=False),
    sa.Column("input_tokens", sa.Integer),
    sa.Column("output_tokens", sa.Integer),
    sa.Column("actual_cost", amount),
    sa.Column("status", sa.String(16), nullable=False),
    sa.Column("error_code", sa.String(64)),
    sa.Column("elapsed_ms", sa.BigInteger),
    sa.Column("created_at", timestamp, nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint(
        "attempt BETWEEN 1 AND 3 AND reserved_input > 0 AND reserved_output > 0 AND reserved_cost >= 0"
    ),
    sa.CheckConstraint("config_hash ~ '^[0-9a-f]{64}$'"),
    sa.CheckConstraint("status IN ('RESERVED','SETTLED','UNKNOWN')"),
    sa.CheckConstraint(
        "(status = 'SETTLED' AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL "
        "AND actual_cost IS NOT NULL AND input_tokens >= 0 AND output_tokens >= 0 AND actual_cost >= 0) "
        "OR (status <> 'SETTLED' AND input_tokens IS NULL AND output_tokens IS NULL AND actual_cost IS NULL)"
    ),
    sa.Index("ix_calls_scope", "project_id", "task_id"),
)
