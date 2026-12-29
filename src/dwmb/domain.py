from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SectionDef:
    code: str
    label: str


SECTIONS: tuple[SectionDef, ...] = (
    SectionDef("video", "Фильмы и клипы"),
    SectionDef("books", "Книги"),
    SectionDef("music", "Музыка"),
    SectionDef("people", "Люди"),
    SectionDef("groups", "Коллекции"),
    SectionDef("other", "Другое"),
)
SECTION_LABELS: dict[str, str] = {s.code: s.label for s in SECTIONS}

SEARCH_GROUPS: dict[str, dict[str, Any]] = {
    "films": {"label": "Фильмы", "categories": ("film",), "section": "video"},
    "series": {"label": "Сериалы", "categories": ("series",), "section": "video"},
    "cartoons": {"label": "Мультфильмы", "categories": ("cartoon",), "section": "video"},
    "cartoon-series": {
        "label": "Мультсериалы",
        "categories": ("cartoon-series",),
        "section": "video",
    },
    "anime-films": {"label": "Аниме-фильмы", "categories": ("anime-film",), "section": "video"},
    "anime-series": {"label": "Аниме-сериалы", "categories": ("anime-series",), "section": "video"},
    "seasons": {"label": "Сезоны", "categories": ("season",), "section": "video"},
    "anime-seasons": {"label": "Сезоны аниме", "categories": ("anime-season",), "section": "video"},
    "video-clips": {"label": "Видео-Клип", "categories": ("clip",), "section": "video"},
    "amv": {"label": "AMV", "categories": ("amv",), "section": "video"},
    "cartoon-clips": {
        "label": "Мульт-Клип",
        "categories": ("cartoon-clip",),
        "section": "video",
    },
    # Совместимые объединённые группы.
    "anime": {"label": "Аниме", "categories": ("anime-film", "anime-series"), "section": "video"},
    "clips": {
        "label": "Клипы",
        "categories": ("clip", "amv", "cartoon-clip"),
        "section": "video",
    },
}


@dataclass(frozen=True)
class TemplateDef:
    code: str
    label: str
    section: str | None = None


TEMPLATES: tuple[TemplateDef, ...] = (
    TemplateDef("movie", "Фильм", "video"),
    TemplateDef("series", "Сериал", "video"),
    TemplateDef("season", "Сезон", "video"),
    TemplateDef("episode", "Эпизод", "video"),
    TemplateDef("clip", "Видео-Клип", "video"),
    TemplateDef("book", "Книга", "books"),
    TemplateDef("audiobook", "Аудиокнига", "books"),
    TemplateDef("artist", "Исполнитель", "music"),
    TemplateDef("album", "Альбом", "music"),
    TemplateDef("song", "Песня", "music"),
    TemplateDef("person", "Персона", "people"),
    TemplateDef("franchise", "Коллекция", "groups"),
)
TEMPLATE_LABELS: dict[str, str] = {t.code: t.label for t in TEMPLATES}
TEMPLATE_CODES: frozenset[str] = frozenset(TEMPLATE_LABELS)
TEMPLATE_SECTIONS: dict[str, str] = {t.code: t.section or "other" for t in TEMPLATES}

WORK_TEMPLATES: frozenset[str] = frozenset(
    {"movie", "series", "season", "episode", "clip", "book", "audiobook", "song"}
)
VIDEO_TEMPLATES: frozenset[str] = frozenset({"movie", "series", "season", "episode", "clip"})
BOOK_TEMPLATES: frozenset[str] = frozenset({"book", "audiobook"})
MUSIC_TEMPLATES: frozenset[str] = frozenset({"artist", "album", "song"})


@dataclass(frozen=True)
class CategorySeed:
    slug: str
    name: str
    section: str
    template: str
    is_system: bool = True


