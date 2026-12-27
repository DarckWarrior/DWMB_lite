from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import ColumnElement, delete, false, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dwmb.db.models import Category, Entity, ListItem, Review, UserList, UserRating
from dwmb.normalize import unique_slug
from dwmb.schemas import (
    ListCreate,
    ListDetail,
    ListItemRead,
    ListItemUpdate,
    ListRead,
    ListUpdate,
    RatingRead,
    ReviewCreate,
    ReviewRead,
)
from dwmb.services.auto_lists import (
    auto_list_condition,
    auto_list_counts,
    is_auto_list_code,
)
from dwmb.services.entities import get_entity, to_mini
from dwmb.services.errors import ConflictError, NotFoundError, ValidationError

DEFAULT_LIST_SORT = "dated_desc"
LIST_SORT_FIELDS: tuple[tuple[str, str], ...] = (
    ("title", "Название"),
    ("rating", "Оценка"),
    ("category", "Категория"),
    ("year", "Год"),
    ("dated", "Дата"),
    ("to_download", "Скачать"),
    ("downloaded", "Скачано"),
)
AUTO_LIST_SORT_FIELDS: tuple[tuple[str, str], ...] = tuple(
    item for item in LIST_SORT_FIELDS if item[0] in {"title", "rating", "category", "year"}
)
_SORT_OPTIONS: dict[str, tuple[str, str]] = {
    "title_asc": ("title", "asc"),
    "title_desc": ("title", "desc"),
    "rating_desc": ("rating", "desc"),
    "rating_asc": ("rating", "asc"),
    "category_asc": ("category", "asc"),
    "category_desc": ("category", "desc"),
    "year_desc": ("year", "desc"),
    "year_asc": ("year", "asc"),
    "dated_desc": ("dated", "desc"),
    "dated_asc": ("dated", "asc"),
    "to_download_desc": ("to_download", "desc"),
    "to_download_asc": ("to_download", "asc"),
    "downloaded_desc": ("downloaded", "desc"),
    "downloaded_asc": ("downloaded", "asc"),
}
_SORT_ALIASES = {"title": "title_asc"}
_DEFAULT_SORT_DIRECTIONS = {
    "title": "asc",
    "rating": "desc",
    "category": "asc",
    "year": "desc",
    "dated": "desc",
    "to_download": "desc",
    "downloaded": "desc",
}


@dataclass(frozen=True)
class ListFilters:
    title: str | None = None
    ratings: tuple[int | None, ...] = ()
    categories: tuple[str, ...] = ()
    year_from: int | None = None
    year_to: int | None = None
    dated_from: date | None = None
    dated_to: date | None = None
    to_download: bool | None = None
    downloaded: bool | None = None

    @property
    def active(self) -> bool:
        return (
            bool(self.title)
            or bool(self.ratings)
            or bool(self.categories)
            or self.year_from is not None
            or self.year_to is not None
            or self.dated_from is not None
            or self.dated_to is not None
            or self.to_download is not None
            or self.downloaded is not None
        )

    @property
    def rating_values(self) -> tuple[str, ...]:
        return tuple("none" if rating is None else str(rating) for rating in self.ratings)

    @property
    def to_download_param(self) -> str:
        if self.to_download is None:
            return ""
        return "yes" if self.to_download else "no"

    @property
    def downloaded_param(self) -> str:
        if self.downloaded is None:
            return ""
        return "yes" if self.downloaded else "no"


def normalize_list_sort(sort: str | None) -> str:
    value = (sort or "").strip()
    value = _SORT_ALIASES.get(value, value)
    return value if value in _SORT_OPTIONS else DEFAULT_LIST_SORT


def list_sort_state(sort: str | None) -> tuple[str, str]:
    return _SORT_OPTIONS[normalize_list_sort(sort)]


