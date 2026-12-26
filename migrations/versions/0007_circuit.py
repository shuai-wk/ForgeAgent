"""Provider-wide cooldown and expiring probe ownership."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.create_table(
        "provider_circuits",
        sa.Column("provider", sa.String(128), primary_key=True),
        sa.Column("failures", sa.Integer, nullable=False, server_default="0"),
        sa.Column("until", sa.DateTime(timezone=True)),
        sa.Column("probe", sa.Uuid),
        sa.Column("opened", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("provider_circuits")
