# REST API

Базовый URL: `http://127.0.0.1:8000/api/v1`. Авторизации нет. Интерактивная документация OpenAPI: `/docs`, JSON-схема: `/openapi.json`. Проверка живости: `GET /healthz`.

Примеры ниже — `curl`; для читаемости JSON можно пропускать через `| python -m json.tool`.

## Формат ошибок

```json
{"detail": "Найдены возможные дубли. Проверьте кандидатов или передайте force=true для создания.",
 "code": "possible_duplicate",
 "candidates": [{"entity": {"id": 1, "title": "Начало", "category_slug": "film", "year": 2010},
                 "score": 0.95, "reasons": ["точное совпадение названия", "та же категория"]}]}
```

| HTTP | `code` | Когда |
|---|---|---|
| 400 | `domain_error` | нарушена доменная логика |
| 404 | `not_found` | сущность/список/задание/рецензия не найдены |
| 409 | `conflict` | конфликт уникальности (список, внешний ID, системный список) |
| 409 | `possible_duplicate` | при создании найден дубль; в ответе `candidates` |
| 422 | `validation_error` | ошибка доменной валидации / Pydantic (`request_validation_error` с `errors`) |

## Справочники

| Метод | Путь | Описание |
|---|---|---|
| GET | `/relation-types` | типы связей из `relation_types`: `id`, `code`, подписи, `hierarchical`, `allowed_from`, `allowed_to`, `allowed_pairs`, `description`, `is_system`, `sort_order`, `relations_count` |
| POST | `/relation-types` | создать пользовательский тип: `{"code": "remade_by", "forward_label": "...", "reverse_label": "...", "allowed_from": ["movie"], "allowed_to": ["movie"], "hierarchical": false, "allowed_pairs": null, "description": "...", "sort_order": 100}` (201; `code` можно опустить — сгенерируется из подписи) |
| PATCH | `/relation-types/{id}` | изменить подписи, иерархию, допустимые шаблоны/пары, описание, порядок; сужение правил при существующих несовместимых рёбрах — 409; `code` менять нельзя |
| DELETE | `/relation-types/{id}` | удалить пользовательский тип без связей (204); системный тип или используемый — 409 |
| GET | `/categories` | список категорий (`id`, `slug`, `name`, `section`, `template`, `is_system`) |
| POST | `/categories` | создать категорию: `{"name": "...", "section": "other", "template": "franchise", "description": "..."}` (slug генерируется) |
| PATCH | `/categories/{id}` | изменить `name`, `description`, `section`, `template` (смена шаблона при наличии сущностей может быть запрещена) |
| DELETE | `/categories/{id}` | удалить пользовательскую пустую категорию (204) |

## Сущности

### Создание

`POST /entities` → `201 EntityDetail`.

```bash
curl -sS -X POST http://127.0.0.1:8000/api/v1/entities \
  -H 'Content-Type: application/json' \
  -d '{
    "category": "film",
    "title": "Начало",
    "year": 2010,
    "description": "Кобб крадёт идеи из снов.",
    "meta": {"genres": ["Фантастика", "Боевик"], "keywords": ["сон", "ограбление"], "runtime_minutes": 148},
    "titles": [{"title": "Inception", "language_code": "en", "title_type": "original"}],
    "external_ids": [{"provider": "tmdb", "external_id": "movie:27205",
                      "url": "https://www.themoviedb.org/movie/27205"}],
    "force": false
  }'
```

Поля: `category_id` или `category` (slug) — обязательно одно; `title` (1..1000); `description`; `year`/`end_year` (0..3000); `poster_url`; `meta` (объект); `titles` (`title`, `language_code`, `title_type`); `external_ids` (`provider`, `external_id`, `url`); `force`.

В `meta` для шаблонов `movie`, `series`, `season`, `clip`, `book`, `artist`, `album`, `song`, `franchise` поддерживаются текстовые списки `genres` («Жанры») и `keywords` («Ключевые слова»): в веб-форме они вводятся через запятую, API принимает массивы строк; провайдеры заполняют их при импорте и обогащении, поиск учитывает значения `meta`.

Особенности:

- Если найдены дубли (score ≥ 0.62) — `409 possible_duplicate` с `candidates`; `force: true` создаёт запись.
- Конфликт внешнего ID с существующей сущностью — тоже `409` (с `force: true` — `conflict`).
- TMDB `external_id` включает тип: `movie:27205`, `tv:1396`, `episode:1396:1:1`.
- Основное название автоматически попадает в `titles` как `is_primary`.

### Чтение и изменение

| Метод | Путь | Описание |
|---|---|---|
| GET | `/entities/{id}` | `EntityDetail`: поля, `titles`, `external_ids`, `media`, `rating`, `reviews`, `relations` (с направлением и подписями), `memberships` |
| PATCH | `/entities/{id}` | частичное обновление: `category_id`/`category`, `title`, `description`, `year`, `end_year`, `poster_url`, `meta`, `titles` (заменяет список), `external_ids` (заменяет список) |
| DELETE | `/entities/{id}` | удалить сущность (204); файлы обложек удаляются, связи и членство в списках каскадно |
| POST | `/entities/{id}/poster` | загрузить обложку `multipart/form-data`, поле `file` (JPEG/PNG/WebP/GIF, до 15 МБ); сохраняет файл, превью и `media_assets`, заменяет текущую обложку |
| POST | `/entities/merge` | `{"source_id": 1, "target_id": 2}` → `{"source_id", "target_id", "moved": {...}}`; транзакционное объединение дублей |
| POST | `/dedup/check` | `{"category": "film", "title": "...", "year": 2010, "titles": [...], "external_ids": [...], "exclude_id": null}` → `{"candidates": [...]}` |

`EntityDetail.relations` содержит рёбра в обе стороны:

```json
{"id": 5, "relation_type": "starring", "direction": "out",
 "label": "в ролях", "reverse_label": "снимался в",
 "position": null, "watch_position": null, "attributes": {"character": "Дом Кобб"},
 "entity": {"id": 7, "title": "Леонардо ДиКаприо", "category_slug": "person", "template": "person"}}
```

`direction`: `out` — от текущей сущности, `in` — к текущей.

## Связи

| Метод | Путь | Тело / описание |
|---|---|---|
| POST | `/entities/{id}/relations` | `{"relation_type": "starring", "to_entity_id": 7, "position": null, "attributes": {"character": "Дом Кобб"}}` → `EntityDetail` |
| PATCH | `/relations/{relation_id}` | `RelationUpdate`: `{"position": 5, "attributes": {"character": "Кобб"}}` (переданные поля заменяют значения; `position: null` и `attributes: {}` очищают) → `EntityDetail` исходной сущности `from_entity_id`; 404, если связи нет |
| PUT | `/entities/{entity_id}/composition/order` | `CompositionOrderUpdate`: `{"relation_ids": [12, 7, 9]}` — новый порядок просмотра коллекции (`franchise`); список должен содержать ровно все исходящие `contains`-связи коллекции без повторов, сервис сохраняет `watch_position` 1..N → `EntityDetail`; ошибки валидации/состава — `422` |
| DELETE | `/relations/{relation_id}` | удалить ребро (204) |