def toggle_list_sort(sort: str | None, field: str) -> str:
    current_field, current_direction = list_sort_state(sort)
    if current_field == field:
        direction = "asc" if current_direction == "desc" else "desc"
    else:
        direction = _DEFAULT_SORT_DIRECTIONS.get(field, "asc")
    return f"{field}_{direction}"


def _last(values: list[str]) -> str | None:
    return values[-1] if values else None


def _parse_int_filter(raw: str | None) -> int | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_date_filter(raw: str | None) -> date | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def parse_flag_filter(value: str | bool | None) -> bool | None:
    if isinstance(value, bool):
        return value
    token = (value or "").strip().lower()
    if token in {"yes", "true", "1", "on", "да"}:
        return True
    if token in {"no", "false", "0", "off", "нет"}:
        return False
    return None


def parse_rating_filters(values: Iterable[str]) -> tuple[int | None, ...]:
    ratings: list[int] = []
    include_unrated = False
    for raw in values:
        for token in str(raw).split(","):
            value = token.strip().lower()
            if not value:
                continue
            if value in {"none", "no", "unrated", "без"}:
                include_unrated = True
                continue
            parsed = _parse_int_filter(value)
            if parsed is not None and 1 <= parsed <= 10 and parsed not in ratings:
                ratings.append(parsed)
    result: list[int | None] = []
    result.extend(sorted(ratings))
    if include_unrated:
        result.append(None)
    return tuple(result)


def parse_category_filters(values: Iterable[str]) -> tuple[str, ...]:
    categories: list[str] = []
    for raw in values:
        for token in str(raw).split(","):
            slug = token.strip()
            if slug and slug not in categories:
                categories.append(slug)
    return tuple(categories)


def parse_list_filters(pairs: Iterable[tuple[str, str]]) -> ListFilters:
    grouped: dict[str, list[str]] = {}
    for key, value in pairs:
        grouped.setdefault(key, []).append(value)
    title = next((value.strip() for value in reversed(grouped.get("title", [])) if value.strip()), None)
    return ListFilters(
        title=title,
        ratings=parse_rating_filters(grouped.get("rating", [])),
        categories=parse_category_filters(grouped.get("category", [])),
        year_from=_parse_int_filter(_last(grouped.get("year_from", []))),
        year_to=_parse_int_filter(_last(grouped.get("year_to", []))),
        dated_from=_parse_date_filter(_last(grouped.get("dated_from", []))),
        dated_to=_parse_date_filter(_last(grouped.get("dated_to", []))),
        to_download=parse_flag_filter(_last(grouped.get("to_download", []))),
        downloaded=parse_flag_filter(_last(grouped.get("downloaded", []))),
    )


def list_query_pairs(sort: str | None = None, filters: ListFilters | None = None) -> list[tuple[str, str]]:
    filters = filters or ListFilters()
    pairs: list[tuple[str, str]] = []
    sort_code = normalize_list_sort(sort)
    if sort_code != DEFAULT_LIST_SORT:
        pairs.append(("sort", sort_code))
    if filters.title:
        pairs.append(("title", filters.title))
    for rating in filters.ratings:
        pairs.append(("rating", "none" if rating is None else str(rating)))
    for category in filters.categories:
        pairs.append(("category", category))
    if filters.year_from is not None:
        pairs.append(("year_from", str(filters.year_from)))
    if filters.year_to is not None:
        pairs.append(("year_to", str(filters.year_to)))
    if filters.dated_from is not None:
        pairs.append(("dated_from", filters.dated_from.isoformat()))
    if filters.dated_to is not None:
        pairs.append(("dated_to", filters.dated_to.isoformat()))
    if filters.to_download is not None:
        pairs.append(("to_download", "yes" if filters.to_download else "no"))
    if filters.downloaded is not None:
        pairs.append(("downloaded", "yes" if filters.downloaded else "no"))
    return pairs


