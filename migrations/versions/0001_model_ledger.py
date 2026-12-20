"""model_ledger

Revision ID: 0001
Revises:
Create Date: 2026-12-20 21:09:21.323750

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "projects",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("max_calls", sa.Integer(), nullable=False),
        sa.Column("max_tokens", sa.BigInteger(), nullable=False),
        sa.Column("max_cost", sa.Numeric(precision=20, scale=9), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("max_calls >= 0 AND max_tokens >= 0 AND max_cost >= 0"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "task_budgets",
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("max_calls", sa.Integer(), nullable=False),
        sa.Column("max_tokens", sa.BigInteger(), nullable=False),
        sa.Column("max_cost", sa.Numeric(precision=20, scale=9), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("max_calls >= 0 AND max_tokens >= 0 AND max_cost >= 0"),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
        ),
        sa.PrimaryKeyConstraint("task_id"),
        sa.UniqueConstraint("project_id", "task_id"),
    )
    op.create_table(
        "model_calls",
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("logical_id", sa.Uuid(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=128), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("prompt_version", sa.String(length=128), nullable=False),
        sa.Column("price_version", sa.String(length=128), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("reserved_input", sa.Integer(), nullable=False),
        sa.Column("reserved_output", sa.Integer(), nullable=False),
        sa.Column("reserved_cost", sa.Numeric(precision=20, scale=9), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_cost", sa.Numeric(precision=20, scale=9), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("elapsed_ms", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'SETTLED' AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL AND actual_cost IS NOT NULL AND input_tokens >= 0 AND output_tokens >= 0 AND actual_cost >= 0) OR (status <> 'SETTLED' AND input_tokens IS NULL AND output_tokens IS NULL AND actual_cost IS NULL)"
        ),
        sa.CheckConstraint("config_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("status IN ('RESERVED','SETTLED','UNKNOWN')"),
        sa.CheckConstraint(
            "attempt BETWEEN 1 AND 3 AND reserved_input > 0 AND reserved_output > 0 AND reserved_cost >= 0"
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "task_id"],
            ["task_budgets.project_id", "task_budgets.task_id"],
        ),
        sa.PrimaryKeyConstraint("request_id"),
        sa.UniqueConstraint("task_id", "logical_id", "attempt"),
    )
    op.create_index("ix_calls_scope", "model_calls", ["project_id", "task_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_calls_scope", table_name="model_calls")
    op.drop_table("model_calls")
    op.drop_table("task_budgets")
    op.drop_table("projects")
