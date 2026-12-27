from __future__ import annotations

import math
from typing import Any

from sqlalchemy import Select, cast, delete, exists, func, or_, select, text, union
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.models import (
    Category,
    Entity,
    EntityRelation,
    EntitySearchDocument,
    EntityTitle,
    ListItem,
    UserList,
    UserRating,
)
from dwmb.domain import TEMPLATE_LABELS
from dwmb.normalize import normalize_title
from dwmb.schemas import SearchResponse
from dwmb.services.auto_lists import auto_list_condition, is_auto_list_code


def _flatten_meta(value: Any) -> list[str]:
    result: list[str] = []
    if isinstance(value, dict):
        for val in value.values():
            result.extend(_flatten_meta(val))
    elif isinstance(value, (list, tuple)):
        for val in value:
            result.extend(_flatten_meta(val))
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text_value = str(value).strip()
        if text_value:
            result.append(text_value)
    return result


async def neighbor_ids(session: AsyncSession, entity_id: int) -> set[int]:
    rows = await session.execute(
        select(EntityRelation.to_entity_id).where(EntityRelation.from_entity_id == entity_id)
    )
    ids = set(rows.scalars().all())
    rows = await session.execute(
        select(EntityRelation.from_entity_id).where(EntityRelation.to_entity_id == entity_id)
    )
    ids.update(rows.scalars().all())
    ids.discard(entity_id)
    return ids


async def refresh_search_document(session: AsyncSession, entity_id: int) -> None:
    """Пересобирает поисковый документ сущности. Вызывается после изменения связей/названий."""
    row = (
        await session.execute(
            select(
                Entity.title,
                Entity.description,
                Entity.meta,
                Entity.category_id,
                Category.name.label("category_name"),
                Category.template,
            )
            .join(Category, Entity.category_id == Category.id)
            .where(Entity.id == entity_id)
        )
    ).first()
    if row is None:
        await session.execute(delete(EntitySearchDocument).where(EntitySearchDocument.entity_id == entity_id))
        return

    titles: list[str] = [row.title]
    variant_rows = await session.execute(select(EntityTitle.title).where(EntityTitle.entity_id == entity_id))
    titles.extend(variant_rows.scalars().all())
    unique_titles: list[str] = []
    seen_titles: set[str] = set()
    for value in titles:
        key = value.strip().casefold()
        if key and key not in seen_titles:
            seen_titles.add(key)
            unique_titles.append(value.strip())

    out_ids = select(EntityRelation.to_entity_id).where(EntityRelation.from_entity_id == entity_id)
    in_ids = select(EntityRelation.from_entity_id).where(EntityRelation.to_entity_id == entity_id)
    neighbor_rows = (
        await session.execute(
            select(Entity.id, Entity.title, Category.template)
            .join(Category, Entity.category_id == Category.id)
            .where(or_(Entity.id.in_(out_ids), Entity.id.in_(in_ids)), Entity.id != entity_id)
        )
    ).all()
    people_titles: list[str] = []
    related_titles: list[str] = []
    for neighbor in neighbor_rows:
        if neighbor.template in {"person", "artist"}:
            people_titles.append(neighbor.title)
        else:
            related_titles.append(neighbor.title)
    if neighbor_rows:
        neighbor_variants = await session.execute(
            select(EntityTitle.entity_id, EntityTitle.title).where(
                EntityTitle.entity_id.in_([n.id for n in neighbor_rows])
            )
        )
        templates_by_id = {n.id: n.template for n in neighbor_rows}
        for variant in neighbor_variants:
            if templates_by_id.get(variant.entity_id) in {"person", "artist"}:
                if variant.title not in people_titles:
                    people_titles.append(variant.title)
            elif variant.title not in related_titles:
                related_titles.append(variant.title)

    meta_values = _flatten_meta(row.meta or {})
    title_param = " ".join(unique_titles)
    people_param = " ".join(dict.fromkeys(people_titles))
    body_parts = [
        row.description or "",
        row.category_name,
        TEMPLATE_LABELS.get(row.template, row.template),
        " ".join(meta_values),
        " ".join(related_titles),
    ]
    body_param = "\n".join(part for part in body_parts if part)
    title_text = " ".join(normalize_title(t) for t in unique_titles if normalize_title(t))
    body_text = "\n".join(
        part
        for part in [
            row.description or "",
            row.category_name,
            " ".join(meta_values),
            " ".join(related_titles),
            " ".join(people_titles),
        ]
        if part
    )

    await session.execute(
        text(
            """
            INSERT INTO entity_search_documents (entity_id, document, title_text, body_text, updated_at)
            VALUES (
                :entity_id,
                setweight(to_tsvector('russian', unaccent(:title_param)), 'A') ||
                setweight(to_tsvector('simple', unaccent(:title_param)), 'A') ||
                setweight(to_tsvector('russian', unaccent(:people_param)), 'B') ||
                setweight(to_tsvector('simple', unaccent(:people_param)), 'B') ||
                setweight(to_tsvector('russian', unaccent(:body_param)), 'C') ||
                setweight(to_tsvector('simple', unaccent(:body_param)), 'C'),
                :title_text,
                :body_text,
                now()
            )
            ON CONFLICT (entity_id) DO UPDATE SET
                document = EXCLUDED.document,
                title_text = EXCLUDED.title_text,
                body_text = EXCLUDED.body_text,
                updated_at = now()
            """
        ),
        {
            "entity_id": entity_id,
            "title_param": title_param,
            "people_param": people_param,
            "body_param": body_param,
            "title_text": title_text,
            "body_text": body_text,
        },
    )