def list_detail_url(slug: str, sort: str | None = None, filters: ListFilters | None = None) -> str:
    query = urlencode(list_query_pairs(sort, filters))
    return f"/lists/{slug}?{query}" if query else f"/lists/{slug}"


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filter_conditions(filters: ListFilters) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if filters.title:
        conditions.append(Entity.title.ilike(f"%{_escape_like(filters.title)}%", escape="\\"))
    if filters.ratings:
        scores = [rating for rating in filters.ratings if rating is not None]
        includes_unrated = None in filters.ratings
        if scores and includes_unrated:
            conditions.append(or_(UserRating.score.in_(scores), UserRating.entity_id.is_(None)))
        elif scores:
            conditions.append(UserRating.score.in_(scores))
        else:
            conditions.append(UserRating.entity_id.is_(None))
    if filters.categories:
        conditions.append(
            Entity.category_id.in_(select(Category.id).where(Category.slug.in_(filters.categories)))
        )
    if filters.year_from is not None:
        conditions.append(Entity.year >= filters.year_from)
    if filters.year_to is not None:
        conditions.append(Entity.year <= filters.year_to)
    if filters.dated_from is not None:
        conditions.append(ListItem.dated_at >= filters.dated_from)
    if filters.dated_to is not None:
        conditions.append(ListItem.dated_at <= filters.dated_to)
    if filters.to_download is not None:
        conditions.append(ListItem.to_download.is_(filters.to_download))
    if filters.downloaded is not None:
        conditions.append(ListItem.downloaded.is_(filters.downloaded))
    return conditions


def _list_read(user_list: UserList, entity_count: int = 0) -> ListRead:
    return ListRead(
        id=user_list.id,
        name=user_list.name,
        slug=user_list.slug,
        description=user_list.description,
        is_system=user_list.is_system,
        is_auto=is_auto_list_code(user_list.system_code),
        system_code=user_list.system_code,
        entity_count=entity_count,
        created_at=user_list.created_at,
        updated_at=user_list.updated_at,
    )


def _ensure_list_mutable(user_list: UserList) -> None:
    if is_auto_list_code(user_list.system_code):
        raise ConflictError("Автосписок рассчитывается автоматически и недоступен для изменений")


async def list_lists(session: AsyncSession) -> list[ListRead]:
    rows = (
        await session.execute(
            select(UserList, func.count(ListItem.entity_id))
            .outerjoin(ListItem, ListItem.list_id == UserList.id)
            .group_by(UserList.id)
            .order_by(UserList.is_system.desc(), UserList.id.asc())
        )
    ).all()
    auto_counts = await auto_list_counts(session)
    result: list[ListRead] = []
    for user_list, count in rows:
        effective_count = (
            auto_counts.get(user_list.system_code, int(count))
            if is_auto_list_code(user_list.system_code)
            else int(count)
        )
        result.append(_list_read(user_list, effective_count))
    return result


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


def _auto_filter_conditions(filters: ListFilters) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if filters.title:
        conditions.append(Entity.title.ilike(f"%{_escape_like(filters.title)}%", escape="\\"))
    if filters.ratings:
        scores = [rating for rating in filters.ratings if rating is not None]
        includes_unrated = None in filters.ratings
        if scores and includes_unrated:
            conditions.append(or_(UserRating.score.in_(scores), UserRating.entity_id.is_(None)))
        elif scores:
            conditions.append(UserRating.score.in_(scores))
        else:
            conditions.append(UserRating.entity_id.is_(None))
    if filters.categories:
        conditions.append(
            Entity.category_id.in_(select(Category.id).where(Category.slug.in_(filters.categories)))
        )
    if filters.year_from is not None:
        conditions.append(Entity.year >= filters.year_from)
    if filters.year_to is not None:
        conditions.append(Entity.year <= filters.year_to)
    if filters.dated_from is not None:
        conditions.append(func.date(Entity.created_at) >= filters.dated_from)
    if filters.dated_to is not None:
        conditions.append(func.date(Entity.created_at) <= filters.dated_to)
    # У виртуальных записей автосписка флаги всегда false.
    if filters.to_download is True:
        conditions.append(false())
    if filters.downloaded is True:
        conditions.append(false())
    return conditions


