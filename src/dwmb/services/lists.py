from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dwmb.db.models import Entity, ListItem, Review, UserList, UserRating
from dwmb.normalize import unique_slug
from dwmb.schemas import (
    ListCreate,
    ListDetail,
    ListItemDateUpdate,
    ListItemRead,
    ListRead,
    ListUpdate,
    RatingRead,
    ReviewCreate,
    ReviewRead,
)
from dwmb.services.entities import get_entity, to_mini
from dwmb.services.errors import ConflictError, NotFoundError, ValidationError


def _list_read(user_list: UserList, entity_count: int = 0) -> ListRead:
    return ListRead(
        id=user_list.id,
        name=user_list.name,
        slug=user_list.slug,
        description=user_list.description,
        is_system=user_list.is_system,
        system_code=user_list.system_code,
        entity_count=entity_count,
        created_at=user_list.created_at,
        updated_at=user_list.updated_at,
    )


async def list_lists(session: AsyncSession) -> list[ListRead]:
    rows = (
        await session.execute(
            select(UserList, func.count(ListItem.entity_id))
            .outerjoin(ListItem, ListItem.list_id == UserList.id)
            .group_by(UserList.id)
            .order_by(UserList.is_system.desc(), UserList.id.asc())
        )
    ).all()
    return [_list_read(user_list, int(count)) for user_list, count in rows]


async def get_list(session: AsyncSession, list_ref: int | str) -> UserList:
    if isinstance(list_ref, int) or str(list_ref).isdigit():
        user_list = await session.get(UserList, int(list_ref))
    else:
        user_list = await session.scalar(
            select(UserList).where((UserList.slug == str(list_ref)) | (UserList.system_code == str(list_ref)))
        )
    if user_list is None:
        raise NotFoundError(f"Список «{list_ref}» не найден")
    return user_list


async def get_list_detail(session: AsyncSession, list_ref: int | str, sort: str = "dated_desc") -> ListDetail:
    user_list = await get_list(session, list_ref)
    count = int(await session.scalar(select(func.count()).where(ListItem.list_id == user_list.id)) or 0)
    stmt = (
        select(ListItem, Entity)
        .join(Entity, Entity.id == ListItem.entity_id)
        .outerjoin(UserRating, UserRating.entity_id == Entity.id)
        .where(ListItem.list_id == user_list.id)
        .options(selectinload(Entity.media_assets), selectinload(Entity.rating), selectinload(Entity.titles))
    )
    order: list[ColumnElement[Any]]
    if sort == "dated_asc":
        order = [ListItem.dated_at.asc(), Entity.id.asc()]
    elif sort == "title":
        order = [func.lower(Entity.title).asc(), Entity.id.asc()]
    elif sort == "year_desc":
        order = [Entity.year.desc().nulls_last(), func.lower(Entity.title).asc()]
    elif sort == "year_asc":
        order = [Entity.year.asc().nulls_last(), func.lower(Entity.title).asc()]
    elif sort == "rating_desc":
        order = [
            UserRating.score.desc().nulls_last(),
            func.lower(Entity.title).asc(),
            Entity.id.asc(),
        ]
    elif sort == "rating_asc":
        order = [
            UserRating.score.asc().nulls_last(),
            func.lower(Entity.title).asc(),
            Entity.id.asc(),
        ]
    else:
        order = [ListItem.dated_at.desc(), ListItem.created_at.desc(), Entity.id.desc()]
    rows = (await session.execute(stmt.order_by(*order))).all()
    items = [
        ListItemRead(
            list_id=item.list_id,
            entity_id=item.entity_id,
            dated_at=item.dated_at,
            created_at=item.created_at,
            entity=to_mini(entity),
        )
        for item, entity in rows
    ]
    base = _list_read(user_list, count)
    return ListDetail(**base.model_dump(), items=items)


async def create_list(session: AsyncSession, data: ListCreate) -> ListRead:
    name = data.name.strip()
    if not name:
        raise ValidationError("Название списка не может быть пустым")
    duplicate = await session.scalar(select(UserList.id).where(func.lower(UserList.name) == name.lower()))
    if duplicate:
        raise ConflictError(f"Список «{name}» уже существует")
    slugs = set((await session.scalars(select(UserList.slug))).all())
    slug = unique_slug(data.slug or name, slugs)
    user_list = UserList(
        name=name,
        slug=slug,
        description=(data.description or "").strip() or None,
        is_system=False,
    )
    session.add(user_list)
    await session.commit()
    await session.refresh(user_list)
    return _list_read(user_list)


async def update_list(session: AsyncSession, list_id: int, data: ListUpdate) -> ListRead:
    user_list = await get_list(session, list_id)
    fields = data.model_fields_set
    if "name" in fields and data.name is not None:
        name = data.name.strip()
        if not name:
            raise ValidationError("Название списка не может быть пустым")
        duplicate = await session.scalar(
            select(UserList.id).where(func.lower(UserList.name) == name.lower(), UserList.id != list_id)
        )
        if duplicate:
            raise ConflictError(f"Список «{name}» уже существует")
        user_list.name = name
    if "description" in fields:
        user_list.description = (data.description or "").strip() or None
    await session.commit()
    await session.refresh(user_list)
    count = int(await session.scalar(select(func.count()).where(ListItem.list_id == list_id)) or 0)
    return _list_read(user_list, count)


async def delete_list(session: AsyncSession, list_id: int) -> None:
    user_list = await get_list(session, list_id)
    if user_list.is_system:
        raise ConflictError("Системный список удалить нельзя")
    await session.delete(user_list)
    await session.commit()


