"""флаги «Скачать» и «Скачано» у записей списков

Revision ID: b3c5d7e9f1a2
Revises: f1a2b3c4d5e6
Create Date: 2026-12-26 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b3c5d7e9f1a2"
down_revision: str | None = "f1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "list_items",
        sa.Column("to_download", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "list_items",
        sa.Column("downloaded", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("list_items", "downloaded")
    op.drop_column("list_items", "to_download")
