from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.models import Category, UserList
from dwmb.domain import DEFAULT_CATEGORIES, DEFAULT_LISTS


async def seed_defaults(session: AsyncSession) -> None:
    """Идемпотентно создаёт системные категории и списки."""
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
    for list_item in DEFAULT_LISTS:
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
    await session.commit()
