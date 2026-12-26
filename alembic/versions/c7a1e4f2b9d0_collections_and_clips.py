"""коллекции и клипы: переименование системной категории, категория клипа

Revision ID: c7a1e4f2b9d0
Revises: b9dcb7fd878b
Create Date: 2026-12-25 19:40:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "c7a1e4f2b9d0"
down_revision: str | None = "b9dcb7fd878b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Системная категория franchise теперь называется «Коллекция» (slug не меняем).
    op.execute(
        """
        UPDATE categories
        SET name = 'Коллекция'
        WHERE slug = 'franchise'
          AND is_system = true
          AND NOT EXISTS (
              SELECT 1 FROM categories WHERE name = 'Коллекция' AND slug <> 'franchise'
          )
        """
    )
    op.execute(
        """
        INSERT INTO categories (slug, name, section, template, is_system)
        VALUES ('clip', 'Клип', 'video', 'clip', true)
        ON CONFLICT DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE categories
        SET name = 'Франшиза'
        WHERE slug = 'franchise'
          AND is_system = true
          AND name = 'Коллекция'
        """
    )
    op.execute(
        """
        DELETE FROM categories
        WHERE slug = 'clip'
          AND is_system = true
          AND NOT EXISTS (SELECT 1 FROM entities WHERE entities.category_id = categories.id)
        """
    )
