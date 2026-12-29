"""исправление пар шаблонов contains для сезонов

Revision ID: c6f8a2b4d1e3
Revises: b5e3f7a1c9d2
Create Date: 2026-12-29 12:20:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c6f8a2b4d1e3"
down_revision: str | None = "b5e3f7a1c9d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _append_pair(bind: sa.Connection, pair: list[str]) -> None:
    pair_json = json.dumps(pair, ensure_ascii=False)
    bind.execute(
        sa.text(
            """
            UPDATE relation_types
            SET allowed_pairs = allowed_pairs || CAST(:append AS jsonb), updated_at = now()
            WHERE is_system
              AND code = 'contains'
              AND allowed_pairs IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM jsonb_array_elements(allowed_pairs) AS item
                  WHERE item = CAST(:pair AS jsonb)
              )
            """
        ),
        {"pair": pair_json, "append": json.dumps([pair], ensure_ascii=False)},
    )


def upgrade() -> None:
    bind = op.get_bind()
    # Удаляет ошибочно добавленные строковые элементы и дубли пар.
    bind.execute(
        sa.text(
            """
            UPDATE relation_types
            SET allowed_pairs = COALESCE(
                    (
                        SELECT jsonb_agg(elem ORDER BY first_ord)
                        FROM (
                            SELECT elem, MIN(ord) AS first_ord
                            FROM jsonb_array_elements(allowed_pairs) WITH ORDINALITY AS t(elem, ord)
                            WHERE jsonb_typeof(elem) = 'array'
                            GROUP BY elem
                        ) AS unique_items
                    ),
                    '[]'::jsonb
                ),
                updated_at = now()
            WHERE is_system
              AND code = 'contains'
              AND allowed_pairs IS NOT NULL
            """
        )
    )
    _append_pair(bind, ["series", "season"])
    _append_pair(bind, ["season", "episode"])


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            UPDATE relation_types
            SET allowed_pairs = COALESCE(
                    (
                        SELECT jsonb_agg(elem)
                        FROM jsonb_array_elements(allowed_pairs) AS elem
                        WHERE elem NOT IN (CAST(:series_season AS jsonb), CAST(:season_episode AS jsonb))
                    ),
                    '[]'::jsonb
                ),
                updated_at = now()
            WHERE is_system
              AND code = 'contains'
              AND allowed_pairs IS NOT NULL
            """
        ),
        {
            "series_season": json.dumps(["series", "season"]),
            "season_episode": json.dumps(["season", "episode"]),
        },
    )