async def refresh_neighbors(session: AsyncSession, entity_id: int) -> None:
    for neighbor_id in await neighbor_ids(session, entity_id):
        await refresh_search_document(session, neighbor_id)


def _apply_filters(
    stmt: Select[Any],
    *,
    category_id: int | None,
    category: str | None,
    category_slugs: list[str] | None,
    section: str | None,
    template: str | None,
    year_from: int | None,
    year_to: int | None,
    genre: str | None,
    country: str | None,
    language: str | None,
    rated: bool | None,
    min_rating: int | None,
    person_id: int | None,
) -> Select[Any]:
    conditions = []
    if category_id is not None:
        conditions.append(Entity.category_id == category_id)
    if category:
        conditions.append(Entity.category_id.in_(select(Category.id).where(Category.slug == category)))
    if category_slugs:
        conditions.append(
            Entity.category_id.in_(select(Category.id).where(Category.slug.in_(category_slugs)))
        )
    if section:
        conditions.append(Entity.category_id.in_(select(Category.id).where(Category.section == section)))
    if template:
        conditions.append(Entity.category_id.in_(select(Category.id).where(Category.template == template)))
    if year_from is not None:
        conditions.append(Entity.year >= year_from)
    if year_to is not None:
        conditions.append(Entity.year <= year_to)
    for field_name, value in (("genres", genre), ("countries", country), ("languages", language)):
        if value:
            conditions.append(cast(Entity.meta[field_name], JSONB).op("@>")(func.jsonb_build_array(value)))
    if rated is True:
        conditions.append(Entity.id.in_(select(UserRating.entity_id)))
    elif rated is False:
        conditions.append(Entity.id.not_in(select(UserRating.entity_id)))
    if min_rating is not None:
        conditions.append(
            exists(select(1).where(UserRating.entity_id == Entity.id, UserRating.score >= min_rating))
        )
    if person_id is not None:
        conditions.append(
            exists(
                select(1)
                .where(
                    EntityRelation.from_entity_id == Entity.id,
                    EntityRelation.to_entity_id == person_id,
                )
                .correlate(Entity)
            )
        )
    if conditions:
        stmt = stmt.where(*conditions)
    return stmt


async def _resolve_list_conditions(
    session: AsyncSession, *, list_id: int | None, list_slug: str | None
) -> list[Any]:
    conditions: list[Any] = []
    if list_id is not None:
        system_code = await session.scalar(select(UserList.system_code).where(UserList.id == list_id))
        if is_auto_list_code(system_code):
            assert system_code is not None
            conditions.append(auto_list_condition(system_code))
        else:
            conditions.append(Entity.id.in_(select(ListItem.entity_id).where(ListItem.list_id == list_id)))
    if list_slug:
        auto_code: str | None = list_slug if is_auto_list_code(list_slug) else None
        if auto_code is None:
            matched_code = await session.scalar(
                select(UserList.system_code).where(
                    or_(UserList.slug == list_slug, UserList.system_code == list_slug)
                )
            )
            if is_auto_list_code(matched_code):
                auto_code = matched_code
        if auto_code is not None:
            conditions.append(auto_list_condition(auto_code))
        else:
            conditions.append(
                Entity.id.in_(
                    select(ListItem.entity_id)
                    .join(UserList, ListItem.list_id == UserList.id)
                    .where(or_(UserList.slug == list_slug, UserList.system_code == list_slug))
                )
            )
    return conditions


