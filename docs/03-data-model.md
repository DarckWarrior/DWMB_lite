# Модель данных

Миграции: `alembic/versions/b9dcb7fd878b_initial_schema.py` — начальная схема (PostgreSQL 17, расширения `pg_trgm`, `unaccent`); `alembic/versions/c7a1e4f2b9d0_collections_and_clips.py` — переименование системной категории `franchise` в «Коллекция» и добавление системной категории `clip`; `alembic/versions/e4b7c2a9d1f3_editable_relation_types.py` — таблица `relation_types` с 13 системными типами связей; `alembic/versions/f1a2b3c4d5e6_clip_categories.py` — переименование категории `clip` в «Видео-Клип» и добавление системных категорий `amv` («AMV») и `cartoon-clip` («Мульт-Клип») с шаблоном `clip`; `alembic/versions/b3c5d7e9f1a2_list_item_flags.py` — флаги `to_download` и `downloaded` у записей списков; `alembic/versions/c4e8a1f2b6d9_app_state.py` — служебная таблица `app_state`; `alembic/versions/e7b9c3d5f1a4_enrichment_attempts.py` — попытки массового поиска недостающих обложек/связей (`enrichment_attempts`). ORM-модели — `src/dwmb/db/models.py`. Актуальную схему всегда можно проверить через `uv run alembic check`.

## Принципы

1. **Всё — сущность.** Фильм, сериал, сезон, эпизод, клип, книга, аудиокнига, исполнитель, альбом, песня, персона, коллекция (шаблон `franchise`) хранятся в `entities`.
2. **Одна основная категория.** `entities.category_id → categories.id` (`ON DELETE RESTRICT`: категорию с сущностями удалить нельзя).
3. **Атрибуты — поля, а не рёбра.** Жанры, страны, длительность, номера сезонов и т. п. — `meta` (JSONB).
4. **Связи — типизированный граф.** Направленные рёбра `entity_relations` с `relation_type`, `position`, `watch_position` и `attributes` (JSONB).
5. **Альтернативные названия и внешние ID** — отдельные таблицы; внешний ID глобально уникален для провайдера.
6. **Нет истории версий.** Оценка одна на сущность; рецензий много; членство в списке одно на пару (список, сущность) с редактируемой датой.

## Таблицы

### `categories`

| Поле | Тип | Примечание |
|---|---|---|
| `id` | bigint identity PK | |
| `slug` | text unique not null | используется в API (`category=film`) и URL |
| `name` | text unique not null | |
| `section` | text not null, index | `video`, `books`, `music`, `people`, `groups`, `other` |
| `template` | text not null, index | один из 12 шаблонов карточки (включая `season`) |
| `description` | text | |
| `is_system` | bool not null default false | системные нельзя удалить |
| `created_at` | timestamptz not null | |

### `relation_types`

Редактируемые определения типов связей. 13 системных типов засеиваются миграцией и идемпотентно проверяются `seed_defaults` (пользовательские правки системных строк не перезаписываются).

| Поле | Тип | Примечание |
|---|---|---|
| `id` | bigint identity PK | |
| `code` | text unique not null | латиница/цифры/`_`, неизменяем после создания |
| `forward_label`, `reverse_label` | text not null | подписи прямой и обратной связи |
| `hierarchical` | bool not null default false | запрет циклов при добавлении рёбер |
| `allowed_from`, `allowed_to` | jsonb (список шаблонов) или null | null = любые шаблоны |
| `allowed_pairs` | jsonb (список `[from, to]`) или null | если задан, имеет приоритет над `allowed_from`/`allowed_to` (используется у `contains`) |
| `description` | text | описание для интерфейса |
| `is_system` | bool not null default false | системный тип нельзя удалить |
| `sort_order` | int not null default 100 | порядок групп связей в карточке |
| `created_at`, `updated_at` | timestamptz not null | |

### `entities`

| Поле | Тип | Примечание |
|---|---|---|
| `id` | bigint identity PK | |
| `category_id` | bigint FK → categories, not null | `ON DELETE RESTRICT` |
| `title` | text not null | основное название |
| `description` | text | |
| `year`, `end_year` | integer | CHECK `0..3000`; для сериалов — годы выхода |
| `poster_url` | text | исходный URL обложки у провайдера |
| `meta` | jsonb not null default `{}` | GIN-индекс `ix_entities_meta_gin` |
| `created_at`, `updated_at` | timestamptz not null | |

