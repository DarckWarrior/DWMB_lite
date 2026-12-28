from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dwmb.db.models import (
    Category,
    Entity,
    EntityRelation,
    EntityTitle,
    ExternalId,
    ListItem,
    MediaAsset,
    Review,
    UserList,
)
from dwmb.domain import (
    SECTION_LABELS,
    TEMPLATE_CODES,
    entity_list_label,
    validate_relation_templates,
)
from dwmb.normalize import normalize_title, unique_slug
from dwmb.schemas import (
    CategoryCreate,
    CategoryRead,
    CategoryUpdate,
    EntityCreate,
    EntityDetail,
    EntityMini,
    EntitySummary,
    EntityUpdate,
    ExternalIdInput,
    ExternalIdRead,
    MediaAssetRead,
    MembershipRead,
    RelationCreate,
    RelationRead,
    RelationUpdate,
    ReviewRead,
    TitleInput,
    TitleRead,
)
from dwmb.services import relation_types as relation_types_service
from dwmb.services.errors import ConflictError, NotFoundError, ValidationError
from dwmb.services.search import refresh_neighbors, refresh_search_document

DUPLICATE_THRESHOLD = 0.62


def _loaded_rating(entity: Entity) -> int | None:
    state = sa_inspect(entity)
    if "rating" in state.unloaded:
        return None
    return entity.rating.score if entity.rating is not None else None


def _primary_media(entity: Entity, role: str = "poster") -> MediaAsset | None:
    state = sa_inspect(entity)
    if "media_assets" in state.unloaded:
        return None
    assets = list(entity.media_assets)
    for asset in assets:
        if asset.role == role:
            return asset
    for asset in assets:
        if asset.role == "poster":
            return asset
    return assets[0] if assets else None


def to_mini(entity: Entity) -> EntityMini:
    asset = _primary_media(entity)
    return EntityMini(
        id=entity.id,
        title=entity.title,
        category_id=entity.category_id,
        category_name=entity.category.name,
        category_slug=entity.category.slug,
        template=entity.category.template,
        section=entity.category.section,
        year=entity.year,
        poster_path=asset.path if asset else None,
        poster_remote_url=entity.poster_url,
        rating=_loaded_rating(entity),
    )


def to_summary(entity: Entity) -> EntitySummary:
    asset = _primary_media(entity)
    return EntitySummary(
        id=entity.id,
        title=entity.title,
        category_id=entity.category_id,
        category_name=entity.category.name,
        category_slug=entity.category.slug,
        template=entity.category.template,
        section=entity.category.section,
        year=entity.year,
        poster_path=asset.path if asset else None,
        poster_remote_url=entity.poster_url,
        rating=_loaded_rating(entity),
        end_year=entity.end_year,
        description=entity.description,
        meta=entity.meta or {},
        created_at=entity.created_at,
        updated_at=entity.updated_at,
    )


def category_read(category: Category, entity_count: int = 0) -> CategoryRead:
    return CategoryRead(
        id=category.id,
        slug=category.slug,
        name=category.name,
        section=category.section,
        template=category.template,
        description=category.description,
        is_system=category.is_system,
        entity_count=entity_count,
        created_at=category.created_at,
    )


async def list_categories(session: AsyncSession) -> list[CategoryRead]:
    rows = (
        await session.execute(
            select(Category, func.count(Entity.id))
            .outerjoin(Entity, Entity.category_id == Category.id)
            .group_by(Category.id)
            .order_by(Category.section, Category.name)
        )
    ).all()
    return [category_read(category, int(count)) for category, count in rows]


async def list_categories_raw(session: AsyncSession) -> list[Category]:
    return list((await session.scalars(select(Category).order_by(Category.section, Category.name))).all())


async def resolve_category(
    session: AsyncSession, category_id: int | None = None, slug: str | None = None
) -> Category:
    if category_id is not None:
        category = await session.get(Category, category_id)
        if category is None:
            raise NotFoundError(f"Категория id={category_id} не найдена")
        return category
    if slug:
        category = await session.scalar(select(Category).where(Category.slug == slug))
        if category is None:
            raise NotFoundError(f"Категория «{slug}» не найдена")
        return category
    raise ValidationError("Не указана категория")


