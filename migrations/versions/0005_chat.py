"""Personal conversations, replayable messages and SSE admission."""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE conversations (
            id UUID NOT NULL,
            build_id UUID NOT NULL,
            owner UUID NOT NULL,
            title VARCHAR(100) NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            FOREIGN KEY(build_id) REFERENCES index_builds (id),
            FOREIGN KEY(owner) REFERENCES users (id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_conversation_owner ON conversations (owner, build_id)
    """)
    op.execute("""
        CREATE TABLE messages (
            id UUID NOT NULL,
            conversation_id UUID NOT NULL,
            position INTEGER NOT NULL,
            role TEXT NOT NULL,
            parent UUID,
            retry_of UUID,
            content TEXT NOT NULL,
            status TEXT NOT NULL,
            seq INTEGER DEFAULT '0' NOT NULL,
            citations JSON NOT NULL,
            context JSON NOT NULL,
            usage JSON NOT NULL,
            model TEXT,
            error TEXT,
            due TIMESTAMP WITH TIME ZONE,
            deadline TIMESTAMP WITH TIME ZONE,
            first_delta TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (conversation_id, position),
            UNIQUE (conversation_id, id),
            FOREIGN KEY(conversation_id, parent) REFERENCES messages (conversation_id, id),
            FOREIGN KEY(conversation_id, retry_of) REFERENCES messages (conversation_id, id),
            CHECK (position>0 AND seq>=0 AND (parent IS NULL OR parent<>id) AND (retry_of IS NULL OR retry_of<>id)),
            CHECK ((role='user' AND status='COMPLETE' AND parent IS NULL) OR (role='assistant' AND parent IS NOT NULL AND status IN ('QUEUED','GENERATING','COMPLETE','INCOMPLETE','CANCELLED'))),
            FOREIGN KEY(conversation_id) REFERENCES conversations (id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_message_dispatch ON messages (status, due)
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_pending_answer ON messages (conversation_id) WHERE status in ('QUEUED','GENERATING')
    """)
    op.execute("""
        CREATE TABLE message_events (
            message_id UUID NOT NULL,
            seq INTEGER NOT NULL,
            kind TEXT NOT NULL,
            payload JSON NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (message_id, seq),
            FOREIGN KEY(message_id) REFERENCES messages (id)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_answer_end ON message_events (message_id) WHERE kind='end'
    """)
    op.execute("""
        CREATE TABLE stream_leases (
            id UUID NOT NULL,
            owner UUID NOT NULL,
            expires TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (id),
            FOREIGN KEY(owner) REFERENCES users (id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_stream_owner ON stream_leases (owner, expires)
    """)


def downgrade() -> None:
    op.drop_table("stream_leases")
    op.drop_table("message_events")
    op.drop_table("messages")
    op.drop_table("conversations")