Проверяется допустимость пары шаблонов по актуальным определениям `relation_types` (при наличии `allowed_pairs` учитываются только они, иначе `allowed_from`/`allowed_to`; пустой список = без ограничения), запрещены самосвязи, дубли ребра `(from, to, type)` дают 409. После изменения обновляются поисковые документы обеих сущностей. Для `member_of` (исполнитель → персона) допустимы атрибуты `roles` (список), `begin`, `end`, `ended`. У ребра `contains` коллекции `watch_position` — пользовательский порядок просмотра: при добавлении новой связи в коллекцию с уже заданным порядком она получает `max + 1` (в конец), при отсутствии сохранённого порядка сортировка «Порядок просмотра» использует `position`; сортировка «По дате выхода» вычисляется по `meta.release_date`/`meta.air_date` (год — начало года, без даты — в конце, равные даты — по `position`/`id`).

## Оценки

| Метод | Путь | Описание |
|---|---|---|
| PUT | `/entities/{id}/rating` | `{"score": 9}` (1..10) → `RatingRead`; повторный вызов перезаписывает |
| DELETE | `/entities/{id}/rating` | сбросить оценку (204) |

## Рецензии

| Метод | Путь | Описание |
|---|---|---|
| POST | `/entities/{id}/reviews` | создать/обновить рецензию |
| DELETE | `/reviews/{review_id}` | удалить (204) |

Тело `ReviewCreate`: `source` (по умолчанию `local`), `external_id`, `author`, `title`, `body` (обязательно, не пустой), `normalized_score` (1..10), `original_score`, `url`, `published_at` (ISO datetime/date), `is_spoiler`. Если задан `external_id`, пара `(entity_id, source, external_id)` обновляет существующую рецензию.

## Списки

| Метод | Путь | Описание |
|---|---|---|
| GET | `/lists` | все списки с количеством элементов; у автосписков `is_auto=true` и вычисляемый `entity_count` |
| POST | `/lists` | `{"name": "Лучшие фильмы", "description": "...", "slug": "..."}` → `201 ListRead` |
| GET | `/lists/{list_ref}` | `list_ref` — id, slug или `system_code`; для автосписка возвращаются вычисляемые элементы, сортировки `title/rating/category/year` и фильтры `title/rating/category/year`; `sort` (по умолчанию `dated_desc` для обычных списков, для автосписка — `title_asc`) → `ListDetail` (`entity_count` — всего записей, `filtered_count` — найдено, `items` с `dated_at`, `to_download`, `downloaded`; у автосписка дата берётся из `created_at`, флаги `false`) |
| PATCH | `/lists/{id}` | `{"name": "...", "description": "..."}` (автосписок — 409) |
| DELETE | `/lists/{id}` | удалить пользовательский список (системный или автосписок — 409) |
| POST | `/lists/{id}/items` | `{"entity_id": 1, "dated_at": "2024-01-15"}` → `201 ListItemRead`; повторный вызов с датой обновляет дату; автосписок — 409 |
| POST | `/lists/{id}/items/bulk` | `{"entity_ids": [1, 2, 3], "dated_at": "..."}` → `{"requested", "added", "missing"}`; автосписок — 409 |
| PATCH | `/lists/{id}/items/{entity_id}` | частично обновить запись: `{"dated_at": "2024-02-20", "to_download": true, "downloaded": false}` → `ListItemRead`; автосписок — 409 |
| DELETE | `/lists/{id}/items/{entity_id}` | удалить из списка (204); автосписок — 409 |

Автосписки (`system_code`/`slug`, `is_auto=true`, `is_system=true`): `missing-poster` («Без обложек» — нет локального постера и URL), `missing-relations` («Без связей»), `missing-external-ids` («Без привязки к ID» — нет `external_ids`), `missing-genres` («Без жанров и тегов» — для `movie`/`series`/`clip`/`book`/`artist`/`album`/`song`), `missing-description` («Без описаний»), `missing-reviews` («Без рецензий»), `missing-lists` («Без списков» — нет `list_items`). Их состав не хранится в БД и пересчитывается при каждом чтении.

Дата `dated_at` — календарная дата `YYYY-MM-DD`; если не передана при добавлении, ставится текущая. Флаги `to_download` («Скачать») и `downloaded` («Скачано») — булевы, по умолчанию `false`.

Параметры `GET /lists/{list_ref}`:

- `sort`: `dated_desc` (по умолчанию), `dated_asc`, `title_asc`, `title_desc` (псевдоним `title` = `title_asc`), `rating_desc`, `rating_asc`, `category_asc`, `category_desc`, `year_desc`, `year_asc`, `to_download_desc`, `to_download_asc`, `downloaded_desc`, `downloaded_asc`. Неизвестное значение сбрасывается на `dated_desc`. При сортировке по оценке и году записи без значения — в конце.
- `title` — подстрока названия без учёта регистра (`ILIKE`, символы `%` и `_` экранируются).
- `rating` — можно повторять (`?rating=9&rating=4`) или перечислять через запятую; значения `1`..`10` и `none` (без оценки).
- `category` — slug категорий, можно повторять или перечислять через запятую.
- `year_from`, `year_to` — диапазон года сущности; `dated_from`, `dated_to` — диапазон даты членства (`YYYY-MM-DD`).
- `to_download`, `downloaded` — `true`/`false` (булевы) по флагам записи.

Условия разных полей комбинируются по «И», значения внутри множественной выборки — по «ИЛИ». `filtered_count` — количество записей после выборок, `entity_count` — общее количество записей списка.

## Поиск

`GET /search` (query-параметры; все необязательны):

