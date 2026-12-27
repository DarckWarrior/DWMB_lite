from __future__ import annotations

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dwmb.db.models import Category, Entity, ListItem, Review, UserList, UserRating
from dwmb.domain import AUTO_LIST_CODES, AUTO_LISTS, SECTION_LABELS, SECTIONS
from dwmb.schemas import (
    CategoryCount,
    IncompleteEntityStat,
    ListStatsItem,
    NamedCount,
    RatingStats,
    SectionCount,
    StatsResponse,
    YearCount,
)
from dwmb.services.auto_lists import auto_list_counts
from dwmb.services.entities import to_mini


async def get_stats(session: AsyncSession) -> StatsResponse:
    total_entities = int(await session.scalar(select(func.count(Entity.id))) or 0)
    total_lists = int(await session.scalar(select(func.count(UserList.id))) or 0)
    total_reviews = int(await session.scalar(select(func.count(Review.id))) or 0)

    category_rows = (
        await session.execute(
            select(
                Category.id,
                Category.slug,
                Category.name,
                Category.section,
                Category.template,
                func.count(Entity.id),
            )
            .outerjoin(Entity, Entity.category_id == Category.id)
            .group_by(Category.id)
            .order_by(func.count(Entity.id).desc(), Category.name)
        )
    ).all()
    by_category = [
        CategoryCount(
            category_id=row[0],
            slug=row[1],
            name=row[2],
            section=row[3],
            template=row[4],
            count=int(row[5]),
        )
        for row in category_rows
    ]

    section_rows = (
        await session.execute(
            select(Category.section, func.count(Entity.id))
            .join(Entity, Entity.category_id == Category.id)
            .group_by(Category.section)
        )
    ).all()
    section_counts = {row[0]: int(row[1]) for row in section_rows}
    by_section = [
        SectionCount(section=s.code, label=s.label, count=section_counts.get(s.code, 0)) for s in SECTIONS
    ]

    list_rows = (
        await session.execute(
            select(UserList.id, UserList.name, UserList.system_code, func.count(ListItem.entity_id))
            .outerjoin(ListItem, ListItem.list_id == UserList.id)
            .where(
                or_(
                    UserList.system_code.is_(None),
                    UserList.system_code.not_in(AUTO_LIST_CODES),
                )
            )
            .group_by(UserList.id)
            .order_by(UserList.is_system.desc(), UserList.id)
        )
    ).all()
    by_list = [
        ListStatsItem(list_id=row[0], name=row[1], system_code=row[2], count=int(row[3])) for row in list_rows
    ]

    auto_rows = (
        await session.execute(
            select(UserList.system_code, UserList.id, UserList.slug).where(
                UserList.system_code.in_(AUTO_LIST_CODES)
            )
        )
    ).all()
    auto_by_code = {row[0]: (int(row[1]), str(row[2])) for row in auto_rows}
    counts_by_code = await auto_list_counts(session)
    incomplete = [
        IncompleteEntityStat(
            code=item.code,
            label=item.name,
            description=item.description or None,
            count=counts_by_code.get(item.code, 0),
            list_id=auto_by_code.get(item.code, (None, item.code))[0],
            list_slug=auto_by_code.get(item.code, (None, item.code))[1],
            search_url=f"/search?list={auto_by_code.get(item.code, (None, item.code))[1]}",
        )
        for item in AUTO_LISTS
    ]

    rated_count = int(await session.scalar(select(func.count(UserRating.entity_id))) or 0)
    average = await session.scalar(select(func.avg(UserRating.score)))
    distribution_rows = (
        await session.execute(select(UserRating.score, func.count()).group_by(UserRating.score))
    ).all()
    distribution = {score: 0 for score in range(1, 11)}
    for score, count in distribution_rows:
        distribution[int(score)] = int(count)
    rating = RatingStats(
        rated_count=rated_count,
        average=round(float(average), 2) if average is not None else None,
        distribution=distribution,
    )

    genre_rows = (
        await session.execute(
            text(
                """
                SELECT value AS name, count(*) AS count
                FROM entities,
                     jsonb_array_elements_text(
                         CASE WHEN jsonb_typeof(meta -> 'genres') = 'array'
                              THEN meta -> 'genres' ELSE '[]'::jsonb END
                     ) AS value
                WHERE btrim(value) <> ''
                GROUP BY value
                ORDER BY count(*) DESC, value
                LIMIT 15
                """
            )
        )
    ).all()
    top_genres = [NamedCount(name=row[0], count=int(row[1])) for row in genre_rows]

    year_rows = (
        await session.execute(
            select(Entity.year, func.count())
            .where(Entity.year.is_not(None))
            .group_by(Entity.year)
            .order_by(Entity.year)
        )
    ).all()
    by_year = [YearCount(year=int(year), count=int(count)) for year, count in year_rows]

    recent_entities = (
        await session.scalars(
            select(Entity)
            .order_by(Entity.created_at.desc(), Entity.id.desc())
            .limit(8)
            .options(selectinload(Entity.media_assets), selectinload(Entity.rating))
        )
    ).all()

    return StatsResponse(
        total_entities=total_entities,
        total_lists=total_lists,
        total_reviews=total_reviews,
        by_category=by_category,
        by_section=by_section,
        by_list=by_list,
        rating=rating,
        top_genres=top_genres,
        by_year=by_year,
        recent=[to_mini(e) for e in recent_entities],
        incomplete=incomplete,
    )


# Не используется в рантайме, но полезно для полноты словаря разделов в документации/шаблонах.
SECTION_LABELS_FOR_TEMPLATES = SECTION_LABELS
