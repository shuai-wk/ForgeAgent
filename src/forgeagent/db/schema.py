"""D2 schema slice. All amounts are USD, per-request precision 10^-9."""

from datetime import datetime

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


circuits = sa.Table(
    "provider_circuits",
    metadata,
    sa.Column("provider", sa.String(128), primary_key=True),
    sa.Column("failures", sa.Integer, nullable=False, server_default="0"),
    sa.Column("until", timestamp),
    sa.Column("probe", sa.Uuid),
    sa.Column("opened", timestamp),
)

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

projects.append_column(sa.Column("status", sa.String(16), nullable=False, server_default="active"))
projects.append_column(
    sa.Column("permission_version", sa.BigInteger, nullable=False, server_default="1")
)
projects.append_constraint(
    sa.CheckConstraint(
        "status in ('active','archived','deleting') AND permission_version>0", name="project_state"
    )
)


def created() -> sa.Column[datetime]:
    return sa.Column("created_at", timestamp, nullable=False, server_default=sa.func.now())


users = sa.Table(
    "users",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("username", sa.String(48), nullable=False, unique=True),
    sa.Column("password_hash", sa.Text, nullable=False),
    sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
    created(),
)

sessions = sa.Table(
    "sessions",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("user_id", sa.Uuid, sa.ForeignKey("users.id"), nullable=False, index=True),
    sa.Column("browser", sa.Boolean, nullable=False),
    sa.Column("expires_at", timestamp, nullable=False),
    sa.Column("revoked_at", timestamp),
    created(),
)

refresh = sa.Table(
    "refresh_tokens",
    metadata,
    sa.Column("digest", sa.String(64), primary_key=True),
    sa.Column("session_id", sa.Uuid, sa.ForeignKey("sessions.id"), nullable=False, index=True),
    sa.Column("replacement", sa.String(64), sa.ForeignKey("refresh_tokens.digest")),
    sa.Column("used_at", timestamp),
    created(),
)

members = sa.Table(
    "project_members",
    metadata,
    sa.Column("project_id", sa.Uuid, sa.ForeignKey("projects.id"), primary_key=True),
    sa.Column("user_id", sa.Uuid, sa.ForeignKey("users.id"), primary_key=True),
    sa.Column("role", sa.String(16), nullable=False),
    sa.CheckConstraint("role in ('Owner','Developer','Viewer')"),
    created(),
)

audit = sa.Table(
    "audit_logs",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("project_id", sa.Uuid, sa.ForeignKey("projects.id"), nullable=False),
    sa.Column("actor", sa.Uuid, sa.ForeignKey("users.id"), nullable=False),
    sa.Column("action", sa.String(48), nullable=False),
    sa.Column("target", sa.Uuid, nullable=False),
    sa.Column("request_id", sa.Uuid, nullable=False),
    sa.Column("result", sa.String(16), nullable=False),
    created(),
)

records = sa.Table(
    "idempotency_records",
    metadata,
    sa.Column("project_id", sa.Uuid, sa.ForeignKey("projects.id"), primary_key=True),
    sa.Column("user_id", sa.Uuid, sa.ForeignKey("users.id"), primary_key=True),
    sa.Column("operation", sa.String(32), primary_key=True),
    sa.Column("key", sa.String(100), primary_key=True),
    sa.Column("request_hash", sa.String(64), nullable=False),
    sa.Column("resource_id", sa.Uuid, nullable=False, unique=True),
    sa.Column("first_status", sa.Integer, nullable=False),
    sa.Column("expires_at", timestamp),
    created(),
)