| Параметр | Тип | Описание |
|---|---|---|
| `q` | строка | полнотекстовый запрос: названия и варианты, люди, описание, жанры/метаданные, связанные сущности; поддерживается нечёткий поиск (опечатки) |
| `category` / `category_id` | slug / id | **точная** категория (аниме не попадает в `film`) |
| `group` | `films`, `series`, `cartoons`, `cartoon-series`, `anime-films`, `anime-series`, `video-clips`, `amv`, `cartoon-clips` | встроенная группа видеокатегорий для меню (каждая соответствует одной категории); совместимые объединённые группы: `anime` (`anime-film` + `anime-series`), `clips` (`clip` + `amv` + `cartoon-clip`). Музыка в меню использует `category=artist|album|song` |
| `section` | `video`, `books`, `music`, `people`, `groups`, `other` | раздел |
| `template` | шаблон | `movie`, `series`, `book`, ... |
| `year_from`, `year_to` | int | диапазон лет |
| `genre`, `country`, `language` | строка | фильтр по `meta` (без учёта регистра) |
| `list_id` / `list` | int / slug или `system_code` | членство в списке; для автосписков (`missing-poster`, `missing-relations`, `missing-external-ids`, `missing-genres`, `missing-description`, `missing-reviews`, `missing-lists`) применяется вычисляемое условие |
| `rated` | bool | `true` — есть оценка, `false` — нет |
| `min_rating` | 1..10 | минимальная пользовательская оценка |
| `person_id` | int | сущности, связанные с персоной |
| `sort` | `relevance`, `title`, `year_desc`, `year_asc`, `rating_desc`, `added_desc`, `added_asc` | сортировка |
| `page` | ≥ 1 | страница (по умолчанию 1) |
| `per_page` | 1..100 | размер страницы (по умолчанию 24) |

Ответ:

```json
{"total": 12, "page": 1, "per_page": 24, "pages": 1,
 "items": [{"id": 1, "title": "Начало", "category_slug": "film", "template": "movie",
            "section": "video", "year": 2010, "rating": 9, ...}]}
```

Примеры:

```bash
curl -sS 'http://127.0.0.1:8000/api/v1/search?q=звезадные'            # опечатка
curl -sS 'http://127.0.0.1:8000/api/v1/search?category=anime-series&sort=rating_desc'
curl -sS 'http://127.0.0.1:8000/api/v1/search?section=video&year_from=2000&year_to=2010'
curl -sS 'http://127.0.0.1:8000/api/v1/search?list=completed&min_rating=8'
```

## Статистика

`GET /stats` → `total_entities`, `total_lists`, `total_reviews`, `by_category` (с `slug`), `by_section`, `by_list`, `rating` (`rated_count`, `average`, `distribution`), `top_genres`, `by_year`, `recent`, `incomplete`: список `IncompleteEntityStat` (`code`, `label`, `description`, `count`, `list_id`, `list_slug`, `search_url`) для 7 автосписков неполных сущностей. `by_list` содержит только обычные списки (без автосписков).

## Провайдеры

| Метод | Путь | Описание |
|---|---|---|
| GET | `/providers` | список провайдеров: `code`, `label`, `configured`, `env_var`, `templates`, `searchable` |
| POST | `/providers/search` | `ProviderSearchRequest` (см. ниже) → `{"query", "candidates": [...], "errors": [...]}` |
| POST | `/providers/apply` | `ProviderApplyRequest` → `{"entity": EntityDetail, "report": {...}}` |
| POST | `/entities/{entity_id}/rescan/search` | `RescanSearchRequest` → `RescanSearchResponse`: пересканирование существующей сущности (`query` по умолчанию — её название, `provider`, `category_id`/`category`/`template`, `limit` 1..50) |
| POST | `/entities/{entity_id}/covers/search` | `CoverSearchRequest` → `CoverSearchResponse`: поиск обложек у провайдеров по внешним ID сущности (см. «Поиск и замена обложек») |
| POST | `/entities/{entity_id}/covers/apply` | `CoverApplyRequest` → `CoverApplyResponse`: перепроверить выбранный URL у провайдера, скачать и заменить локальную обложку |
| POST | `/entities/{entity_id}/collections/search` | `CollectionSearchRequest` → `CollectionSearchResponse`: поиск коллекций TMDB для существующей сущности (см. «Поиск и привязка коллекций») |
| POST | `/entities/{entity_id}/collections/apply` | `CollectionApplyRequest` → `CollectionApplyResponse`: сохранить/обновить коллекцию и связать её с записью и существующими частями |
| POST | `/providers/enrich` | `{"items": [{"entity_id": 1} | {"entity_id": 1, "provider": "tmdb", "external_id": "movie:1", "query": "..."}], "mode": "fill_empty", "download_media": true}` → `202 JobRead` (до 200 элементов) |
| POST | `/providers/load-seasons` | `{"entity_id": 5, "season_numbers": [1, 2], "download_media": false}` — синхронная загрузка только сезонов сериала из TMDB: создаёт/переиспользует сущности `season`/`anime-season` с описанием, постером, датой, кредитами и внешним ID `tmdb season:{tv}:{n}`, связывает `series → season` (`attributes.season_number`); без `season_numbers` берутся все обычные сезоны из `/tv/{id}.seasons` (максимум 30) |
| POST | `/providers/load-seasons/async` | то же тело → `202 JobRead` с заданием `load_seasons` (рекомендуется для агента) |
| POST | `/providers/load-episodes` | `{"entity_id": 5, "season_numbers": [1], "download_media": false}` — синхронная загрузка эпизодов для сериала (`series → season → episode`, сезоны можно не указывать — возьмутся все по `meta.seasons_count`, максимум 30) или для сезона (загружается его собственный сезон); создаёт/переиспользует сущности сезонов с кредитами, при необходимости создаёт материнский сериал для сезона без родителя и убирает дублирующие прямые `series → episode` |
| POST | `/providers/load-episodes/async` | то же тело → `202 JobRead` с заданием `load_episodes` (рекомендуется для агента) |
| POST | `/admin/reindex` | `202 JobRead` — пересобрать все поисковые документы |

`ProviderSearchRequest`: `query` (обязательно), `template` или `category_id`/`category` (уточняют провайдера и подсказку шаблона), `provider` (если не задан — опрашиваются все подходящие провайдеры шаблона), `limit` (1..50, по умолчанию 10). Кандидат: `provider`, `external_id`, `title`, `subtitle`, `year`, `image_url`, `source_url` (ссылка на исходную карточку у провайдера: TMDB `/{movie|tv|collection}/{id}`, AniList `siteUrl`, Open Library `/works/{id}`, Google Books `books?id={id}`, MusicBrainz `/artist|release|recording/{id}`, iTunes/Apple Music `trackViewUrl`, Deezer `/artist|album|track/{id}`, Discogs `/artist|release/{id}`), `template`, `score`. Для шаблона `franchise` TMDB ищет коллекции (`/search/collection`), `external_id` кандидата — `collection:{id}`. Для шаблона `clip` доступен провайдер `itunes`: кандидат `clip:{trackId}`, `subtitle` — исполнитель, `image_url` — обложка клипа. Для `artist`/`album` выбираются `musicbrainz`, `deezer`, `itunes` и `discogs` (Discogs — при заданном `DISCOGS_TOKEN`), для `song` — `musicbrainz`, `deezer`, `itunes`. При поиске без явного `provider` опрашиваются настроенные провайдеры шаблона.