async def create_category(session: AsyncSession, data: CategoryCreate) -> CategoryRead:
    if data.section not in SECTION_LABELS:
        raise ValidationError(f"Неизвестный раздел: {data.section}")
    if data.template not in TEMPLATE_CODES:
        raise ValidationError(f"Неизвестный шаблон: {data.template}")
    name = data.name.strip()
    if await session.scalar(select(Category.id).where(func.lower(Category.name) == name.lower())):
        raise ConflictError(f"Категория «{name}» уже существует")
    slugs = set((await session.scalars(select(Category.slug))).all())
    slug = unique_slug(data.slug or name, slugs)
    category = Category(
        slug=slug,
        name=name,
        section=data.section,
        template=data.template,
        description=(data.description or "").strip() or None,
        is_system=False,
    )
    session.add(category)
    await session.commit()
    await session.refresh(category)
    return category_read(category)


async def update_category(session: AsyncSession, category_id: int, data: CategoryUpdate) -> CategoryRead:
    category = await session.get(Category, category_id)
    if category is None:
        raise NotFoundError(f"Категория id={category_id} не найдена")
    fields = data.model_fields_set
    if "name" in fields and data.name is not None:
        name = data.name.strip()
        exists_name = await session.scalar(
            select(Category.id).where(func.lower(Category.name) == name.lower(), Category.id != category_id)
        )
        if exists_name:
            raise ConflictError(f"Категория «{name}» уже существует")
        category.name = name
    if "description" in fields:
        category.description = (data.description or "").strip() or None
    if "section" in fields and data.section is not None:
        if data.section not in SECTION_LABELS:
            raise ValidationError(f"Неизвестный раздел: {data.section}")
        if category.is_system and data.section != category.section:
            raise ValidationError("Раздел системной категории менять нельзя")
        category.section = data.section
    if "template" in fields and data.template is not None:
        if data.template not in TEMPLATE_CODES:
            raise ValidationError(f"Неизвестный шаблон: {data.template}")
        if data.template != category.template:
            if category.is_system:
                raise ValidationError("Шаблон системной категории менять нельзя")
            count = await session.scalar(
                select(func.count(Entity.id)).where(Entity.category_id == category_id)
            )
            if count:
                raise ConflictError("Нельзя сменить шаблон категории, в которой уже есть сущности")
            category.template = data.template
    await session.commit()
    return category_read(category)


async def delete_category(session: AsyncSession, category_id: int) -> None:
    category = await session.get(Category, category_id)
    if category is None:
        raise NotFoundError(f"Категория id={category_id} не найдена")
    if category.is_system:
        raise ConflictError("Системную категорию удалить нельзя")
    count = await session.scalar(select(func.count(Entity.id)).where(Entity.category_id == category_id))
    if count:
        raise ConflictError("Нельзя удалить категорию, в которой есть сущности")
    await session.delete(category)
    await session.commit()


def _normalize_external_inputs(inputs: list[ExternalIdInput]) -> list[ExternalIdInput]:
    result: list[ExternalIdInput] = []
    seen: set[tuple[str, str]] = set()
    for item in inputs:
        provider = item.provider.strip().lower()
        external_id = item.external_id.strip()
        if not provider or not external_id:
            continue
        key = (provider, external_id)
        if key in seen:
            continue
        seen.add(key)
        result.append(ExternalIdInput(provider=provider, external_id=external_id, url=item.url))
    return result


def _build_titles(primary_title: str, inputs: list[TitleInput]) -> list[EntityTitle]:
    primary = primary_title.strip()
    canonical_language: str | None = None
    for item in inputs:
        if item.title.strip().casefold() == primary.casefold() and item.language_code:
            canonical_language = item.language_code
            break
    rows: list[EntityTitle] = [
        EntityTitle(
            title=primary,
            normalized_title=normalize_title(primary),
            language_code=canonical_language,
            title_type="primary",
            is_primary=True,
        )
    ]
    seen = {primary.casefold()}
    for item in inputs:
        title = item.title.strip()
        key = title.casefold()
        if not title or key in seen:
            continue
        seen.add(key)
        rows.append(
            EntityTitle(
                title=title,
                normalized_title=normalize_title(title),
                language_code=(item.language_code or None),
                title_type=item.title_type or "alternative",
                is_primary=False,
            )
        )
    return rows


