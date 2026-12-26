from __future__ import annotations

from collections import defaultdict
from typing import Any

from sqlalchemy import case, delete, exists, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from dwmb.db.models import (
    Category,
    Entity,
    EntityRelation,
    EntityTitle,
    ExternalId,
    ListItem,
    MediaAsset,
    Review,
    SourceRecord,
    UserRating,
)
from dwmb.normalize import normalize_title
from dwmb.schemas import DuplicateCandidate, ExternalIdInput, MergeResponse
from dwmb.services.entities import get_entity, to_mini
from dwmb.services.errors import ValidationError
from dwmb.services.search import refresh_search_document


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


async def find_duplicates(
    session: AsyncSession,
    *,
    title: str,
    category_id: int | None = None,
    template: str | None = None,
    year: int | None = None,
    extra_titles: list[str] | None = None,
    external_ids: list[ExternalIdInput] | None = None,
    exclude_id: int | None = None,
    limit: int = 8,
) -> list[DuplicateCandidate]:
    if template is None and category_id is not None:
        template = await session.scalar(select(Category.template).where(Category.id == category_id))
    norms = [normalize_title(title)] + [normalize_title(t) for t in (extra_titles or [])]
    norms = list(dict.fromkeys(n for n in norms if n))

    candidate_scores: dict[int, dict[str, Any]] = {}

    def ensure(entity_id: int) -> dict[str, Any]:
        if entity_id not in candidate_scores:
            candidate_scores[entity_id] = {
                "score": 0.0,
                "reasons": [],
                "exact": False,
                "sim": 0.0,
                "category_id": None,
                "year": None,
                "template": None,
            }
        return candidate_scores[entity_id]

    for ext in external_ids or []:
        owner_id = await session.scalar(
            select(ExternalId.entity_id).where(
                ExternalId.provider == ext.provider.strip().lower(),
                ExternalId.external_id == ext.external_id.strip(),
            )
        )
        if owner_id is not None and owner_id != exclude_id:
            info = ensure(int(owner_id))
            info["score"] = 1.0
            info["reasons"] = [f"совпадение внешнего ID {ext.provider}:{ext.external_id}"]

    if norms:
        sim_columns = [func.similarity(EntityTitle.normalized_title, norm) for norm in norms]
        title_match = or_(
            EntityTitle.normalized_title.in_(norms),
            *[column > 0.3 for column in sim_columns],
        )
        stmt = (
            select(
                EntityTitle.entity_id,
                EntityTitle.normalized_title,
                Entity.category_id,
                Entity.year,
                Category.template,
                *sim_columns,
            )
            .join(Entity, Entity.id == EntityTitle.entity_id)
            .join(Category, Category.id == Entity.category_id)
            .where(title_match)
        )
        if exclude_id is not None:
            stmt = stmt.where(Entity.id != exclude_id)
        if template is not None:
            stmt = stmt.where(Category.template == template)
        stmt = stmt.limit(300)
        rows = (await session.execute(stmt)).all()
        for row in rows:
            values = list(row)
            entity_id = int(values[0])
            matched_title = values[1]
            category_id_value = values[2]
            year_value = values[3]
            template_value = values[4]
            sims = [float(v or 0.0) for v in values[5:]]
            best_sim = max(sims) if sims else 0.0
            is_exact = matched_title in norms
            info = ensure(entity_id)
            info["category_id"] = category_id_value
            info["year"] = year_value
            info["template"] = template_value
            if is_exact:
                info["exact"] = True
            info["sim"] = max(float(info["sim"]), 1.0 if is_exact else best_sim)

    for info in candidate_scores.values():
        if any(reason.startswith("совпадение внешнего ID") for reason in info["reasons"]):
            continue
        exact = bool(info["exact"])
        sim = float(info["sim"])
        base = 0.92 if exact else 0.82 * sim
        reasons: list[str] = []
        if exact:
            reasons.append("точное совпадение названия")
        else:
            reasons.append(f"похожее название ({round(sim * 100)}%)")
        score = base
        if category_id is not None and info["category_id"] == category_id:
            score += 0.03
            reasons.append("та же категория")
        if year is not None and info["year"] is not None:
            diff = abs(int(info["year"]) - year)
            if diff == 0:
                score += 0.05
                reasons.append("совпадает год")
            elif diff <= 1:
                score += 0.02
                reasons.append("год отличается на 1")
            else:
                score -= 0.06
                reasons.append(f"год отличается на {diff}")
        info["score"] = round(max(0.0, min(1.0, score)), 4)
        info["reasons"] = reasons

    sorted_ids = sorted(candidate_scores, key=lambda eid: candidate_scores[eid]["score"], reverse=True)[
        :limit
    ]
    result: list[DuplicateCandidate] = []
    for entity_id in sorted_ids:
        entity = await session.scalar(select(Entity).where(Entity.id == entity_id).options())
        if entity is None:
            continue
        entity = await get_entity(session, entity_id)
        info = candidate_scores[entity_id]
        result.append(
            DuplicateCandidate(
                entity=to_mini(entity),
                score=float(info["score"]),
                reasons=list(info["reasons"]),
            )
        )
    return result


