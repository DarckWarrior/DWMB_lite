from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.models import (
    AppState,
    Category,
    Entity,
    EntityRelation,
    ListItem,
    Review,
    UserList,
    UserRating,
)
from dwmb.domain import validate_relation_templates
from dwmb.schemas import EntityCreate
from dwmb.services import relation_types as relation_types_service
from dwmb.services.entities import create_entity
from dwmb.services.errors import ValidationError
from dwmb.services.search import refresh_search_document

DEMO_SEED_KEY = "demo_seed"
DEMO_SEED_VERSION = 1
DEMO_SEED_LOCK_KEY = 73_010_002


@dataclass(frozen=True)
class DemoEntity:
    key: str
    category: str
    title: str
    year: int | None = None
    end_year: int | None = None
    description: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


DemoRelation = tuple[str, str, str, int | None, dict[str, Any]]


def _e(
    key: str,
    category: str,
    title: str,
    year: int | None = None,
    *,
    end_year: int | None = None,
    description: str | None = None,
    **meta: Any,
) -> DemoEntity:
    return DemoEntity(key, category, title, year, end_year, description, meta)


def _r(
    from_key: str,
    relation_type: str,
    to_key: str,
    position: int | None = None,
    **attributes: Any,
) -> DemoRelation:
    return (from_key, relation_type, to_key, position, attributes)