`RescanSearchRequest`: `query` (необязательно; пустое значение — текущее название сущности), `reference` (необязательно; ссылка или внешний ID провайдера — приоритетнее `query`, разбирается `parse_provider_reference`: TMDB/AniList/Open Library/Google Books/MusicBrainz/iTunes (включая альбомы и песни)/Deezer/Discogs, `tmdb tv:57406`, `tmdb season:57406:2` и т. п.), `provider` (необязательно; пусто — настроенные провайдеры шаблона; можно явно выбрать любого поискового провайдера, включая Deezer/Apple Music/Discogs для музыки), `category_id`/`category` (уточнить шаблон поиска), `template`, `limit` (1..50, по умолчанию 10). Кандидат `RescanSearchResponse.candidates` наследует `source_url` и расширяет `ProviderCandidate` полями `existing_entity_id`, `existing_entity_title`, `match_status` (`new` — внешний ID ещё не в базе, `current` — уже привязан к этой сущности, `conflict` — занят другой сущностью), `match_score` (сходство названий/синонимов с учётом года: точный год +0.12, ±1 год +0.02, иначе −0.08; максимум 1.12) и `recommended` (первый неконфликтный кандидат с оценкой ≥ 0.55). Ответ: `entity_id`, `query`, `candidates` (по убыванию `match_score`), `errors` провайдеров. Ошибки: неизвестный провайдер или провайдер без поиска — `400`, несуществующая сущность — `404`.

`ProviderApplyRequest`: `provider`, `external_id`, `entity_id` (обновить существующую) **или** `category_id`/`category` (создать; иначе первая подходящая сущность по внешнему ID или категория по умолчанию), `template` (необязательная подсказка шаблона, если не удаётся определить по категории/сущности; например `franchise` для `collection:{id}`, `clip` для `itunes`), `mode` (`fill_empty` — заполнять только пустые поля и не трогать ручные значения; `overwrite` — перезаписать поля провайдера; `replace` — исправить ошибочную существующую запись: полная замена названия, описания, годов, `poster_url`, `meta`, названий, внешних ID, managed- и несовместимых связей и `source_records`; категория — явная из запроса, иначе текущая при совпадении шаблона провайдера, иначе категория по умолчанию для шаблона; конфликт нового внешнего ID с другой сущностью — `409 conflict` с `existing_entity_id`/`existing_entity_title` до любых изменений; обложка при `download_media=true` заменяется, а при отсутствии `image_url` старый локальный постер удаляется и `poster_url` очищается; при `download_media=false` медиа не трогается; валидные структурные `contains` сериал→сезоны, сериал→эпизоды, сезон→эпизоды и альбом→треки сохраняются), `download_media` (по умолчанию `true`). Для TMDB-коллекции (`collection:{id}`) создаётся сущность-коллекция (`franchise`) с описанием/обложкой и связями `contains` на фильмы состава (части тоже создаются/обновляются с постерами; части без названия или даты выпуска, например пустые анонсы-заглушки, отбрасываются, позиции перенумеровываются). Для исполнителя MusicBrainz (`artist` MBID) или Discogs (`discogs artist:{id}`, нужен `DISCOGS_TOKEN`) при обогащении создаются участники (`person`, связь `member_of` с ролями/годами); выборочный поиск/загрузка состава есть в веб-карточке (`/artist-members` с выбором провайдера MusicBrainz по умолчанию или Discogs, `/load-members` → задание `load_members`) и в сервисе `search_artist_members`/`load_artist_members` (`provider_name`, `selected_items`). Поиск альбомов исполнителя в карточке (`/artist-releases`, `/load-releases`) также принимает `provider` (по умолчанию `musicbrainz`, также `deezer`, `itunes`, `discogs`); сервис `search_artist_releases(..., provider_name=...)` возвращает `provider`, `artist_external_id`, `artist_name`, `candidates`. Фолбэк обложек: у исполнителя без обложки ищется портрет в Deezer; у альбома/песни при отсутствии или 404 Cover Art Archive ищется обложка в Deezer (`search/track`/`search/album`), затем в iTunes (`entity=song`). У альбома сохранённая обложка распространяется на связанные песни; если при импорте песни у неё нет обложки, берётся обложка альбома из локального файла или `poster_url`, а затем потоковый фолбэк. При `download_media: true` обложки связанных сущностей (фото персон из `profile_path`, постеры частей коллекции, обложки клипов/исполнителей/альбомов/песен) сохраняются локально. В отчёте дополнительно может быть `media_provider` (`deezer`/`itunes`). При применении TMDB-сезона (`season:{tv}:{n}`) автоматически находится или создаётся материнский сериал (`tmdb tv:{tv}`) с полным описанием/метаданными/связями и связывается с сезоном `series → season`; в отчёте — `parent_series_id`, `parent_series_title`, `parent_series_created`, `parent_series_link_created`.

Отчёт `report`: `action` (`created`/`updated`), `entity_id`, `title`, `created_fields`, `updated_fields`, `removed_fields` (для `replace` — очищенные поля, включая `description`, `year`, `poster_url`, `meta.*`), `titles_added`, `titles_removed`, `external_ids_added`, `external_ids_removed`, `relations_created`, `relations_existing`, `relations_invalid`, `relations_removed`, `related_entities_created`, `category_changed` (только `replace`), `media_action` (`stored`/`skipped`/`failed`/`no_image`/`removed`), `media_removed`, `media_path`, `warnings`.

### Поиск и замена обложек

Позволяет выбрать обложку у другого провайдера или другое изображение того же провайдера без ручного поиска URL и скачивания.

`POST /entities/{entity_id}/covers/search`

Тело `CoverSearchRequest` (все поля необязательны):

- `provider` — `tmdb`, `anilist`, `openlibrary`, `googlebooks`, `musicbrainz`, `itunes` или музыкальный фолбэк `deezer`; неизвестный провайдер → `400`. Discogs в панели обложек пока не отдельный источник (его обложка сохраняется при импорте).
- `external_id` — фильтр по конкретному внешнему ID (например, `movie:27205`).
- `template` — переопределить шаблон сущности для запроса обложек.
- `limit` — 1..100, по умолчанию 50.

Ответ `CoverSearchResponse`:

```json
{
  "entity_id": 1,
  "template": "movie",
  "candidates": [
    {"provider": "tmdb", "external_id": "movie:27205",
     "image_url": "https://image.tmdb.org/t/p/w500/gallery-best.jpg",
     "title": "Начало", "subtitle": "ru · 1000×1500",
     "width": 1000, "height": 1500, "language": "ru",
     "kind": "poster", "source": "TMDB · постеры", "template": "movie",
     "score": 9.2, "current": false, "recommended": true}
  ],
  "errors": []
}
```

