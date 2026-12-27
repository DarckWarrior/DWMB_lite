from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.models import Category, RelationType, UserList
from dwmb.domain import AUTO_LISTS, DEFAULT_CATEGORIES, DEFAULT_LISTS, RELATION_TYPES

DEFAULTS_SEED_LOCK_KEY = 73_010_001


async def seed_defaults(session: AsyncSession) -> None:
    """Идемпотентно создаёт системные категории, списки и типы связей."""
    # Блокировка на транзакцию защищает от гонки web/worker при первом запуске.
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": DEFAULTS_SEED_LOCK_KEY})
    existing_categories = set((await session.scalars(select(Category.slug))).all())
    for item in DEFAULT_CATEGORIES:
        if item.slug not in existing_categories:
            session.add(
                Category(
                    slug=item.slug,
                    name=item.name,
                    section=item.section,
                    template=item.template,
                    is_system=item.is_system,
                )
            )
    existing_lists = set((await session.scalars(select(UserList.slug))).all())
    for list_item in (*DEFAULT_LISTS, *AUTO_LISTS):
        if list_item.code not in existing_lists:
            session.add(
                UserList(
                    name=list_item.name,
                    slug=list_item.code,
                    description=list_item.description,
                    is_system=True,
                    system_code=list_item.code,
                )
            )
    existing_relation_types = set((await session.scalars(select(RelationType.code))).all())
    for definition in RELATION_TYPES.values():
        if definition.code in existing_relation_types:
            continue
        session.add(
            RelationType(
                code=definition.code,
                forward_label=definition.forward_label,
                reverse_label=definition.reverse_label,
                hierarchical=definition.hierarchical,
                allowed_from=sorted(definition.allowed_from) if definition.allowed_from else None,
                allowed_to=sorted(definition.allowed_to) if definition.allowed_to else None,
                allowed_pairs=(
                    [list(pair) for pair in sorted(definition.allowed_pairs)]
                    if definition.allowed_pairs
                    else None
                ),
                description=definition.description or None,
                is_system=True,
                sort_order=definition.sort_order,
            )
        )
    await session.commit()
