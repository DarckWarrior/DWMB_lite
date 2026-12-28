from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from time import monotonic as _monotonic
from typing import Any

import httpx
from sqlalchemy import and_, case, exists, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dwmb.config import Settings
from dwmb.db.models import (
    Category,
    EnrichmentAttempt,
    Entity,
    EntityRelation,
    ExternalId,
    SourceRecord,
)
from dwmb.domain import validate_relation_templates
from dwmb.normalize import normalize_title
from dwmb.providers import (
    ProviderCandidate,
    ProviderError,
    make_http_client,
    provider_configured,
)
from dwmb.providers.base import safe_year
from dwmb.providers.tmdb import TMDB_IMAGE_BASE, TMDB_WEB_BASE, TmdbProvider
from dwmb.schemas import CollectionCandidate, CollectionSearchResponse
from dwmb.services import relation_types as relation_types_service
from dwmb.services.enrichment import apply_provider_item
from dwmb.services.entities import (
    append_collection_watch_position,
    find_existing_by_external_id,
    get_entity,
)
from dwmb.services.errors import DomainError, ValidationError
from dwmb.services.search import refresh_search_document

logger = logging.getLogger(__name__)

COLLECTION_PROVIDER = "tmdb"
COLLECTION_TEMPLATE = "franchise"
# Попытки обхода самих коллекций (entity_id — сущность-коллекция).
COLLECTION_TRAVERSAL_SCOPE = "collection"
# Попытки проверки сущностей на вхождение в сохранённые коллекции (entity_id — сущность).
COLLECTION_LINK_SCOPE = "collections"
COLLECTION_DONE_STATUSES = ("matched", "unmatched", "ambiguous")
COLLECTION_MEMBER_TEMPLATES = frozenset({"movie", "series", "clip", "book", "audiobook", "episode"})
COLLECTION_SEARCHABLE_TEMPLATES = frozenset({"movie", "series", "clip", "franchise"})
COLLECTION_REQUEST_DELAY = 1.5
PROVIDER_FAILURE_COOLDOWN = 300.0
MAX_COLLECTIONS_LIMIT = 200
# Старый текст отметки «unmatched» до появления поиска коллекций в TMDB:
# такие записи перепроверяются автоматически один раз после обновления.
LEGACY_UNMATCHED_MESSAGE = "Не найдено в сохранённых коллекциях"

_PROVIDER_FAILURE_TOKENS = ("сетевая ошибка", "таймаут", "http 5", "http 429", "превышен лимит")

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _is_provider_failure(message: str) -> bool:
    lowered = message.lower()
    return any(token in lowered for token in _PROVIDER_FAILURE_TOKENS)


async def _notify_progress(
    callback: ProgressCallback | None,
    result: dict[str, Any],
) -> None:
    if callback is not None:
        await callback(dict(result))


@dataclass
class _PartRef:
    collection_id: int
    external_ids: set[str] = field(default_factory=set)
    titles: set[str] = field(default_factory=set)
    year: int | None = None
    entity_id: int | None = None
    position: int | None = None


@dataclass
class _CollectionSnapshot:
    collections: dict[int, str]
    collection_external: dict[int, str]
    parts: list[_PartRef]
    contained: dict[int, set[int]]
    max_position: dict[int, int]


def _entity_title_norms(entity: Entity) -> set[str]:
    values = [entity.title, *(row.title for row in (entity.titles or []))]
    result = {normalize_title(value) for value in values if value and value.strip()}
    result.discard("")
    return result


def _entity_tmdb_external_ids(entity: Entity) -> set[str]:
    return {
        row.external_id.strip()
        for row in (entity.external_ids or [])
        if (row.provider or "").strip().lower() == COLLECTION_PROVIDER and row.external_id.strip()
    }


def _year_compatible(left: int | None, right: int | None) -> bool:
    if left is None or right is None:
        return True
    return int(left) == int(right)


def _entities_match(left: Entity, right: Entity) -> bool:
    if left.id == right.id:
        return True
    if _entity_tmdb_external_ids(left) & _entity_tmdb_external_ids(right):
        return True
    if not (_entity_title_norms(left) & _entity_title_norms(right)):
        return False
    return _year_compatible(left.year, right.year)


