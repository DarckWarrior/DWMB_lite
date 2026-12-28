"""порядок просмотра в связях коллекции

Revision ID: a4d2e6f8b1c3
Revises: e7b9c3d5f1a4
Create Date: 2026-12-28 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a4d2e6f8b1c3"
down_revision: str | None = "e7b9c3d5f1a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "entity_relations",
        sa.Column("watch_position", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("entity_relations", "watch_position")