async def _get_auto_list_detail(
    session: AsyncSession,
    user_list: UserList,
    auto_code: str,
    sort: str,
    filters: ListFilters,
) -> ListDetail:
    base_condition = auto_list_condition(auto_code)
    entity_count = int(await session.scalar(select(func.count(Entity.id)).where(base_condition)) or 0)
    conditions = [base_condition, *_auto_filter_conditions(filters)]
    sort_field, sort_direction = list_sort_state(sort)
    if sort_field not in {field for field, _ in AUTO_LIST_SORT_FIELDS}:
        sort_field, sort_direction = "title", "asc"
    descending = sort_direction == "desc"
    title_expr = func.lower(Entity.title)
    category_name = select(Category.name).where(Category.id == Entity.category_id).scalar_subquery()
    category_expr = func.lower(category_name)
    order: list[ColumnElement[Any]]
    if sort_field == "rating":
        score = UserRating.score.desc() if descending else UserRating.score.asc()
        order = [score.nulls_last(), title_expr.asc(), Entity.id.asc()]
    elif sort_field == "category":
        order = [
            (category_expr.desc() if descending else category_expr.asc()),
            title_expr.asc(),
            Entity.id.asc(),
        ]
    elif sort_field == "year":
        year_expr = Entity.year.desc() if descending else Entity.year.asc()
        order = [year_expr.nulls_last(), title_expr.asc(), Entity.id.asc()]
    else:
        order = [(title_expr.desc() if descending else title_expr.asc()), Entity.id.asc()]
    stmt = (
        select(Entity)
        .outerjoin(UserRating, UserRating.entity_id == Entity.id)
        .where(*conditions)
        .options(selectinload(Entity.media_assets), selectinload(Entity.rating), selectinload(Entity.titles))
        .order_by(*order)
    )
    entities = (await session.scalars(stmt)).all()
    items = [
        ListItemRead(
            list_id=user_list.id,
            entity_id=entity.id,
            dated_at=entity.created_at.date(),
            to_download=False,
            downloaded=False,
            created_at=entity.created_at,
            entity=to_mini(entity),
        )
        for entity in entities
    ]
    base = _list_read(user_list, entity_count)
    return ListDetail(**base.model_dump(), filtered_count=len(items), items=items)


async def get_list_detail(
    session: AsyncSession,
    list_ref: int | str,
    sort: str = DEFAULT_LIST_SORT,
    filters: ListFilters | None = None,
) -> ListDetail:
    user_list = await get_list(session, list_ref)
    filters = filters or ListFilters()
    if is_auto_list_code(user_list.system_code):
        assert user_list.system_code is not None
        return await _get_auto_list_detail(session, user_list, user_list.system_code, sort, filters)
    count = int(await session.scalar(select(func.count()).where(ListItem.list_id == user_list.id)) or 0)
    conditions = [ListItem.list_id == user_list.id, *_filter_conditions(filters)]
    stmt = (
        select(ListItem, Entity)
        .join(Entity, Entity.id == ListItem.entity_id)
        .outerjoin(UserRating, UserRating.entity_id == Entity.id)
        .where(*conditions)
        .options(selectinload(Entity.media_assets), selectinload(Entity.rating), selectinload(Entity.titles))
    )
    sort_field, sort_direction = list_sort_state(sort)
    descending = sort_direction == "desc"
    title_expr = func.lower(Entity.title)
    category_name = select(Category.name).where(Category.id == Entity.category_id).scalar_subquery()
    category_expr = func.lower(category_name)
    order: list[ColumnElement[Any]]
    if sort_field == "title":
        order = [(title_expr.desc() if descending else title_expr.asc()), Entity.id.asc()]
    elif sort_field == "rating":
        score = UserRating.score.desc() if descending else UserRating.score.asc()
        order = [score.nulls_last(), title_expr.asc(), Entity.id.asc()]
    elif sort_field == "category":
        order = [
            (category_expr.desc() if descending else category_expr.asc()),
            title_expr.asc(),
            Entity.id.asc(),
        ]
    elif sort_field == "year":
        year_expr = Entity.year.desc() if descending else Entity.year.asc()
        order = [year_expr.nulls_last(), title_expr.asc(), Entity.id.asc()]
    elif sort_field == "dated":
        if descending:
            order = [ListItem.dated_at.desc(), ListItem.created_at.desc(), Entity.id.desc()]
        else:
            order = [ListItem.dated_at.asc(), Entity.id.asc()]
    elif sort_field == "to_download":
        flag = ListItem.to_download.desc() if descending else ListItem.to_download.asc()
        order = [flag, title_expr.asc(), Entity.id.asc()]
    else:
        flag = ListItem.downloaded.desc() if descending else ListItem.downloaded.asc()
        order = [flag, title_expr.asc(), Entity.id.asc()]
    rows = (await session.execute(stmt.order_by(*order))).all()
    items = [
        ListItemRead(
            list_id=item.list_id,
            entity_id=item.entity_id,
            dated_at=item.dated_at,
            to_download=item.to_download,
            downloaded=item.downloaded,
            created_at=item.created_at,
            entity=to_mini(entity),
        )
        for item, entity in rows
    ]
    base = _list_read(user_list, count)
    return ListDetail(**base.model_dump(), filtered_count=len(items), items=items)