async def _ensure_external_ids_free(
    session: AsyncSession, inputs: list[ExternalIdInput], *, entity_id: int | None = None
) -> None:
    for item in inputs:
        stmt = select(ExternalId.entity_id).where(
            ExternalId.provider == item.provider, ExternalId.external_id == item.external_id
        )
        if entity_id is not None:
            stmt = stmt.where(ExternalId.entity_id != entity_id)
        owner = await session.scalar(stmt)
        if owner is not None:
            raise ConflictError(
                f"Внешний ID {item.provider}:{item.external_id} уже привязан к сущности id={owner}",
                extra={"existing_entity_id": int(owner)},
            )


async def get_entity(session: AsyncSession, entity_id: int) -> Entity:
    stmt = (
        select(Entity)
        .where(Entity.id == entity_id)
        .options(
            selectinload(Entity.titles),
            selectinload(Entity.external_ids),
            selectinload(Entity.media_assets),
            selectinload(Entity.rating),
        )
    )
    entity = await session.scalar(stmt)
    if entity is None:
        raise NotFoundError(f"Сущность id={entity_id} не найдена")
    return entity


async def find_existing_by_external_id(
    session: AsyncSession, provider: str, external_id: str
) -> Entity | None:
    entity_id = await session.scalar(
        select(ExternalId.entity_id).where(
            ExternalId.provider == provider.strip().lower(), ExternalId.external_id == external_id.strip()
        )
    )
    if entity_id is None:
        return None
    return await get_entity(session, int(entity_id))


async def create_entity(
    session: AsyncSession,
    data: EntityCreate,
    *,
    commit: bool = True,
    check_duplicates: bool = True,
) -> Entity:
    category = await resolve_category(session, data.category_id, data.category)
    title = data.title.strip()
    if not title:
        raise ValidationError("Название не может быть пустым")
    if data.year is not None and data.end_year is not None and data.end_year < data.year:
        raise ValidationError("Год окончания не может быть меньше года начала")
    external_inputs = _normalize_external_inputs(data.external_ids)
    if check_duplicates and not data.force:
        from dwmb.services.dedup import find_duplicates

        candidates = await find_duplicates(
            session,
            title=title,
            category_id=category.id,
            template=category.template,
            year=data.year,
            extra_titles=[t.title for t in data.titles],
            external_ids=external_inputs,
        )
        blocking = [c for c in candidates if c.score >= DUPLICATE_THRESHOLD]
        if blocking:
            raise_duplicate(blocking)
    await _ensure_external_ids_free(session, external_inputs)
    entity = Entity(
        category_id=category.id,
        title=title,
        description=(data.description or "").strip() or None,
        year=data.year,
        end_year=data.end_year,
        poster_url=data.poster_url,
        meta=dict(data.meta or {}),
    )
    session.add(entity)
    await session.flush()
    for title_row in _build_titles(title, data.titles):
        title_row.entity_id = entity.id
        session.add(title_row)
    for ext in external_inputs:
        session.add(
            ExternalId(entity_id=entity.id, provider=ext.provider, external_id=ext.external_id, url=ext.url)
        )
    await session.flush()
    await refresh_search_document(session, entity.id)
    if commit:
        await session.commit()
        return await get_entity(session, entity.id)
    return entity


def raise_duplicate(candidates: list[Any]) -> None:
    from dwmb.services.errors import DuplicateEntityError

    serialized = [c.model_dump(mode="json") if hasattr(c, "model_dump") else c for c in candidates]
    raise DuplicateEntityError(
        "Найдены возможные дубли. Проверьте кандидатов или передайте force=true для создания.",
        serialized,
    )