# Демонстрационный набор для первого запуска. Основу составляют произведения
# в общественном достоянии; для современных категорий (аниме, AMV, мульт-клипы)
# добавлены явно помеченные вымышленные демо-записи без сторонних материалов.
DEMO_ENTITIES: tuple[DemoEntity, ...] = (
    # --- Персоны ---
    _e(
        "pushkin",
        "person",
        "Александр Пушкин",
        1799,
        end_year=1837,
        description="Русский поэт, драматург и прозаик; произведения в общественном достоянии.",
        countries=["Россия"],
        occupations=["Поэт", "Писатель"],
    ),
    _e(
        "gogol",
        "person",
        "Николай Гоголь",
        1809,
        end_year=1852,
        description="Русский писатель; произведения в общественном достоянии.",
        countries=["Россия"],
        occupations=["Писатель", "Драматург"],
    ),
    _e(
        "lermontov",
        "person",
        "Михаил Лермонтов",
        1814,
        end_year=1841,
        description="Русский поэт и писатель; произведения в общественном достоянии.",
        countries=["Россия"],
        occupations=["Поэт", "Писатель"],
    ),
    _e(
        "stoker",
        "person",
        "Брэм Стокер",
        1847,
        end_year=1912,
        description="Ирландский писатель, автор романа «Дракула» (общественное достояние).",
        countries=["Ирландия"],
        occupations=["Писатель"],
    ),
    _e(
        "euclid",
        "person",
        "Евклид",
        description="Древнегреческий математик; «Начала» — классический труд в общественном достоянии.",
        countries=["Древняя Греция"],
        occupations=["Математик"],
    ),
    _e(
        "magnitsky",
        "person",
        "Леонтий Магницкий",
        1669,
        end_year=1739,
        description="Русский математик и педагог; «Арифметика» в общественном достоянии.",
        countries=["Россия"],
        occupations=["Математик", "Педагог"],
    ),
    _e(
        "melies",
        "person",
        "Жорж Мельес",
        1861,
        end_year=1938,
        description="Французский кинорежиссёр и иллюзионист, пионер игрового кино.",
        countries=["Франция"],
        occupations=["Кинорежиссёр", "Иллюзионист"],
    ),
    _e(
        "lumiere",
        "person",
        "Луи Люмьер",
        1864,
        end_year=1948,
        description="Французский изобретатель и один из братьев Люмьер, пионеров кинематографа.",
        countries=["Франция"],
        occupations=["Изобретатель", "Кинорежиссёр"],
    ),
    _e(
        "murnau",
        "person",
        "Фридрих Вильгельм Мурнау",
        1888,
        end_year=1931,
        description="Немецкий кинорежиссёр эпохи немого кино.",
        countries=["Германия"],
        occupations=["Кинорежиссёр"],
    ),
    _e(
        "feyade",
        "person",
        "Луи Фейад",
        1873,
        end_year=1925,
        description="Французский кинорежиссёр, автор ранних сериалов «Фантомас» и «Вампиры».",
        countries=["Франция"],
        occupations=["Кинорежиссёр"],
    ),
    _e(
        "mccay",
        "person",
        "Уинзор Маккей",
        1869,
        end_year=1934,
        description="Американский художник и один из первых аниматоров.",
        countries=["США"],
        occupations=["Художник", "Аниматор"],
    ),
    _e(
        "dickson",
        "person",
        "Уильям Диксон",
        1860,
        end_year=1935,
        description="Изобретатель и кинорежиссёр, один из пионеров кинематографа.",
        countries=["США", "Великобритания"],
        occupations=["Изобретатель", "Кинорежиссёр"],
    ),
    _e(
        "demo_narrator",
        "person",
        "Демо-диктор",
        description="Вымышленный диктор демонстрационных аудиокниг; запись создана для проверки интерфейса.",
        countries=["Россия"],
        occupations=["Диктор"],
    ),
    # --- Фильмы ---
    _e(
        "arrival",
        "film",
        "Прибытие поезда на вокзал Ла-Сьота",
        1895,
        description="Один из первых фильмов братьев Люмьер; общественное достояние.",
        genres=["Документальный", "Короткометражный"],
        countries=["Франция"],
        runtime_minutes=1,
        release_date="1895-12-28",
    ),
    _e(
        "moon",
        "film",
        "Путешествие на Луну",
        1902,
        description="Фантастический фильм Жоржа Мельеса; общественное достояние.",
        genres=["Фантастика", "Приключения"],
        countries=["Франция"],
        runtime_minutes=14,
        release_date="1902-09-01",
    ),
    _e(
        "nosferatu",
        "film",
        "Носферату, симфония ужаса",
        1922,
        description="Классический немой фильм ужасов Ф. В. Мурнау; общественное достояние.",
        genres=["Ужасы", "Немое кино"],
        countries=["Германия"],
        runtime_minutes=94,
        release_date="1922-03-04",
    ),
    # --- Сериалы ---
    _e(
        "fantomas",
        "series",
        "Фантомас",
        1913,
        end_year=1914,
        description="Ранний французский немой киносериал Луи Фейада; общественное достояние.",
        genres=["Криминал", "Немое кино"],
        countries=["Франция"],
        seasons_count=1,
        episodes_count=5,
        status="Завершён",
        runtime_minutes=40,
    ),
    _e(
        "vampires",
        "series",
        "Вампиры",
        1915,
        end_year=1916,
        description="Французский немой киносериал Луи Фейада; общественное достояние.",
        genres=["Детектив", "Немое кино"],
        countries=["Франция"],
        seasons_count=1,
        episodes_count=10,
        status="Завершён",
        runtime_minutes=35,
    ),
    # --- Мультфильмы ---
    _e(
        "gertie",
        "cartoon",
        "Динозавр Герти",
        1914,
        description="Один из первых мультфильмов Уинзора Маккея; общественное достояние.",
        genres=["Анимация", "Короткометражный"],
        countries=["США"],
        runtime_minutes=12,
        release_date="1914-02-08",
    ),
    _e(
        "little_nemo",
        "cartoon",
        "Маленький Немо",
        1911,
        description="Ранний мультфильм Уинзора Маккея; общественное достояние.",
        genres=["Анимация", "Фэнтези"],
        countries=["США"],
        runtime_minutes=3,
        release_date="1911-04-08",
    ),
    # --- Мультсериалы ---
    _e(
        "brush_tales",
        "cartoon-series",
        "Демо-мультсериал «Кисти и краски»",
        2026,
        description="Оригинальный вымышленный демо-мультсериал без сторонних материалов.",
        genres=["Анимация", "Демо"],
        countries=["Россия"],
        seasons_count=1,
        episodes_count=4,
        status="Демо",
        runtime_minutes=8,
    ),
    _e(
        "paper_heroes",
        "cartoon-series",
        "Демо-мультсериал «Бумажные герои»",
        2025,
        description="Оригинальный вымышленный демо-мультсериал для проверки раздела мультсериалов.",
        genres=["Анимация", "Демо"],
        countries=["Россия"],
        seasons_count=1,
        episodes_count=6,
        status="Демо",
        runtime_minutes=6,
    ),
    # --- Аниме-фильмы ---
    _e(
        "moon_legend",
        "anime-film",
        "Демо-аниме-фильм «Лунная легенда»",
        2026,
        description="Вымышленная демонстрационная запись для проверки категории аниме-фильмов.",
        genres=["Аниме", "Фэнтези"],
        countries=["Япония"],
        runtime_minutes=96,
        release_date="2026-03-14",
    ),
    _e(
        "sky_samurai",
        "anime-film",
        "Демо-аниме-фильм «Небесный самурай»",
        2025,
        description="Вымышленная демонстрационная запись; сторонние материалы не используются.",
        genres=["Аниме", "Приключения"],
        countries=["Япония"],
        runtime_minutes=102,
        release_date="2025-10-04",
    ),
    # --- Аниме-сериалы ---
    _e(
        "star_chronicles",
        "anime-series",
        "Демо-аниме-сериал «Хроники звёздного пути»",
        2025,
        description="Вымышленный демонстрационный аниме-сериал для проверки раздела.",
        genres=["Аниме", "Фантастика"],
        countries=["Япония"],
        seasons_count=1,
        episodes_count=12,
        status="Демо",
        runtime_minutes=24,
    ),
    _e(
        "alchemy_school",
        "anime-series",
        "Демо-аниме-сериал «Школа алхимии»",
        2024,
        description="Вымышленный демонстрационный аниме-сериал; сторонние материалы не используются.",
        genres=["Аниме", "Фэнтези"],
        countries=["Япония"],
        seasons_count=2,
        episodes_count=24,
        status="Демо",
        runtime_minutes=23,
    ),
    # --- Сезоны ---
    _e(
        "fantomas_season1",
        "season",
        "Фантомас: Сезон 1",
        1913,
        description="Первый сезон немого киносериала «Фантомас»; общественное достояние.",
        genres=["Криминал", "Немое кино"],
        season_number=1,
        episodes_count=2,
        air_date="1913-02-07",
    ),
    _e(
        "vampires_season1",
        "season",
        "Вампиры: Сезон 1",
        1915,
        description="Первый сезон немого киносериала «Вампиры»; общественное достояние.",
        genres=["Детектив", "Немое кино"],
        season_number=1,
        episodes_count=2,
        air_date="1915-11-13",
    ),
    _e(
        "star_chronicles_season1",
        "anime-season",
        "Демо-аниме-сериал «Хроники звёздного пути»: Сезон 1",
        2025,
        description="Вымышленный демонстрационный первый сезон для проверки категории сезонов аниме.",
        genres=["Аниме", "Фантастика"],
        season_number=1,
        episodes_count=12,
        air_date="2025-01-10",
    ),
    _e(
        "alchemy_school_season1",
        "anime-season",
        "Демо-аниме-сериал «Школа алхимии»: Сезон 1",
        2024,
        description="Вымышленный демонстрационный первый сезон; сторонние материалы не используются.",
        genres=["Аниме", "Фэнтези"],
        season_number=1,
        episodes_count=12,
        air_date="2024-01-12",
    ),
    # --- Эпизоды ---
    _e(
        "fantomas_ep1",
        "episode",
        "Фантомас: Эпизод 1",
        1913,
        description="Демонстрационная запись первого эпизода сериала «Фантомас».",
        season_number=1,
        episode_number=1,
        air_date="1913-02-07",
        runtime_minutes=40,
    ),
    _e(
        "fantomas_ep2",
        "episode",
        "Фантомас: Эпизод 2",
        1913,
        description="Демонстрационная запись второго эпизода сериала «Фантомас».",
        season_number=1,
        episode_number=2,
        air_date="1913-02-14",
        runtime_minutes=40,
    ),
    _e(
        "vampires_ep1",
        "episode",
        "Вампиры: Эпизод 1",
        1915,
        description="Демонстрационная запись первого эпизода сериала «Вампиры».",
        season_number=1,
        episode_number=1,
        air_date="1915-11-13",
        runtime_minutes=35,
    ),
    _e(
        "vampires_ep2",
        "episode",
        "Вампиры: Эпизод 2",
        1915,
        description="Демонстрационная запись второго эпизода сериала «Вампиры».",
        season_number=1,
        episode_number=2,
        air_date="1915-11-20",
        runtime_minutes=35,
    ),
    # --- Видео-клипы ---
    _e(
        "serpentine_dance",
        "clip",
        "Танец Лоуи Фуллер",
        1894,
        description="Ранний короткометражный фильм Томаса Эдисона и Уильяма Диксона; общественное достояние.",
        genres=["Документальный", "Короткометражный"],
        countries=["США"],
        release_date="1894-01-01",
        duration_seconds=30,
    ),
    _e(
        "factory_exit",
        "clip",
        "Выход рабочих с фабрики",
        1895,
        description="Один из первых фильмов братьев Люмьер; общественное достояние.",
        genres=["Документальный", "Короткометражный"],
        countries=["Франция"],
        release_date="1895-03-22",
        duration_seconds=45,
    ),
    # --- AMV ---
    _e(
        "amv_silent",
        "amv",
        "Демо-AMV «Немое кино»",
        2026,
        description=(
            "Оригинальная вымышленная демо-запись для проверки категории AMV; сторонних материалов нет."
        ),
        genres=["AMV", "Демо"],
        countries=["Россия"],
        release_date="2026-01-15",
        duration_seconds=90,
    ),
    _e(
        "amv_space",
        "amv",
        "Демо-AMV «Космический вальс»",
        2026,
        description="Оригинальная демонстрационная запись; не содержит фрагментов защищённых произведений.",
        genres=["AMV", "Демо"],
        countries=["Россия"],
        release_date="2026-02-20",
        duration_seconds=75,
    ),
    # --- Мульт-клипы ---
    _e(
        "cartoon_clip_boat",
        "cartoon-clip",
        "Демо-мульт-клип «Бумажный кораблик»",
        2026,
        description="Оригинальная вымышленная демо-запись для проверки категории мульт-клипов.",
        genres=["Анимация", "Демо"],
        countries=["Россия"],
        release_date="2026-04-01",
        duration_seconds=45,
    ),
    _e(
        "cartoon_clip_cloud",
        "cartoon-clip",
        "Демо-мульт-клип «Облачный город»",
        2026,
        description="Оригинальная демонстрационная запись без сторонних материалов.",
        genres=["Анимация", "Демо"],
        countries=["Россия"],
        release_date="2026-05-10",
        duration_seconds=50,
    ),
    # --- Книги ---
    _e(
        "onegin",
        "book",
        "Евгений Онегин",
        1833,
        description="Роман в стихах Александра Пушкина; общественное достояние.",
        genres=["Классика", "Поэзия"],
        language="ru",
        pages=224,
    ),
    _e(
        "dead_souls",
        "book",
        "Мёртвые души",
        1842,
        description="Поэма Николая Гоголя; общественное достояние.",
        genres=["Классика", "Сатира"],
        language="ru",
        pages=352,
    ),
    _e(
        "hero",
        "book",
        "Герой нашего времени",
        1840,
        description="Роман Михаила Лермонтова; общественное достояние.",
        genres=["Классика"],
        language="ru",
        pages=192,
    ),
    _e(
        "dracula",
        "book",
        "Дракула",
        1897,
        description="Готический роман Брэма Стокера; общественное достояние.",
        genres=["Ужасы", "Классика"],
        language="en",
        pages=418,
    ),
    # --- Учебники ---
    _e(
        "elements",
        "textbook",
        "Начала",
        1482,
        description="Труд Евклида по геометрии (первое печатное издание); общественное достояние.",
        genres=["Математика", "Учебник"],
        language="ru",
        pages=456,
    ),
    _e(
        "arithmetic",
        "textbook",
        "Арифметика",
        1703,
        description="Учебник Леонтия Магницкого; общественное достояние.",
        genres=["Математика", "Учебник"],
        language="ru",
        pages=312,
    ),
    # --- Аудиокниги ---
    _e(
        "onegin_audio",
        "audiobook",
        "Евгений Онегин (аудиокнига)",
        2026,
        description="Демонстрационная запись аудиокниги по роману А. С. Пушкина.",
        duration_minutes=420,
        language="ru",
        publisher="Демо-издание",
    ),
    _e(
        "dead_souls_audio",
        "audiobook",
        "Мёртвые души (аудиокнига)",
        2026,
        description="Демонстрационная запись аудиокниги по поэме Н. В. Гоголя.",
        duration_minutes=480,
        language="ru",
        publisher="Демо-издание",
    ),
    # --- Исполнители ---
    _e(
        "tchaikovsky",
        "artist",
        "Пётр Чайковский",
        1840,
        end_year=1893,
        description="Русский композитор; его музыка находится в общественном достоянии.",
        genres=["Классика"],
        countries=["Россия"],
        years_active="1860–1893",
    ),
    _e(
        "beethoven",
        "artist",
        "Людвиг ван Бетховен",
        1770,
        end_year=1827,
        description="Немецкий композитор; его музыка находится в общественном достоянии.",
        genres=["Классика"],
        countries=["Германия"],
        years_active="1782–1827",
    ),
    # --- Альбомы ---
    _e(
        "seasons",
        "album",
        "Времена года",
        1876,
        description="Цикл фортепианных пьес Петра Чайковского; общественное достояние.",
        genres=["Классика"],
        release_date="1876-01-01",
        album_type="Цикл пьес",
        track_count=12,
        duration_minutes=45,
        label="Общественное достояние",
    ),
    _e(
        "moonlight",
        "album",
        "Лунная соната",
        1801,
        description="Соната для фортепиано Людвига ван Бетховена; общественное достояние.",
        genres=["Классика"],
        release_date="1801-01-01",
        album_type="Соната",
        track_count=3,
        duration_minutes=15,
        label="Общественное достояние",
    ),
    # --- Песни (композиции) ---
    _e(
        "march",
        "song",
        "Март. Песня жаворонка",
        1876,
        description="Пьеса из цикла «Времена года»; общественное достояние.",
        duration_seconds=150,
        genres=["Классика"],
    ),
    _e(
        "april",
        "song",
        "Апрель. Подснежник",
        1876,
        description="Пьеса из цикла «Времена года»; общественное достояние.",
        duration_seconds=160,
        genres=["Классика"],
    ),
    _e(
        "adagio",
        "song",
        "Лунная соната: I. Adagio sostenuto",
        1801,
        description="Первая часть сонаты Бетховена; общественное достояние.",
        duration_seconds=360,
        genres=["Классика"],
    ),
    _e(
        "allegretto",
        "song",
        "Лунная соната: II. Allegretto",
        1801,
        description="Вторая часть сонаты Бетховена; общественное достояние.",
        duration_seconds=120,
        genres=["Классика"],
    ),
    # --- Коллекции ---
    _e(
        "silent",
        "franchise",
        "Классика немого кино",
        2026,
        description="Демонстрационная коллекция ранних фильмов и сериалов в общественном достоянии.",
        genres=["Немое кино", "Коллекция"],
        countries=["Франция", "Германия", "США"],
    ),
    _e(
        "literature",
        "franchise",
        "Русская классическая литература",
        2026,
        description="Демонстрационная коллекция произведений русской классики в общественном достоянии.",
        genres=["Классика", "Литература"],
        countries=["Россия"],
    ),
)


