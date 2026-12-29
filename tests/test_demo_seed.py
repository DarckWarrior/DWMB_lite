from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.models import (
    AppState,
    Category,
    Entity,
    EntityRelation,
    EntitySearchDocument,
    ListItem,
    Review,
    UserRating,
)
from dwmb.schemas import EntityCreate
from dwmb.services import entities as entity_service
from dwmb.services.demo_seed import DEMO_SEED_KEY, seed_demo_data


async def test_demo_seed_populates_all_categories_and_is_idempotent(db_session: AsyncSession) -> None:
    result = await seed_demo_data(db_session)
    assert result is not None
    assert result["entities"] >= 36
    assert result["relations"] >= 20
    assert result["ratings"] >= 1
    assert result["reviews"] >= 1
    assert result["list_items"] >= 1

    category_rows = (
        await db_session.execute(
            select(Category.slug, func.count(Entity.id))
            .outerjoin(Entity, Entity.category_id == Category.id)
            .group_by(Category.slug)
        )
    ).all()
    category_counts = {str(slug): int(count) for slug, count in category_rows}
    assert len(category_counts) == 20
    assert all(count >= 2 for count in category_counts.values()), category_counts

    entity_count = int(await db_session.scalar(select(func.count(Entity.id))) or 0)
    assert entity_count == result["entities"]
    relation_count = int(await db_session.scalar(select(func.count(EntityRelation.id))) or 0)
    assert relation_count == result["relations"]
    relation_types = set((await db_session.scalars(select(EntityRelation.relation_type))).all())
    assert {
        "contains",
        "directed_by",
        "authored_by",
        "adaptation_of",
        "variant_of",
        "performed_by",
        "narrated_by",
        "related_to",
    } <= relation_types
    assert await db_session.scalar(select(func.count(EntitySearchDocument.entity_id))) == entity_count
    assert await db_session.scalar(select(func.count(UserRating.entity_id))) == result["ratings"]
    assert await db_session.scalar(select(func.count(Review.id))) == result["reviews"]
    assert await db_session.scalar(select(func.count(ListItem.entity_id))) == result["list_items"]

    marker = await db_session.get(AppState, DEMO_SEED_KEY)
    assert marker is not None
    assert marker.value["seeded"] is True

    # Демонстрационные данные содержат узнаваемые открытые произведения и связи.
    arrival = await db_session.scalar(
        select(Entity).where(Entity.title == "Прибытие поезда на вокзал Ла-Сьота")
    )
    assert arrival is not None
    assert arrival.year == 1895
    dracula = await db_session.scalar(select(Entity).where(Entity.title == "Дракула"))
    nosferatu = await db_session.scalar(select(Entity).where(Entity.title == "Носферату, симфония ужаса"))
    assert dracula is not None and nosferatu is not None
    assert await db_session.scalar(
        select(EntityRelation.id).where(
            EntityRelation.from_entity_id == nosferatu.id,
            EntityRelation.to_entity_id == dracula.id,
            EntityRelation.relation_type == "adaptation_of",
        )
    )

    # Повторный запуск идемпотентен.
    assert await seed_demo_data(db_session) is None
    assert await db_session.scalar(select(func.count(Entity.id))) == entity_count


async def test_demo_seed_skips_non_empty_database_and_does_not_reseed_after_clear(
    db_session: AsyncSession,
) -> None:
    existing = await entity_service.create_entity(
        db_session,
        EntityCreate(category="film", title="Существующая запись"),
        check_duplicates=False,
    )
    assert await seed_demo_data(db_session) is None
    assert await db_session.scalar(select(func.count(Entity.id))) == 1
    marker = await db_session.get(AppState, DEMO_SEED_KEY)
    assert marker is not None
    assert marker.value["seeded"] is False
    assert marker.value["reason"] == "database_not_empty"

    await entity_service.delete_entity(db_session, existing.id)
    assert await db_session.scalar(select(func.count(Entity.id))) == 0
    # Маркер не даёт повторно заполнить базу после того, как пользователь её очистил.
    assert await seed_demo_data(db_session) is None
    assert await db_session.scalar(select(func.count(Entity.id))) == 0