DEFAULT_CATEGORIES: tuple[CategorySeed, ...] = (
    CategorySeed("film", "Фильм", "video", "movie"),
    CategorySeed("series", "Сериал", "video", "series"),
    CategorySeed("cartoon", "Мультфильм", "video", "movie"),
    CategorySeed("cartoon-series", "Мультсериал", "video", "series"),
    CategorySeed("anime-film", "Аниме-фильм", "video", "movie"),
    CategorySeed("anime-series", "Аниме-сериал", "video", "series"),
    CategorySeed("season", "Сезон", "video", "season"),
    CategorySeed("anime-season", "Сезон аниме", "video", "season"),
    CategorySeed("episode", "Эпизод", "video", "episode"),
    CategorySeed("clip", "Видео-Клип", "video", "clip"),
    CategorySeed("amv", "AMV", "video", "clip"),
    CategorySeed("cartoon-clip", "Мульт-Клип", "video", "clip"),
    CategorySeed("book", "Книга", "books", "book"),
    CategorySeed("textbook", "Учебник", "books", "book"),
    CategorySeed("audiobook", "Аудиокнига", "books", "audiobook"),
    CategorySeed("artist", "Исполнитель", "music", "artist"),
    CategorySeed("album", "Альбом", "music", "album"),
    CategorySeed("song", "Песня", "music", "song"),
    CategorySeed("person", "Персона", "people", "person"),
    CategorySeed("franchise", "Коллекция", "groups", "franchise"),
)


@dataclass(frozen=True)
class RelationTypeDef:
    code: str
    forward_label: str
    reverse_label: str
    hierarchical: bool = False
    allowed_from: frozenset[str] | None = None
    allowed_to: frozenset[str] | None = None
    description: str = ""
    allowed_pairs: frozenset[tuple[str, str]] | None = None
    sort_order: int = 100


CONTAINS_ALLOWED_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("franchise", "franchise"),
        ("franchise", "movie"),
        ("franchise", "series"),
        ("franchise", "clip"),
        ("franchise", "book"),
        ("franchise", "audiobook"),
        ("franchise", "episode"),
        ("series", "season"),
        ("series", "episode"),
        ("season", "episode"),
        ("album", "song"),
    }
)

