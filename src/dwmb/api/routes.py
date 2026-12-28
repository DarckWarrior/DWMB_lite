from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.session import get_db
from dwmb.domain import SEARCH_GROUPS
from dwmb.schemas import (
    CategoryCreate,
    CategoryRead,
    CategoryUpdate,
    CompositionOrderUpdate,
    DedupRequest,
    DedupResponse,
    EntityCreate,
    EntityDetail,
    EntityUpdate,
    ListCreate,
    ListDetail,
    ListItemAdd,
    ListItemBulkAdd,
    ListItemRead,
    ListItemUpdate,
    ListRead,
    ListUpdate,
    MergeRequest,
    MergeResponse,
    RatingRead,
    RatingSet,
    RelationCreate,
    RelationTypeCreate,
    RelationTypeRead,
    RelationTypeUpdate,
    RelationUpdate,
    ReviewCreate,
    ReviewRead,
    SearchResponse,
    StatsResponse,
)
from dwmb.services import dedup as dedup_service
from dwmb.services import entities as entity_service
from dwmb.services import lists as list_service
from dwmb.services import media as media_service
from dwmb.services import relation_types as relation_types_service
from dwmb.services import search as search_service
from dwmb.services import stats as stats_service
from dwmb.services.errors import ValidationError

router = APIRouter()


# ---------- Служебное ----------


@router.get("/relation-types", response_model=list[RelationTypeRead], tags=["dictionaries"])
async def relation_types(session: AsyncSession = Depends(get_db)) -> list[RelationTypeRead]:
    return await relation_types_service.list_relation_types(session)


@router.post(
    "/relation-types",
    response_model=RelationTypeRead,
    status_code=status.HTTP_201_CREATED,
    tags=["dictionaries"],
)
async def relation_types_create(
    data: RelationTypeCreate, session: AsyncSession = Depends(get_db)
) -> RelationTypeRead:
    return await relation_types_service.create_relation_type(session, data)


@router.patch("/relation-types/{relation_type_id}", response_model=RelationTypeRead, tags=["dictionaries"])
async def relation_types_update(
    relation_type_id: int,
    data: RelationTypeUpdate,
    session: AsyncSession = Depends(get_db),
) -> RelationTypeRead:
    return await relation_types_service.update_relation_type(session, relation_type_id, data)