async def update_entity(session: AsyncSession, entity_id: int, data: EntityUpdate) -> Entity:
    entity = await get_entity(session, entity_id)
    fields = data.model_fields_set
    old_template = entity.category.template
    title_changed = False
    category_changed = False

    if "category_id" in fields or "category" in fields:
        if data.category_id is None and not data.category:
            raise ValidationError("Не указана категория")
        new_category = await resolve_category(session, data.category_id, data.category)
        if new_category.id != entity.category_id:
            await _validate_category_change(session, entity_id, new_category)
            entity.category_id = new_category.id
            entity.category = new_category
            category_changed = True

    if "title" in fields and data.title is not None:
        new_title = data.title.strip()
        if not new_title:
            raise ValidationError("Название не может быть пустым")
        if new_title != entity.title:
            entity.title = new_title
            title_changed = True

    if "description" in fields:
        entity.description = (data.description or "").strip() or None
    if "year" in fields:
        entity.year = data.year
    if "end_year" in fields:
        entity.end_year = data.end_year
    if entity.year is not None and entity.end_year is not None and entity.end_year < entity.year:
        raise ValidationError("Год окончания не может быть меньше года начала")
    if "poster_url" in fields:
        entity.poster_url = data.poster_url
    if "meta" in fields:
        entity.meta = dict(data.meta or {})

    if "external_ids" in fields:
        new_ext = _normalize_external_inputs(data.external_ids or [])
        await _ensure_external_ids_free(session, new_ext, entity_id=entity.id)
        await session.execute(delete(ExternalId).where(ExternalId.entity_id == entity.id))
        await session.flush()
        for ext in new_ext:
            session.add(
                ExternalId(
                    entity_id=entity.id, provider=ext.provider, external_id=ext.external_id, url=ext.url
                )
            )
        session.expire(entity, ["external_ids"])

    if "titles" in fields:
        await session.execute(delete(EntityTitle).where(EntityTitle.entity_id == entity.id))
        await session.flush()
        for title_row in _build_titles(entity.title, data.titles or []):
            title_row.entity_id = entity.id
            session.add(title_row)
        # Сбрасываем кэш relationships, чтобы последующее чтение увидело новые строки.
        session.expire(entity, ["titles"])
    elif title_changed:
        primary = await session.scalar(
            select(EntityTitle).where(EntityTitle.entity_id == entity.id, EntityTitle.is_primary.is_(True))
        )
        if primary is None:
            primary = EntityTitle(
                entity_id=entity.id,
                title=entity.title,
                normalized_title=normalize_title(entity.title),
                title_type="primary",
                is_primary=True,
            )
            session.add(primary)
        else:
            primary.title = entity.title
            primary.normalized_title = normalize_title(entity.title)
            primary.title_type = "primary"
        session.expire(entity, ["titles"])

    await session.flush()
    await refresh_search_document(session, entity.id)
    if title_changed or category_changed or old_template != entity.category.template:
        await refresh_neighbors(session, entity.id)
    await session.commit()
    session.expire(entity, ["titles", "external_ids", "media_assets", "rating", "category"])
    return await get_entity(session, entity.id)


async def _validate_category_change(session: AsyncSession, entity_id: int, new_category: Category) -> None:
    rows = (
        await session.execute(
            select(
                EntityRelation.relation_type,
                Category.template.label("neighbor_template"),
            )
            .join(Entity, Entity.id == EntityRelation.to_entity_id)
            .join(Category, Category.id == Entity.category_id)
            .where(EntityRelation.from_entity_id == entity_id)
        )
    ).all()
    outgoing = [(r.relation_type, new_category.template, r.neighbor_template) for r in rows]
    rows_in = (
        await session.execute(
            select(EntityRelation.relation_type, Category.template.label("neighbor_template"))
            .join(Entity, Entity.id == EntityRelation.from_entity_id)
            .join(Category, Category.id == Entity.category_id)
            .where(EntityRelation.to_entity_id == entity_id)
        )
    ).all()
    incoming = [(r.relation_type, r.neighbor_template, new_category.template) for r in rows_in]
    definitions = await relation_types_service.get_relation_type_map(session)
    for relation_type, from_template, to_template in [*outgoing, *incoming]:
        if not validate_relation_templates(relation_type, from_template, to_template, definitions):
            raise ConflictError(
                f"Смена категории нарушит совместимость с существующей связью «{relation_type}». "
                "Сначала удалите связи."
            )