RELATION_TYPES: dict[str, RelationTypeDef] = {
    "related_to": RelationTypeDef(
        "related_to",
        "связано с",
        "связано с",
        description="Произвольная связь",
        sort_order=0,
    ),
    "contains": RelationTypeDef(
        "contains",
        "содержит",
        "входит в",
        hierarchical=True,
        allowed_from=frozenset({"franchise", "series", "season", "album"}),
        allowed_to=frozenset(
            {
                "franchise",
                "movie",
                "series",
                "season",
                "clip",
                "book",
                "audiobook",
                "episode",
                "song",
            }
        ),
        description=(
            "Иерархия: коллекция → произведения, сериал → сезоны и эпизоды, сезон → эпизоды, альбом → песни"
        ),
        allowed_pairs=CONTAINS_ALLOWED_PAIRS,
        sort_order=1,
    ),
    "adaptation_of": RelationTypeDef(
        "adaptation_of",
        "является экранизацией",
        "имеет экранизацию",
        allowed_from=frozenset({"movie", "series", "episode"}),
        allowed_to=frozenset({"book", "audiobook"}),
        description="Экранизация книги",
        sort_order=2,
    ),
    "variant_of": RelationTypeDef(
        "variant_of",
        "является вариантом",
        "имеет вариант",
        hierarchical=True,
        allowed_from=frozenset({"audiobook"}),
        allowed_to=frozenset({"book"}),
        description="Аудиокнига является вариантом книги",
        sort_order=3,
    ),
    "follows": RelationTypeDef(
        "follows",
        "следует за",
        "предшествует",
        allowed_from=WORK_TEMPLATES,
        allowed_to=WORK_TEMPLATES,
        description="Хронологическое продолжение",
        sort_order=4,
    ),
    "spin_off_of": RelationTypeDef(
        "spin_off_of",
        "является спин-оффом",
        "имеет спин-офф",
        allowed_from=WORK_TEMPLATES,
        allowed_to=WORK_TEMPLATES,
        description="Спин-офф произведения",
        sort_order=5,
    ),
    "member_of": RelationTypeDef(
        "member_of",
        "состав",
        "входит в состав",
        allowed_from=frozenset({"artist"}),
        allowed_to=frozenset({"person"}),
        description="Участник группы или исполнительского коллектива",
        sort_order=6,
    ),
    "performed_by": RelationTypeDef(
        "performed_by",
        "исполняется",
        "исполняет",
        allowed_from=frozenset({"album", "song", "clip"}),
        allowed_to=frozenset({"artist"}),
        description="Исполнитель альбома, песни или клипа",
        sort_order=7,
    ),
    "directed_by": RelationTypeDef(
        "directed_by",
        "снят режиссёром",
        "режиссёр",
        allowed_from=VIDEO_TEMPLATES,
        allowed_to=frozenset({"person", "artist"}),
        description="Режиссёр фильма, сериала или эпизода",
        sort_order=8,
    ),
    "written_by": RelationTypeDef(
        "written_by",
        "написан сценаристом",
        "сценарист",
        allowed_from=VIDEO_TEMPLATES,
        allowed_to=frozenset({"person", "artist"}),
        description="Сценарист",
        sort_order=9,
    ),
    "authored_by": RelationTypeDef(
        "authored_by",
        "написан",
        "автор",
        allowed_from=BOOK_TEMPLATES,
        allowed_to=frozenset({"person", "artist"}),
        description="Автор книги",
        sort_order=10,
    ),
    "starring": RelationTypeDef(
        "starring",
        "в ролях",
        "снимался в",
        allowed_from=VIDEO_TEMPLATES,
        allowed_to=frozenset({"person", "artist"}),
        description="Актёрский состав",
        sort_order=11,
    ),
    "narrated_by": RelationTypeDef(
        "narrated_by",
        "читает",
        "диктор",
        allowed_from=frozenset({"audiobook"}),
        allowed_to=frozenset({"person", "artist"}),
        description="Диктор аудиокниги",
        sort_order=12,
    ),
}
RELATION_TYPE_CHOICES: tuple[str, ...] = tuple(RELATION_TYPES.keys())


def validate_relation_templates(
    relation_type: str,
    from_template: str,
    to_template: str,
    definitions: dict[str, RelationTypeDef] | None = None,
) -> bool:
    """Проверяет допустимость пары шаблонов для типа связи."""
    source = RELATION_TYPES if definitions is None else definitions
    definition = source.get(relation_type)
    if definition is None:
        return False
    if definition.allowed_pairs:
        return (from_template, to_template) in definition.allowed_pairs
    if definition.allowed_from is not None and from_template not in definition.allowed_from:
        return False
    return not (definition.allowed_to is not None and to_template not in definition.allowed_to)


@dataclass(frozen=True)
class SystemListSeed:
    code: str
    name: str
    description: str = ""


DEFAULT_LISTS: tuple[SystemListSeed, ...] = (
    SystemListSeed("planned", "Буду смотреть / читать / слушать", "Запланировано"),
    SystemListSeed("in_progress", "Смотрю / читаю / слушаю", "В процессе"),
    SystemListSeed("completed", "Просмотрено / прочитано / прослушано", "Завершено"),
    SystemListSeed("collection", "В коллекции", "Есть в коллекции"),
    SystemListSeed("dropped", "Брошено", "Не завершено"),
    SystemListSeed("disliked", "Не понравилось", "Отрицательная оценка"),
    SystemListSeed("once", "На один раз", "Достаточно одного раза"),
    SystemListSeed("downloaded", "Скачано", "Файлы загружены"),
    SystemListSeed("want_download", "Буду качать", "Планируется скачать"),
)