### `entity_titles`

Альтернативные названия (включая оригинальные). Основное название дублируется сюда же (`is_primary=true`), чтобы поиск и дедупликация работали единообразно.

| Поле | Примечание |
|---|---|
| `entity_id` | FK → entities `ON DELETE CASCADE`, index |
| `title` | как отображается |
| `normalized_title` | результат `normalize_title`; GIN trgm-индекс `ix_entity_titles_normalized_trgm` |
| `language_code` | ISO-код (например, `en`) |
| `title_type` | `primary` / `original` / `alternative` (по умолчанию `alternative`) |
| `is_primary` | bool |

### `external_ids`

| Поле | Примечание |
|---|---|
| `entity_id` | FK → entities `ON DELETE CASCADE` |
| `provider` | `tmdb`, `imdb`, `openlibrary`, `googlebooks`, `musicbrainz`, ... |
| `external_id` | ID внутри провайдера; для TMDB включает тип: `movie:27205`, `tv:1396`, `episode:1396:1:1`, `collection:1241984`; для iTunes: `clip:1516825825`, `artist:555` |
| `url` | каноническая ссылка (необязательно) |

Уникальность: `(provider, external_id)`. Повторная привязка ID к другой сущности запрещена (409/предупреждение о дубле).

### `entity_relations`

| Поле | Примечание |
|---|---|
| `from_entity_id`, `to_entity_id` | FK → entities `ON DELETE CASCADE` |
| `relation_type` | text not null, index | код из `relation_types.code` (проверяется приложением) |
| `position` | integer — исходный порядок в иерархии/составе (TMDB, трек, запасной порядок) |
| `watch_position` | integer nullable — пользовательский порядок просмотра для ребра `contains` коллекции (`franchise → …`); при `NULL` используется `position`; при сохранении порядка просмотра перенумеровывается 1..N, новая связь добавляется в конец (`max + 1`) |
| `attributes` | jsonb not null default `{}`: `season_number`, `episode_number`, `disc_number`, `track_number`, `duration_seconds`, `character` и др. |
| `created_at` | timestamptz |

Ограничения: уникальность `(from_entity_id, to_entity_id, relation_type)`, CHECK `from_entity_id <> to_entity_id`. Допустимость пары шаблонов проверяется в приложении (`validate_relation_templates`).

### `app_state`

Служебная таблица состояния приложения: `key` text PRIMARY KEY, `value` jsonb not null default `{}`, `updated_at` timestamptz. Используется для однократного демо-заполнения пустой БД (`key = 'demo_seed'`, значение содержит версию, признак `seeded` и счётчики). В JSON-экспорт `dwmb-lite-db` не входит; при импорте базы маркер сохраняется, поэтому импортированная пустая база автоматически не заполняется демо-данными.

### `enrichment_attempts`

Служебная таблица попыток фонового поиска недостающих данных: составной PRIMARY KEY `(entity_id, scope)` (`scope` — `posters`, `relations`, `tags` для `refresh_missing`; `collection` — обход коллекции-TMDB, `collections` — проверка вхождения записи в сохранённые коллекции для `check_collections`), `status` (`matched`/`unmatched`/`ambiguous`/`error`), `provider`, `external_id`, `message`, `attempted_at`; FK `entity_id → entities.id ON DELETE CASCADE`. Для `scope=collection` строка привязана к сущности-коллекции и хранит `external_id=collection:{id}`; успешные/ненайденные/неоднозначные попытки исключают повторный обход, `error` повторяется автоматически, `retry_failed` возвращает все. Для `scope=collections` строка привязана к проверяемой записи и хранит коллекцию/сообщение о результате; старые отметки `unmatched` с сообщением «Не найдено в сохранённых коллекциях» (до появления поиска коллекций в TMDB) перепроверяются автоматически один раз, а новые несопоставленные записи получают уточняющий текст и исключаются из повторной выборки. Нужна, чтобы повторные запуски `refresh_missing` и `check_collections` не перепроверяли одни и те же записи; при импорте БД очищается каскадно вместе с сущностями. В JSON-экспорт `dwmb-lite-db` не входит.

### `media_assets`

| Поле | Примечание |
|---|---|
| `entity_id` | FK → entities `ON DELETE CASCADE` |
| `role` | `poster` (задел под другие роли) |
| `path`, `thumbnail_path` | относительные пути в `MEDIA_DIR` |
| `mime_type`, `width`, `height`, `sha256` | метаданные файла |
| `source_url`, `provider` | происхождение (URL провайдера или `upload`) |
| `created_at` | |