async def delete_entity(session: AsyncSession, entity_id: int) -> None:
    entity = await get_entity(session, entity_id)
    neighbors = await _neighbor_ids(session, entity_id)
    await session.delete(entity)
    await session.commit()
    for neighbor_id in neighbors:
        await refresh_search_document(session, neighbor_id)
    if neighbors:
        await session.commit()


async def _neighbor_ids(session: AsyncSession, entity_id: int) -> set[int]:
    out_rows = await session.scalars(
        select(EntityRelation.to_entity_id).where(EntityRelation.from_entity_id == entity_id)
    )
    in_rows = await session.scalars(
        select(EntityRelation.from_entity_id).where(EntityRelation.to_entity_id == entity_id)
    )
    result = set(out_rows.all()) | set(in_rows.all())
    result.discard(entity_id)
    return result


async def relation_type_info(session: AsyncSession, relation_type: str) -> tuple[str, str, bool]:
    definition = await relation_types_service.get_relation_type_def(session, relation_type)
    if definition is None:
        raise ValidationError(f"Неизвестный тип связи: {relation_type}")
    return definition.forward_label, definition.reverse_label, definition.hierarchical


async def _would_create_cycle(
    session: AsyncSession, from_entity_id: int, to_entity_id: int, relation_type: str
) -> bool:
    cte = (
        select(EntityRelation.to_entity_id.label("id"))
        .where(
            EntityRelation.from_entity_id == to_entity_id,
            EntityRelation.relation_type == relation_type,
        )
        .cte(recursive=True)
    )
    cte = cte.union(
        select(EntityRelation.to_entity_id).where(
            EntityRelation.from_entity_id == cte.c.id,
            EntityRelation.relation_type == relation_type,
        )
    )
    found = await session.scalar(select(cte.c.id).where(cte.c.id == from_entity_id).limit(1))
    return found is not None


async def append_collection_watch_position(
    session: AsyncSession,
    relation: EntityRelation,
    *,
    from_template: str,
) -> None:
    """Добавляет новую связь коллекции в конец уже заданного порядка просмотра."""
    if relation.relation_type != "contains" or from_template != "franchise":
        return
    if relation.watch_position is not None:
        return
    max_watch = await session.scalar(
        select(func.max(EntityRelation.watch_position)).where(
            EntityRelation.from_entity_id == relation.from_entity_id,
            EntityRelation.relation_type == "contains",
            EntityRelation.watch_position.is_not(None),
        )
    )
    if max_watch is None:
        return
    relation.watch_position = int(max_watch) + 1
    await session.flush()


async def reorder_collection(
    session: AsyncSession,
    collection_id: int,
    relation_ids: list[int],
) -> list[EntityRelation]:
    """Сохраняет новый порядок просмотра состава коллекции."""
    entity = await get_entity(session, collection_id)
    if entity.category.template != "franchise":
        raise ValidationError("Порядок просмотра доступен только для коллекций")
    relations = list(
        (
            await session.scalars(
                select(EntityRelation)
                .where(
                    EntityRelation.from_entity_id == collection_id,
                    EntityRelation.relation_type == "contains",
                )
                .order_by(EntityRelation.id)
            )
        ).all()
    )
    if not relations:
        raise ValidationError("В коллекции пока нет произведений")
    if len(relation_ids) != len(set(relation_ids)):
        raise ValidationError("В порядке просмотра повторяются элементы")
    by_id = {relation.id: relation for relation in relations}
    if set(relation_ids) != set(by_id):
        raise ValidationError("Состав коллекции изменился — обновите страницу и повторите сортировку")
    for watch_position, relation_id in enumerate(relation_ids, start=1):
        by_id[relation_id].watch_position = watch_position
    await session.flush()
    await session.commit()
    return [by_id[relation_id] for relation_id in relation_ids]