def _candidate_variants(candidate: ProviderCandidate) -> list[str]:
    variants: list[str] = [candidate.title]
    if candidate.subtitle:
        variants.append(candidate.subtitle)
    raw = candidate.raw if isinstance(candidate.raw, dict) else {}
    for key in ("original_name", "original_title"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            variants.append(value)
    values = raw.get("title_variants")
    if isinstance(values, list):
        variants.extend(str(value) for value in values if isinstance(value, str))
    return [value.strip() for value in dict.fromkeys(variants) if value and value.strip()]


def _collection_match_score(target_titles: list[str], candidate: ProviderCandidate) -> float:
    target_norms = [normalize_title(value) for value in target_titles]
    target_norms = [value for value in target_norms if value]
    if not target_norms:
        return 0.0
    best = 0.0
    for value in _candidate_variants(candidate):
        candidate_norm = normalize_title(value)
        if not candidate_norm:
            continue
        for target_norm in target_norms:
            if candidate_norm == target_norm:
                similarity = 1.0
            elif target_norm in candidate_norm or candidate_norm in target_norm:
                similarity = max(0.8, SequenceMatcher(None, target_norm, candidate_norm).ratio())
            else:
                similarity = SequenceMatcher(None, target_norm, candidate_norm).ratio()
            if similarity > best:
                best = similarity
            if best >= 1.0:
                break
        if best >= 1.0:
            break
    return round(min(best, 1.12), 3)


async def _owner_map(session: AsyncSession, external_ids: list[str]) -> dict[str, tuple[int, str]]:
    keys = [value.strip() for value in external_ids if value and value.strip()]
    if not keys:
        return {}
    rows = await session.execute(
        select(ExternalId.external_id, ExternalId.entity_id, Entity.title)
        .join(Entity, Entity.id == ExternalId.entity_id)
        .where(ExternalId.provider == COLLECTION_PROVIDER, ExternalId.external_id.in_(keys))
    )
    return {str(external): (int(entity_id), str(title)) for external, entity_id, title in rows.all()}


async def _collection_owner_map(session: AsyncSession, external_ids: list[str]) -> dict[str, tuple[int, str]]:
    return await _owner_map(session, external_ids)


async def _record_attempt(
    session: AsyncSession,
    entity_id: int,
    scope: str,
    status: str,
    *,
    provider: str | None = None,
    external_id: str | None = None,
    message: str | None = None,
    commit: bool = True,
) -> None:
    stmt = pg_insert(EnrichmentAttempt).values(
        entity_id=entity_id,
        scope=scope,
        status=status,
        provider=provider,
        external_id=external_id,
        message=message,
        attempted_at=func.now(),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["entity_id", "scope"],
        set_={
            "status": status,
            "provider": provider,
            "external_id": external_id,
            "message": message,
            "attempted_at": func.now(),
        },
    )
    await session.execute(stmt)
    if commit:
        await session.commit()


def _btc_records(payload: Any, target: dict[int, dict[str, Any]]) -> None:
    if not isinstance(payload, dict):
        return
    btc = payload.get("belongs_to_collection")
    if not isinstance(btc, dict) or not btc.get("id"):
        return
    try:
        collection_id = int(btc["id"])
    except (TypeError, ValueError):
        return
    target.setdefault(collection_id, btc)


async def collection_search(
    session: AsyncSession,
    settings: Settings,
    entity_id: int,
    *,
    query: str | None = None,
    limit: int = 10,
) -> CollectionSearchResponse:
    """Ищет коллекции TMDB для существующей сущности и помечает уже сохранённые."""
    entity = await get_entity(session, entity_id)
    text = (query or "").strip() or entity.title.strip()
    if not text:
        raise ValidationError("Введите запрос для поиска коллекций")
    normalized_limit = min(max(int(limit), 1), 50)
    errors: list[str] = []
    candidates: list[ProviderCandidate] = []
    if not provider_configured(COLLECTION_PROVIDER, settings):
        return CollectionSearchResponse(
            entity_id=entity.id,
            query=text,
            candidates=[],
            errors=["TMDB не настроен: проверьте TMDB_API_KEY в .env"],
        )
    async with make_http_client(settings) as client:
        provider = TmdbProvider(settings, client)
        try:
            candidates = await provider.search(text, template=COLLECTION_TEMPLATE, limit=normalized_limit)
        except ProviderError as exc:
            errors.append(str(exc))
        except Exception as exc:
            logger.exception("Не удалось выполнить поиск коллекций TMDB")
            errors.append(f"tmdb: ошибка поиска коллекций ({exc})")

    cached_collections: dict[int, dict[str, Any]] = {}
    payloads = (
        await session.scalars(
            select(SourceRecord.payload).where(
                SourceRecord.entity_id == entity.id,
                SourceRecord.provider == COLLECTION_PROVIDER,
            )
        )
    ).all()
    for payload in payloads:
        _btc_records(payload, cached_collections)

    seen_external = {candidate.external_id.strip() for candidate in candidates}
    for collection_id, btc in sorted(cached_collections.items()):
        external = f"collection:{collection_id}"
        if external in seen_external:
            continue
        poster_path = btc.get("poster_path")
        image_url = (
            f"{TMDB_IMAGE_BASE}{poster_path}"
            if isinstance(poster_path, str) and poster_path.strip()
            else None
        )
        candidates.append(
            ProviderCandidate(
                provider=COLLECTION_PROVIDER,
                external_id=external,
                title=str(btc.get("name") or "").strip() or f"Коллекция {collection_id}",
                image_url=image_url,
                source_url=f"{TMDB_WEB_BASE}/collection/{collection_id}",
                template=COLLECTION_TEMPLATE,
                raw={"belongs_to_collection": True},
            )
        )
        seen_external.add(external)

    owner_map = await _collection_owner_map(session, [c.external_id for c in candidates])
    linked_ids = set(
        (
            await session.scalars(
                select(EntityRelation.from_entity_id)
                .join(Entity, Entity.id == EntityRelation.from_entity_id)
                .join(Category, Category.id == Entity.category_id)
                .where(
                    EntityRelation.to_entity_id == entity.id,
                    EntityRelation.relation_type == "contains",
                    Category.template == COLLECTION_TEMPLATE,
                )
            )
        ).all()
    )
    if entity.category.template == COLLECTION_TEMPLATE:
        linked_ids.add(entity.id)

    target_titles = list(
        dict.fromkeys(
            value.strip()
            for value in [text, entity.title, *(row.title for row in entity.titles)]
            if value and value.strip()
        )
    )
    enriched: list[CollectionCandidate] = []
    for candidate in candidates:
        external = candidate.external_id.strip()
        parsed_collection_id: int | None = None
        if external.startswith("collection:"):
            raw_id = external.split(":", 1)[1].strip()
            if raw_id.isdigit():
                parsed_collection_id = int(raw_id)
        owner = owner_map.get(external)
        existing_id = owner[0] if owner is not None else None
        existing_title = owner[1] if owner is not None else None
        in_collection = existing_id is not None and existing_id in linked_ids
        raw = candidate.raw if isinstance(candidate.raw, dict) else {}
        overview = raw.get("overview")
        description = str(overview).strip() if isinstance(overview, str) and overview.strip() else None
        match_score = _collection_match_score(target_titles, candidate)
        belongs = bool(raw.get("belongs_to_collection")) or (
            parsed_collection_id is not None and parsed_collection_id in cached_collections
        )
        enriched.append(
            CollectionCandidate(
                provider=(candidate.provider or COLLECTION_PROVIDER).strip().lower(),
                external_id=external,
                title=candidate.title.strip() or f"Коллекция {external}",
                subtitle=candidate.subtitle,
                image_url=candidate.image_url,
                source_url=candidate.source_url
                or (
                    f"{TMDB_WEB_BASE}/collection/{parsed_collection_id}"
                    if parsed_collection_id is not None
                    else None
                ),
                description=description,
                template=candidate.template or COLLECTION_TEMPLATE,
                score=candidate.score,
                match_score=match_score,
                existing_entity_id=existing_id,
                existing_entity_title=existing_title,
                in_collection=in_collection,
                recommended=belongs,
            )
        )

    if not any(item.recommended for item in enriched):
        for item in sorted(enriched, key=lambda c: (c.match_score or 0.0, c.score or 0.0), reverse=True):
            if (item.match_score or 0.0) >= 0.55:
                item.recommended = True
                break
    enriched.sort(
        key=lambda c: (
            not c.recommended,
            -(c.match_score or 0.0),
            -(c.score or 0.0),
            c.title.casefold(),
        )
    )
    return CollectionSearchResponse(
        entity_id=entity.id,
        query=text,
        candidates=enriched,
        errors=errors,
    )


async def _collection_part_entities(session: AsyncSession, collection_id: int) -> list[Entity]:
    rows = (
        await session.scalars(
            select(Entity)
            .join(EntityRelation, EntityRelation.to_entity_id == Entity.id)
            .where(
                EntityRelation.from_entity_id == collection_id,
                EntityRelation.relation_type == "contains",
            )
            .options(selectinload(Entity.titles), selectinload(Entity.external_ids))
            .order_by(EntityRelation.position, Entity.id)
        )
    ).all()
    return list(rows)


async def _next_contains_position(session: AsyncSession, collection_id: int) -> int:
    max_position = await session.scalar(
        select(func.max(EntityRelation.position)).where(
            EntityRelation.from_entity_id == collection_id,
            EntityRelation.relation_type == "contains",
        )
    )
    return int(max_position or 0) + 1


async def collection_apply(
    session: AsyncSession,
    settings: Settings,
    entity_id: int,
    *,
    provider: str = COLLECTION_PROVIDER,
    external_id: str,
    download_media: bool = True,
    client: httpx.AsyncClient | None = None,
) -> tuple[Entity, Entity, dict[str, Any]]:
    """Сохраняет коллекцию TMDB без дублей и связывает её с текущей сущностью."""
    provider_name = (provider or COLLECTION_PROVIDER).strip().lower()
    if provider_name != COLLECTION_PROVIDER:
        raise DomainError("Коллекции поддерживаются только у провайдера tmdb")
    external = (external_id or "").strip()
    if not external.startswith("collection:"):
        raise ValidationError("Внешний ID коллекции должен иметь вид collection:{id}")
    raw_collection_id = external.split(":", 1)[1].strip()
    if not raw_collection_id.isdigit():
        raise ValidationError("Внешний ID коллекции должен иметь вид collection:{id}")
    current = await get_entity(session, entity_id)
    existing_collection = await find_existing_by_external_id(session, COLLECTION_PROVIDER, external)
    if (
        current.category.template == COLLECTION_TEMPLATE
        and existing_collection is not None
        and existing_collection.id != current.id
    ):
        raise DomainError(
            f"Коллекция {external} уже сохранена в сущности «{existing_collection.title}» "
            f"(id={existing_collection.id})"
        )

    own_client = client is None
    http_client = client if client is not None else make_http_client(settings)
    try:
        target_entity_id: int | None
        if existing_collection is not None:
            target_entity_id = existing_collection.id
        elif current.category.template == COLLECTION_TEMPLATE:
            target_entity_id = current.id
        else:
            target_entity_id = None
        try:
            collection_entity, report = await apply_provider_item(
                session,
                settings,
                provider_name=COLLECTION_PROVIDER,
                external_id=external,
                entity_id=target_entity_id,
                template=COLLECTION_TEMPLATE,
                mode="fill_empty",
                download_media=download_media,
                client=http_client,
                commit=False,
            )
        except DomainError:
            await session.rollback()
            raise
        except Exception:
            await session.rollback()
            raise

        collection_id = collection_entity.id
        await session.flush()
        session.expire_all()
        current = await get_entity(session, entity_id)
        collection_entity = await get_entity(session, collection_id)
        report["collection_entity_id"] = collection_id
        report["collection_title"] = collection_entity.title
        report["collection_external_id"] = external
        report["collection_created"] = report.get("action") == "created"
        report.setdefault("warnings", [])

        linked_current = False
        link_created = False
        if current.id == collection_id:
            linked_current = True
        else:
            edge_id = await session.scalar(
                select(EntityRelation.id).where(
                    EntityRelation.from_entity_id == collection_id,
                    EntityRelation.to_entity_id == current.id,
                    EntityRelation.relation_type == "contains",
                )
            )
            if edge_id is not None:
                linked_current = True
            else:
                parts = await _collection_part_entities(session, collection_id)
                matched_part = next(
                    (part for part in parts if _entities_match(current, part)),
                    None,
                )
                if matched_part is not None:
                    definitions = await relation_types_service.get_relation_type_map(session)
                    if validate_relation_templates(
                        "contains",
                        collection_entity.category.template,
                        current.category.template,
                        definitions,
                    ):
                        position = await _next_contains_position(session, collection_id)
                        new_edge = EntityRelation(
                            from_entity_id=collection_id,
                            to_entity_id=current.id,
                            relation_type="contains",
                            position=position,
                            attributes={},
                        )
                        session.add(new_edge)
                        await session.flush()
                        await append_collection_watch_position(
                            session, new_edge, from_template=collection_entity.category.template
                        )
                        await refresh_search_document(session, collection_id)
                        await refresh_search_document(session, current.id)
                        report["relations_created"] = int(report.get("relations_created") or 0) + 1
                        linked_current = True
                        link_created = True
                    else:
                        report["warnings"].append(
                            "Связь contains для текущей сущности недопустима по шаблонам"
                        )
                else:
                    report["warnings"].append("Текущая запись не входит в состав коллекции")
        report["linked_current"] = linked_current
        report["link_created"] = link_created

        await _record_attempt(
            session,
            collection_id,
            COLLECTION_TRAVERSAL_SCOPE,
            "matched",
            provider=COLLECTION_PROVIDER,
            external_id=external,
            message=None,
            commit=False,
        )
        if linked_current and current.id != collection_id:
            await _record_attempt(
                session,
                current.id,
                COLLECTION_LINK_SCOPE,
                "matched",
                provider=COLLECTION_PROVIDER,
                external_id=external,
                message=collection_entity.title,
                commit=False,
            )
        await session.commit()
        current = await get_entity(session, entity_id)
        collection_entity = await get_entity(session, collection_id)
        return current, collection_entity, report
    except (DomainError, ValidationError):
        raise
    except Exception:
        await session.rollback()
        raise
    finally:
        if own_client:
            await http_client.aclose()


def _franchise_subquery() -> Any:
    return (
        select(Entity.id)
        .join(Category, Category.id == Entity.category_id)
        .where(Category.template == COLLECTION_TEMPLATE)
    )


def _unlinked_conditions() -> list[Any]:
    return [
        Category.template.in_(sorted(COLLECTION_MEMBER_TEMPLATES)),
        ~exists(
            select(EntityRelation.id).where(
                EntityRelation.to_entity_id == Entity.id,
                EntityRelation.relation_type == "contains",
                EntityRelation.from_entity_id.in_(_franchise_subquery()),
            )
        ),
    ]


def _traversal_attempt_condition() -> Any:
    return ~exists(
        select(EnrichmentAttempt.entity_id).where(
            EnrichmentAttempt.entity_id == Entity.id,
            EnrichmentAttempt.scope == COLLECTION_TRAVERSAL_SCOPE,
            EnrichmentAttempt.status.in_(COLLECTION_DONE_STATUSES),
        )
    )


def _link_attempt_condition() -> Any:
    return ~exists(
        select(EnrichmentAttempt.entity_id).where(
            EnrichmentAttempt.entity_id == Entity.id,
            EnrichmentAttempt.scope == COLLECTION_LINK_SCOPE,
            EnrichmentAttempt.status.in_(COLLECTION_DONE_STATUSES),
            ~and_(
                EnrichmentAttempt.status == "unmatched",
                EnrichmentAttempt.message == LEGACY_UNMATCHED_MESSAGE,
            ),
        )
    )


async def _count_unlinked(session: AsyncSession, *, exclude_attempted: bool) -> int:
    conditions = _unlinked_conditions()
    if exclude_attempted:
        conditions.append(_link_attempt_condition())
    value = await session.scalar(
        select(func.count(Entity.id)).join(Category, Category.id == Entity.category_id).where(*conditions)
    )
    return int(value or 0)


async def collection_stats(session: AsyncSession, settings: Settings) -> dict[str, int]:
    collection_count = int(
        await session.scalar(
            select(func.count(Entity.id))
            .join(Category, Category.id == Entity.category_id)
            .where(Category.template == COLLECTION_TEMPLATE)
        )
        or 0
    )
    tmdb_collection_conditions = [
        Category.template == COLLECTION_TEMPLATE,
        exists(
            select(ExternalId.id).where(
                ExternalId.entity_id == Entity.id,
                ExternalId.provider == COLLECTION_PROVIDER,
                ExternalId.external_id.like("collection:%"),
            )
        ),
    ]
    tmdb_collections = int(
        await session.scalar(
            select(func.count(Entity.id))
            .join(Category, Category.id == Entity.category_id)
            .where(*tmdb_collection_conditions)
        )
        or 0
    )
    collections_pending = int(
        await session.scalar(
            select(func.count(Entity.id))
            .join(Category, Category.id == Entity.category_id)
            .where(*tmdb_collection_conditions, _traversal_attempt_condition())
        )
        or 0
    )
    unlinked_entities = await _count_unlinked(session, exclude_attempted=False)
    unlinked_pending = await _count_unlinked(session, exclude_attempted=True)
    links_total = int(
        await session.scalar(
            select(func.count(EntityRelation.id)).where(
                EntityRelation.relation_type == "contains",
                EntityRelation.from_entity_id.in_(_franchise_subquery()),
            )
        )
        or 0
    )
    return {
        "saved_collections": collection_count,
        "tmdb_collections": tmdb_collections,
        "collections_pending": collections_pending,
        "unlinked_entities": unlinked_entities,
        "unlinked_pending": unlinked_pending,
        "links_total": links_total,
    }


async def _load_collection_snapshot(session: AsyncSession) -> _CollectionSnapshot:
    collection_rows = (
        await session.execute(
            select(Entity.id, Entity.title)
            .join(Category, Category.id == Entity.category_id)
            .where(Category.template == COLLECTION_TEMPLATE)
            .order_by(Entity.id)
        )
    ).all()
    collections = {int(row[0]): str(row[1]) for row in collection_rows}
    snapshot = _CollectionSnapshot(
        collections=collections,
        collection_external={},
        parts=[],
        contained=defaultdict(set),
        max_position=defaultdict(int),
    )
    if not collections:
        return snapshot
    collection_ids = list(collections)
    ext_rows = (
        await session.execute(
            select(ExternalId.entity_id, ExternalId.external_id)
            .where(
                ExternalId.entity_id.in_(collection_ids),
                ExternalId.provider == COLLECTION_PROVIDER,
            )
            .order_by(ExternalId.id)
        )
    ).all()
    for entity_id, external_id in ext_rows:
        value = str(external_id).strip()
        if value.startswith("collection:") and int(entity_id) not in snapshot.collection_external:
            snapshot.collection_external[int(entity_id)] = value

    relation_rows = (
        await session.execute(
            select(
                EntityRelation.from_entity_id,
                EntityRelation.to_entity_id,
                EntityRelation.position,
            ).where(
                EntityRelation.from_entity_id.in_(collection_ids),
                EntityRelation.relation_type == "contains",
            )
        )
    ).all()
    part_ids = {int(row[1]) for row in relation_rows}
    entity_ext_ids: dict[int, set[str]] = defaultdict(set)
    entity_titles: dict[int, set[str]] = defaultdict(set)
    entity_years: dict[int, int | None] = {}
    if part_ids:
        part_entities = (
            await session.scalars(
                select(Entity)
                .where(Entity.id.in_(part_ids))
                .options(selectinload(Entity.titles), selectinload(Entity.external_ids))
            )
        ).all()
        for entity in part_entities:
            entity_ext_ids[entity.id] = _entity_tmdb_external_ids(entity)
            entity_titles[entity.id] = _entity_title_norms(entity)
            entity_years[entity.id] = entity.year
    for collection_id, to_entity_id, position in relation_rows:
        cid = int(collection_id)
        tid = int(to_entity_id)
        snapshot.contained[cid].add(tid)
        if position is not None and int(position) > snapshot.max_position[cid]:
            snapshot.max_position[cid] = int(position)
        snapshot.parts.append(
            _PartRef(
                collection_id=cid,
                external_ids=set(entity_ext_ids.get(tid, set())),
                titles=set(entity_titles.get(tid, set())),
                year=entity_years.get(tid),
                entity_id=tid,
                position=int(position) if position is not None else None,
            )
        )

    source_rows = (
        await session.scalars(
            select(SourceRecord).where(
                SourceRecord.entity_id.in_(collection_ids),
                SourceRecord.provider == COLLECTION_PROVIDER,
            )
        )
    ).all()
    for source in source_rows:
        payload = source.payload if isinstance(source.payload, dict) else {}
        raw_parts = payload.get("parts")
        if not isinstance(raw_parts, list):
            continue
        for item in raw_parts:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            titles = {
                normalize_title(str(item.get(key) or ""))
                for key in ("title", "original_title", "name")
                if str(item.get(key) or "").strip()
            }
            titles.discard("")
            if not titles:
                continue
            try:
                part_id = int(item["id"])
            except (TypeError, ValueError):
                continue
            snapshot.parts.append(
                _PartRef(
                    collection_id=int(source.entity_id),
                    external_ids={f"movie:{part_id}"},
                    titles=titles,
                    year=safe_year(item.get("release_date") or item.get("first_air_date")),
                    entity_id=None,
                    position=None,
                )
            )
    return snapshot


def _build_part_indexes(
    parts: list[_PartRef],
) -> tuple[dict[str, list[_PartRef]], dict[str, list[_PartRef]]]:
    by_external: dict[str, list[_PartRef]] = defaultdict(list)
    by_title: dict[str, list[_PartRef]] = defaultdict(list)
    for part in parts:
        for external in part.external_ids:
            by_external[external].append(part)
        for title in part.titles:
            by_title[title].append(part)
    return by_external, by_title


def _matching_parts(
    entity: Entity,
    snapshot: _CollectionSnapshot,
    by_external: dict[str, list[_PartRef]],
    by_title: dict[str, list[_PartRef]],
) -> list[_PartRef]:
    matched: dict[int, _PartRef] = {}
    for external in _entity_tmdb_external_ids(entity):
        for part in by_external.get(external, []):
            if part.collection_id == entity.id:
                continue
            matched.setdefault(part.collection_id, part)
    for title_norm in _entity_title_norms(entity):
        for part in by_title.get(title_norm, []):
            if part.collection_id == entity.id:
                continue
            if part.collection_id in matched:
                continue
            if not _year_compatible(entity.year, part.year):
                continue
            matched[part.collection_id] = part
    return [matched[collection_id] for collection_id in sorted(matched)]


async def _refresh_pending_collections(
    session: AsyncSession,
    settings: Settings,
    result: dict[str, Any],
    *,
    retry_failed: bool,
    limit: int,
    progress_callback: ProgressCallback | None = None,
) -> None:
    collection_rows = (
        await session.execute(
            select(Entity.id, Entity.title)
            .join(Category, Category.id == Entity.category_id)
            .where(Category.template == COLLECTION_TEMPLATE)
            .order_by(Entity.id)
        )
    ).all()
    result["collections_total"] = len(collection_rows)
    collection_ids = [int(row[0]) for row in collection_rows]
    if not collection_ids:
        return
    ext_rows = (
        await session.execute(
            select(ExternalId.entity_id, ExternalId.external_id)
            .where(
                ExternalId.entity_id.in_(collection_ids),
                ExternalId.provider == COLLECTION_PROVIDER,
            )
            .order_by(ExternalId.id)
        )
    ).all()
    collection_external: dict[int, str] = {}
    for entity_id, external_id in ext_rows:
        value = str(external_id).strip()
        if value.startswith("collection:") and int(entity_id) not in collection_external:
            collection_external[int(entity_id)] = value

    pending_conditions: list[Any] = [Category.template == COLLECTION_TEMPLATE]
    if not retry_failed:
        pending_conditions.append(_traversal_attempt_condition())
    pending_rows = (
        await session.execute(
            select(Entity.id, Entity.title)
            .join(Category, Category.id == Entity.category_id)
            .where(*pending_conditions)
            .order_by(Entity.id)
        )
    ).all()
    pending_with_provider = [
        (int(row[0]), str(row[1]), collection_external.get(int(row[0])))
        for row in pending_rows
        if collection_external.get(int(row[0])) is not None
    ]
    provider_collections = [
        int(row[0]) for row in collection_rows if collection_external.get(int(row[0])) is not None
    ]
    result["collections_skipped"] = max(0, len(provider_collections) - len(pending_with_provider))
    if len(pending_with_provider) > limit:
        result["collections_skipped"] += len(pending_with_provider) - limit
        pending_with_provider = pending_with_provider[:limit]
    if not pending_with_provider:
        return
    if not provider_configured(COLLECTION_PROVIDER, settings):
        result["warnings"].append("TMDB не настроен: обновление состава сохранённых коллекций пропущено")
        return

    cooldown_until: float | None = None
    cooldown_message = ""
    async with make_http_client(settings) as client:
        for index, (collection_id, title, external_id) in enumerate(pending_with_provider):
            assert external_id is not None
            if cooldown_until is not None and _monotonic() < cooldown_until:
                result["warnings"].append(
                    f"Пауза после ошибки провайдера: коллекция «{title}» и следующие пропущены"
                )
                result["collections_skipped"] += len(pending_with_provider) - index
                break
            try:
                _, report = await apply_provider_item(
                    session,
                    settings,
                    provider_name=COLLECTION_PROVIDER,
                    external_id=external_id,
                    entity_id=collection_id,
                    template=COLLECTION_TEMPLATE,
                    mode="fill_empty",
                    download_media=False,
                    client=client,
                    commit=True,
                )
            except Exception as exc:
                await session.rollback()
                detail = exc.detail if isinstance(exc, DomainError) else str(exc)
                await _record_attempt(
                    session,
                    collection_id,
                    COLLECTION_TRAVERSAL_SCOPE,
                    "error",
                    provider=COLLECTION_PROVIDER,
                    external_id=external_id,
                    message=detail[:1000],
                )
                result["collections_failed"] += 1
                result["errors"] += 1
                if _is_provider_failure(detail):
                    cooldown_until = _monotonic() + PROVIDER_FAILURE_COOLDOWN
                    cooldown_message = detail
                    result["warnings"].append(
                        f"Ошибка провайдера по коллекции «{title}»: {cooldown_message[:200]}"
                    )
                await _notify_progress(progress_callback, result)
                continue
            await _record_attempt(
                session,
                collection_id,
                COLLECTION_TRAVERSAL_SCOPE,
                "matched",
                provider=COLLECTION_PROVIDER,
                external_id=external_id,
                message=None,
            )
            result["collections_processed"] += 1
            result["collections_related_created"] += int(report.get("related_entities_created") or 0)
            result["collections_existing_relations"] += int(report.get("relations_existing") or 0)
            await _notify_progress(progress_callback, result)
            if index + 1 < len(pending_with_provider):
                await asyncio.sleep(COLLECTION_REQUEST_DELAY)


async def _cached_collection_map(session: AsyncSession, entity_ids: list[int]) -> dict[int, int]:
    if not entity_ids:
        return {}
    rows = await session.execute(
        select(SourceRecord.entity_id, SourceRecord.payload).where(
            SourceRecord.entity_id.in_(entity_ids),
            SourceRecord.provider == COLLECTION_PROVIDER,
        )
    )
    result: dict[int, int] = {}
    for entity_id, payload in rows.all():
        collections: dict[int, dict[str, Any]] = {}
        _btc_records(payload, collections)
        if collections and int(entity_id) not in result:
            result[int(entity_id)] = min(collections)
    return result


async def _discover_entity_collection(
    entity: Entity,
    *,
    cached_collection_id: int | None,
    tmdb_provider: TmdbProvider | None,
    provider_skip: dict[str, tuple[str, float]],
) -> tuple[int | None, str | None, bool]:
    """Определяет коллекцию TMDB для записи: кэш belongs_to_collection или лёгкий запрос фильма."""
    if cached_collection_id is not None:
        return cached_collection_id, None, True
    if tmdb_provider is None or entity.category.template != "movie":
        return None, None, False
    external_id = next(
        (
            row.external_id.strip()
            for row in (entity.external_ids or [])
            if (row.provider or "").strip().lower() == COLLECTION_PROVIDER
            and row.external_id.strip().startswith("movie:")
        ),
        None,
    )
    if not external_id:
        return None, None, False
    skipped = provider_skip.get(COLLECTION_PROVIDER)
    if skipped is not None and _monotonic() < skipped[1]:
        return None, skipped[0], True
    provider_skip.pop(COLLECTION_PROVIDER, None)
    try:
        btc = await tmdb_provider.fetch_belongs_to_collection(external_id)
    except ProviderError as exc:
        message = str(exc)
        if _is_provider_failure(message):
            provider_skip[COLLECTION_PROVIDER] = (message, _monotonic() + PROVIDER_FAILURE_COOLDOWN)
        await asyncio.sleep(COLLECTION_REQUEST_DELAY)
        return None, message, True
    except Exception as exc:
        logger.exception("Не удалось проверить коллекцию TMDB для сущности id=%s", entity.id)
        await asyncio.sleep(COLLECTION_REQUEST_DELAY)
        return None, f"{COLLECTION_PROVIDER}: ошибка проверки коллекции ({exc})", True
    await asyncio.sleep(COLLECTION_REQUEST_DELAY)
    if not isinstance(btc, dict) or not btc.get("id"):
        return None, None, True
    try:
        return int(btc["id"]), None, True
    except (TypeError, ValueError):
        return None, None, True


async def _link_entity_to_collection(
    session: AsyncSession,
    entity: Entity,
    collection_id: int,
    collection_title: str,
    definitions: dict[str, Any],
    *,
    external_id: str | None,
) -> tuple[bool, str]:
    if not validate_relation_templates(
        "contains",
        COLLECTION_TEMPLATE,
        entity.category.template,
        definitions,
    ):
        message = "Связь contains для этой категории недопустима"
        await _record_attempt(
            session,
            entity.id,
            COLLECTION_LINK_SCOPE,
            "unmatched",
            provider=COLLECTION_PROVIDER,
            external_id=external_id,
            message=message,
        )
        return False, message
    existing_edge = await session.scalar(
        select(EntityRelation.id).where(
            EntityRelation.from_entity_id == collection_id,
            EntityRelation.to_entity_id == entity.id,
            EntityRelation.relation_type == "contains",
        )
    )
    if existing_edge is None:
        position = await _next_contains_position(session, collection_id)
        new_edge = EntityRelation(
            from_entity_id=collection_id,
            to_entity_id=entity.id,
            relation_type="contains",
            position=position,
            attributes={},
        )
        session.add(new_edge)
        await session.flush()
        await append_collection_watch_position(session, new_edge, from_template=COLLECTION_TEMPLATE)
        await refresh_search_document(session, collection_id)
        await refresh_search_document(session, entity.id)
    message = (
        f"Добавлено в коллекции: «{collection_title}»"
        if existing_edge is None
        else "Подходящие коллекции уже содержат запись"
    )
    await _record_attempt(
        session,
        entity.id,
        COLLECTION_LINK_SCOPE,
        "matched",
        provider=COLLECTION_PROVIDER,
        external_id=external_id,
        message=message,
        commit=False,
    )
    await session.commit()
    return existing_edge is None, message


async def check_collections(
    session: AsyncSession,
    settings: Settings,
    *,
    limit: int = 25,
    retry_failed: bool = False,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Проверяет несвязанные сущности на вхождение в сохранённые коллекции.

    Сохранённые коллекции TMDB обходятся из провайдера не чаще одного раза:
    успешный/неуспешный обход фиксируется в ``enrichment_attempts`` (scope=collection),
    повторно коллекция обрабатывается только при ``retry_failed=true`` или после ошибки.
    Результаты проверки сущностей фиксируются там же (scope=collections).
    """
    batch_limit = max(1, min(int(limit), MAX_COLLECTIONS_LIMIT))
    result: dict[str, Any] = {
        "scope": "collections",
        "total": 0,
        "processed": 0,
        "succeeded": 0,
        "unmatched": 0,
        "failed": 0,
        "errors": 0,
        "linked_relations": 0,
        "collections_total": 0,
        "collections_processed": 0,
        "collections_created": 0,
        "collections_skipped": 0,
        "collections_failed": 0,
        "collections_related_created": 0,
        "collections_existing_relations": 0,
        "remaining": 0,
        "items": [],
        "warnings": [],
    }
    await _notify_progress(progress_callback, result)
    await _refresh_pending_collections(
        session,
        settings,
        result,
        retry_failed=retry_failed,
        limit=batch_limit,
        progress_callback=progress_callback,
    )

    snapshot = await _load_collection_snapshot(session)
    by_external, by_title = _build_part_indexes(snapshot.parts)

    conditions = _unlinked_conditions()
    if not retry_failed:
        conditions.append(_link_attempt_condition())
    total_before = int(
        await session.scalar(
            select(func.count(Entity.id)).join(Category, Category.id == Entity.category_id).where(*conditions)
        )
        or 0
    )
    result["total"] = total_before
    await _notify_progress(progress_callback, result)
    order_terms: list[Any] = [Entity.id]
    if retry_failed:
        has_attempt = exists(
            select(EnrichmentAttempt.entity_id).where(
                EnrichmentAttempt.entity_id == Entity.id,
                EnrichmentAttempt.scope == COLLECTION_LINK_SCOPE,
            )
        )
        order_terms = [case((has_attempt, 1), else_=0), Entity.id]
    rows = (
        await session.execute(
            select(Entity.id)
            .join(Category, Category.id == Entity.category_id)
            .where(*conditions)
            .order_by(*order_terms)
            .limit(batch_limit)
        )
    ).all()
    entity_ids = [int(row[0]) for row in rows]
    if not entity_ids:
        result["remaining"] = await _count_unlinked(session, exclude_attempted=not retry_failed)
        return result

    definitions = await relation_types_service.get_relation_type_map(session)
    cached_collections = await _cached_collection_map(session, entity_ids)
    tmdb_configured = provider_configured(COLLECTION_PROVIDER, settings)
    saved_collections: dict[str, tuple[int, str]] = {
        external: (
            collection_id,
            snapshot.collections.get(collection_id, f"Коллекция {collection_id}"),
        )
        for collection_id, external in snapshot.collection_external.items()
    }
    provider_skip: dict[str, tuple[str, float]] = {}

    async with AsyncExitStack() as stack:
        tmdb_client: httpx.AsyncClient | None = None
        tmdb_provider: TmdbProvider | None = None
        if tmdb_configured:
            tmdb_client = await stack.enter_async_context(make_http_client(settings))
            tmdb_provider = TmdbProvider(settings, tmdb_client)

        for raw_entity_id in entity_ids:
            entity = await session.scalar(
                select(Entity)
                .where(Entity.id == raw_entity_id)
                .options(selectinload(Entity.titles), selectinload(Entity.external_ids))
            )
            if entity is None:
                continue
            item_result: dict[str, Any] = {
                "entity_id": entity.id,
                "title": entity.title,
                "year": entity.year,
                "template": entity.category.template,
                "status": "unmatched",
                "collections": [],
                "relations_created": 0,
                "message": None,
            }
            matched_parts = _matching_parts(entity, snapshot, by_external, by_title)
            compatible = [
                part
                for part in matched_parts
                if validate_relation_templates(
                    "contains",
                    COLLECTION_TEMPLATE,
                    entity.category.template,
                    definitions,
                )
            ]
            result["processed"] += 1
            if not compatible:
                discovered_id: int | None = None
                discovery_error: str | None = None
                discovery_checked = False
                if tmdb_provider is not None:
                    (
                        discovered_id,
                        discovery_error,
                        discovery_checked,
                    ) = await _discover_entity_collection(
                        entity,
                        cached_collection_id=cached_collections.get(entity.id),
                        tmdb_provider=tmdb_provider,
                        provider_skip=provider_skip,
                    )
                if discovery_error:
                    await _record_attempt(
                        session,
                        entity.id,
                        COLLECTION_LINK_SCOPE,
                        "error",
                        provider=COLLECTION_PROVIDER,
                        message=discovery_error[:1000],
                    )
                    result["errors"] += 1
                    result["failed"] += 1
                    item_result["status"] = "error"
                    item_result["message"] = discovery_error
                    result["items"].append(item_result)
                    await _notify_progress(progress_callback, result)
                    continue
                if discovered_id is not None:
                    external = f"collection:{discovered_id}"
                    if external in saved_collections:
                        collection_id, collection_title = saved_collections[external]
                        created, message = await _link_entity_to_collection(
                            session,
                            entity,
                            collection_id,
                            collection_title,
                            definitions,
                            external_id=external,
                        )
                        item_result["collections"] = [{"id": collection_id, "title": collection_title}]
                        item_result["relations_created"] = 1 if created else 0
                        item_result["message"] = message
                        if message.startswith("Связь contains"):
                            result["unmatched"] += 1
                        else:
                            result["succeeded"] += 1
                            if created:
                                result["linked_relations"] += 1
                            item_result["status"] = "linked"
                        result["items"].append(item_result)
                        await _notify_progress(progress_callback, result)
                        continue
                    assert tmdb_client is not None
                    try:
                        _, collection_entity, report = await collection_apply(
                            session,
                            settings,
                            raw_entity_id,
                            external_id=external,
                            download_media=False,
                            client=tmdb_client,
                        )
                    except Exception as exc:
                        await session.rollback()
                        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
                        if _is_provider_failure(detail):
                            provider_skip[COLLECTION_PROVIDER] = (
                                detail,
                                _monotonic() + PROVIDER_FAILURE_COOLDOWN,
                            )
                        await _record_attempt(
                            session,
                            raw_entity_id,
                            COLLECTION_LINK_SCOPE,
                            "error",
                            provider=COLLECTION_PROVIDER,
                            external_id=external,
                            message=detail[:1000],
                        )
                        result["failed"] += 1
                        result["errors"] += 1
                        item_result["status"] = "error"
                        item_result["message"] = detail
                        await asyncio.sleep(COLLECTION_REQUEST_DELAY)
                        result["items"].append(item_result)
                        await _notify_progress(progress_callback, result)
                        continue
                    await asyncio.sleep(COLLECTION_REQUEST_DELAY)
                    saved_collections[external] = (collection_entity.id, collection_entity.title)
                    if report.get("collection_created"):
                        result["collections_created"] += 1
                    snapshot = await _load_collection_snapshot(session)
                    by_external, by_title = _build_part_indexes(snapshot.parts)
                    result["collections_total"] = len(snapshot.collections)
                    for cid, ext in snapshot.collection_external.items():
                        saved_collections[ext] = (
                            cid,
                            snapshot.collections.get(cid, f"Коллекция {cid}"),
                        )
                    item_result["collections"] = [
                        {"id": collection_entity.id, "title": collection_entity.title}
                    ]
                    if report.get("linked_current"):
                        relations_created = int(report.get("relations_created") or 0)
                        message = (
                            f"Добавлено в коллекции: «{collection_entity.title}»"
                            if relations_created
                            else "Подходящие коллекции уже содержат запись"
                        )
                        result["succeeded"] += 1
                        result["linked_relations"] += relations_created
                        item_result["status"] = "linked"
                        item_result["relations_created"] = relations_created
                        item_result["message"] = message
                    else:
                        message = (
                            f"Коллекция «{collection_entity.title}» сохранена, "
                            "но запись не входит в её состав"
                        )
                        await _record_attempt(
                            session,
                            raw_entity_id,
                            COLLECTION_LINK_SCOPE,
                            "unmatched",
                            provider=COLLECTION_PROVIDER,
                            external_id=external,
                            message=message,
                        )
                        result["unmatched"] += 1
                        item_result["status"] = "unmatched"
                        item_result["message"] = message
                    result["items"].append(item_result)
                    await _notify_progress(progress_callback, result)
                    continue
                message = (
                    "Не найдено ни в сохранённых коллекциях, ни в TMDB"
                    if discovery_checked
                    else "Не найдено в сохранённых коллекциях (без проверки TMDB)"
                )
                await _record_attempt(
                    session,
                    entity.id,
                    COLLECTION_LINK_SCOPE,
                    "unmatched",
                    provider=COLLECTION_PROVIDER,
                    message=message,
                )
                result["unmatched"] += 1
                item_result["message"] = message
                result["items"].append(item_result)
                await _notify_progress(progress_callback, result)
                continue
            created_edges = 0
            collection_refs: list[dict[str, Any]] = []
            try:
                for part in compatible:
                    collection_id = part.collection_id
                    if collection_id not in snapshot.collections:
                        continue
                    existing_edge = await session.scalar(
                        select(EntityRelation.id).where(
                            EntityRelation.from_entity_id == collection_id,
                            EntityRelation.to_entity_id == entity.id,
                            EntityRelation.relation_type == "contains",
                        )
                    )
                    if existing_edge is not None:
                        continue
                    snapshot.max_position[collection_id] += 1
                    new_edge = EntityRelation(
                        from_entity_id=collection_id,
                        to_entity_id=entity.id,
                        relation_type="contains",
                        position=snapshot.max_position[collection_id],
                        attributes={},
                    )
                    session.add(new_edge)
                    await session.flush()
                    await append_collection_watch_position(
                        session, new_edge, from_template=COLLECTION_TEMPLATE
                    )
                    created_edges += 1
                    collection_refs.append(
                        {
                            "id": collection_id,
                            "title": snapshot.collections[collection_id],
                        }
                    )
                if created_edges:
                    await session.flush()
                    for ref in collection_refs:
                        await refresh_search_document(session, int(ref["id"]))
                    await refresh_search_document(session, entity.id)
                    message = "Добавлено в коллекции: " + ", ".join(
                        f"«{ref['title']}»" for ref in collection_refs
                    )
                    first_collection_id = int(collection_refs[0]["id"])
                    await _record_attempt(
                        session,
                        entity.id,
                        COLLECTION_LINK_SCOPE,
                        "matched",
                        provider=COLLECTION_PROVIDER,
                        external_id=snapshot.collection_external.get(first_collection_id),
                        message=message,
                        commit=False,
                    )
                    await session.commit()
                    result["succeeded"] += 1
                    result["linked_relations"] += created_edges
                    item_result["status"] = "linked"
                    item_result["collections"] = collection_refs
                    item_result["relations_created"] = created_edges
                    item_result["message"] = message
                else:
                    message = "Подходящие коллекции уже содержат запись"
                    await _record_attempt(
                        session,
                        entity.id,
                        COLLECTION_LINK_SCOPE,
                        "matched",
                        provider=COLLECTION_PROVIDER,
                        message=message,
                    )
                    result["succeeded"] += 1
                    item_result["status"] = "linked"
                    item_result["message"] = message
            except Exception as exc:
                await session.rollback()
                detail = exc.detail if isinstance(exc, DomainError) else str(exc)
                await _record_attempt(
                    session,
                    raw_entity_id,
                    COLLECTION_LINK_SCOPE,
                    "error",
                    provider=COLLECTION_PROVIDER,
                    message=detail[:1000],
                )
                result["failed"] += 1
                result["errors"] += 1
                item_result["status"] = "error"
                item_result["message"] = detail
            result["items"].append(item_result)
            await _notify_progress(progress_callback, result)

    result["remaining"] = await _count_unlinked(session, exclude_attempted=not retry_failed)
    return result


__all__ = [
    "COLLECTION_DONE_STATUSES",
    "COLLECTION_LINK_SCOPE",
    "COLLECTION_MEMBER_TEMPLATES",
    "COLLECTION_PROVIDER",
    "COLLECTION_REQUEST_DELAY",
    "COLLECTION_SEARCHABLE_TEMPLATES",
    "COLLECTION_TEMPLATE",
    "COLLECTION_TRAVERSAL_SCOPE",
    "MAX_COLLECTIONS_LIMIT",
    "PROVIDER_FAILURE_COOLDOWN",
    "check_collections",
    "collection_apply",
    "collection_search",
    "collection_stats",
]
