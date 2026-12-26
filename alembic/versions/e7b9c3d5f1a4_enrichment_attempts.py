"""попытки массового обогащения недостающих данных

Revision ID: e7b9c3d5f1a4
Revises: c4e8a1f2b6d9
Create Date: 2026-12-26 17:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e7b9c3d5f1a4"
down_revision: str | None = "c4e8a1f2b6d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "enrichment_attempts",
        sa.Column("entity_id", sa.BigInteger(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=True),
        sa.Column("external_id", sa.Text(), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column(
            "attempted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["entity_id"], ["entities.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("entity_id", "scope"),
    )
    op.create_index(
        "ix_enrichment_attempts_scope_status",
        "enrichment_attempts",
        ["scope", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_enrichment_attempts_scope_status", table_name="enrichment_attempts")
    op.drop_table("enrichment_attempts")
