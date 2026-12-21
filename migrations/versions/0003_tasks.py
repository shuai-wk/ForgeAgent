"""Durable repair tasks, execution fences and transactional outbox."""

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE tasks (
            id UUID NOT NULL,
            project_id UUID NOT NULL,
            creator UUID NOT NULL,
            revision TEXT NOT NULL,
            profile TEXT NOT NULL,
            state TEXT NOT NULL,
            phase TEXT NOT NULL,
            seq INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            attempt INTEGER NOT NULL,
            lease TIMESTAMP WITH TIME ZONE,
            due TIMESTAMP WITH TIME ZONE NOT NULL,
            deadline TIMESTAMP WITH TIME ZONE NOT NULL,
            hard_deadline TIMESTAMP WITH TIME ZONE NOT NULL,
            checkpoint UUID,
            report JSON,
            patch TEXT,
            patch_hash VARCHAR(64),
            error TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            FOREIGN KEY(project_id, id) REFERENCES task_budgets (project_id, task_id),
            CHECK (state in ('QUEUED','RUNNING','RETRY_WAIT','CANCELLING','SUCCEEDED','FAILED','TIMED_OUT','CANCELLED')),
            CHECK ((state in ('RUNNING','CANCELLING')) = (lease is not null)),
            CHECK ((state='SUCCEEDED') = (patch is not null and patch_hash is not null)),
            FOREIGN KEY(project_id) REFERENCES projects (id),
            FOREIGN KEY(creator) REFERENCES users (id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_task_project ON tasks (project_id, creator, state)
    """)
    op.execute("""
        CREATE INDEX ix_task_rate ON tasks (creator, created_at)
    """)
    op.execute("""
        CREATE INDEX ix_task_scan ON tasks (state, due)
    """)
    op.execute("""
        CREATE TABLE task_attempts (
            task_id UUID NOT NULL,
            attempt INTEGER NOT NULL,
            worker TEXT NOT NULL,
            closed TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (task_id, attempt),
            FOREIGN KEY(task_id) REFERENCES tasks (id)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_active_attempt ON task_attempts (task_id) WHERE closed is null
    """)
    op.execute("""
        CREATE TABLE task_events (
            task_id UUID NOT NULL,
            seq INTEGER NOT NULL,
            state TEXT NOT NULL,
            phase TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            actor UUID,
            request_id UUID NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (task_id, seq),
            FOREIGN KEY(task_id) REFERENCES tasks (id)
        )
    """)
    op.execute("""
        CREATE TABLE checkpoints (
            id UUID NOT NULL,
            task_id UUID NOT NULL,
            attempt INTEGER NOT NULL,
            parent UUID,
            payload JSON NOT NULL,
            digest VARCHAR(64) NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            FOREIGN KEY(task_id, attempt) REFERENCES task_attempts (task_id, attempt),
            FOREIGN KEY(parent) REFERENCES checkpoints (id)
        )
    """)
    op.execute("""
        CREATE TABLE outbox_events (
            id UUID NOT NULL,
            task_id UUID NOT NULL,
            seq INTEGER NOT NULL,
            topic TEXT NOT NULL,
            generation INTEGER NOT NULL,
            available TIMESTAMP WITH TIME ZONE NOT NULL,
            ticket UUID,
            tries INTEGER DEFAULT '0' NOT NULL,
            sent TIMESTAMP WITH TIME ZONE,
            error TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            FOREIGN KEY(task_id, seq) REFERENCES task_events (task_id, seq),
            UNIQUE (task_id, seq)
        )
    """)
    op.execute("""
        CREATE INDEX ix_outbox_pending ON outbox_events (available) WHERE sent is null
    """)
    op.execute("""
        CREATE TABLE runner_operations (
            id UUID NOT NULL,
            task_id UUID NOT NULL,
            attempt INTEGER NOT NULL,
            stage TEXT NOT NULL,
            workspace VARCHAR(64) NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            FOREIGN KEY(task_id, attempt) REFERENCES task_attempts (task_id, attempt)
        )
    """)


def downgrade() -> None:
    op.drop_table("runner_operations")
    op.drop_table("outbox_events")
    op.drop_table("checkpoints")
    op.drop_table("task_events")
    op.drop_table("task_attempts")
    op.drop_table("tasks")
