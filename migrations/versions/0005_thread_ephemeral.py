"""Mark a thread as ephemeral.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "thread",
        sa.Column("ephemeral", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        schema="agentman",
    )


def downgrade() -> None:
    op.drop_column("thread", "ephemeral", schema="agentman")