DEMO_RELATIONS: tuple[DemoRelation, ...] = (
    # Режиссёры
    _r("arrival", "directed_by", "lumiere"),
    _r("moon", "directed_by", "melies"),
    _r("nosferatu", "directed_by", "murnau"),
    _r("fantomas", "directed_by", "feyade"),
    _r("vampires", "directed_by", "feyade"),
    _r("fantomas_ep1", "directed_by", "feyade"),
    _r("fantomas_ep2", "directed_by", "feyade"),
    _r("gertie", "directed_by", "mccay"),
    _r("little_nemo", "directed_by", "mccay"),
    _r("serpentine_dance", "directed_by", "dickson"),
    _r("factory_exit", "directed_by", "lumiere"),
    # Литература и экранизации
    _r("nosferatu", "adaptation_of", "dracula"),
    _r("onegin", "authored_by", "pushkin"),
    _r("dead_souls", "authored_by", "gogol"),
    _r("hero", "authored_by", "lermontov"),
    _r("dracula", "authored_by", "stoker"),
    _r("elements", "authored_by", "euclid"),
    _r("arithmetic", "authored_by", "magnitsky"),
    _r("onegin_audio", "variant_of", "onegin"),
    _r("dead_souls_audio", "variant_of", "dead_souls"),
    _r("onegin_audio", "narrated_by", "demo_narrator"),
    _r("dead_souls_audio", "narrated_by", "demo_narrator"),
    # Музыка
    _r("seasons", "performed_by", "tchaikovsky"),
    _r("moonlight", "performed_by", "beethoven"),
    _r("march", "performed_by", "tchaikovsky"),
    _r("april", "performed_by", "tchaikovsky"),
    _r("adagio", "performed_by", "beethoven"),
    _r("allegretto", "performed_by", "beethoven"),
    _r("seasons", "contains", "march", 1, disc_number=1, track_number=1),
    _r("seasons", "contains", "april", 2, disc_number=1, track_number=2),
    _r("moonlight", "contains", "adagio", 1, disc_number=1, track_number=1),
    _r("moonlight", "contains", "allegretto", 2, disc_number=1, track_number=2),
    # Сериалы, сезоны и эпизоды
    _r("fantomas", "contains", "fantomas_season1", 1, season_number=1),
    _r("fantomas_season1", "contains", "fantomas_ep1", 1, season_number=1, episode_number=1),
    _r("fantomas_season1", "contains", "fantomas_ep2", 2, season_number=1, episode_number=2),
    _r("vampires", "contains", "vampires_season1", 1, season_number=1),
    _r("vampires_season1", "contains", "vampires_ep1", 1, season_number=1, episode_number=1),
    _r("vampires_season1", "contains", "vampires_ep2", 2, season_number=1, episode_number=2),
    _r("star_chronicles", "contains", "star_chronicles_season1", 1, season_number=1),
    _r("alchemy_school", "contains", "alchemy_school_season1", 1, season_number=1),
    # Коллекции
    _r("silent", "contains", "arrival", 1),
    _r("silent", "contains", "moon", 2),
    _r("silent", "contains", "nosferatu", 3),
    _r("silent", "contains", "fantomas", 4),
    _r("silent", "contains", "vampires", 5),
    _r("literature", "contains", "onegin", 1),
    _r("literature", "contains", "dead_souls", 2),
    _r("literature", "contains", "hero", 3),
    _r("literature", "contains", "dracula", 4),
    _r("literature", "contains", "onegin_audio", 5),
    # Произвольные связи для демо-клипов
    _r("amv_silent", "related_to", "arrival"),
    _r("amv_space", "related_to", "moon"),
    _r("cartoon_clip_boat", "related_to", "little_nemo"),
    _r("cartoon_clip_cloud", "related_to", "gertie"),
)

