"""сезоны сериалов

Revision ID: b5e3f7a1c9d2
Revises: a4d2e6f8b1c3
Create Date: 2026-12-29 12:00:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b5e3f7a1c9d2"
down_revision: str | None = "a4d2e6f8b1c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONTAINS_DESCRIPTION = (
    "Иерархия: коллекция → произведения, сериал → сезоны и эпизоды, сезон → эпизоды, альбом → песни"
)
_OLD_CONTAINS_DESCRIPTION = "Иерархия: коллекция → произведения, сериал → эпизоды, альбом → песни"


def _append_jsonb_item(
    bind: sa.Connection,
    column: str,
    *,
    code: str,
    value_json: str,
) -> None:
    bind.execute(
        sa.text(
            f"""
            UPDATE relation_types
            SET {column} = {column} || CAST(:append AS jsonb), updated_at = now()
            WHERE is_system
              AND code = :code
              AND {column} IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM jsonb_array_elements({column}) AS item
                  WHERE item = CAST(:value AS jsonb)
              )
            """
        ),
        {
            "code": code,
            "value": value_json,
            "append": json.dumps([json.loads(value_json)], ensure_ascii=False),
        },
    )


def _remove_jsonb_item(bind: sa.Connection, column: str, *, code: str, value_json: str) -> None:
    bind.execute(
        sa.text(
            f"""
            UPDATE relation_types
            SET {column} = COALESCE(
                    (SELECT jsonb_agg(item)
                     FROM jsonb_array_elements({column}) AS item
                     WHERE item <> CAST(:value AS jsonb)),
                    '[]'::jsonb
                ),
                updated_at = now()
            WHERE is_system AND code = :code AND {column} IS NOT NULL
            """
        ),
        {"code": code, "value": value_json},
    )


def _ensure_contains_edge(
    bind: sa.Connection,
    *,
    from_entity_id: int,
    to_entity_id: int,
    position: int,
    attributes: dict[str, object],
) -> None:
    bind.execute(
        sa.text(
            """
            INSERT INTO entity_relations
                (from_entity_id, to_entity_id, relation_type, position, attributes)
            SELECT :from_id, :to_id, 'contains', :position, CAST(:attributes AS jsonb)
            WHERE NOT EXISTS (
                SELECT 1 FROM entity_relations
                WHERE from_entity_id = :from_id
                  AND to_entity_id = :to_id
                  AND relation_type = 'contains'
            )
            """
        ),
        {
            "from_id": from_entity_id,
            "to_id": to_entity_id,
            "position": position,
            "attributes": json.dumps(attributes, ensure_ascii=False),
        },
    )


def _ensure_external_id(
    bind: sa.Connection,
    *,
    entity_id: int,
    provider: str,
    external_id: str,
    url: str | None,
) -> None:
    exists_any = bind.execute(
        sa.text(
            """
            SELECT entity_id FROM external_ids
            WHERE provider = :provider AND external_id = :external_id
            """
        ),
        {"provider": provider, "external_id": external_id},
    ).scalar()
    if exists_any is not None:
        return
    bind.execute(
        sa.text(
            """
            INSERT INTO external_ids (entity_id, provider, external_id, url)
            VALUES (:entity_id, :provider, :external_id, :url)
            """
        ),
        {
            "entity_id": entity_id,
            "provider": provider,
            "external_id": external_id,
            "url": url,
        },
    )


def _rework_abyss_seasons(bind: sa.Connection) -> None:
    """Живая миграция #2174/#2175: сериал → сезон 1 и сезон 2, коллекция → сериал."""
    row_2174 = (
        bind.execute(
            sa.text(
                """
            SELECT e.id, e.title, e.description, e.year, e.end_year, e.poster_url,
                   e.meta, e.category_id, c.slug, c.template
            FROM entities e
            JOIN categories c ON c.id = e.category_id
            WHERE e.id = 2174
            """
            )
        )
        .mappings()
        .first()
    )
    if row_2174 is None or row_2174["template"] != "series":
        return
    tmdb_ext = bind.execute(
        sa.text(
            """
            SELECT external_id FROM external_ids
            WHERE entity_id = 2174 AND provider = 'tmdb'
            """
        )
    ).scalar()
    if tmdb_ext != "tv:72636":
        return

    anime_season_category_id = bind.execute(
        sa.text("SELECT id FROM categories WHERE slug = 'anime-season'")
    ).scalar()
    if anime_season_category_id is None:
        return
    anime_series_category_id = row_2174["category_id"]

    parent_id = bind.execute(
        sa.text(
            """
            SELECT e.id
            FROM entities e
            JOIN categories c ON c.id = e.category_id
            WHERE c.template = 'series'
              AND e.id <> 2174
              AND EXISTS (
                  SELECT 1 FROM external_ids x
                  WHERE x.entity_id = e.id
                    AND x.provider = 'tmdb'
                    AND x.external_id = 'tv:72636'
              )
            ORDER BY e.id
            LIMIT 1
            """
        )
    ).scalar()
    parent_meta = dict(row_2174["meta"] or {})
    if parent_id is None:
        parent_id = bind.execute(
            sa.text(
                """
                INSERT INTO entities
                    (category_id, title, description, year, end_year, poster_url, meta)
                VALUES
                    (:category_id, :title, :description, :year, :end_year, :poster_url,
                     CAST(:meta AS jsonb))
                RETURNING id
                """
            ),
            {
                "category_id": anime_series_category_id,
                "title": row_2174["title"] or "Созданный в Бездне",
                "description": row_2174["description"],
                "year": row_2174["year"],
                "end_year": row_2174["end_year"],
                "poster_url": row_2174["poster_url"],
                "meta": json.dumps(parent_meta, ensure_ascii=False),
            },
        ).scalar_one()
        bind.execute(
            sa.text(
                """
                INSERT INTO entity_titles
                    (entity_id, title, normalized_title, language_code, title_type, is_primary)
                SELECT :parent_id, title, normalized_title, language_code, title_type, is_primary
                FROM entity_titles
                WHERE entity_id = 2174
                """
            ),
            {"parent_id": parent_id},
        )
    parent_id = int(parent_id)

    # Общесериальные внешние ID и кэш TMDB переносятся на родительский сериал.
    bind.execute(
        sa.text(
            """
            UPDATE external_ids
            SET entity_id = :parent_id
            WHERE entity_id = 2174
              AND (
                  (provider = 'tmdb' AND external_id = 'tv:72636')
                  OR (provider = 'imdb' AND external_id = 'tt7222086')
              )
            """
        ),
        {"parent_id": parent_id},
    )
    bind.execute(
        sa.text(
            """
            UPDATE source_records
            SET entity_id = :parent_id
            WHERE entity_id = 2174
              AND provider = 'tmdb'
              AND external_id = 'tv:72636'
            """
        ),
        {"parent_id": parent_id},
    )
    _ensure_external_id(
        bind,
        entity_id=parent_id,
        provider="tmdb",
        external_id="tv:72636",
        url="https://www.themoviedb.org/tv/72636",
    )
    _ensure_external_id(
        bind,
        entity_id=parent_id,
        provider="imdb",
        external_id="tt7222086",
        url="https://www.imdb.com/title/tt7222086/",
    )
    _ensure_external_id(
        bind,
        entity_id=parent_id,
        provider="anilist",
        external_id="anilist:97986",
        url="https://anilist.co/anime/97986",
    )

    # #2174 становится первым сезоном.
    season1_meta = dict(row_2174["meta"] or {})
    season1_meta["season_number"] = 1
    season1_meta["episodes_count"] = 13
    season1_meta.pop("seasons_count", None)
    season1_meta.pop("imdb_id", None)
    season1_meta.pop("tmdb_id", None)
    bind.execute(
        sa.text(
            """
            UPDATE entities
            SET category_id = :category_id,
                meta = CAST(:meta AS jsonb),
                updated_at = now()
            WHERE id = 2174
            """
        ),
        {
            "category_id": anime_season_category_id,
            "meta": json.dumps(season1_meta, ensure_ascii=False),
        },
    )
    _ensure_external_id(
        bind,
        entity_id=2174,
        provider="tmdb",
        external_id="season:72636:1",
        url="https://www.themoviedb.org/tv/72636/season/1",
    )
    _ensure_contains_edge(
        bind,
        from_entity_id=parent_id,
        to_entity_id=2174,
        position=1,
        attributes={"season_number": 1},
    )
    bind.execute(
        sa.text(
            """
            UPDATE entity_relations
            SET position = (attributes->>'episode_number')::int
            WHERE from_entity_id = 2174
              AND relation_type = 'contains'
              AND (attributes->>'season_number') = '1'
              AND (attributes->>'episode_number') ~ '^[0-9]+$'
            """
        )
    )

    row_2175 = (
        bind.execute(
            sa.text(
                """
            SELECT e.id, e.title, e.meta, e.category_id, c.template
            FROM entities e
            JOIN categories c ON c.id = e.category_id
            WHERE e.id = 2175
            """
            )
        )
        .mappings()
        .first()
    )
    if (
        row_2175 is not None
        and row_2175["template"] == "series"
        and "бездн" in str(row_2175["title"]).casefold()
    ):
        season2_meta = dict(row_2175["meta"] or {})
        season2_meta["season_number"] = 2
        season2_meta["episodes_count"] = 12
        season2_meta.pop("seasons_count", None)
        season2_meta.pop("world_art_type", None)
        bind.execute(
            sa.text(
                """
                UPDATE entities
                SET category_id = :category_id,
                    meta = CAST(:meta AS jsonb),
                    updated_at = now()
                WHERE id = 2175
                """
            ),
            {
                "category_id": anime_season_category_id,
                "meta": json.dumps(season2_meta, ensure_ascii=False),
            },
        )
        _ensure_external_id(
            bind,
            entity_id=2175,
            provider="tmdb",
            external_id="season:72636:2",
            url="https://www.themoviedb.org/tv/72636/season/2",
        )
        _ensure_external_id(
            bind,
            entity_id=2175,
            provider="anilist",
            external_id="anilist:114745",
            url="https://anilist.co/anime/114745",
        )
        _ensure_contains_edge(
            bind,
            from_entity_id=parent_id,
            to_entity_id=2175,
            position=2,
            attributes={"season_number": 2},
        )
        # Эпизоды второго сезона переносятся с #2174 на #2175 без дублей.
        bind.execute(
            sa.text(
                """
                DELETE FROM entity_relations old
                USING entity_relations existing
                WHERE old.from_entity_id = 2174
                  AND old.relation_type = 'contains'
                  AND (old.attributes->>'season_number') = '2'
                  AND existing.from_entity_id = 2175
                  AND existing.to_entity_id = old.to_entity_id
                  AND existing.relation_type = 'contains'
                """
            )
        )
        bind.execute(
            sa.text(
                """
                UPDATE entity_relations
                SET from_entity_id = 2175,
                    position = CASE
                        WHEN (attributes->>'episode_number') ~ '^[0-9]+$'
                        THEN (attributes->>'episode_number')::int
                        ELSE position
                    END
                WHERE from_entity_id = 2174
                  AND relation_type = 'contains'
                  AND (attributes->>'season_number') = '2'
                """
            )
        )

    # Кредиты сериала копируются на родительский сериал (сезоны получат свои).
    bind.execute(
        sa.text(
            """
            INSERT INTO entity_relations
                (from_entity_id, to_entity_id, relation_type, position, attributes)
            SELECT :parent_id, r.to_entity_id, r.relation_type, r.position, r.attributes
            FROM entity_relations r
            WHERE r.from_entity_id = 2174
              AND r.relation_type IN ('directed_by', 'written_by', 'starring')
              AND NOT EXISTS (
                  SELECT 1 FROM entity_relations existing
                  WHERE existing.from_entity_id = :parent_id
                    AND existing.to_entity_id = r.to_entity_id
                    AND existing.relation_type = r.relation_type
              )
            """
        ),
        {"parent_id": parent_id},
    )

    # В коллекции #35313 сериал заменяет бывший сезон.
    collection_new = bind.execute(
        sa.text(
            """
            SELECT id FROM entity_relations
            WHERE from_entity_id = 35313
              AND to_entity_id = :parent_id
              AND relation_type = 'contains'
            """
        ),
        {"parent_id": parent_id},
    ).scalar()
    collection_old = bind.execute(
        sa.text(
            """
            SELECT id FROM entity_relations
            WHERE from_entity_id = 35313
              AND to_entity_id = 2174
              AND relation_type = 'contains'
            """
        )
    ).scalar()
    if collection_old is not None:
        if collection_new is not None:
            bind.execute(
                sa.text("DELETE FROM entity_relations WHERE id = :id"),
                {"id": collection_old},
            )
        else:
            bind.execute(
                sa.text("UPDATE entity_relations SET to_entity_id = :parent_id WHERE id = :id"),
                {"id": collection_old, "parent_id": parent_id},
            )


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            INSERT INTO categories (slug, name, section, template, is_system)
            VALUES
                ('season', 'Сезон', 'video', 'season', true),
                ('anime-season', 'Сезон аниме', 'video', 'season', true)
            ON CONFLICT DO NOTHING
            """
        )
    )
    _append_jsonb_item(bind, "allowed_from", code="contains", value_json='"season"')
    _append_jsonb_item(bind, "allowed_to", code="contains", value_json='"season"')
    _append_jsonb_item(bind, "allowed_pairs", code="contains", value_json='["series","season"]')
    _append_jsonb_item(bind, "allowed_pairs", code="contains", value_json='["season","episode"]')
    for code in (
        "adaptation_of",
        "directed_by",
        "written_by",
        "starring",
        "follows",
        "spin_off_of",
    ):
        _append_jsonb_item(bind, "allowed_from", code=code, value_json='"season"')
    for code in ("follows", "spin_off_of"):
        _append_jsonb_item(bind, "allowed_to", code=code, value_json='"season"')
    bind.execute(
        sa.text(
            """
            UPDATE relation_types
            SET description = :new_description, updated_at = now()
            WHERE is_system
              AND code = 'contains'
              AND description = :old_description
            """
        ),
        {"new_description": _CONTAINS_DESCRIPTION, "old_description": _OLD_CONTAINS_DESCRIPTION},
    )
    _rework_abyss_seasons(bind)


def downgrade() -> None:
    bind = op.get_bind()
    for code in ("follows", "spin_off_of"):
        _remove_jsonb_item(bind, "allowed_to", code=code, value_json='"season"')
    for code in (
        "adaptation_of",
        "directed_by",
        "written_by",
        "starring",
        "follows",
        "spin_off_of",
    ):
        _remove_jsonb_item(bind, "allowed_from", code=code, value_json='"season"')
    _remove_jsonb_item(bind, "allowed_pairs", code="contains", value_json='["series","season"]')
    _remove_jsonb_item(bind, "allowed_pairs", code="contains", value_json='["season","episode"]')
    _remove_jsonb_item(bind, "allowed_from", code="contains", value_json='"season"')
    _remove_jsonb_item(bind, "allowed_to", code="contains", value_json='"season"')
    bind.execute(
        sa.text(
            """
            UPDATE relation_types
            SET description = :old_description, updated_at = now()
            WHERE is_system
              AND code = 'contains'
              AND description = :new_description
            """
        ),
        {"new_description": _CONTAINS_DESCRIPTION, "old_description": _OLD_CONTAINS_DESCRIPTION},
    )
    bind.execute(
        sa.text(
            """
            DELETE FROM categories
            WHERE slug IN ('season', 'anime-season')
              AND is_system = true
              AND NOT EXISTS (SELECT 1 FROM entities WHERE entities.category_id = categories.id)
            """
        )
    )