async def _list_item_read(
    session: AsyncSession, list_id: int, entity_id: int, dated_at: date | None = None
) -> ListItemRead:
    item = await session.get(ListItem, {"list_id": list_id, "entity_id": entity_id})
    if item is None:
        raise NotFoundError("Запись списка не найдена")
    entity = await get_entity(session, entity_id)
    return ListItemRead(
        list_id=item.list_id,
        entity_id=item.entity_id,
        dated_at=item.dated_at,
        created_at=item.created_at,
        entity=to_mini(entity),
    )


async def add_list_item(
    session: AsyncSession, list_id: int, entity_id: int, dated_at: date | None = None
) -> ListItemRead:
    await get_list(session, list_id)
    await get_entity(session, entity_id)
    values: dict[str, Any] = {"list_id": list_id, "entity_id": entity_id}
    if dated_at is not None:
        values["dated_at"] = dated_at
    stmt = pg_insert(ListItem).values(**values)
    if dated_at is not None:
        stmt = stmt.on_conflict_do_update(
            index_elements=["list_id", "entity_id"], set_={"dated_at": dated_at}
        )
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=["list_id", "entity_id"])
    await session.execute(stmt)
    await session.commit()
    return await _list_item_read(session, list_id, entity_id)


async def add_list_items_bulk(
    session: AsyncSession, list_id: int, entity_ids: list[int], dated_at: date | None = None
) -> dict[str, Any]:
    await get_list(session, list_id)
    unique_ids = list(dict.fromkeys(entity_ids))
    existing_ids = set((await session.scalars(select(Entity.id).where(Entity.id.in_(unique_ids)))).all())
    missing = [eid for eid in unique_ids if eid not in existing_ids]
    valid = [eid for eid in unique_ids if eid in existing_ids]
    if valid:
        values = [
            {"list_id": list_id, "entity_id": eid, **({"dated_at": dated_at} if dated_at else {})}
            for eid in valid
        ]
        stmt = pg_insert(ListItem).values(values)
        if dated_at is not None:
            stmt = stmt.on_conflict_do_update(
                index_elements=["list_id", "entity_id"], set_={"dated_at": dated_at}
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=["list_id", "entity_id"])
        await session.execute(stmt)
        await session.commit()
    return {"requested": len(unique_ids), "added": len(valid), "missing": missing}


async def update_list_item_date(
    session: AsyncSession, list_id: int, entity_id: int, data: ListItemDateUpdate
) -> ListItemRead:
    item = await session.get(ListItem, {"list_id": list_id, "entity_id": entity_id})
    if item is None:
        raise NotFoundError("Запись списка не найдена")
    item.dated_at = data.dated_at
    await session.commit()
    return await _list_item_read(session, list_id, entity_id)


async def remove_list_item(session: AsyncSession, list_id: int, entity_id: int) -> None:
    item = await session.get(ListItem, {"list_id": list_id, "entity_id": entity_id})
    if item is None:
        raise NotFoundError("Запись списка не найдена")
    await session.delete(item)
    await session.commit()


async def set_rating(session: AsyncSession, entity_id: int, score: int) -> RatingRead:
    if not 1 <= score <= 10:
        raise ValidationError("Оценка должна быть от 1 до 10")
    await get_entity(session, entity_id)
    stmt = (
        pg_insert(UserRating)
        .values(entity_id=entity_id, score=score)
        .on_conflict_do_update(index_elements=["entity_id"], set_={"score": score, "updated_at": func.now()})
    )
    await session.execute(stmt)
    await session.commit()
    rating = await session.get(UserRating, entity_id)
    if rating is None:
        raise NotFoundError("Оценка не сохранилась")
    await session.refresh(rating)
    return RatingRead.model_validate(rating)


async def delete_rating(session: AsyncSession, entity_id: int) -> None:
    await session.execute(delete(UserRating).where(UserRating.entity_id == entity_id))
    await session.commit()


async def add_review(session: AsyncSession, entity_id: int, data: ReviewCreate) -> ReviewRead:
    await get_entity(session, entity_id)
    source = data.source.strip().lower() or "local"
    external_id = data.external_id.strip() if data.external_id else None
    existing: Review | None = None
    if external_id is not None:
        existing = await session.scalar(
            select(Review).where(
                Review.entity_id == entity_id,
                Review.source == source,
                Review.external_id == external_id,
            )
        )
    if existing is not None:
        existing.author = data.author
        existing.title = data.title
        existing.body = data.body
        existing.normalized_score = data.normalized_score
        existing.original_score = data.original_score
        existing.url = data.url
        existing.is_spoiler = data.is_spoiler
        existing.published_at = data.published_at
        review = existing
    else:
        review = Review(
            entity_id=entity_id,
            source=source,
            external_id=external_id,
            author=(data.author or "").strip() or None,
            title=(data.title or "").strip() or None,
            body=data.body.strip(),
            normalized_score=data.normalized_score,
            original_score=data.original_score,
            url=data.url,
            is_spoiler=data.is_spoiler,
            published_at=data.published_at,
        )
        session.add(review)
    await session.commit()
    await session.refresh(review)
    return ReviewRead.model_validate(review)


async def delete_review(session: AsyncSession, review_id: int) -> None:
    review = await session.get(Review, review_id)
    if review is None:
        raise NotFoundError(f"Рецензия id={review_id} не найдена")
    await session.delete(review)
    await session.commit()


async def reviews_for_entity(session: AsyncSession, entity_id: int) -> list[ReviewRead]:
    rows = await session.scalars(
        select(Review)
        .where(Review.entity_id == entity_id)
        .order_by(Review.created_at.desc(), Review.id.desc())
    )
    return [ReviewRead.model_validate(review) for review in rows]
