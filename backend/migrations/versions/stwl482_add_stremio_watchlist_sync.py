"""add Stremio library <-> watchlist sync columns

Revision ID: stwl482
Revises: lol2merge481
Create Date: 2026-12-03
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "stwl482"
down_revision = "lol2merge481"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "media_server_connections",
        sa.Column("stremio_sync_watchlist", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column(
        "media_server_connections",
        sa.Column("stremio_push_watchlist", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column(
        "media_server_connections",
        sa.Column("stremio_watchlist_synced_keys", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("media_server_connections", "stremio_watchlist_synced_keys")
    op.drop_column("media_server_connections", "stremio_push_watchlist")
    op.drop_column("media_server_connections", "stremio_sync_watchlist")