async def list_filter_categories(session: AsyncSession, list_id: int) -> list[dict[str, str]]:
    user_list = await session.get(UserList, list_id)
    if user_list is not None and is_auto_list_code(user_list.system_code):
        assert user_list.system_code is not None
        stmt = (
            select(Category.slug, Category.name)
            .join(Entity, Entity.category_id == Category.id)
            .where(auto_list_condition(user_list.system_code))
            .distinct()
            .order_by(Category.name, Category.slug)
        )
    else:
        stmt = (
            select(Category.slug, Category.name)
            .join(Entity, Entity.category_id == Category.id)
            .join(ListItem, ListItem.entity_id == Entity.id)
            .where(ListItem.list_id == list_id)
            .distinct()
            .order_by(Category.name, Category.slug)
        )
    rows = (await session.execute(stmt)).all()
    return [{"slug": slug, "name": name} for slug, name in rows]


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
    _ensure_list_mutable(user_list)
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
    _ensure_list_mutable(user_list)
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
        to_download=item.to_download,
        downloaded=item.downloaded,
        created_at=item.created_at,
        entity=to_mini(entity),
    )


async def add_list_item(
    session: AsyncSession, list_id: int, entity_id: int, dated_at: date | None = None
) -> ListItemRead:
    user_list = await get_list(session, list_id)
    _ensure_list_mutable(user_list)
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
    user_list = await get_list(session, list_id)
    _ensure_list_mutable(user_list)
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


async def update_list_item(
    session: AsyncSession, list_id: int, entity_id: int, data: ListItemUpdate
) -> ListItemRead:
    user_list = await get_list(session, list_id)
    _ensure_list_mutable(user_list)
    item = await session.get(ListItem, {"list_id": list_id, "entity_id": entity_id})
    if item is None:
        raise NotFoundError("Запись списка не найдена")
    fields = data.model_fields_set
    if "dated_at" in fields:
        if data.dated_at is None:
            raise ValidationError("Укажите дату")
        item.dated_at = data.dated_at
    if "to_download" in fields and data.to_download is not None:
        item.to_download = data.to_download
    if "downloaded" in fields and data.downloaded is not None:
        item.downloaded = data.downloaded
    await session.commit()
    return await _list_item_read(session, list_id, entity_id)


async def remove_list_item(session: AsyncSession, list_id: int, entity_id: int) -> None:
    user_list = await get_list(session, list_id)
    _ensure_list_mutable(user_list)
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