Правила: кандидаты собираются по `external_ids` сущности (и фолбэкам Deezer/iTunes для шаблонов `artist`/`album`/`song`, `external_id = "entity:{id}"`); ошибки отдельных провайдеров попадают в `errors` и не роняют весь поиск; дубли URL удаляются; `current=true` отмечает совпадение с `poster_url`/`source_url` текущего постера; если текущей обложки в выдаче нет, первый кандидат-постер получает `recommended=true`. `image_url` можно использовать только в `covers/apply` (сервер его перепроверит).

`POST /entities/{entity_id}/covers/apply`

Тело `CoverApplyRequest`: `provider`, `external_id`, `image_url`, `template` (необязательно).

Сервер заново получает список обложек выбранных провайдера, внешнего ID и шаблона и требует точного совпадения `image_url` (произвольный URL/SSRF → `422 validation_error`). Затем изображение скачивается и сохраняется локально (`media_assets`, `role=poster`, `provider`, `source_url`), создаётся превью, старые файлы постера удаляются, `entities.poster_url` обновляется; остальные поля сущности не меняются, схема БД не меняется.

Ответ `CoverApplyResponse`: `{"entity": EntityDetail, "media": MediaAssetRead, "provider": "tmdb"}`. Ошибка сети/провайдера или невалидное изображение → `400 domain_error`, старый постер и его файлы сохраняются.

### Поиск и привязка коллекций

Позволяет найти коллекцию TMDB для уже существующей записи, сохранить её состав без дублей и связать запись с коллекцией и её частями.

`POST /entities/{entity_id}/collections/search`

Тело `CollectionSearchRequest` (все поля необязательны):

- `query` — запрос; по умолчанию название сущности.
- `limit` — 1..50, по умолчанию 10.

Кандидат `CollectionCandidate`: `provider` (`tmdb`), `external_id` (`collection:{id}`), `title`, `subtitle`, `image_url`, `source_url` (`https://www.themoviedb.org/collection/{id}`), `description`, `template` (`franchise`), `score` (популярность TMDB), `match_score` (сходство названий), `existing_entity_id`/`existing_entity_title` (коллекция уже сохранена в базе), `in_collection` (текущая запись уже входит в эту коллекцию или сама является коллекцией), `recommended` (кэшированный `belongs_to_collection` фильма либо лучший кандидат со сходством ≥ 0.55). Ответ: `entity_id`, `query`, `candidates` (рекомендованные первыми), `errors` (например, «TMDB не настроен…»). Отсутствие сущности — `404`.

`POST /entities/{entity_id}/collections/apply`

Тело `CollectionApplyRequest`: `provider` (по умолчанию/пока только `tmdb`), `external_id` (`collection:{id}`), `download_media` (по умолчанию `true`). Сервер применяет коллекцию через `apply_provider_item(..., template="franchise", mode="fill_empty")`: существующая коллекция по внешнему ID переиспользуется, части ищутся по `tmdb movie:{id}` или названию и переиспользуются, недостающие создаются, связи `contains` добавляются без дублей. Если текущая запись входит в состав (совпадает с частью по внешнему ID или названию/году), она связывается с коллекцией; если её нет в составе TMDB (например, сериал — коллекции TMDB состоят из фильмов), связь `contains` всё равно создаётся вручную (если позволяет шаблон) с `report.attached_manually=true`, без предупреждения; при недопустимой паре шаблонов коллекция сохраняется с предупреждением. Повторное применение не дублирует связь (`link_created=false`, `attached_manually=false`). Попытки обхода фиксируются в `enrichment_attempts`: `scope=collection` на сущности-коллекции, `scope=collections` на текущей записи при успешной привязке. Ответ `CollectionApplyResponse`: `entity` (текущая запись, `EntityDetail`), `collection` (сохранённая коллекция, `EntityDetail`), `report` (`action`, `collection_entity_id`, `collection_title`, `collection_external_id`, `collection_created`, `linked_current`, `link_created`, `attached_manually`, `related_entities_created`, `relations_created`, `relations_existing`, `external_ids_added`, `media_action`, `warnings` и др.). Ошибки: неверный формат ID → `422`, неизвестный провайдер или конфликт коллекций → `400`, сущность не найдена → `404`.

`POST /admin/collections/check`

Тело `CollectionCheckRequest`: `{"limit": 25, "retry_failed": false}` (лимит 1..200) → `202 JobRead` с заданием `check_collections`. Задание обходит до `limit` сохранённых коллекций TMDB не чаще одного раза (отметки `enrichment_attempts.scope=collection`), затем локально сопоставляет несвязанные записи с частями сохранённых коллекций (по `tmdb movie:{id}` из связей/`source_records.payload.parts` или по названию и году) и добавляет `contains`. Если локального совпадения нет, для фильма (`movie`) с внешним ID `tmdb movie:{id}` коллекция ищется в TMDB: по кэшированному `belongs_to_collection` из `source_records` или запросом `GET /movie/{id}`; найденная коллекция сохраняется (без медиа) и связывается с записью. Запросы последовательные с паузой 1,5 с, cooldown при ошибке — 5 минут; ошибки фиксируются и повторяются в следующем запуске. Результат: `scope="collections"`, `total`, `processed`, `succeeded`, `unmatched`, `failed`, `remaining`, `linked_relations`, `collections_total`, `collections_processed`, `collections_created`, `collections_skipped`, `collections_failed`, `collections_related_created`, `collections_existing_relations`, `errors`, `items`, `warnings`. `retry_failed=true` повторно обходит уже обработанные коллекции и записи; старые отметки `unmatched` без проверки TMDB перепроверяются автоматически один раз.

## Импорт

| Метод | Путь | Описание |
|---|---|---|
| POST | `/import/by-id` | веб-эндпоинт импорта по ссылке/ID (HTMX-партиал): поля `reference` (URL или ID), `provider` (необязательно), `category_id`, `mode`, `download_media`, `dry_run`; разбирает ссылки TMDB/AniList/Open Library/Google Books/MusicBrainz/iTunes (включая альбомы и песни)/Deezer/Discogs и ID `tmdb tv:57406`, `anilist:2205` и т. п., возвращает план dry-run или сообщение со ссылкой на карточку |
| POST | `/import/resolve` | подбор по списку названий: `{"items": [{"title": "Начало", "year": 2010, "category_id": 1}], "provider": "tmdb"}` (до 100) → `{"items": [{"item", "query", "year", "candidates", "suggested", "errors"}]}`; ничего не записывает |
| POST | `/import/batch` | синхронный импорт/обновление до 100 записей: `ImportBatchRequest` → отчёт |
| POST | `/import/batch/async` | `202 JobRead`; тот же `ImportBatchRequest` в фоновом задании |

