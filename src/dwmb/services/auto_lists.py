from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.models import (
    Category,
    Entity,
    EntityRelation,
    ExternalId,
    ListItem,
    MediaAsset,
    Review,
)
from dwmb.domain import AUTO_LIST_CODES, AUTO_LISTS, SystemListSeed

AUTO_LIST_DEFS: dict[str, SystemListSeed] = {item.code: item for item in AUTO_LISTS}

# Те же шаблоны, для которых имеет смысл проверять жанры/ключевые слова
# (см. refresh_missing, scope=tags).
_TAGS_TEMPLATES = ("movie", "series", "season", "clip", "book", "artist", "album", "song")
_KEYWORD_TEMPLATES = ("movie", "series", "season", "book", "artist", "album", "song")


def is_auto_list_code(code: str | None) -> bool:
    return bool(code and code in AUTO_LIST_CODES)


def auto_list_def(code: str) -> SystemListSeed | None:
    return AUTO_LIST_DEFS.get(code)


def _meta_array_present(key: str) -> Any:
    value = Entity.meta[key]
    return case(
        (func.jsonb_typeof(value) == "array", func.jsonb_array_length(value) > 0),
        else_=False,
    )


def auto_list_condition(code: str) -> ColumnElement[bool]:
    """Условие SQL для элементов автосписка."""
    if code == "missing-poster":
        return and_(
            ~exists(
                select(MediaAsset.id).where(
                    MediaAsset.entity_id == Entity.id,
                    MediaAsset.role == "poster",
                )
            ),
            or_(Entity.poster_url.is_(None), func.btrim(Entity.poster_url) == ""),
        )
    if code == "missing-relations":
        return ~exists(
            select(EntityRelation.id).where(
                or_(
                    EntityRelation.from_entity_id == Entity.id,
                    EntityRelation.to_entity_id == Entity.id,
                )
            )
        )
    if code == "missing-external-ids":
        return ~exists(select(ExternalId.id).where(ExternalId.entity_id == Entity.id))
    if code == "missing-genres":
        tags_categories = select(Category.id).where(Category.template.in_(_TAGS_TEMPLATES))
        keyword_categories = select(Category.id).where(Category.template.in_(_KEYWORD_TEMPLATES))
        return and_(
            Entity.category_id.in_(tags_categories),
            or_(
                ~_meta_array_present("genres"),
                and_(
                    Entity.category_id.in_(keyword_categories),
                    ~_meta_array_present("keywords"),
                ),
            ),
        )
    if code == "missing-description":
        return or_(Entity.description.is_(None), func.btrim(Entity.description) == "")
    if code == "missing-reviews":
        return ~exists(select(Review.id).where(Review.entity_id == Entity.id))
    if code == "missing-lists":
        return ~exists(select(ListItem.entity_id).where(ListItem.entity_id == Entity.id))
    raise ValueError(f"Неизвестный автосписок: {code}")


async def auto_list_counts(session: AsyncSession, codes: tuple[str, ...] | None = None) -> dict[str, int]:
    selected_codes = codes or tuple(AUTO_LIST_DEFS)
    result: dict[str, int] = {}
    for code in selected_codes:
        if code not in AUTO_LIST_DEFS:
            continue
        value = await session.scalar(select(func.count(Entity.id)).where(auto_list_condition(code)))
        result[code] = int(value or 0)
    return result


__all__ = [
    "AUTO_LIST_DEFS",
    "auto_list_condition",
    "auto_list_counts",
    "auto_list_def",
    "is_auto_list_code",
]