tasks = sa.Table(
    "tasks",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("project_id", sa.Uuid, sa.ForeignKey("projects.id"), nullable=False),
    sa.ForeignKeyConstraint(
        ["project_id", "id"], ["task_budgets.project_id", "task_budgets.task_id"]
    ),
    sa.Column("creator", sa.Uuid, sa.ForeignKey("users.id"), nullable=False),
    sa.Column("revision", sa.Text, nullable=False),
    sa.Column("profile", sa.Text, nullable=False),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("phase", sa.Text, nullable=False),
    sa.Column("seq", sa.Integer, nullable=False),
    sa.Column("generation", sa.Integer, nullable=False),
    sa.Column("attempt", sa.Integer, nullable=False),
    sa.Column("lease", timestamp),
    sa.Column("due", timestamp, nullable=False),
    sa.Column("deadline", timestamp, nullable=False),
    sa.Column("hard_deadline", timestamp, nullable=False),
    sa.Column("checkpoint", sa.Uuid),
    sa.Column("workflow", sa.JSON, nullable=False, server_default=sa.text("'{}'::json")),
    sa.Column("report", sa.JSON),
    sa.Column("patch", sa.Text),
    sa.Column("patch_hash", sa.String(64)),
    sa.Column("error", sa.Text),
    created(),
    sa.CheckConstraint(
        "state in ('QUEUED','RUNNING','RETRY_WAIT','WAITING_APPROVAL','CANCELLING','SUCCEEDED','FAILED','TIMED_OUT','CANCELLED')"
    ),
    sa.CheckConstraint("(state in ('RUNNING','CANCELLING')) = (lease is not null)"),
    sa.CheckConstraint("(state='SUCCEEDED') = (patch is not null and patch_hash is not null)"),
    sa.Index("ix_task_scan", "state", "due"),
    sa.Index("ix_task_project", "project_id", "creator", "state"),
    sa.Index("ix_task_rate", "creator", "created_at"),
)

attempts = sa.Table(
    "task_attempts",
    metadata,
    sa.Column("task_id", sa.Uuid, sa.ForeignKey("tasks.id"), primary_key=True),
    sa.Column("attempt", sa.Integer, primary_key=True),
    sa.Column("worker", sa.Text, nullable=False),
    sa.Column("closed", timestamp),
    created(),
    sa.Index(
        "one_active_attempt", "task_id", unique=True, postgresql_where=sa.text("closed is null")
    ),
)

events = sa.Table(
    "task_events",
    metadata,
    sa.Column("task_id", sa.Uuid, sa.ForeignKey("tasks.id"), primary_key=True),
    sa.Column("seq", sa.Integer, primary_key=True),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("phase", sa.Text, nullable=False),
    sa.Column("attempt", sa.Integer, nullable=False),
    sa.Column("actor", sa.Uuid),
    sa.Column("request_id", sa.Uuid, nullable=False),
    created(),
)

outbox = sa.Table(
    "outbox_events",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("task_id", sa.Uuid, nullable=False),
    sa.Column("seq", sa.Integer, nullable=False),
    sa.ForeignKeyConstraint(["task_id", "seq"], ["task_events.task_id", "task_events.seq"]),
    sa.Column("topic", sa.Text, nullable=False),
    sa.Column("generation", sa.Integer, nullable=False),
    sa.Column("available", timestamp, nullable=False),
    sa.Column("ticket", sa.Uuid),
    sa.Column("tries", sa.Integer, nullable=False, server_default="0"),
    sa.Column("sent", timestamp),
    sa.Column("error", sa.Text),
    created(),
    sa.UniqueConstraint("task_id", "seq"),
    sa.Index("ix_outbox_pending", "available", postgresql_where=sa.text("sent is null")),
)

checkpoints = sa.Table(
    "checkpoints",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("task_id", sa.Uuid, nullable=False),
    sa.Column("attempt", sa.Integer, nullable=False),
    sa.ForeignKeyConstraint(
        ["task_id", "attempt"], ["task_attempts.task_id", "task_attempts.attempt"]
    ),
    sa.Column("parent", sa.Uuid, sa.ForeignKey("checkpoints.id")),
    sa.Column("payload", sa.JSON, nullable=False),
    sa.Column("digest", sa.String(64), nullable=False),
    created(),
)
operations = sa.Table(
    "runner_operations",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("task_id", sa.Uuid, nullable=False),
    sa.Column("attempt", sa.Integer, nullable=False),
    sa.ForeignKeyConstraint(
        ["task_id", "attempt"], ["task_attempts.task_id", "task_attempts.attempt"]
    ),
    sa.Column("stage", sa.Text, nullable=False),
    sa.Column("workspace", sa.String(64), nullable=False),
    created(),
)