async def add_relation(
    session: AsyncSession,
    from_entity_id: int,
    data: RelationCreate,
    *,
    upsert: bool = False,
) -> EntityRelation:
    definition = await relation_types_service.get_relation_type_def(session, data.relation_type)
    if definition is None:
        raise ValidationError(f"Неизвестный тип связи: {data.relation_type}")
    hierarchical = definition.hierarchical
    if from_entity_id == data.to_entity_id:
        raise ValidationError("Нельзя связать сущность саму с собой")
    source = await get_entity(session, from_entity_id)
    target = await get_entity(session, data.to_entity_id)
    if not validate_relation_templates(
        data.relation_type,
        source.category.template,
        target.category.template,
        {definition.code: definition},
    ):
        raise ValidationError(
            f"Связь «{data.relation_type}» недопустима между шаблонами "
            f"«{source.category.template}» и «{target.category.template}»"
        )
    existing = await session.scalar(
        select(EntityRelation).where(
            EntityRelation.from_entity_id == from_entity_id,
            EntityRelation.to_entity_id == data.to_entity_id,
            EntityRelation.relation_type == data.relation_type,
        )
    )
    if existing is not None:
        if not upsert:
            raise ConflictError("Такая связь уже существует")
        existing.position = data.position
        existing.attributes = dict(data.attributes or {})
        await session.flush()
    else:
        if hierarchical and await _would_create_cycle(
            session, from_entity_id, data.to_entity_id, data.relation_type
        ):
            raise ValidationError("Связь создаёт цикл в иерархии")
        existing = EntityRelation(
            from_entity_id=from_entity_id,
            to_entity_id=data.to_entity_id,
            relation_type=data.relation_type,
            position=data.position,
            attributes=dict(data.attributes or {}),
        )
        session.add(existing)
        await session.flush()
    await append_collection_watch_position(session, existing, from_template=source.category.template)
    await refresh_search_document(session, from_entity_id)
    await refresh_search_document(session, data.to_entity_id)
    await session.commit()
    await session.refresh(existing)
    return existing


async def update_relation(session: AsyncSession, relation_id: int, data: RelationUpdate) -> EntityRelation:
    relation = await session.get(EntityRelation, relation_id)
    if relation is None:
        raise NotFoundError(f"Связь id={relation_id} не найдена")
    fields = data.model_fields_set
    if "position" in fields:
        relation.position = data.position
    if "attributes" in fields:
        relation.attributes = dict(data.attributes or {})
    await session.flush()
    await refresh_search_document(session, relation.from_entity_id)
    await refresh_search_document(session, relation.to_entity_id)
    await session.commit()
    await session.refresh(relation)
    return relation


async def delete_relation(session: AsyncSession, relation_id: int) -> None:
    relation = await session.get(EntityRelation, relation_id)
    if relation is None:
        raise NotFoundError(f"Связь id={relation_id} не найдена")
    from_id, to_id = relation.from_entity_id, relation.to_entity_id
    await session.delete(relation)
    await session.flush()
    await refresh_search_document(session, from_id)
    await refresh_search_document(session, to_id)
    await session.commit()


async def list_relations(session: AsyncSession, entity_id: int) -> list[RelationRead]:
    def neighbor_options() -> tuple[Any, ...]:
        return (
            selectinload(Entity.media_assets),
            selectinload(Entity.rating),
            selectinload(Entity.titles),
        )

    outgoing_rows = (
        await session.execute(
            select(EntityRelation, Entity)
            .join(Entity, Entity.id == EntityRelation.to_entity_id)
            .where(EntityRelation.from_entity_id == entity_id)
            .options(*neighbor_options())
        )
    ).all()
    incoming_rows = (
        await session.execute(
            select(EntityRelation, Entity)
            .join(Entity, Entity.id == EntityRelation.from_entity_id)
            .where(EntityRelation.to_entity_id == entity_id)
            .options(*neighbor_options())
        )
    ).all()
    definitions = await relation_types_service.get_relation_type_map(session)
    result: list[RelationRead] = []
    for relation, neighbor in outgoing_rows:
        definition = definitions.get(relation.relation_type)
        forward = definition.forward_label if definition is not None else relation.relation_type
        result.append(
            RelationRead(
                id=relation.id,
                relation_type=relation.relation_type,
                label=forward,
                direction="out",
                position=relation.position,
                watch_position=relation.watch_position,
                attributes=relation.attributes or {},
                entity=to_mini(neighbor),
            )
        )
    for relation, neighbor in incoming_rows:
        definition = definitions.get(relation.relation_type)
        reverse = definition.reverse_label if definition is not None else relation.relation_type
        result.append(
            RelationRead(
                id=relation.id,
                relation_type=relation.relation_type,
                label=reverse,
                direction="in",
                position=relation.position,
                watch_position=relation.watch_position,
                attributes=relation.attributes or {},
                entity=to_mini(neighbor),
            )
        )
    return result


