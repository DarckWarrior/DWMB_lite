from __future__ import annotations

import re
from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from dwmb.db.models import Category, Entity, EntityRelation, RelationType
from dwmb.domain import TEMPLATE_CODES, RelationTypeDef, validate_relation_templates
from dwmb.normalize import slugify
from dwmb.schemas import RelationTypeCreate, RelationTypeRead, RelationTypeUpdate
from dwmb.services.errors import ConflictError, NotFoundError, ValidationError

CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def definition_from_model(row: RelationType) -> RelationTypeDef:
    pairs: frozenset[tuple[str, str]] | None = None
    if row.allowed_pairs:
        pairs = frozenset(
            (str(pair[0]), str(pair[1]))
            for pair in row.allowed_pairs
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        )
    return RelationTypeDef(
        code=row.code,
        forward_label=row.forward_label,
        reverse_label=row.reverse_label,
        hierarchical=bool(row.hierarchical),
        allowed_from=frozenset(str(item) for item in row.allowed_from) if row.allowed_from else None,
        allowed_to=frozenset(str(item) for item in row.allowed_to) if row.allowed_to else None,
        description=row.description or "",
        allowed_pairs=pairs,
        sort_order=row.sort_order,
    )


def relation_type_read(row: RelationType, relations_count: int = 0) -> RelationTypeRead:
    pairs = (
        [[str(pair[0]), str(pair[1])] for pair in row.allowed_pairs if len(pair) == 2]
        if row.allowed_pairs
        else None
    )
    return RelationTypeRead(
        id=row.id,
        code=row.code,
        forward_label=row.forward_label,
        reverse_label=row.reverse_label,
        hierarchical=bool(row.hierarchical),
        allowed_from=list(row.allowed_from) if row.allowed_from else None,
        allowed_to=list(row.allowed_to) if row.allowed_to else None,
        allowed_pairs=pairs,
        description=row.description,
        is_system=bool(row.is_system),
        sort_order=row.sort_order,
        relations_count=relations_count,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def list_relation_types(session: AsyncSession) -> list[RelationTypeRead]:
    count_rows = (
        await session.execute(
            select(EntityRelation.relation_type, func.count(EntityRelation.id)).group_by(
                EntityRelation.relation_type
            )
        )
    ).all()
    counts: dict[str, int] = {str(code): int(count) for code, count in count_rows}
    rows = (
        await session.scalars(
            select(RelationType).order_by(
                RelationType.sort_order, func.lower(RelationType.forward_label), RelationType.code
            )
        )
    ).all()
    return [relation_type_read(row, int(counts.get(row.code, 0))) for row in rows]


async def list_relation_type_models(session: AsyncSession) -> list[RelationType]:
    return list(
        (
            await session.scalars(
                select(RelationType).order_by(
                    RelationType.sort_order, func.lower(RelationType.forward_label), RelationType.code
                )
            )
        ).all()
    )


async def get_relation_type_map(session: AsyncSession) -> dict[str, RelationTypeDef]:
    rows = await list_relation_type_models(session)
    return {row.code: definition_from_model(row) for row in rows}


async def get_relation_type_def(session: AsyncSession, code: str) -> RelationTypeDef | None:
    row = await session.scalar(select(RelationType).where(RelationType.code == code))
    return definition_from_model(row) if row is not None else None


async def get_relation_type_model(session: AsyncSession, relation_type_id: int) -> RelationType:
    row = await session.get(RelationType, relation_type_id)
    if row is None:
        raise NotFoundError(f"Тип связи id={relation_type_id} не найден")
    return row


def _normalize_code(raw: str | None, forward_label: str) -> str:
    if raw is not None and raw.strip():
        code = raw.strip().lower().replace("-", "_").replace(" ", "_")
    else:
        code = slugify(forward_label).replace("-", "_").lower()
        code = re.sub(r"[^a-z0-9_]", "", code).strip("_")
    if not code or not CODE_RE.fullmatch(code):
        raise ValidationError(
            "Код типа связи должен начинаться с латинской буквы и содержать только "
            "строчные латинские буквы, цифры и «_» (до 64 символов)"
        )
    return code


def _normalize_templates(values: Iterable[str] | None, field_label: str) -> list[str] | None:
    if values is None:
        return None
    cleaned: set[str] = set()
    unknown: list[str] = []
    for raw in values:
        code = str(raw).strip()
        if not code:
            continue
        if code not in TEMPLATE_CODES:
            unknown.append(code)
        else:
            cleaned.add(code)
    if unknown:
        raise ValidationError(f"{field_label}: неизвестные шаблоны — {', '.join(sorted(set(unknown)))}")
    return sorted(cleaned) or None


def _normalize_pairs(pairs: list[list[str]] | None) -> list[list[str]] | None:
    if pairs is None:
        return None
    cleaned: set[tuple[str, str]] = set()
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValidationError("Особая пара шаблонов должна состоять из двух кодов")
        from_template, to_template = (str(pair[0]).strip(), str(pair[1]).strip())
        if from_template in TEMPLATE_CODES and to_template in TEMPLATE_CODES:
            cleaned.add((from_template, to_template))
    return [[left, right] for left, right in sorted(cleaned)] or None


async def _existing_edges_compatible(session: AsyncSession, code: str, definition: RelationTypeDef) -> None:
    from_entity = aliased(Entity)
    to_entity = aliased(Entity)
    from_category = aliased(Category)
    to_category = aliased(Category)
    edge_rows = (
        await session.execute(
            select(
                EntityRelation.id,
                from_category.template,
                to_category.template,
            )
            .select_from(EntityRelation)
            .join(from_entity, from_entity.id == EntityRelation.from_entity_id)
            .join(from_category, from_category.id == from_entity.category_id)
            .join(to_entity, to_entity.id == EntityRelation.to_entity_id)
            .join(to_category, to_category.id == to_entity.category_id)
            .where(EntityRelation.relation_type == code)
        )
    ).all()
    incompatible = [
        (int(edge_id), from_template, to_template)
        for edge_id, from_template, to_template in edge_rows
        if not validate_relation_templates(code, from_template, to_template, {code: definition})
    ]
    if incompatible:
        sample = ", ".join(f"#{edge_id} ({left} → {right})" for edge_id, left, right in incompatible[:5])
        raise ConflictError(
            "Нельзя изменить допустимые шаблоны: существующие связи станут недопустимыми "
            f"({sample}). Сначала удалите или исправьте эти связи."
        )


async def create_relation_type(session: AsyncSession, data: RelationTypeCreate) -> RelationTypeRead:
    forward_label = data.forward_label.strip()
    reverse_label = data.reverse_label.strip()
    if not forward_label or not reverse_label:
        raise ValidationError("Укажите прямую и обратную подписи типа связи")
    code = _normalize_code(data.code, forward_label)
    existing = await session.scalar(select(RelationType).where(RelationType.code == code))
    if existing is not None:
        raise ConflictError(f"Тип связи с кодом «{code}» уже существует")
    allowed_pairs = _normalize_pairs(data.allowed_pairs)
    allowed_from = _normalize_templates(data.allowed_from, "Исходные шаблоны")
    allowed_to = _normalize_templates(data.allowed_to, "Целевые шаблоны")
    if allowed_pairs and allowed_from is None and allowed_to is None:
        allowed_from = sorted({pair[0] for pair in allowed_pairs})
        allowed_to = sorted({pair[1] for pair in allowed_pairs})
    row = RelationType(
        code=code,
        forward_label=forward_label,
        reverse_label=reverse_label,
        hierarchical=data.hierarchical,
        allowed_from=allowed_from,
        allowed_to=allowed_to,
        allowed_pairs=allowed_pairs,
        description=(data.description or "").strip() or None,
        is_system=False,
        sort_order=data.sort_order,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return relation_type_read(row)


async def update_relation_type(
    session: AsyncSession, relation_type_id: int, data: RelationTypeUpdate
) -> RelationTypeRead:
    row = await get_relation_type_model(session, relation_type_id)
    fields = data.model_fields_set
    if "code" in fields and data.code is not None:
        code = _normalize_code(data.code, row.forward_label)
        if code != row.code:
            raise ValidationError("Код типа связи менять нельзя")
    if "forward_label" in fields and data.forward_label is not None:
        label = data.forward_label.strip()
        if not label:
            raise ValidationError("Прямая подпись не может быть пустой")
        row.forward_label = label
    if "reverse_label" in fields and data.reverse_label is not None:
        label = data.reverse_label.strip()
        if not label:
            raise ValidationError("Обратная подпись не может быть пустой")
        row.reverse_label = label
    if "hierarchical" in fields and data.hierarchical is not None:
        row.hierarchical = data.hierarchical
    if "description" in fields:
        row.description = (data.description or "").strip() or None
    if "sort_order" in fields and data.sort_order is not None:
        row.sort_order = data.sort_order

    rules_changed = False
    if "allowed_from" in fields:
        row.allowed_from = _normalize_templates(data.allowed_from, "Исходные шаблоны")
        rules_changed = True
    if "allowed_to" in fields:
        row.allowed_to = _normalize_templates(data.allowed_to, "Целевые шаблоны")
        rules_changed = True
    if "allowed_pairs" in fields:
        row.allowed_pairs = _normalize_pairs(data.allowed_pairs)
        rules_changed = True
    elif "allowed_from" in fields or "allowed_to" in fields:
        # Явное изменение списков «откуда/куда» по API задаёт обычные правила
        # и снимает прежние особые пары, если они не переданы в том же запросе.
        row.allowed_pairs = None

    if rules_changed:
        await _existing_edges_compatible(session, row.code, definition_from_model(row))
    await session.commit()
    await session.refresh(row)
    count = int(
        await session.scalar(
            select(func.count(EntityRelation.id)).where(EntityRelation.relation_type == row.code)
        )
        or 0
    )
    return relation_type_read(row, count)


async def delete_relation_type(session: AsyncSession, relation_type_id: int) -> None:
    row = await get_relation_type_model(session, relation_type_id)
    if row.is_system:
        raise ConflictError("Системный тип связи удалить нельзя")
    count = int(
        await session.scalar(
            select(func.count(EntityRelation.id)).where(EntityRelation.relation_type == row.code)
        )
        or 0
    )
    if count:
        raise ConflictError(f"Нельзя удалить тип связи «{row.forward_label}»: используется в {count} связях")
    await session.delete(row)
    await session.commit()