`ImportBatchRequest`:

```json
{
  "items": [
    {"provider": "tmdb", "external_id": "movie:27205", "category": "film"},
    {"provider": "tmdb", "external_id": "tv:1396", "category": "series"},
    {"provider": "tmdb", "external_id": "collection:1241984", "category": "franchise", "template": "franchise"},
    {"provider": "itunes", "external_id": "clip:1516825825", "category": "clip"},
    {"provider": "musicbrainz", "external_id": "release-group:...", "category": "album"}
  ],
  "mode": "fill_empty",
  "download_media": true,
  "dry_run": false
}
```

Элемент также может содержать `entity_id` (обновить конкретную сущность), `template` (подсказка шаблона, например `franchise` для `collection:{id}`), `mode`, `download_media`. Общий `mode` пакета и индивидуальный `mode` элемента поддерживают `fill_empty`, `overwrite` и `replace` (см. `ProviderApplyRequest`); при `replace` с `entity_id` применяется полная замена записи, конфликт внешнего ID даёт ошибку элемента (`failed`) без его изменения. В `dry_run: true` возвращается план (`action: "create" | "update"`, `existing_entity_id`, `title`, `template`, `year`, `external_ids`, `description_present`, `image_url`, `relations`, `related_by_template`, `meta_fields`) без записи в БД. Повторный импорт того же внешнего ID обновляет существующую сущность (идемпотентность). Веб-форма `POST /import/apply` также принимает `entity_id` и `mode=replace`. Для добавления только источника к существующей карточке в веб-интерфейсе используется `POST /import/add-source` (`provider`, `external_id`, `url`, `entity_ref` — `#ID` или название) и `POST /entity/{id}/enrich/add-source`; поля, связи и обложка не меняются, добавляется только запись в `external_ids` (конфликт владельца — ошибка).

## Задания

| Метод | Путь | Описание |
|---|---|---|
| GET | `/jobs?limit=50` | последние задания (1..200) |
| GET | `/jobs/{id}` | статус, payload, result, error |
| DELETE | `/jobs/{id}` | удалить задание, кроме `running` (409) |

`JobRead`: `id`, `type`, `status` (`queued`/`running`/`succeeded`/`failed`), `payload`, `result`, `error`, `idempotency_key`, `created_at`, `started_at`, `finished_at`, `updated_at`. У выполняющихся `refresh_missing` и `check_collections` в `result` сохраняется промежуточный прогресс (счётчики и `in_progress: true`, без `items`), обновляемый после каждой обработанной записи; при ошибке задания `result` очищается, полный итог записывается после завершения.

Задание `load_seasons` ставится из веб-формы на карточке сериала (`POST /entity/{id}/seasons`, payload `entity_id`, `season_numbers`, `download_media`); в REST API синхронный вариант — `POST /providers/load-seasons`. Задание `load_episodes` ставится из веб-формы на карточке сериала или сезона (`POST /entity/{id}/episodes`); в REST API синхронный вариант — `POST /providers/load-episodes`. Задание `load_members` ставится из карточки исполнителя (`POST /entity/{id}/load-members`, payload `entity_id`, `selected_mbids`, `download_media`). Задание `reload_posters` ставится через `POST /admin/posters/reload` или форму на `/settings/posters` (payload `limit`, 1..1000). Задание `refresh_missing` ставится через `POST /admin/refresh-missing` или формы `/settings/posters/enrich`, `/settings/relations/enrich` и `/settings/tags/enrich`: `{"scope": "posters"|"relations"|"tags", "limit": 25, "retry_failed": false}` (лимит 1..200). Задание `check_collections` ставится через `POST /admin/collections/check` или форму `/settings/collections/check` (`{"limit": 25, "retry_failed": false}`). Воркер обрабатывает задания `enrich_batch`, `import_batch`, `load_seasons`, `load_episodes`, `load_members`, `reindex`, `reload_posters`, `refresh_missing`, `check_collections`.

## Экспорт и импорт базы данных

| Метод | Путь | Описание |
|---|---|---|
| GET | `/admin/database/export` | JSON-экспорт всех таблиц: `Content-Type: application/json`, `Content-Disposition: attachment; filename="dwmb-lite-db-YYYYMMDD_HHMMSS.json"`, `Cache-Control: no-store` |
| POST | `/admin/database/import` | `multipart/form-data`, поле `file` — файл экспорта (до 100 МБ) → `{"status": "ok", "format": "dwmb-lite-db", "format_version": 1, "counts": {...}}` |

Формат `dwmb-lite-db` версии 1:

```json
{
  "app": "DWMB lite",
  "format": "dwmb-lite-db",
  "format_version": 1,
  "exported_at": "2026-12-26T12:00:00+00:00",
  "tables": {
    "categories": [...],
    "relation_types": [...],
    "entities": [...],
    "entity_titles": [...],
    "external_ids": [...],
    "entity_relations": [...],
    "media_assets": [...],
    "user_ratings": [...],
    "reviews": [...],
    "lists": [...],
    "list_items": [...],
    "source_records": [...],
    "jobs": [...]
  }
}
```

В `tables` должны присутствовать все 13 таблиц с полным набором колонок; строки — JSON-объекты с теми же полями, что и в БД (`datetime`/`date` — ISO 8601, `Numeric` — число или строка). `entity_search_documents` в файл не входит и пересобирается при импорте. Импорт полностью заменяет содержимое таблиц в одной транзакции, сохраняет `id`, сбрасывает identity-последовательности на `max(id)+1` и пересобирает поисковый индекс; при любой ошибке (некорректный JSON, неверный формат/версия, состав таблиц, тип поля, ограничение БД) возвращается `422 validation_error`, а база остаётся без изменений. Медиафайлы в JSON не входят.

## Экспорт и импорт постеров