async def search_entities(
    session: AsyncSession,
    *,
    q: str | None = None,
    category_id: int | None = None,
    category: str | None = None,
    category_slugs: list[str] | None = None,
    section: str | None = None,
    template: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    genre: str | None = None,
    country: str | None = None,
    language: str | None = None,
    list_id: int | None = None,
    list_slug: str | None = None,
    rated: bool | None = None,
    min_rating: int | None = None,
    person_id: int | None = None,
    sort: str = "relevance",
    page: int = 1,
    per_page: int = 24,
) -> SearchResponse:
    from dwmb.services.entities import to_summary

    page = max(1, page)
    per_page = min(max(1, per_page), 100)
    query_text = (q or "").strip()
    norm_q = normalize_title(query_text)
    relevance_sort = bool(
        norm_q
        and sort not in {"title", "year_desc", "year_asc", "rating_desc", "created_desc", "updated_desc"}
    )
    russian_q = func.websearch_to_tsquery("russian", func.unaccent(query_text)) if norm_q else None
    simple_q = func.websearch_to_tsquery("simple", func.unaccent(query_text)) if norm_q else None
    if norm_q:
        # Нечёткий поиск по названиям: порог word_similarity для оператора %>.
        await session.execute(text("SET LOCAL pg_trgm.word_similarity_threshold = 0.5"))
    list_conditions = await _resolve_list_conditions(session, list_id=list_id, list_slug=list_slug)

    def build_base(columns: tuple[Any, ...], *, with_documents: bool = False) -> Select[Any]:
        # Текстовый поиск — объединение ID из FTS-документов и названий (UNION, CTE).
        # Так планировщик использует GIN/trgm-индексы на избирательных запросах и
        # не перебирает сущности коррелированным EXISTS или JOIN с OR по разным таблицам.
        base: Select[Any] = select(*columns).select_from(Entity)
        if with_documents:
            base = base.join(EntitySearchDocument, EntitySearchDocument.entity_id == Entity.id)
        if norm_q and russian_q is not None and simple_q is not None:
            fts_match = or_(
                EntitySearchDocument.document.op("@@")(russian_q),
                EntitySearchDocument.document.op("@@")(simple_q),
            )
            title_match = or_(
                EntityTitle.normalized_title.op("%")(norm_q),
                EntityTitle.normalized_title.op("%>")(norm_q),
                EntityTitle.normalized_title.contains(norm_q, autoescape=True),
            )
            fts_ids = select(EntitySearchDocument.entity_id.label("entity_id")).where(fts_match)
            title_ids = select(EntityTitle.entity_id.label("entity_id")).where(title_match)
            matched = union(fts_ids, title_ids).cte("matched")
            base = base.join(matched, matched.c.entity_id == Entity.id)
        if sort == "rating_desc":
            base = base.outerjoin(UserRating, UserRating.entity_id == Entity.id)
        filtered = _apply_filters(
            base,
            category_id=category_id,
            category=category,
            category_slugs=category_slugs,
            section=section,
            template=template,
            year_from=year_from,
            year_to=year_to,
            genre=genre,
            country=country,
            language=language,
            rated=rated,
            min_rating=min_rating,
            person_id=person_id,
        )
        if list_conditions:
            filtered = filtered.where(*list_conditions)
        return filtered

    if sort == "title":
        order = [func.lower(Entity.title).asc(), Entity.id.asc()]
    elif sort == "year_desc":
        order = [Entity.year.desc().nulls_last(), func.lower(Entity.title).asc(), Entity.id.asc()]
    elif sort == "year_asc":
        order = [Entity.year.asc().nulls_last(), func.lower(Entity.title).asc(), Entity.id.asc()]
    elif sort == "rating_desc":
        order = [UserRating.score.desc().nulls_last(), func.lower(Entity.title).asc(), Entity.id.asc()]
    elif sort == "created_desc":
        order = [Entity.created_at.desc(), Entity.id.desc()]
    elif sort == "updated_desc":
        order = [Entity.updated_at.desc(), Entity.id.desc()]
    elif relevance_sort and russian_q is not None and simple_q is not None:
        # ts_rank заметно дешевле ts_rank_cd; документ подключается только для
        # релевантностной сортировки. Один запрос с count(*) OVER() отдаёт и страницу,
        # и общее число совпадений, не выполняя текстовый поиск дважды.
        fts_rank = func.ts_rank(EntitySearchDocument.document, russian_q) + func.ts_rank(
            EntitySearchDocument.document, simple_q
        )
        rank = func.coalesce(fts_rank, 0.0) + func.similarity(func.lower(Entity.title), norm_q) * 0.25
        order = [rank.desc(), Entity.id.desc()]
    else:
        # Сортировка по id (identity) позволяет пройти PK-индекс в обратном порядке
        # и остановиться после первой страницы, не сортируя всю выборку.
        order = [Entity.id.desc()]

    data_stmt = (
        build_base((Entity, func.count().over().label("_total")), with_documents=relevance_sort)
        .order_by(*order)
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    raw_rows = (await session.execute(data_stmt)).all()
    rows = [row[0] for row in raw_rows]
    if raw_rows:
        total = int(raw_rows[0][1] or 0)
    elif page == 1:
        total = 0
    else:
        # Страница за пределами выдачи: в окно не попало ни одной строки — считаем отдельно.
        id_subquery = build_base((Entity.id,)).subquery()
        total = int(await session.scalar(select(func.count()).select_from(id_subquery)) or 0)
    items = [to_summary(entity) for entity in rows]
    pages = math.ceil(total / per_page) if total else 0
    return SearchResponse(items=items, total=total, page=page, per_page=per_page, pages=pages)