# Автосписки не хранят элементы в list_items: состав вычисляется по текущему
# состоянию базы. Они отображаются в разделе «Списки» и доступны в поиске.
AUTO_LISTS: tuple[SystemListSeed, ...] = (
    SystemListSeed(
        "missing-poster",
        "Без обложек",
        "Автосписок: сущности без локальной обложки и без URL обложки",
    ),
    SystemListSeed(
        "missing-relations",
        "Без связей",
        "Автосписок: сущности без входящих и исходящих связей",
    ),
    SystemListSeed(
        "missing-external-ids",
        "Без привязки к ID",
        "Автосписок: сущности без внешних идентификаторов провайдеров",
    ),
    SystemListSeed(
        "missing-genres",
        "Без жанров и тегов",
        "Автосписок: сущности без жанров или ключевых слов (для шаблонов, где они предусмотрены)",
    ),
    SystemListSeed(
        "missing-description",
        "Без описаний",
        "Автосписок: сущности без описания",
    ),
    SystemListSeed(
        "missing-reviews",
        "Без рецензий",
        "Автосписок: сущности без рецензий",
    ),
    SystemListSeed(
        "missing-lists",
        "Без списков",
        "Автосписок: сущности, не входящие ни в один список",
    ),
)
AUTO_LIST_CODES: frozenset[str] = frozenset(item.code for item in AUTO_LISTS)

SYSTEM_LIST_LABELS: dict[str, dict[str, str]] = {
    "planned": {
        "video": "Буду смотреть",
        "books": "Буду читать",
        "music": "Буду слушать",
        "other": "В планах",
    },
    "in_progress": {
        "video": "Смотрю",
        "books": "Читаю",
        "music": "Слушаю",
        "other": "В процессе",
    },
    "completed": {
        "video": "Просмотрено",
        "books": "Прочитано",
        "music": "Прослушано",
        "other": "Завершено",
    },
}

FIELD_LABELS: dict[str, str] = {
    "genres": "Жанры",
    "keywords": "Ключевые слова",
    "countries": "Страны",
    "languages": "Языки",
    "runtime": "Длительность",
    "runtime_minutes": "Длительность, мин",
    "seasons_count": "Сезонов",
    "episodes_count": "Эпизодов",
    "status": "Статус",
    "network": "Телеканал / платформа",
    "studio": "Студия",
    "age_rating": "Возрастной рейтинг",
    "release_date": "Дата выхода",
    "air_date": "Дата эфира",
    "season_number": "Сезон",
    "episode_number": "Номер эпизода",
    "pages": "Страниц",
    "isbn": "ISBN",
    "publisher": "Издательство",
    "language": "Язык",
    "duration_minutes": "Длительность, мин",
    "duration_seconds": "Длительность, сек",
    "label": "Лейбл",
    "album_type": "Тип релиза",
    "track_count": "Треков",
    "disc_count": "Дисков",
    "bpm": "BPM",
    "years_active": "Годы активности",
    "birth_date": "Дата рождения",
    "death_date": "Дата смерти",
    "occupations": "Занятия",
    "original_name": "Оригинальное имя",
    "disambiguation": "Уточнение",
    "external_ratings": "Внешние оценки",
    "external_votes": "Число голосов",
    "imdb_id": "IMDb ID",
    "tmdb_id": "TMDB ID",
    "musicbrainz_id": "MusicBrainz ID",
    "overview_source": "Источник описания",
    "ratings": "Внешние рейтинги",
    "imdb_rating": "Рейтинг IMDb",
    "imdb_votes": "Голосов IMDb",
    "metascore": "Metascore",
    "awards": "Награды",
    "preview_url": "Превью",
    "preview_video_url": "Превью",
}


def section_for_template(template: str) -> str:
    return TEMPLATE_SECTIONS.get(template, "other")


