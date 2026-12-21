"""Durable repair plans and approval waits."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def states(wait: bool) -> None:
    op.drop_constraint("tasks_state_check", "tasks", type_="check")
    options = (
        "'QUEUED','RUNNING','RETRY_WAIT','CANCELLING','SUCCEEDED','FAILED','TIMED_OUT','CANCELLED'"
    )
    if wait:
        options += ",'WAITING_APPROVAL'"
    op.create_check_constraint("tasks_state_check", "tasks", f"state IN ({options})")


def upgrade() -> None:
    states(True)
    op.add_column(
        "tasks",
        sa.Column("workflow", sa.JSON, nullable=False, server_default=sa.text("'{}'::json")),
    )


def downgrade() -> None:
    states(False)
    op.drop_column("tasks", "workflow")