async def merge_entities(session: AsyncSession, source_id: int, target_id: int) -> MergeResponse:
    if source_id == target_id:
        raise ValidationError("Нельзя объединить сущность саму с собой")
    source = await get_entity(session, source_id)
    target = await get_entity(session, target_id)
    if source.category.template != target.category.template:
        raise ValidationError("Объединять можно только сущности с одинаковым шаблоном карточки")

    moved: dict[str, int] = defaultdict(int)

    # Названия: переносим только те, которых нет у целевой сущности.
    target_title = aliased(EntityTitle)
    await session.execute(
        delete(EntityTitle).where(
            EntityTitle.entity_id == source_id,
            exists(
                select(1).where(
                    target_title.entity_id == target_id,
                    target_title.normalized_title == EntityTitle.normalized_title,
                )
            ),
        )
    )
    result = await session.execute(
        update(EntityTitle)
        .where(EntityTitle.entity_id == source_id)
        .values(
            entity_id=target_id,
            is_primary=False,
            title_type=case(
                (EntityTitle.title_type == "primary", "alternative"), else_=EntityTitle.title_type
            ),
        )
    )
    moved["titles"] = _rowcount(result)

    # Внешние ID.
    target_ext = aliased(ExternalId)
    await session.execute(
        delete(ExternalId).where(
            ExternalId.entity_id == source_id,
            exists(
                select(1).where(
                    target_ext.entity_id == target_id,
                    target_ext.provider == ExternalId.provider,
                    target_ext.external_id == ExternalId.external_id,
                )
            ),
        )
    )
    result = await session.execute(
        update(ExternalId).where(ExternalId.entity_id == source_id).values(entity_id=target_id)
    )
    moved["external_ids"] = _rowcount(result)

    # Списки.
    target_item = aliased(ListItem)
    await session.execute(
        delete(ListItem).where(
            ListItem.entity_id == source_id,
            exists(
                select(1).where(
                    target_item.entity_id == target_id,
                    target_item.list_id == ListItem.list_id,
                )
            ),
        )
    )
    result = await session.execute(
        update(ListItem).where(ListItem.entity_id == source_id).values(entity_id=target_id)
    )
    moved["list_items"] = _rowcount(result)

    # Оценка: приоритет у целевой; при отсутствии переносим оценку источника.
    source_rating = await session.get(UserRating, source_id)
    target_rating = await session.get(UserRating, target_id)
    if source_rating is not None:
        if target_rating is None:
            await session.execute(
                insert(UserRating).values(
                    entity_id=target_id,
                    score=source_rating.score,
                    created_at=source_rating.created_at,
                    updated_at=source_rating.updated_at,
                )
            )
            moved["rating"] = 1
        await session.execute(delete(UserRating).where(UserRating.entity_id == source_id))

    # Рецензии.
    target_review = aliased(Review)
    await session.execute(
        delete(Review).where(
            Review.entity_id == source_id,
            Review.external_id.is_not(None),
            exists(
                select(1).where(
                    target_review.entity_id == target_id,
                    target_review.source == Review.source,
                    target_review.external_id == Review.external_id,
                )
            ),
        )
    )
    result = await session.execute(
        update(Review).where(Review.entity_id == source_id).values(entity_id=target_id)
    )
    moved["reviews"] = _rowcount(result)

    # Медиа.
    target_media = aliased(MediaAsset)
    await session.execute(
        delete(MediaAsset).where(
            MediaAsset.entity_id == source_id,
            exists(
                select(1).where(
                    target_media.entity_id == target_id,
                    target_media.sha256 == MediaAsset.sha256,
                    target_media.role == MediaAsset.role,
                )
            ),
        )
    )
    result = await session.execute(
        update(MediaAsset).where(MediaAsset.entity_id == source_id).values(entity_id=target_id)
    )
    moved["media"] = _rowcount(result)

    # Кэш сырых ответов провайдеров.
    target_source = aliased(SourceRecord)
    await session.execute(
        delete(SourceRecord).where(
            SourceRecord.entity_id == source_id,
            exists(
                select(1).where(
                    target_source.entity_id == target_id,
                    target_source.provider == SourceRecord.provider,
                    target_source.external_id == SourceRecord.external_id,
                )
            ),
        )
    )
    result = await session.execute(
        update(SourceRecord).where(SourceRecord.entity_id == source_id).values(entity_id=target_id)
    )
    moved["source_records"] = _rowcount(result)

    # Связи графа.
    edge_rows = (
        await session.execute(
            select(
                EntityRelation.id,
                EntityRelation.from_entity_id,
                EntityRelation.to_entity_id,
                EntityRelation.relation_type,
            ).where(
                or_(
                    EntityRelation.from_entity_id == source_id,
                    EntityRelation.to_entity_id == source_id,
                    EntityRelation.from_entity_id == target_id,
                    EntityRelation.to_entity_id == target_id,
                )
            )
        )
    ).all()
    # Собираем соседей до удаления source, чтобы обновить их поисковые документы.
    neighbor_ids: set[int] = set()
    target_keys: set[tuple[int, int, str]] = set()
    source_edges: list[tuple[int, int, int, str]] = []
    for edge_id, from_id, to_id, relation_type in edge_rows:
        if from_id == source_id or to_id == source_id:
            source_edges.append((int(edge_id), int(from_id), int(to_id), str(relation_type)))
            if from_id != source_id:
                neighbor_ids.add(int(from_id))
            if to_id != source_id:
                neighbor_ids.add(int(to_id))
        if (from_id == target_id or to_id == target_id) and from_id != source_id and to_id != source_id:
            target_keys.add((int(from_id), int(to_id), str(relation_type)))
    neighbor_ids.discard(source_id)
    neighbor_ids.discard(target_id)

    to_delete: list[int] = []
    to_move: list[tuple[int, int, int, str]] = []
    for edge_id, from_id, to_id, relation_type in source_edges:
        new_from = target_id if from_id == source_id else from_id
        new_to = target_id if to_id == source_id else to_id
        key = (new_from, new_to, relation_type)
        if new_from == new_to or key in target_keys:
            to_delete.append(edge_id)
        else:
            target_keys.add(key)
            to_move.append((edge_id, new_from, new_to, relation_type))
    if to_delete:
        await session.execute(delete(EntityRelation).where(EntityRelation.id.in_(to_delete)))
        await session.flush()
    for edge_id, new_from, new_to, _ in to_move:
        await session.execute(
            update(EntityRelation)
            .where(EntityRelation.id == edge_id)
            .values(from_entity_id=new_from, to_entity_id=new_to)
        )
    moved["relations"] = len(to_move)

    # Удаляем исходную сущность (оставшиеся дочерние строки удалит ON DELETE CASCADE).
    await session.execute(delete(Entity).where(Entity.id == source_id))
    await session.flush()
    await refresh_search_document(session, target_id)
    for neighbor_id in neighbor_ids:
        await refresh_search_document(session, neighbor_id)
    await session.commit()
    session.expire_all()
    return MergeResponse(source_id=source_id, target_id=target_id, moved=dict(moved))