| Метод | Путь | Описание |
|---|---|---|
| GET | `/admin/posters/export?from_id=&to_id=` | ZIP-архив постеров: `Content-Type: application/zip`, `Content-Disposition: attachment; filename="dwmb-lite-posters-YYYYMMDD_HHMMSS.zip"`, `Cache-Control: no-store`, `X-Poster-Assets` — число ассетов; необязательный диапазон ID сущностей `from_id`/`to_id` |
| POST | `/admin/posters/import` | `multipart/form-data`: поле `file` — ZIP-архив, необязательное поле `replace=true` — заменять существующие постеры → отчёт `{"status": "ok", "format": "dwmb-lite-posters", "format_version": 1, "total", "created", "updated", "skipped_existing", "skipped_missing_entity"}` |
| POST | `/admin/posters/reload` | `{"limit": 100}` (`PosterReloadRequest`, 1..1000) → `202 JobRead` с заданием `reload_posters`: докачка отсутствующих файлов по сохранённым URL |
| POST | `/admin/refresh-missing` | `{"scope": "posters"|"relations"|"tags", "limit": 25, "retry_failed": false}` (`RefreshMissingRequest`, лимит 1..200) → `202 JobRead` с заданием `refresh_missing`: поиск недостающих обложек, связей, жанров и ключевых слов у провайдеров по названию и году |
| POST | `/admin/collections/check` | `{"limit": 25, "retry_failed": false}` (`CollectionCheckRequest`, лимит 1..200) → `202 JobRead` с заданием `check_collections`: однократный обход сохранённых коллекций, поиск коллекций TMDB для фильмов и привязка несвязанных сущностей |

Формат архива `dwmb-lite-posters` версии 1 — ZIP без пересжатия (`ZIP_STORED`) с `manifest.json` и файлами `posters/...`, `thumbs/...`:

```json
{
  "app": "DWMB lite",
  "format": "dwmb-lite-posters",
  "format_version": 1,
  "exported_at": "2026-12-26T12:00:00+00:00",
  "entity_count": 1,
  "asset_count": 1,
  "total_bytes": 123456,
  "skipped_assets": 0,
  "assets": [{
    "entity_id": 1, "role": "poster",
    "path": "posters/1/abcdef0123456789abcd.png",
    "thumbnail_path": "thumbs/1/abcdef0123456789abcd.jpg",
    "mime_type": "image/png", "width": 60, "height": 90,
    "sha256": "…", "source_url": null, "provider": "upload",
    "created_at": "2026-12-26T12:00:00+00:00"
  }]
}
```

Ограничения формата: до 200 000 постеров, 8 ГБ на архив / распакованный объём, 15 МБ на оригинал, 5 МБ на превью, 64 МБ на `manifest.json`. Импорт проверяет формат/версию, обязательные поля, безопасность путей (только `posters/{entity_id}/...` и `thumbs/{entity_id}/...`, без `..`), отсутствие дублирующихся/лишних файлов и SHA-256 оригиналов до записи. Постеры сопоставляются с сущностями по `entity_id` и роли; отсутствующие сущности пропускаются, существующие файлы не перезаписываются без `replace=true`. Изменения БД и файлов откатываются при ошибке; старые файлы удаляются только после успешного коммита. При превышении лимитов экспорт возвращает `422 validation_error` с предложением выгрузить диапазон ID.

## Служебные HTTP-маршруты

| Метод | Путь | Описание |
|---|---|---|
| GET | `/healthz` | проверка БД и приложения (`status`, `app`, `version`) |
| GET | `/docs` | Swagger UI |
| GET | `/static/...` | статика UI |
| GET | `/media/{path}` | файлы обложек из `MEDIA_DIR` |

## Веб-интерфейс

Страницы: `/` (главная), `/search` (разделы «Фильмы и клипы», «Книги», «Музыка», «Люди», «Коллекции», «Другое»; группы меню `group=films|series|cartoons|anime|clips`), `/entity/new`, `/entity/{id}` (вверху карточки — хлебные крошки «раздел → категория → родители → текущая сущность» со ссылками `/search?section=...`, `/search?group=...` для видеокатегорий или `/search?category=...` для остальных, `/entity/{id}` и кнопкой «Назад» ←; текущая сущность без ссылки), `/entity/{id}/rescan` (HTMX-панель пересканирования: поиск по названию или ссылке/ID провайдера в поле `reference`; кандидат с кнопками «Сравнить поля», «Добавить источник» и применением `fill_empty`/`replace`), `/entity/{id}/enrich` (выбор провайдера и поиск кандидата; `POST /entity/{id}/enrich/search` — HTMX-выдача; `GET /entity/{id}/enrich/preview` — таблица различий «текущее/новое» с редактируемыми значениями и режимами `fill_empty`/`merge`/`replace`; `POST /entity/{id}/enrich/apply` — сохранение выбранных полей), `/entity/{id}/edit`, `/lists`, `/lists/{ref}`, `/stats`, `/categories`, `/jobs`, `/import`, `/settings` (хаб настроек), `/settings/relations` (рёбра связей), `/settings/relation-types` (определения типов связей: создание, редактирование, удаление пользовательских), `/settings/providers` (статус ключей и провайдеров без раскрытия значений, инструкции по `.env`), `/settings/database` (экспорт/импорт БД: скачивание JSON, загрузка файла до 100 МБ с подтверждением и предупреждением о полной замене данных), `/settings/posters` (статистика постеров, экспорт всего архива или диапазона ID, импорт ZIP с опцией замены, запуск фоновой докачки отсутствующих), `/settings/tags` (статистика и фоновое обновление жанров и ключевых слов у существующих сущностей), `/settings/collections` (статистика коллекций и фоновое задание `check_collections`), `/settings/interface` (задел). Верхнее меню: выпадающий список «Видео» (Фильмы, Сериалы, Мультфильмы, Мультсериалы, Аниме-фильмы, Аниме-сериалы, Видео-Клип, AMV, Мульт-Клип), выпадающий список «Музыка» (Исполнитель, Альбом, Песня — преднастроенные фильтры категории); «Задания», «Категории», «Экспорт базы данных», «Импорт базы данных», «Экспорт постеров» и «Импорт постеров» — в меню шестерёнки. На странице списка `/lists/{ref}`: нумерация пунктов, таблица полей «Название, Оценка, Категория, Год, Дата, Скачать, Скачано», сортировка одной кнопкой в заголовке каждого поля (повторное нажатие меняет направление, стрелка `↑`/`↓`, по умолчанию `dated_desc`), выборки по всем полям с мультивыбором оценок и категорий, диапазонами года/даты, флагами «Да/Нет», счётчиком «Найдено X из Y» и HTMX-обновлением партиала `partials/list_results.html` (`HX-Request: true`). Флаги в строках — чекбоксы (`POST /lists/{id}/items/{entity_id}/flags`, поля `next`, `field=to_download|downloaded`, `value=1`; без `value` снимает флаг); формы даты/удаления/добавления сохраняют в `next` сортировку и выборки. В плитках выдачи описания не выводятся, альтернативные названия в карточке скрыты под спойлером. Обычные формы отправляют POST и отвечают редиректом `303` с `?notice=` / `?error=` (если в `next` уже есть query-параметры, уведомление добавляется через `&`). HTMX-эндпоинты импорта (`HX-Request: true` → HTML-партиал, без перезагрузки страницы; без заголовка — прежний редирект): `POST /import/search`, `POST /import/by-id` (раздел «Импорт по ID или ссылке» на `/import`), `POST /import/apply` (статус и ссылка на карточку в новом окне; принимает `entity_id` и `mode=replace`), `POST /import/apply-bulk` (массовый импорт отмеченных чекбоксами кандидатов в фоновом задании `import_batch`, до 100 записей; `mode=replace`), `POST /import/batch` (`mode=replace`), `POST /import/resolve` (в `resolve` у каждого кандидата свой чекбокс и bulk-форма). Значения чекбоксов: `provider|external_id|template|category_id`.

