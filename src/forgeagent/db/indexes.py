"""Immutable published builds, scoped through version -> repository -> project."""

from typing import Any

import sqlalchemy as sa

from .schema import created, metadata, timestamp


class Vector(sa.types.UserDefinedType[str]):
    cache_ok = True

    def __init__(self, dimension: int = 256) -> None:
        self.dimension = int(dimension)

    def get_col_spec(self, **kw: Any) -> str:
        return f"vector({self.dimension})"


repos = sa.Table(
    "repositories",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("project_id", sa.Uuid, sa.ForeignKey("projects.id"), nullable=False),
    sa.Column("catalog", sa.Text, nullable=False),
    sa.Column("current_version", sa.Uuid),
    sa.Column("desired_build", sa.Uuid),
    sa.UniqueConstraint("project_id", "catalog"),
    created(),
)
versions = sa.Table(
    "repository_versions",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("repo_id", sa.Uuid, sa.ForeignKey("repositories.id"), nullable=False),
    sa.Column("revision", sa.String(40), nullable=False),
    sa.Column("snapshot", sa.String(64), nullable=False),
    sa.Column("active", sa.Integer),
    sa.Column("latest", sa.Integer, nullable=False),
    sa.UniqueConstraint("repo_id", "revision"),
    created(),
)
builds = sa.Table(
    "index_builds",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("version_id", sa.Uuid, sa.ForeignKey("repository_versions.id"), nullable=False),
    sa.Column("generation", sa.Integer, nullable=False),
    sa.Column("creator", sa.Uuid, sa.ForeignKey("users.id"), nullable=False),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("error", sa.Text),
    sa.Column("model", sa.Text, nullable=False),
    sa.Column("parser", sa.Text, nullable=False),
    sa.Column("incremental", sa.Boolean, nullable=False),
    sa.Column("manifest", sa.JSON),
    sa.Column("reused", sa.Integer, nullable=False, server_default="0"),
    sa.Column("count", sa.Integer, nullable=False, server_default="0"),
    sa.UniqueConstraint("version_id", "generation"),
    sa.CheckConstraint("state in ('BUILDING','READY','FAILED','SUPERSEDED')"),
    created(),
)
batches = sa.Table(
    "index_batches",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("build_id", sa.Uuid, sa.ForeignKey("index_builds.id"), nullable=False),
    sa.Column("number", sa.Integer, nullable=False),
    sa.Column("checksum", sa.String(64), nullable=False),
    sa.Column("state", sa.Text, nullable=False),
    sa.Column("attempt", sa.Integer, nullable=False, server_default="0"),
    sa.Column("due", timestamp, nullable=False, server_default=sa.func.now()),
    sa.Column("sent", timestamp),
    sa.Column("outputs", sa.Integer, nullable=False, server_default="0"),
    sa.Column("error", sa.Text),
    sa.UniqueConstraint("build_id", "number"),
    sa.UniqueConstraint("build_id", "id"),
    sa.CheckConstraint("state in ('QUEUED','RUNNING','DONE','FAILED')"),
    sa.Index("ix_pending_index", "state", "due"),
    created(),
)
files = sa.Table(
    "code_files",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("build_id", sa.Uuid, sa.ForeignKey("index_builds.id"), nullable=False),
    sa.Column("path", sa.Text, nullable=False),
    sa.Column("checksum", sa.String(64), nullable=False),
    sa.Column("source", sa.Text, nullable=False),
    sa.Column("fallback", sa.Boolean, nullable=False),
    sa.UniqueConstraint("build_id", "path"),
    sa.UniqueConstraint("build_id", "id"),
)
chunks = sa.Table(
    "code_chunks",
    metadata,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("build_id", sa.Uuid, nullable=False),
    sa.Column("file_id", sa.Uuid, nullable=False),
    sa.Column("batch_id", sa.Uuid),
    sa.Column("first_line", sa.Integer, nullable=False),
    sa.Column("first_column", sa.Integer, nullable=False),
    sa.Column("syntax", sa.JSON, nullable=False),
    sa.Column("last_line", sa.Integer, nullable=False),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("symbol", sa.Text, nullable=False),
    sa.Column("signature", sa.Text, nullable=False),
    sa.Column("imports", sa.JSON, nullable=False),
    sa.Column("text", sa.Text, nullable=False),
    sa.Column("checksum", sa.String(64), nullable=False),
    sa.Column("terms", sa.JSON, nullable=False),
    sa.Column("embedding", Vector()),
    sa.ForeignKeyConstraint(["build_id", "file_id"], ["code_files.build_id", "code_files.id"]),
    sa.ForeignKeyConstraint(
        ["build_id", "batch_id"], ["index_batches.build_id", "index_batches.id"]
    ),
    sa.UniqueConstraint("build_id", "file_id", "first_line", "first_column"),
    sa.CheckConstraint("first_line>=1 and last_line>=first_line"),
    sa.Index("ix_chunks_symbols", "build_id", "symbol"),
)
