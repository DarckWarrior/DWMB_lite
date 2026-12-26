"""категории клипов: Видео-Клип, AMV и Мульт-Клип

Revision ID: f1a2b3c4d5e6
Revises: e4b7c2a9d1f3
Create Date: 2026-12-25 23:40:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "f1a2b3c4d5e6"
down_revision: str | None = "e4b7c2a9d1f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE categories
        SET name = 'Видео-Клип'
        WHERE slug = 'clip'
          AND is_system = true
          AND name = 'Клип'
        """
    )
    op.execute(
        """
        INSERT INTO categories (slug, name, section, template, is_system)
        VALUES
            ('amv', 'AMV', 'video', 'clip', true),
            ('cartoon-clip', 'Мульт-Клип', 'video', 'clip', true)
        ON CONFLICT DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE categories
        SET name = 'Клип'
        WHERE slug = 'clip'
          AND is_system = true
          AND name = 'Видео-Клип'
        """
    )
    op.execute(
        """
        DELETE FROM categories
        WHERE slug IN ('amv', 'cartoon-clip')
          AND is_system = true
          AND NOT EXISTS (SELECT 1 FROM entities WHERE entities.category_id = categories.id)
        """
    )