async def list_relation_group(
    session: AsyncSession, entity_id: int, *, direction: Literal["out", "in"], relation_type: str
) -> list[RelationRead]:
    """Возвращает связи одной группы (направление + тип) без загрузки остальных соседей."""
    if direction not in {"out", "in"}:
        raise ValidationError("Направление связи должно быть out или in")
    neighbor_options = (
        selectinload(Entity.media_assets),
        selectinload(Entity.rating),
        selectinload(Entity.titles),
    )
    if direction == "out":
        rows = (
            await session.execute(
                select(EntityRelation, Entity)
                .join(Entity, Entity.id == EntityRelation.to_entity_id)
                .where(
                    EntityRelation.from_entity_id == entity_id,
                    EntityRelation.relation_type == relation_type,
                )
                .options(*neighbor_options)
                .order_by(EntityRelation.position, EntityRelation.id)
            )
        ).all()
    else:
        rows = (
            await session.execute(
                select(EntityRelation, Entity)
                .join(Entity, Entity.id == EntityRelation.from_entity_id)
                .where(
                    EntityRelation.to_entity_id == entity_id,
                    EntityRelation.relation_type == relation_type,
                )
                .options(*neighbor_options)
                .order_by(EntityRelation.position, EntityRelation.id)
            )
        ).all()
    definition = await relation_types_service.get_relation_type_def(session, relation_type)
    result: list[RelationRead] = []
    for relation, neighbor in rows:
        if definition is None:
            label = relation_type
        elif direction == "out":
            label = definition.forward_label
        else:
            label = definition.reverse_label
        result.append(
            RelationRead(
                id=relation.id,
                relation_type=relation.relation_type,
                label=label,
                direction=direction,
                position=relation.position,
                watch_position=relation.watch_position,
                attributes=relation.attributes or {},
                entity=to_mini(neighbor),
            )
        )
    return result


async def get_entity_detail(
    session: AsyncSession, entity_id: int, *, include_relations: bool = True
) -> EntityDetail:
    entity = await get_entity(session, entity_id)
    reviews = list(
        (
            await session.scalars(
                select(Review)
                .where(Review.entity_id == entity_id)
                .order_by(Review.created_at.desc(), Review.id.desc())
            )
        ).all()
    )
    memberships_rows = (
        await session.execute(
            select(UserList, ListItem)
            .join(ListItem, ListItem.list_id == UserList.id)
            .where(ListItem.entity_id == entity_id)
            .order_by(UserList.is_system.desc(), UserList.id.asc())
        )
    ).all()
    memberships = [
        MembershipRead(
            list_id=user_list.id,
            name=user_list.name,
            slug=user_list.slug,
            system_code=user_list.system_code,
            is_system=user_list.is_system,
            dated_at=item.dated_at,
            label=entity_list_label(user_list.system_code, user_list.name, entity.category.template),
        )
        for user_list, item in memberships_rows
    ]
    relations = await list_relations(session, entity_id) if include_relations else []
    asset = _primary_media(entity)
    return EntityDetail(
        id=entity.id,
        title=entity.title,
        description=entity.description,
        year=entity.year,
        end_year=entity.end_year,
        poster_url=entity.poster_url,
        poster_path=asset.path if asset else None,
        meta=entity.meta or {},
        category=category_read(entity.category),
        category_id=entity.category_id,
        template=entity.category.template,
        section=entity.category.section,
        rating=_loaded_rating(entity),
        titles=[TitleRead.model_validate(t) for t in entity.titles],
        external_ids=[ExternalIdRead.model_validate(e) for e in entity.external_ids],
        media=[MediaAssetRead.model_validate(m) for m in entity.media_assets],
        reviews=[ReviewRead.model_validate(r) for r in reviews],
        memberships=memberships,
        relations=relations,
        created_at=entity.created_at,
        updated_at=entity.updated_at,
    )


async def get_entity_mini(session: AsyncSession, entity_id: int) -> EntityMini:
    return to_mini(await get_entity(session, entity_id))