@router.delete(
    "/relation-types/{relation_type_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["dictionaries"]
)
async def relation_types_delete(relation_type_id: int, session: AsyncSession = Depends(get_db)) -> Response:
    await relation_types_service.delete_relation_type(session, relation_type_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- Категории ----------


@router.get("/categories", response_model=list[CategoryRead], tags=["categories"])
async def categories_list(session: AsyncSession = Depends(get_db)) -> list[CategoryRead]:
    return await entity_service.list_categories(session)


@router.post(
    "/categories", response_model=CategoryRead, status_code=status.HTTP_201_CREATED, tags=["categories"]
)
async def categories_create(data: CategoryCreate, session: AsyncSession = Depends(get_db)) -> CategoryRead:
    return await entity_service.create_category(session, data)


@router.patch("/categories/{category_id}", response_model=CategoryRead, tags=["categories"])
async def categories_update(
    category_id: int, data: CategoryUpdate, session: AsyncSession = Depends(get_db)
) -> CategoryRead:
    return await entity_service.update_category(session, category_id, data)


@router.delete("/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["categories"])
async def categories_delete(category_id: int, session: AsyncSession = Depends(get_db)) -> Response:
    await entity_service.delete_category(session, category_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- Сущности ----------


async def _detail(session: AsyncSession, entity_id: int) -> EntityDetail:
    return await entity_service.get_entity_detail(session, entity_id)


@router.post("/entities", response_model=EntityDetail, status_code=status.HTTP_201_CREATED, tags=["entities"])
async def entities_create(data: EntityCreate, session: AsyncSession = Depends(get_db)) -> EntityDetail:
    entity = await entity_service.create_entity(session, data)
    return await _detail(session, entity.id)


@router.post("/entities/merge", response_model=MergeResponse, tags=["entities"])
async def entities_merge(data: MergeRequest, session: AsyncSession = Depends(get_db)) -> MergeResponse:
    return await dedup_service.merge_entities(session, data.source_id, data.target_id)


@router.get("/entities/{entity_id}", response_model=EntityDetail, tags=["entities"])
async def entities_get(entity_id: int, session: AsyncSession = Depends(get_db)) -> EntityDetail:
    return await _detail(session, entity_id)


@router.patch("/entities/{entity_id}", response_model=EntityDetail, tags=["entities"])
async def entities_update(
    entity_id: int, data: EntityUpdate, session: AsyncSession = Depends(get_db)
) -> EntityDetail:
    entity = await entity_service.update_entity(session, entity_id, data)
    return await _detail(session, entity.id)


@router.post("/entities/{entity_id}/poster", response_model=EntityDetail, tags=["entities"])
async def entities_upload_poster(
    entity_id: int,
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db),
) -> EntityDetail:
    entity = await entity_service.get_entity(session, entity_id)
    data = await file.read(15 * 1024 * 1024 + 1)
    asset = await media_service.store_image_bytes(
        session, entity, data, role="poster", provider="upload", replace=True
    )
    if asset is None:
        raise ValidationError("Не удалось сохранить изображение: проверьте формат и размер (до 15 МБ)")
    await session.commit()
    return await _detail(session, entity_id)


@router.delete("/entities/{entity_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["entities"])
async def entities_delete(entity_id: int, session: AsyncSession = Depends(get_db)) -> Response:
    await entity_service.delete_entity(session, entity_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/entities/{entity_id}/relations", response_model=EntityDetail, tags=["relations"])
async def entities_add_relation(
    entity_id: int, data: RelationCreate, session: AsyncSession = Depends(get_db)
) -> EntityDetail:
    await entity_service.add_relation(session, entity_id, data)
    return await _detail(session, entity_id)


@router.put(
    "/entities/{entity_id}/composition/order",
    response_model=EntityDetail,
    tags=["relations"],
)
async def entities_composition_order(
    entity_id: int,
    data: CompositionOrderUpdate,
    session: AsyncSession = Depends(get_db),
) -> EntityDetail:
    await entity_service.reorder_collection(session, entity_id, data.relation_ids)
    return await _detail(session, entity_id)


@router.patch("/relations/{relation_id}", response_model=EntityDetail, tags=["relations"])
async def relations_update(
    relation_id: int, data: RelationUpdate, session: AsyncSession = Depends(get_db)
) -> EntityDetail:
    relation = await entity_service.update_relation(session, relation_id, data)
    return await _detail(session, relation.from_entity_id)


@router.delete("/relations/{relation_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["relations"])
async def relations_delete(relation_id: int, session: AsyncSession = Depends(get_db)) -> Response:
    await entity_service.delete_relation(session, relation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/entities/{entity_id}/reviews",
    response_model=ReviewRead,
    status_code=status.HTTP_201_CREATED,
    tags=["reviews"],
)
async def reviews_create(
    entity_id: int, data: ReviewCreate, session: AsyncSession = Depends(get_db)
) -> ReviewRead:
    return await list_service.add_review(session, entity_id, data)


@router.delete("/reviews/{review_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["reviews"])
async def reviews_delete(review_id: int, session: AsyncSession = Depends(get_db)) -> Response:
    await list_service.delete_review(session, review_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/entities/{entity_id}/rating", response_model=RatingRead, tags=["ratings"])
async def ratings_set(entity_id: int, data: RatingSet, session: AsyncSession = Depends(get_db)) -> RatingRead:
    return await list_service.set_rating(session, entity_id, data.score)


@router.delete("/entities/{entity_id}/rating", status_code=status.HTTP_204_NO_CONTENT, tags=["ratings"])
async def ratings_delete(entity_id: int, session: AsyncSession = Depends(get_db)) -> Response:
    await list_service.delete_rating(session, entity_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- Списки ----------


@router.get("/lists", response_model=list[ListRead], tags=["lists"])
async def lists_list(session: AsyncSession = Depends(get_db)) -> list[ListRead]:
    return await list_service.list_lists(session)


@router.post("/lists", response_model=ListRead, status_code=status.HTTP_201_CREATED, tags=["lists"])
async def lists_create(data: ListCreate, session: AsyncSession = Depends(get_db)) -> ListRead:
    return await list_service.create_list(session, data)


@router.get("/lists/{list_ref}", response_model=ListDetail, tags=["lists"])
async def lists_get(
    list_ref: str,
    sort: str = Query("dated_desc"),
    title: str | None = None,
    rating: list[str] | None = Query(None),
    category: list[str] | None = Query(None),
    year_from: int | None = None,
    year_to: int | None = None,
    dated_from: date | None = None,
    dated_to: date | None = None,
    to_download: bool | None = None,
    downloaded: bool | None = None,
    session: AsyncSession = Depends(get_db),
) -> ListDetail:
    filters = list_service.ListFilters(
        title=(title or "").strip() or None,
        ratings=list_service.parse_rating_filters(rating or []),
        categories=list_service.parse_category_filters(category or []),
        year_from=year_from,
        year_to=year_to,
        dated_from=dated_from,
        dated_to=dated_to,
        to_download=to_download,
        downloaded=downloaded,
    )
    return await list_service.get_list_detail(session, list_ref, sort=sort, filters=filters)


@router.patch("/lists/{list_id}", response_model=ListRead, tags=["lists"])
async def lists_update(list_id: int, data: ListUpdate, session: AsyncSession = Depends(get_db)) -> ListRead:
    return await list_service.update_list(session, list_id, data)


@router.delete("/lists/{list_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["lists"])
async def lists_delete(list_id: int, session: AsyncSession = Depends(get_db)) -> Response:
    await list_service.delete_list(session, list_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/lists/{list_id}/items",
    response_model=ListItemRead,
    status_code=status.HTTP_201_CREATED,
    tags=["lists"],
)
async def lists_add_item(
    list_id: int, data: ListItemAdd, session: AsyncSession = Depends(get_db)
) -> ListItemRead:
    return await list_service.add_list_item(session, list_id, data.entity_id, data.dated_at)


@router.post("/lists/{list_id}/items/bulk", tags=["lists"])
async def lists_add_items_bulk(
    list_id: int, data: ListItemBulkAdd, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    return await list_service.add_list_items_bulk(session, list_id, data.entity_ids, data.dated_at)


@router.patch("/lists/{list_id}/items/{entity_id}", response_model=ListItemRead, tags=["lists"])
async def lists_update_item(
    list_id: int, entity_id: int, data: ListItemUpdate, session: AsyncSession = Depends(get_db)
) -> ListItemRead:
    return await list_service.update_list_item(session, list_id, entity_id, data)


@router.delete("/lists/{list_id}/items/{entity_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["lists"])
async def lists_remove_item(
    list_id: int, entity_id: int, session: AsyncSession = Depends(get_db)
) -> Response:
    await list_service.remove_list_item(session, list_id, entity_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- Поиск, дедупликация, статистика ----------


@router.get("/search", response_model=SearchResponse, tags=["search"])
async def search_endpoint(
    q: str | None = None,
    category_id: int | None = None,
    category: str | None = None,
    group: str | None = None,
    section: str | None = None,
    template: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    genre: str | None = None,
    country: str | None = None,
    language: str | None = None,
    list_id: int | None = None,
    list_slug: str | None = Query(None, alias="list"),
    rated: bool | None = None,
    min_rating: int | None = Query(None, ge=1, le=10),
    person_id: int | None = None,
    sort: str = "relevance",
    page: int = Query(1, ge=1),
    per_page: int = Query(24, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
) -> SearchResponse:
    group_def = SEARCH_GROUPS.get(group) if group else None
    group_categories = group_def.get("categories") if group_def else None
    group_section = group_def.get("section") if group_def else None
    return await search_service.search_entities(
        session,
        q=q,
        category_id=category_id,
        category=category,
        category_slugs=list(group_categories) if group_categories else None,
        section=section or (str(group_section) if group_section else None),
        template=template,
        year_from=year_from,
        year_to=year_to,
        genre=genre,
        country=country,
        language=language,
        list_id=list_id,
        list_slug=list_slug,
        rated=rated,
        min_rating=min_rating,
        person_id=person_id,
        sort=sort,
        page=page,
        per_page=per_page,
    )


@router.post("/dedup/check", response_model=DedupResponse, tags=["dedup"])
async def dedup_check(data: DedupRequest, session: AsyncSession = Depends(get_db)) -> DedupResponse:
    if not data.category_id and not data.category:
        raise ValidationError("Нужно указать category_id или category")
    category = await entity_service.resolve_category(session, data.category_id, data.category)
    candidates = await dedup_service.find_duplicates(
        session,
        title=data.title,
        category_id=category.id,
        template=category.template,
        year=data.year,
        extra_titles=data.titles,
        external_ids=data.external_ids,
        exclude_id=data.exclude_id,
    )
    return DedupResponse(candidates=candidates)


@router.get("/stats", response_model=StatsResponse, tags=["stats"])
async def stats_endpoint(session: AsyncSession = Depends(get_db)) -> StatsResponse:
    return await stats_service.get_stats(session)