Поиск коллекции в карточке сущности (шаблоны `movie`, `series`, `clip`, `franchise`): кнопка «Найти коллекцию» загружает ленивую HTMX-панель `GET /entity/{id}/collections` (`partials/collections_panel.html`), поиск `POST /entity/{id}/collections` возвращает `partials/collections_results.html` (кандидаты с пометками «рекомендуется», «уже в базе», «запись уже в коллекции», описание, форма с `download_media`), сохранение `POST /entity/{id}/collections/apply` возвращает `partials/import_status.html` со ссылкой на карточку коллекции; без `HX-Request` — полная страница `collections.html` / редирект `303` на карточку с `notice` или `error`. Страница `/settings/collections` показывает счётчики (`saved_collections`, `tmdb_collections`, `collections_pending`, `unlinked_entities`, `unlinked_pending`, `links_total`), форму `POST /settings/collections/check` (`limit` 1..200, `retry_failed`) → задание `check_collections` и редирект на `/jobs`.

Пересканирование в карточке сущности: кнопка «Пересканировать» в блоке действий загружает ленивую HTMX-панель `GET /entity/{id}/rescan` (`partials/rescan_panel.html`), поиск `POST /entity/{id}/rescan` возвращает `partials/rescan_results.html` (статусы `current`/`new`/`conflict`, владелец при конфликте, метка «рекомендуется», форма применения с выбором `mode=fill_empty|replace`, `download_media` и необязательным `category_id`), применение `POST /entity/{id}/rescan/apply` возвращает `partials/import_status.html` (`mode=replace` — уведомление «заменена данными провайдера»); без заголовка `HX-Request` те же маршруты отдают полную страницу `rescan.html` / редирект `303` на карточку с `?notice=` или `?error=`. Формы имеют обычные `method=post` и `action` как fallback без HTMX. Для конфликтного кандидата форма применения не показывается; при гонке конфликт возвращает `409`/сообщение об ошибке.

Карточка сущности: связи скрыты под отдельными `<details>`-спойлерами по группам `(direction, relation_type)`, каждый с `hx-get="/entity/{id}/relations?direction=...&relation_type=..."` и `hx-trigger="toggle once"`; при открытии группа подгружается партиалом `partials/entity_relation_group.html` (только её рёбра, формы редактирования `POST /relations/{relation_id}/edit` с `next`, `position`, `attributes` и удаления). `GET /entity/{id}/relations` без параметров отдаёт полный партиал `partials/entity_relations.html` для совместимости. Форма добавления связи вынесена в ленивый спойлер `GET /entity/{id}/relation-form`. Удаление — `POST /relations/{relation_id}/delete`. Описание редактируется inline: `POST /entity/{id}/description` (`description`, `next`) — блок показывается всегда, даже при пустом описании; превью-ссылка клипа (`meta.preview_url`) в карточке не выводится. В «Составе» коллекции сортировка по умолчанию — «По дате выхода» (`GET /entity/{id}`), переключение — `?sort=release|watch`; в строке показываются номер и дата выхода. Режим редактирования порядка просмотра — `GET /entity/{id}?sort=watch&edit=1` (drag-and-drop за маркер и стрелки ↑/↓), сохранение — `POST /entity/{id}/composition/order` с полями `next` и повторяющимся `order=<relation_id>` (редирект `303` с уведомлением «Порядок просмотра сохранён»). Также есть inline-форма добавления существующей сущности (`POST /entity/{id}/relations` с `relation_type=contains` и `to_entity_ref`). В настройках создание связи — `POST /settings/relations` (`from_entity_ref`, `relation_type`, `to_entity_ref`, `position`, `attributes`); типы связей создаются/редактируются/удаляются формами `POST /settings/relation-types`, `/settings/relation-types/{id}/edit`, `/settings/relation-types/{id}/delete`.

Карточка исполнителя: `POST /entity/{id}/artist-members` (HTMX-партиал со списком участников из MusicBrainz или Discogs с чекбоксами и пометкой «уже в базе»; форма с выбором провайдера, по умолчанию MusicBrainz, и кнопкой «Найти и загрузить состав группы»), `POST /entity/{id}/load-members` (выбранные `selected` вида `provider|external_id|person|` → фоновое задание `load_members`: персоны создаются или переиспользуются по MusicBrainz/Discogs ID, добавляются связи `member_of` с ролями/годами; HTMX-партиал со статусом задания). Также `POST /entity/{id}/artist-releases` (форма с выбором провайдера рядом с кнопкой «Найти и загрузить альбомы и песни»: MusicBrainz по умолчанию, Deezer, Apple Music, Discogs; HTMX-партиал со списком альбомов с чекбоксами), `POST /entity/{id}/load-releases` (выбранные `selected` → фоновое задание `import_batch`: альбомы со всеми треками; HTMX-партиал со статусом задания). Статус задания для HTMX-опроса: `GET /jobs/{id}/status` (партиал `job_status`: при `queued`/`running` содержит `hx-get` каждые 2 с, после завершения — ссылки на созданные сущности).

Веб-формы экспорта/импорта БД: `GET /settings/database/export` (скачивание файла) и `POST /settings/database/import` (`multipart/form-data`, поле `file`; при успехе — `303 /settings/database?notice=...`, при ошибке — `303 /settings/database?error=...`).

Веб-формы постеров: `GET /settings/posters/export?from_id=&to_id=` (скачивание ZIP; ошибки диапазона — `303 /settings/posters?error=...`), `POST /settings/posters/import` (`multipart/form-data`: `file`, необязательный `replace=1`; успех/ошибка — редирект `303` на `/settings/posters` с `notice`/`error`), `POST /settings/posters/reload` (`limit` 1..1000 → задание `reload_posters`), `POST /settings/posters/enrich` (`scope=posters`, `limit` 1..200, `retry_failed=1` → задание `refresh_missing`, редирект на `/jobs`). Похожие формы `POST /settings/relations/enrich` и `POST /settings/tags/enrich` создают задание `refresh_missing` с `scope=relations` и `scope=tags` соответственно.

Административная переиндексация: `POST /admin/reindex`.