DEMO_RATINGS: tuple[tuple[str, int], ...] = (
    ("arrival", 10),
    ("onegin", 9),
    ("seasons", 9),
    ("gertie", 8),
)

DEMO_REVIEWS: tuple[tuple[str, str, str, float], ...] = (
    (
        "arrival",
        "Демонстрационная рецензия",
        "Один из первых публичных киносеансов братьев Люмьер; фильм находится в общественном достоянии.",
        10.0,
    ),
    (
        "onegin",
        "Демонстрационная рецензия",
        "Классический роман в стихах; текст произведения находится в общественном достоянии.",
        9.0,
    ),
)

DEMO_LIST_ITEMS: tuple[tuple[str, str, bool, bool], ...] = (
    ("completed", "arrival", False, True),
    ("completed", "onegin", False, True),
    ("completed", "seasons", False, True),
    ("planned", "dracula", True, False),
    ("collection", "gertie", False, False),
)


async def seed_demo_data(session: AsyncSession) -> dict[str, int] | None:
    """Однократно наполняет пустую БД демонстрационным набором.

    Возвращает счётчики созданного или None, если набор уже обрабатывался ранее
    либо база не пуста. Маркер хранится в app_state и не экспортируется в JSON.
    """
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": DEMO_SEED_LOCK_KEY})
    marker = await session.get(AppState, DEMO_SEED_KEY)
    if marker is not None:
        await session.commit()
        return None

    existing_entities = int(await session.scalar(select(func.count(Entity.id))) or 0)
    if existing_entities > 0:
        session.add(
            AppState(
                key=DEMO_SEED_KEY,
                value={"version": DEMO_SEED_VERSION, "seeded": False, "reason": "database_not_empty"},
            )
        )
        await session.commit()
        return None

    try:
        categories = {category.slug: category for category in (await session.scalars(select(Category))).all()}
        missing_categories = sorted(
            {spec.category for spec in DEMO_ENTITIES if spec.category not in categories}
        )
        if missing_categories:
            raise ValidationError(
                "Для демо-данных не хватает системных категорий: " + ", ".join(missing_categories)
            )
        definitions = await relation_types_service.get_relation_type_map(session)

        ids: dict[str, int] = {}
        templates: dict[str, str] = {}
        for spec in DEMO_ENTITIES:
            entity = await create_entity(
                session,
                EntityCreate(
                    category=spec.category,
                    title=spec.title,
                    description=spec.description,
                    year=spec.year,
                    end_year=spec.end_year,
                    meta=spec.meta,
                ),
                commit=False,
                check_duplicates=False,
            )
            ids[spec.key] = int(entity.id)
            templates[spec.key] = categories[spec.category].template

        relation_keys: set[tuple[str, str, str]] = set()
        for from_key, relation_type, to_key, position, attributes in DEMO_RELATIONS:
            edge_key = (from_key, relation_type, to_key)
            if edge_key in relation_keys:
                continue
            relation_keys.add(edge_key)
            from_id = ids.get(from_key)
            to_id = ids.get(to_key)
            if from_id is None or to_id is None:
                raise ValidationError(f"Демо-связь ссылается на неизвестную запись: {edge_key}")
            if not validate_relation_templates(
                relation_type,
                templates[from_key],
                templates[to_key],
                definitions,
            ):
                raise ValidationError(f"Демо-связь недопустима: {from_key} --{relation_type}--> {to_key}")
            session.add(
                EntityRelation(
                    from_entity_id=from_id,
                    to_entity_id=to_id,
                    relation_type=relation_type,
                    position=position,
                    attributes=attributes,
                )
            )

        for key, score in DEMO_RATINGS:
            session.add(UserRating(entity_id=ids[key], score=score))
        for key, title, body, normalized_score in DEMO_REVIEWS:
            session.add(
                Review(
                    entity_id=ids[key],
                    source="local",
                    author="Демонстрация",
                    title=title,
                    body=body,
                    normalized_score=normalized_score,
                    is_spoiler=False,
                )
            )

        lists = {
            row.system_code: row
            for row in (
                await session.scalars(select(UserList).where(UserList.system_code.is_not(None)))
            ).all()
        }
        today = date.today()
        for list_code, key, to_download, downloaded in DEMO_LIST_ITEMS:
            user_list = lists.get(list_code)
            if user_list is None:
                raise ValidationError(f"Для демо-данных не найден системный список {list_code}")
            session.add(
                ListItem(
                    list_id=user_list.id,
                    entity_id=ids[key],
                    dated_at=today,
                    to_download=to_download,
                    downloaded=downloaded,
                )
            )

        await session.flush()
        for entity_id in ids.values():
            await refresh_search_document(session, entity_id)
        result = {
            "entities": len(DEMO_ENTITIES),
            "relations": len(relation_keys),
            "ratings": len(DEMO_RATINGS),
            "reviews": len(DEMO_REVIEWS),
            "list_items": len(DEMO_LIST_ITEMS),
        }
        session.add(
            AppState(
                key=DEMO_SEED_KEY,
                value={"version": DEMO_SEED_VERSION, "seeded": True, "counts": result},
            )
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return result
