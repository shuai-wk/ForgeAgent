"""Versioned code index and exact vector retrieval."""

from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("""
        CREATE TABLE repositories (
            id UUID NOT NULL,
            project_id UUID NOT NULL,
            catalog TEXT NOT NULL,
            current_version UUID,
            desired_build UUID,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (project_id, catalog),
            FOREIGN KEY(project_id) REFERENCES projects (id)
        )
    """)
    op.execute("""
        CREATE TABLE repository_versions (
            id UUID NOT NULL,
            repo_id UUID NOT NULL,
            revision VARCHAR(40) NOT NULL,
            snapshot VARCHAR(64) NOT NULL,
            active INTEGER,
            latest INTEGER NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (repo_id, revision),
            FOREIGN KEY(repo_id) REFERENCES repositories (id)
        )
    """)
    op.execute("""
        CREATE TABLE index_builds (
            id UUID NOT NULL,
            version_id UUID NOT NULL,
            generation INTEGER NOT NULL,
            creator UUID NOT NULL,
            state TEXT NOT NULL,
            error TEXT,
            model TEXT NOT NULL,
            parser TEXT NOT NULL,
            incremental BOOLEAN NOT NULL,
            manifest JSON,
            reused INTEGER DEFAULT '0' NOT NULL,
            count INTEGER DEFAULT '0' NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (version_id, generation),
            CHECK (state in ('BUILDING','READY','FAILED','SUPERSEDED')),
            FOREIGN KEY(version_id) REFERENCES repository_versions (id),
            FOREIGN KEY(creator) REFERENCES users (id)
        )
    """)
    op.execute("""
        CREATE TABLE code_files (
            id UUID NOT NULL,
            build_id UUID NOT NULL,
            path TEXT NOT NULL,
            checksum VARCHAR(64) NOT NULL,
            source TEXT NOT NULL,
            fallback BOOLEAN NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (build_id, path),
            UNIQUE (build_id, id),
            FOREIGN KEY(build_id) REFERENCES index_builds (id)
        )
    """)
    op.execute("""
        CREATE TABLE index_batches (
            id UUID NOT NULL,
            build_id UUID NOT NULL,
            number INTEGER NOT NULL,
            checksum VARCHAR(64) NOT NULL,
            state TEXT NOT NULL,
            attempt INTEGER DEFAULT '0' NOT NULL,
            due TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            sent TIMESTAMP WITH TIME ZONE,
            outputs INTEGER DEFAULT '0' NOT NULL,
            error TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (build_id, number),
            UNIQUE (build_id, id),
            CHECK (state in ('QUEUED','RUNNING','DONE','FAILED')),
            FOREIGN KEY(build_id) REFERENCES index_builds (id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_pending_index ON index_batches (state, due)
    """)
    op.execute("""
        CREATE TABLE code_chunks (
            id UUID NOT NULL,
            build_id UUID NOT NULL,
            file_id UUID NOT NULL,
            batch_id UUID,
            first_line INTEGER NOT NULL,
            first_column INTEGER NOT NULL,
            syntax JSON NOT NULL,
            last_line INTEGER NOT NULL,
            kind TEXT NOT NULL,
            symbol TEXT NOT NULL,
            signature TEXT NOT NULL,
            imports JSON NOT NULL,
            text TEXT NOT NULL,
            checksum VARCHAR(64) NOT NULL,
            terms JSON NOT NULL,
            embedding vector(256),
            PRIMARY KEY (id),
            FOREIGN KEY(build_id, file_id) REFERENCES code_files (build_id, id),
            FOREIGN KEY(build_id, batch_id) REFERENCES index_batches (build_id, id),
            UNIQUE (build_id, file_id, first_line, first_column),
            CHECK (first_line>=1 and last_line>=first_line)
        )
    """)
    op.execute("""
        CREATE INDEX ix_chunks_symbols ON code_chunks (build_id, symbol)
    """)


def downgrade() -> None:
    op.drop_table("code_chunks")
    op.drop_table("index_batches")
    op.drop_table("code_files")
    op.drop_table("index_builds")
    op.drop_table("repository_versions")
    op.drop_table("repositories")