Уникальность: `(entity_id, sha256, role)`. BLOB в БД не хранятся. Файлы постеров можно переносить ZIP-архивом `dwmb-lite-posters` (манифест с метаданными `media_assets` + оригиналы и превью), см. `docs/06-operations.md`.

### `user_ratings`

Одна оценка на сущность: `entity_id` PK/FK `ON DELETE CASCADE`, `score` integer CHECK `1..10`, `created_at`, `updated_at`.

### `reviews`

| Поле | Примечание |
|---|---|
| `entity_id` | FK `ON DELETE CASCADE` |
| `source` | `local` (ручная) или внешний источник (`kinopoisk`, `imdb`, ...) |
| `external_id` | ID рецензии у источника; уникальность `(entity_id, source, external_id)` при `external_id IS NOT NULL` |
| `author`, `title`, `body` | текст |
| `normalized_score` | numeric(4,2), CHECK `1..10` или NULL |
| `original_score` | оценка в исходной шкале («8/10») |
| `url`, `published_at`, `is_spoiler`, `created_at` | |

Внешние оценки (`meta.ratings`, `meta.imdb_rating` и т. п.) не смешиваются с пользовательской оценкой из `user_ratings`.

### `lists` и `list_items`

- `lists`: `id`, `name` unique, `slug` unique, `description`, `is_system`, `system_code` unique (у системных), `created_at`, `updated_at`.
- `list_items`: PK `(list_id, entity_id)`, `dated_at` date not null (по умолчанию `CURRENT_DATE`), `to_download` bool not null default false («Скачать»), `downloaded` bool not null default false («Скачано»), `created_at`. FK с `ON DELETE CASCADE`. Индекс по `entity_id`.

### `entity_search_documents`

| Поле | Примечание |
|---|---|
| `entity_id` | PK, FK `ON DELETE CASCADE` |
| `document` | `tsvector` (GIN-индекс `ix_entity_search_documents_document_gin`) |
| `title_text` | нормализованные названия; GIN trgm-индекс |
| `body_text` | текст для ILIKE-фолбэка |
| `updated_at` | |

### `source_records`

Кэш сырых ответов провайдеров: `entity_id`, `provider`, `external_id`, `payload` JSONB, `fetched_at`. Уникальность `(entity_id, provider, external_id)`.

### `jobs`

| Поле | Примечание |
|---|---|
| `id` | PK |
| `type` | `enrich_batch`, `import_batch`, `load_episodes`, `load_members`, `reindex` |
| `status` | CHECK `queued`, `running`, `succeeded`, `failed` |
| `payload`, `result` | jsonb |
| `error` | text |
| `idempotency_key` | text unique (nullable) |
| `created_at`, `started_at`, `finished_at`, `updated_at` | |

## Шаблоны карточек

Шаблон определяет набор полей `meta` и доступные связи. Пользовательская категория выбирает один из шаблонов и раздел.

| Шаблон | Раздел по умолчанию | Поля `meta` (`TEMPLATE_FIELDS`) |
|---|---|---|
| `movie` | video | `genres`, `keywords`, `countries`, `languages`, `runtime_minutes`, `studio`, `age_rating`, `release_date` |
| `series` | video | `genres`, `keywords`, `countries`, `languages`, `seasons_count`, `episodes_count`, `status`, `network`, `runtime_minutes` |
| `episode` | video | `season_number`, `episode_number`, `air_date`, `runtime_minutes` |
| `clip` | video | `genres`, `keywords`, `release_date`, `duration_seconds` (+ `preview_url` из iTunes хранится в `meta`, но в карточке не выводится) |
| `book` | books | `genres`, `keywords`, `pages`, `isbn`, `publisher`, `language` |
| `audiobook` | books | `duration_minutes`, `publisher`, `language`, `isbn` |
| `artist` | music | `genres`, `keywords`, `countries`, `years_active`, `disambiguation` |
| `album` | music | `genres`, `keywords`, `release_date`, `label`, `album_type`, `track_count`, `duration_minutes` |
| `song` | music | `duration_seconds`, `genres`, `keywords` |
| `person` | people | `original_name`, `birth_date`, `death_date`, `countries`, `occupations` |
| `franchise` | groups | `genres`, `keywords`, `countries` (отображается как «Коллекция») |