def entity_list_label(list_code: str | None, list_name: str, template: str) -> str:
    """Подпись системного списка с учётом типа сущности."""
    if not list_code:
        return list_name
    if list_code == "completed" and template == "audiobook":
        return "Прослушано"
    section = section_for_template(template)
    if list_code in SYSTEM_LIST_LABELS:
        return SYSTEM_LIST_LABELS[list_code].get(section, SYSTEM_LIST_LABELS[list_code]["other"])
    return list_name


def humanize_field(key: str) -> str:
    return FIELD_LABELS.get(key, key.replace("_", " ").capitalize())


@dataclass(frozen=True)
class TemplateField:
    key: str
    label: str
    kind: str = "text"  # text | number | list | date


TEMPLATE_FIELDS: dict[str, tuple[TemplateField, ...]] = {
    "movie": (
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
        TemplateField("countries", "Страны", "list"),
        TemplateField("languages", "Языки", "list"),
        TemplateField("runtime_minutes", "Длительность, мин", "number"),
        TemplateField("studio", "Студия"),
        TemplateField("age_rating", "Возрастной рейтинг"),
        TemplateField("release_date", "Дата выхода"),
    ),
    "series": (
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
        TemplateField("countries", "Страны", "list"),
        TemplateField("languages", "Языки", "list"),
        TemplateField("seasons_count", "Сезонов", "number"),
        TemplateField("episodes_count", "Эпизодов", "number"),
        TemplateField("status", "Статус"),
        TemplateField("network", "Телеканал / платформа"),
        TemplateField("runtime_minutes", "Длительность серии, мин", "number"),
    ),
    "season": (
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
        TemplateField("season_number", "Номер сезона", "number"),
        TemplateField("episodes_count", "Эпизодов", "number"),
        TemplateField("air_date", "Дата эфира"),
        TemplateField("release_date", "Дата выхода"),
        TemplateField("runtime_minutes", "Длительность, мин", "number"),
    ),
    "episode": (
        TemplateField("season_number", "Сезон", "number"),
        TemplateField("episode_number", "Номер эпизода", "number"),
        TemplateField("air_date", "Дата эфира"),
        TemplateField("runtime_minutes", "Длительность, мин", "number"),
    ),
    "clip": (
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
        TemplateField("release_date", "Дата выхода"),
        TemplateField("duration_seconds", "Длительность, сек", "number"),
    ),
    "book": (
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
        TemplateField("pages", "Страниц", "number"),
        TemplateField("isbn", "ISBN"),
        TemplateField("publisher", "Издательство"),
        TemplateField("language", "Язык"),
    ),
    "audiobook": (
        TemplateField("duration_minutes", "Длительность, мин", "number"),
        TemplateField("publisher", "Издательство"),
        TemplateField("language", "Язык"),
        TemplateField("isbn", "ISBN"),
    ),
    "artist": (
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
        TemplateField("countries", "Страны", "list"),
        TemplateField("years_active", "Годы активности"),
        TemplateField("disambiguation", "Уточнение"),
    ),
    "album": (
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
        TemplateField("release_date", "Дата выхода"),
        TemplateField("label", "Лейбл"),
        TemplateField("album_type", "Тип релиза"),
        TemplateField("track_count", "Треков", "number"),
        TemplateField("duration_minutes", "Длительность, мин", "number"),
    ),
    "song": (
        TemplateField("duration_seconds", "Длительность, сек", "number"),
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
    ),
    "person": (
        TemplateField("original_name", "Оригинальное имя"),
        TemplateField("birth_date", "Дата рождения"),
        TemplateField("death_date", "Дата смерти"),
        TemplateField("countries", "Страны", "list"),
        TemplateField("occupations", "Занятия", "list"),
    ),
    "franchise": (
        TemplateField("genres", "Жанры", "list"),
        TemplateField("keywords", "Ключевые слова", "list"),
        TemplateField("countries", "Страны", "list"),
    ),
}
