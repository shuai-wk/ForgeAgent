import sqlalchemy as sa

from .indexes import builds
from .schema import created, metadata, timestamp

threads = sa.Table(
    "conversations",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("build_id", sa.Uuid, sa.ForeignKey(builds.c.id), nullable=False),
    sa.Column("owner", sa.Uuid, sa.ForeignKey("users.id"), nullable=False),
    sa.Column("title", sa.String(100), nullable=False),
    created(),
    sa.Index("ix_conversation_owner", "owner", "build_id"),
)

messages = sa.Table(
    "messages",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("conversation_id", sa.Uuid, sa.ForeignKey("conversations.id"), nullable=False),
    sa.Column("position", sa.Integer, nullable=False),
    sa.Column("role", sa.Text, nullable=False),
    sa.Column("parent", sa.Uuid),
    sa.Column("retry_of", sa.Uuid),
    sa.Column("content", sa.Text, nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("seq", sa.Integer, nullable=False, server_default="0"),
    sa.Column("citations", sa.JSON, nullable=False),
    sa.Column("context", sa.JSON, nullable=False),
    sa.Column("usage", sa.JSON, nullable=False),
    sa.Column("model", sa.Text),
    sa.Column("error", sa.Text),
    sa.Column("due", timestamp),
    sa.Column("deadline", timestamp),
    sa.Column("first_delta", timestamp),
    created(),
    sa.UniqueConstraint("conversation_id", "position"),
    sa.UniqueConstraint("conversation_id", "id"),
    sa.ForeignKeyConstraint(
        ["conversation_id", "parent"], ["messages.conversation_id", "messages.id"]
    ),
    sa.ForeignKeyConstraint(
        ["conversation_id", "retry_of"], ["messages.conversation_id", "messages.id"]
    ),
    sa.CheckConstraint(
        "position>0 AND seq>=0 AND (parent IS NULL OR parent<>id) AND (retry_of IS NULL OR retry_of<>id)"
    ),
    sa.CheckConstraint(
        "(role='user' AND status='COMPLETE' AND parent IS NULL) OR (role='assistant' AND parent IS NOT NULL AND status IN ('QUEUED','GENERATING','COMPLETE','INCOMPLETE','CANCELLED'))"
    ),
    sa.Index(
        "one_pending_answer",
        "conversation_id",
        unique=True,
        postgresql_where=sa.text("status in ('QUEUED','GENERATING')"),
    ),
    sa.Index("ix_message_dispatch", "status", "due"),
)

events = sa.Table(
    "message_events",
    metadata,
    sa.Column("message_id", sa.Uuid, sa.ForeignKey("messages.id"), primary_key=True),
    sa.Column("seq", sa.Integer, primary_key=True),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("payload", sa.JSON, nullable=False),
    created(),
    sa.Index("one_answer_end", "message_id", unique=True, postgresql_where=sa.text("kind='end'")),
)

streams = sa.Table(
    "stream_leases",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("owner", sa.Uuid, sa.ForeignKey("users.id"), nullable=False),
    sa.Column("expires", timestamp, nullable=False),
    sa.Index("ix_stream_owner", "owner", "expires"),
)