`genres` и `keywords` — списки строк в `meta` (текстовое представление через запятую в карточке и форме редактирования; отдельной таблицы и фильтра по ключевым словам нет). Значения `meta` входят в поисковый документ, поэтому ключевые слова находятся полнотекстовым поиском.

Дополнительные ключи `meta` (вне шаблона) сохраняются и показываются в блоке «Прочее» карточки; форма редактирования позволяет задать их через JSON-поле «Дополнительные поля». Внешние рейтинги хранятся в `meta.ratings` (словарь провайдеров) и `meta.imdb_rating` / `imdb_votes` / `metascore` / `ratings`.

## Системные категории (18)

| slug | Название | Раздел | Шаблон |
|---|---|---|---|
| `film` | Фильм | video | movie |
| `series` | Сериал | video | series |
| `cartoon` | Мультфильм | video | movie |
| `cartoon-series` | Мультсериал | video | series |
| `anime-film` | Аниме-фильм | video | movie |
| `anime-series` | Аниме-сериал | video | series |
| `episode` | Эпизод | video | episode |
| `clip` | Видео-Клип | video | clip |
| `amv` | AMV | video | clip |
| `cartoon-clip` | Мульт-Клип | video | clip |
| `book` | Книга | books | book |
| `textbook` | Учебник | books | book |
| `audiobook` | Аудиокнига | books | audiobook |
| `artist` | Исполнитель | music | artist |
| `album` | Альбом | music | album |
| `song` | Песня | music | song |
| `person` | Персона | people | person |
| `franchise` | Коллекция | groups | franchise |

Засеиваются идемпотентно (`seed_defaults`) при старте `web`/`worker` и в тестах. Внутренний код `franchise` и slug `franchise` сохранены для совместимости API; отображаемое название — «Коллекция». Разделы: `video` — «Фильмы и клипы», `groups` — «Коллекции».

## Типы связей

Строки по умолчанию в `relation_types` (доступны для редактирования на `/settings/relation-types`; `related_to` и `contains` имеют `sort_order` 0/1 и т. д.):

| Код | Прямая подпись | Обратная подпись | Откуда → куда |
|---|---|---|---|
| `contains` | содержит | входит в | franchise → franchise/movie/series/clip/book/audiobook/episode; series → episode; album → song |
| `variant_of` | является вариантом | имеет вариант | audiobook → book |
| `adaptation_of` | является экранизацией | имеет экранизацию | movie/series/episode → book/audiobook |
| `follows` | следует за | предшествует | произведения → произведения |
| `spin_off_of` | является спин-оффом | имеет спин-офф | произведения → произведения |
| `performed_by` | исполняется | исполняет | album/song/clip → artist |
| `member_of` | состав | входит в состав | artist → person |
| `authored_by` | написан | автор | book/audiobook → person/artist |
| `directed_by` | снят режиссёром | режиссёр | movie/series/episode → person/artist |
| `written_by` | написан сценаристом | сценарист | movie/series/episode → person/artist |
| `starring` | в ролях | снимался в | movie/series/episode → person/artist |
| `narrated_by` | читает | диктор | audiobook → person/artist |
| `related_to` | связано с | связано с | любые → любые |

Разрешённые пары шаблонов проверяются по актуальным строкам `relation_types` при добавлении ребра; недопустимые возвращают 422, а при импорте из провайдера — пропускаются с предупреждением (`relations_invalid`). Сужение допустимых шаблонов типа, для которого уже есть несовместимые рёбра, отклоняется с 409. `preview_url` клипа остаётся в `meta`, но не выводится в карточке.

### Соглашения по атрибутам рёбер

- `contains` (сериал → эпизод): `{"season_number": int, "episode_number": int}`, `position` необязателен.
- `contains` (альбом → песня): `{"disc_number": int, "track_number": int, "duration_seconds": int}`, `position` — запасной порядок.
- `contains` (коллекция → произведение): `position` — исходный/запасной порядок, `watch_position` — пользовательский порядок просмотра; отображение по умолчанию сортируется по дате выхода (`meta.release_date`/`meta.air_date`, затем `year`; год трактуется как начало года, записи без даты — в конце, при равных датах — по `position` и `id`).
- `contains` (коллекция → клип): `position` — исходный порядок, `watch_position` — порядок просмотра.
- `member_of` (исполнитель → персона, состав группы): `{"roles": ["lead vocals", "guitar"], "begin": "1993-01-01", "end": null, "ended": false}` — роли из MusicBrainz (`attributes`), годы начала/окончания участия и флаг завершения (необязательны).
- `clip` (`meta`): `genres` (список), `keywords` (список), `release_date` (`YYYY-MM-DD`), `duration_seconds` (int), `preview_url` (ссылка на видео iTunes).
- `starring`: `{"character": "имя персонажа"}`.
- `follows` / `spin_off_of` / `adaptation_of`: могут содержать `note`.

