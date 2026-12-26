#!/usr/bin/env python3
"""Нагрузочная проверка поиска DWMB lite на 100–200 тыс. сущностей.

Скрипт создаёт синтетические сущности в отдельной категории «load-test»
(шаблон movie), наполняет названия и поисковые документы, замеряет основные
поисковые запросы через сервис search_entities и (по умолчанию) удаляет
тестовые данные. Пользовательские сущности не затрагиваются, но запускать
лучше на тестовой базе или во время простоя.

Примеры:
    uv run python scripts/load_test.py --count 150000
    uv run python scripts/load_test.py --count 150000 --keep
    uv run python scripts/load_test.py --database-url postgresql+asyncpg://dwmb:dwmb@127.0.0.1:5433/dwmb_test
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import time
from typing import Any

CATEGORY_SLUG = "load-test"
CATEGORY_NAME = "Нагрузочный тест"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--count", type=int, default=150_000, help="число синтетических сущностей")
    parser.add_argument("--iters", type=int, default=5, help="повторов на каждый запрос (после прогрева)")
    parser.add_argument("--keep", action="store_true", help="не удалять тестовые данные после замера")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("LOAD_TEST_DATABASE_URL", ""),
        help="URL БД (по умолчанию DATABASE_URL/.env); поддерживается только postgresql+asyncpg",
    )
    parser.add_argument("--seed", type=int, default=42, help="базовое число для генерации названий")
    return parser.parse_args()


async def _cleanup(session: Any, category_id: int, *, drop_category: bool) -> None:
    from sqlalchemy import text

    await session.execute(text("DELETE FROM entities WHERE category_id = :cid"), {"cid": category_id})
    if drop_category:
        await session.execute(text("DELETE FROM categories WHERE id = :cid"), {"cid": category_id})
    await session.commit()


async def run(args: argparse.Namespace) -> int:
    if args.count < 1:
        raise SystemExit("--count должен быть положительным")
    if args.database_url:
        os.environ["DATABASE_URL"] = args.database_url

    from sqlalchemy import text

    from dwmb.db.session import dispose_engine, get_sessionmaker
    from dwmb.services.search import search_entities

    started = time.perf_counter()
    try:
        async with get_sessionmaker()() as session:
            category_id = await session.scalar(
                text("SELECT id FROM categories WHERE slug = :slug"), {"slug": CATEGORY_SLUG}
            )
            if category_id is None:
                category_id = await session.scalar(
                    text(
                        """
                        INSERT INTO categories (slug, name, section, template, description, is_system)
                        VALUES (:slug, :name, 'other', 'movie', 'Синтетические данные нагрузочного теста', false)
                        RETURNING id
                        """
                    ),
                    {"slug": CATEGORY_SLUG, "name": CATEGORY_NAME},
                )
                await session.commit()
            assert category_id is not None
            # Убираем остатки прошлого запуска, чтобы цифры были воспроизводимыми.
            await _cleanup(session, int(category_id), drop_category=False)

            print(f"Генерация {args.count:,} сущностей в категории «{CATEGORY_SLUG}»…".replace(",", " "))
            t0 = time.perf_counter()
            seed = int(args.seed)
            await session.execute(
                text(
                    """
                    INSERT INTO entities (category_id, title, description, year, meta)
                    SELECT :cid,
                           'Нагрузочный фильм ' || (g + :seed),
                           'Синтетическое описание номер ' || (g + :seed)
                               || ' для проверки полнотекстового поиска и производительности.',
                           1950 + ((g + :seed) % 70),
                           jsonb_build_object(
                               'genres', jsonb_build_array(
                                   CASE WHEN (g + :seed) % 2 = 0 THEN 'Драма' ELSE 'Фантастика' END
                               ),
                               'countries', jsonb_build_array('Тестовая страна')
                           )
                    FROM generate_series(1, CAST(:count AS integer)) AS g
                    """
                ),
                {"cid": int(category_id), "seed": seed, "count": args.count},
            )
            await session.execute(
                text(
                    """
                    INSERT INTO entity_titles (entity_id, title, normalized_title, language_code, title_type, is_primary)
                    SELECT id, title, lower(title), 'ru', 'primary', true
                    FROM entities WHERE category_id = :cid
                    """
                ),
                {"cid": int(category_id)},
            )
            await session.execute(
                text(
                    """
                    INSERT INTO entity_titles (entity_id, title, normalized_title, language_code, title_type, is_primary)
                    SELECT id, 'Load Test Movie ' || id, lower('Load Test Movie ' || id), 'en', 'original', false
                    FROM entities WHERE category_id = :cid
                    """
                ),
                {"cid": int(category_id)},
            )
            await session.execute(
                text(
                    """
                    INSERT INTO entity_search_documents (entity_id, document, title_text, body_text, updated_at)
                    SELECT e.id,
                           setweight(to_tsvector('russian', unaccent(e.title)), 'A') ||
                           setweight(to_tsvector('simple', unaccent(e.title)), 'A') ||
                           setweight(to_tsvector('russian', unaccent(
                               coalesce(e.description, '') || ' ' || e.meta::text)), 'C') ||
                           setweight(to_tsvector('simple', unaccent(
                               coalesce(e.description, '') || ' ' || e.meta::text)), 'C'),
                           lower(e.title),
                           coalesce(e.description, '') || ' ' || e.meta::text,
                           now()
                    FROM entities e
                    WHERE e.category_id = :cid
                    """
                ),
                {"cid": int(category_id)},
            )
            await session.commit()
            # После массовой вставки чистим pending list GIN-индексов, иначе первые
            # запросы сканируют его (эффект разовый, autovacuum сделал бы это позже).
            for index_name in (
                "ix_entity_search_documents_document_gin",
                "ix_entity_titles_normalized_trgm",
            ):
                await session.execute(text("SELECT gin_clean_pending_list(:idx)"), {"idx": index_name})
            await session.execute(text("ANALYZE entities, entity_titles, entity_search_documents"))
            await session.commit()
            seed_seconds = time.perf_counter() - t0
            rows = int(
                await session.scalar(
                    text("SELECT count(*) FROM entities WHERE category_id = :cid"), {"cid": int(category_id)}
                )
                or 0
            )
            print(
                f"Заполнение: {seed_seconds:.2f} с "
                f"({rows / seed_seconds:.0f} сущностей/с), всего в категории: {rows}"
            )

            sample = seed + 77_777 % max(args.count, 1)
            queries: list[tuple[str, dict[str, Any]]] = [
                (
                    "FTS: точная фраза",
                    {"q": f"синтетическое описание {sample}", "category": CATEGORY_SLUG},
                ),
                ("FTS: частое слово", {"q": "Нагрузочный", "category": CATEGORY_SLUG}),
                ("Fuzzy: опечатка", {"q": "Нагрузочный филмь", "category": CATEGORY_SLUG}),
                (
                    "Фильтр категории + сортировка",
                    {"category": CATEGORY_SLUG, "sort": "year_desc", "per_page": 24},
                ),
                ("Фильтр жанра", {"category": CATEGORY_SLUG, "genre": "Драма", "per_page": 24}),
                (
                    "Категория + сортировка по названию",
                    {"category": CATEGORY_SLUG, "sort": "title", "per_page": 24},
                ),
            ]
            print()
            print(f"{'Запрос':<38} {'найдено':>9} {'мин, мс':>9} {'медиана, мс':>12} {'макс, мс':>9}")
            print("-" * 82)
            for label, params in queries:
                # Прогрев (план запроса, кеши).
                result = await search_entities(session, **params)
                found = result.total
                timings: list[float] = []
                for _ in range(args.iters):
                    q_start = time.perf_counter()
                    await search_entities(session, **params)
                    timings.append((time.perf_counter() - q_start) * 1000)
                await session.rollback()
                print(
                    f"{label:<38} {found:>9} {min(timings):>9.1f} "
                    f"{statistics.median(timings):>12.1f} {max(timings):>9.1f}"
                )
            print()

            if not args.keep:
                await _cleanup(session, int(category_id), drop_category=True)
                print("Тестовые данные удалены.")
            else:
                print(f"Тестовые данные оставлены (категория slug={CATEGORY_SLUG}).")
    finally:
        await dispose_engine()
    print(f"Готово за {time.perf_counter() - started:.1f} с.")
    return 0


def main() -> int:
    args = parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