## Системные списки (9) и автосписки (7)

| `system_code` | Название | Назначение |
|---|---|---|
| `planned` | Буду смотреть / читать / слушать | Запланировано |
| `in_progress` | Смотрю / читаю / слушаю | В процессе |
| `completed` | Просмотрено / прочитано / прослушано | Завершено |
| `collection` | В коллекции | Есть в коллекции |
| `dropped` | Брошено | Не завершено |
| `disliked` | Не понравилось | Отрицательная оценка |
| `once` | На один раз | Достаточно одного раза |
| `downloaded` | Скачано | Файлы загружены |
| `want_download` | Буду качать | Планируется скачать |

Системные списки нельзя удалить; переименование допустимо. Подписи в карточках адаптируются под раздел (`entity_list_label`): например, для фильма `completed` — «Просмотрено», для книги — «Прочитано», для аудиокниги — «Прослушано».

Дополнительно в таблице `lists` засеиваются 7 автосписков (`is_system=true`, `system_code` = `slug`: `missing-poster`, `missing-relations`, `missing-external-ids`, `missing-genres`, `missing-description`, `missing-reviews`, `missing-lists`). Для них строки `list_items` не создаются: состав вычисляется по текущему состоянию `entities`, `entity_relations`, `external_ids`, `media_assets`, `reviews`, `list_items` и передаётся через `ListRead.is_auto=true`. Ручное изменение автосписков и их элементов отклоняется с `409`.

## Дедупликация

`find_duplicates` (`services/dedup.py`) оценивает кандидатов:

- совпадение внешнего ID — score `1.0` (сильнейший сигнал);
- точное совпадение нормализованного названия (включая альтернативные) — база `0.92`;
- похожее название (триграммы, `similarity > 0.3`) — `0.82 × similarity`;
- бонусы/штрафы: та же категория `+0.03`, совпадение года `+0.05`, разница в 1 год `+0.02`, большая разница `−0.06`;
- сравнение только в пределах одного шаблона карточки.

Порог блокировки при создании — `DUPLICATE_THRESHOLD = 0.62` (см. `services/entities.py`). При `POST /api/v1/entities` с найденным дублем возвращается `409 possible_duplicate` с `candidates`; `force=true` создаёт запись (но уникальность внешних ID всё равно соблюдается). Веб-форма показывает предупреждение и чекбокс «Всё равно создать».

`POST /api/v1/dedup/check` возвращает кандидатов без создания. `POST /api/v1/entities/merge` транзакционно переносит с `source` на `target`: названия, внешние ID, связи (с пересборкой и удалением дублей/петель), оценки (если у цели нет), рецензии, медиа, членство в списках, кэш провайдеров, затем удаляет `source` и обновляет поисковые документы. Объединять можно только сущности с одинаковым шаблоном.

## Формат отчёта импорта

`import_batch` возвращает:

```json
{
  "total": 1, "created": 1, "updated": 0, "failed": 0,
  "dry_run": false, "mode": "fill_empty",
  "items": [{
    "provider": "tmdb", "external_id": "movie:27205", "title": "Начало",
    "action": "created", "entity_id": 1,
    "created_fields": ["title", "titles", "external_ids"],
    "updated_fields": [], "removed_fields": [],
    "titles_added": 2, "titles_removed": 0,
    "external_ids_added": 1, "external_ids_removed": 0,
    "relations_created": 4, "relations_existing": 0, "relations_invalid": 0,
    "relations_removed": 0, "related_entities_created": 3,
    "media_action": "stored", "media_removed": 0, "category_changed": false,
    "media_path": "posters/1/…png", "warnings": []
  }],
  "errors": []
}
```

В `dry_run` элемент содержит план: `action: "create" | "update"`, `existing_entity_id`, `title`, `template`, `year`, `external_ids`, `description_present`, `image_url`, `relations`, `related_by_template`, `meta_fields`.
