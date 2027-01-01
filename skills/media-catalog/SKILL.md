---
name: media-catalog
description: Наполнение и ведение локального медиакаталога DWMB lite через REST API: разбор списков фильмов, сериалов, аниме, клипов, книг, музыки, коллекций; подбор у провайдеров, dry-run, пакетный импорт, обогащение, загрузка эпизодов и состава групп, поиск и замена обложек у провайдеров, поиск и привязка коллекций к существующим записям, правка связей и типов связей; лимиты партий и уточнение неоднозначностей
---

# Наполнение медиакаталога DWMB lite

Скилл для ИИ-агента OpenCode: как добавлять и обновлять медиапроизведения в локальной базе DWMB lite **только через REST API**.

Базовый URL по умолчанию: `http://127.0.0.1:8000` (`DWMB_ORIGIN`), REST API — `$DWMB_ORIGIN/api/v1` (`DWMB_API`). Авторизации нет. Если API недоступен — сообщить пользователю и предложить `docker compose up -d --build` (см. `docs/06-operations.md`), не пытаться обходить его.

## Жёсткие правила

1. **Только REST API.** Никогда не подключаться к PostgreSQL и не писать в БД напрямую, не вызывать внешние API провайдеров (TMDB, Open Library, MusicBrainz, iTunes и т. д.) напрямую из командной строки/скриптов — всё делается через эндпоинты `/providers/*`, `/import/*`, `/search`, `/entities/*`, `/relations/*`. Связи и их атрибуты правятся через `PATCH /relations/{id}` (или в веб-настройках `/settings/relations`); типы связей (подписи, иерархия, допустимые шаблоны) — через `/relation-types` (`POST`/`PATCH`/`DELETE`) или `/settings/relation-types`; состав коллекции — через `POST /entities/{id}/relations` (`contains`) и `DELETE /relations/{id}`.
2. **Сначала проверить, потом создавать.** Перед созданием искать существующее через `/search` (включая альтернативные названия и внешние ID через импорт); при совпадении — обновлять/обогащать, а не плодить дубль.
3. **Неоднозначность — вопрос пользователю.** Если у названия несколько равноправных кандидатов, не совпадает год/категория или есть сомнения (ремейк, омоним, другое издание) — задать вопрос с вариантами (название, год, провайдер, ID, оценка сходства), не выбирать молча.
4. **Dry-run перед пакетом.** Для партий больше 3–5 названий сначала `dry_run: true`, показать пользователю план (create/update, годы, предупреждения) и выполнить импорт после подтверждения (если пользователь заранее явно не попросил «импортировать без вопросов»).
5. **Не перезаписывать ручные данные.** По умолчанию `mode: "fill_empty"`. `mode: "overwrite"` и `mode: "replace"` — только по явной просьбе пользователя. `replace` (исправление ошибочной записи с `entity_id`) полностью заменяет название, категорию, внешние ID, обложку, описание/годы/`meta`, managed- и несовместимые связи и `source_records`; конфликт внешнего ID с другой сущностью (`409`) данные не меняет — сначала нужно объединить/исправить владельца. Если меняется категория, передавайте её явно или полагайтесь на правило «явная категория → текущая при совпадении шаблона → категория по умолчанию для шаблона».
6. **Аниме — отдельные категории.** Для аниме указывать `anime-film` / `anime-series`; не импортировать аниме как `film`/`series`. Мультфильмы — `cartoon`/`cartoon-series`.
7. **Музыка:** по умолчанию добавлять только явно перечисленные альбомы. Полная дискография исполнителя — только по явной команде. Треки одного альбома берутся из него; плоский список треков (100–200) группировать по альбомам/исполнителям. В веб-карточке исполнителя есть кнопка «Найти и загрузить альбомы и песни» с выбором провайдера рядом (**MusicBrainz по умолчанию**, также Deezer, Apple Music/iTunes, Discogs при заданном `DISCOGS_TOKEN`) и интерактивным выбором альбомов чекбоксами; агент через REST делает то же через `POST /providers/search` с `category: "album"`, `provider` (musicbrainz/deezer/itunes/discogs) и `query: "<исполнитель> <альбом>"`. Обложка песни без собственной картинки берётся у альбома (включая локальный файл), при отсутствии/404 фолбэки/провайдеры Deezer/Apple Music сохраняют локальный файл и рабочий `poster_url`; состав группы приходит из MusicBrainz `member of band` (по умолчанию) или Discogs `members[]` (при токене) в связях `member_of` (artist → person). В веб-карточке исполнителя есть кнопка «Найти и загрузить состав группы» с выбором провайдера и выбором участников чекбоксами → задание `load_members`, существующие персоны переиспользуются; при пересканировании провайдер (включая Deezer/Apple Music/Discogs) выбирается в форме.
8. **Коллекции TMDB** (внутренний slug/шаблон `franchise`, отображается как «Коллекция»). Для новой коллекции использовать категорию `franchise`: `POST /providers/search` с `category: "franchise"` (или `template: "franchise"`) возвращает кандидатов `external_id: "collection:{id}"`; импорт `{"provider": "tmdb", "external_id": "collection:{id}", "category": "franchise", "template": "franchise"}` создаёт коллекцию с описанием/обложкой и связями `contains` на части (части без названия/даты выпуска отбрасываются, позиции перенумеровываются; части создаются/обновляются вместе с постерами). Повторный импорт не дублирует. Для **существующей записи** (фильм/сериал/клип/коллекция), которую нужно привязать к коллекции, используйте `POST /entities/{id}/collections/search` (`{"query": "...", "limit": 10}`; по умолчанию запрос — название, кандидаты помечают `existing_entity_id`, `in_collection`, `recommended`, `match_score` и учитывают кэшированный `belongs_to_collection`) → `POST /entities/{id}/collections/apply` (`{"provider": "tmdb", "external_id": "collection:{id}", "download_media": true}`): коллекция и части создаются/обновляются без дублей, существующие сущности переиспользуются по `tmdb movie:{id}` или названию/году, текущая запись связывается `contains`; если её нет в `parts` TMDB (например, сериал — коллекции TMDB состоят из фильмов), связь создаётся вручную (`report.attached_manually=true`). Повторное сохранение идемпотентно. Состав можно дополнить существующей сущностью (`POST /entities/{id}/relations` с `relation_type: "contains"` и `to_entity_id`) или убрать лишнее (`DELETE /relations/{relation_id}`) — не создавать несуществующие части. В карточке состав по умолчанию сортируется по дате выхода (полная дата, год — начало года, без даты — в конце); пользовательский порядок просмотра хранится в `entity_relations.watch_position` и меняется через `PUT /entities/{collection_id}/composition/order` (`{"relation_ids": [...]}` — ровно все связи `contains` коллекции в новом порядке; веб-кнопка «Отредактировать порядок просмотра» с drag-and-drop/стрелками). Новая связь коллекции при сохранённом порядке добавляется в конец. Массовая проверка и поиск коллекций — `POST /admin/collections/check` (`{"limit": 25, "retry_failed": false}` → задание `check_collections`): коллекции TMDB обходятся не чаще одного раза (попытки в `enrichment_attempts`), затем локально добавляются недостающие `contains`, а для фильмов с `tmdb movie:{id}` без локального совпадения коллекция ищется в TMDB (кэшированный `belongs_to_collection` или `GET /movie/{id}`), сохраняется и связывается; запросы последовательные с паузой и cooldown 5 минут, ошибки повторяются автоматически, `retry_failed=true` повторяет обработанные. Прогресс долгого задания виден в `result`/`updated_at`. Кандидаты `/providers/search`, `/import/resolve` и `/entities/{id}/rescan/search` содержат `source_url` — ссылку на исходную карточку у провайдера.
9. **Обложки персон и частей** (TMDB `profile_path` у режиссёров/актёров, постеры фильмов коллекции) скачиваются локально автоматически при `download_media: true`; отдельной загрузки не требуют. Клипы (`category: "clip"` — «Видео-Клип», `"amv"` — «AMV», `"cartoon-clip"` — «Мульт-Клип»; шаблон у всех `clip`) импортируются через провайдер `itunes` (`clip:{trackId}`): обложка, жанр, дата, длительность, `preview_url` (хранится в `meta`, в веб-карточке не выводится) и связь `performed_by` с исполнителем (существующий исполнитель переиспользуется). Описание клипа редактируется inline в карточке (`POST /entity/{id}/description`). Для замены существующей обложки на другой вариант от того же или другого провайдера используйте `POST /entities/{id}/covers/search` → `POST /entities/{id}/covers/apply`; не передавайте в `apply` произвольные URL — сервер перепроверяет `image_url` по свежему списку обложек выбранных провайдера, внешнего ID и шаблона.
10. **Сезоны и эпизоды сериалов — по запросу.** Не загружать эпизоды автоматически при импорте сериала; только если пользователь попросил (или это нужно для его задачи). По умолчанию сначала загружать сезоны (`/providers/load-seasons/async`), затем эпизоды в карточке сезона (`/providers/load-episodes/async` с `entity_id` сезона); допустим и совместный режим `load-episodes`. Создаются/переиспользуются отдельные сущности сезонов (`season`/`anime-season`) с иерархией `series → season → episode` и собственными кредитами; при добавлении TMDB-сезона автоматически находится/создаётся материнский сериал; сезоны не добавляются в коллекции.
11. **Внешние рейтинги ≠ оценка пользователя.** OMDb/TMDB идут в `meta` (`ratings`, `imdb_rating`); пользовательская оценка (`PUT /entities/{id}/rating`) ставится только по просьбе пользователя.
12. **Отчитываться фактами.** В конце — что создано/обновлено/пропущено, ID сущностей, предупреждения и ошибки; не выдумывать результаты, брать из `report`/`result` API.
13. **Сетевые ошибки и лимиты.** Провайдеры сами повторяют запросы (до 5 попыток, backoff, `Retry-After`). Если в ответе всё же `429`/таймаут/сетевая ошибка — не зацикливать вызовы, уменьшить партию, сообщить пользователю и проверить `/settings/providers` / `GOOGLE_BOOKS_API_KEY` (после правки `.env` нужен `docker compose up -d --build`).

## Лимиты партий

| Операция | Эндпоинт | Лимит |
|---|---|---|
| Подбор названий (`resolve`) | `POST /import/resolve` | 100 строк за вызов, ничего не пишет |
| Синхронный импорт | `POST /import/batch` | 100 записей; для больших партий — `POST /import/batch/async` |
| Фоновый импорт | `POST /import/batch/async` | 100 записей на задание (дробить на задания) |
| Обогащение | `POST /providers/enrich` | 200 записей на задание |
| Поиск у провайдеров | `POST /providers/search` | `limit` 1..50 |
| Пересканирование сущности | `POST /entities/{id}/rescan/search` | `limit` 1..50; ничего не пишет, помечает `new`/`current`/`conflict` |
| Поиск и замена обложки | `POST /entities/{id}/covers/search`, `/covers/apply` | поиск: `limit` 1..100; применение только URL из свежего списка выбранного провайдера/внешнего ID |
| Загрузка сезонов | `POST /providers/load-seasons/async` | список сезонов до 50; создаёт карточки сезонов |
| Загрузка эпизодов | `POST /providers/load-episodes/async` | список сезонов до 50; создаёт сезоны при необходимости |
| Коллекция (TMDB-коллекция) | `POST /providers/apply` | одна коллекция за вызов; части создаются/обновляются автоматически, пустые заглушки отбрасываются |
| Поиск/привязка коллекции к существующей записи | `POST /entities/{id}/collections/search`, `/collections/apply` | поиск: `limit` 1..50; сохранение без дублей и с привязкой существующих частей/текущей записи |
| Проверка и поиск коллекций | `POST /admin/collections/check` | задание `check_collections`: `limit` 1..200 записей, `retry_failed`; коллекции обходятся не чаще раза без флажка, фильмы дополнительно проверяются в TMDB |
| Клип (iTunes) | `POST /providers/apply` | один клип за вызов (`clip:{trackId}`) |
| Выбранные альбомы (веб-карточка исполнителя) | «Найти и загрузить альбомы и песни» | до 100 альбомов за задание (каждый с треками) |
| Выбранные участники группы (веб-карточка исполнителя) | «Найти и загрузить состав группы» (`/load-members` → `load_members`) | до 100 участников за задание |
| Типы связей | `/api/v1/relation-types` | CRUD пользовательских типов; системные типы не удаляются, сужение правил при существующих рёбрах → 409 |

Практические размеры партий с учётом rate limit провайдеров:

- **TMDB** (видео): 30–50 названий в пакете без спешки.
- **Книги** (Open Library + Google Books): 30–50 названий; Open Library ограничен ~4 запроса/с, Google Books без ключа может отдавать 429 — дробить и проверять `errors`.
- **MusicBrainz**: ~1 запрос/с; 10–20 альбомов на партию; один альбом = поиск + загрузка релиза + возможные исполнители/треки, поэтому не запускать несколько музыкальных импортов параллельно.
- **Пилот:** 20–30 видео/книг, 5–10 альбомов. Рабочая партия: 30–50 записей.
- **API-создание вручную** (`POST /entities`): до 100 записей за раз.

## Проверка готовности

```bash
DWMB_ORIGIN="${DWMB_ORIGIN:-http://127.0.0.1:8000}"
DWMB_API="$DWMB_ORIGIN/api/v1"
curl -sS "$DWMB_ORIGIN/healthz"
curl -sS "$DWMB_API/providers" | python -m json.tool
```

В `/providers` смотреть `configured`:

- `tmdb` — нужен `TMDB_API_KEY` (видео/аниме/эпизоды). `itunes`/Apple Music без ключа поддерживает исполнителей, альбомы, песни и клипы; `musicbrainz` — исполнителей/альбомы/песни и состав групп (по умолчанию для музыки; если контейнеры не видят MusicBrainz по SNI, провайдер уже использует SNI `api.musicbrainz.org`); `deezer` — исполнителей/альбомы/треки без ключа; `discogs` — состав групп, релизы и треклисты, нужен `DISCOGS_TOKEN` (без токена опция не настроена);
- `openlibrary` — работает без ключа; `googlebooks` — желателен `GOOGLE_BOOKS_API_KEY`;
- `musicbrainz` — работает без ключа, важен `MUSICBRAINZ_USER_AGENT` (исполнители, состав групп, альбомы, песни);
- `itunes` — работает без ключа (музыкальные клипы);
- `deezer` — публичный API без ключа (исполнители/альбомы/треки, портреты и фолбэк обложек альбомов/песен; плюс iTunes-фолбэк);
- `omdb` — опционально, `OMDB_API_KEY` (внешние рейтинги).

Если ключ не задан — сказать пользователю, какой параметр добавить в `.env` (и что после правки `.env` нужна пересборка `docker compose up -d --build`), и продолжить с доступными провайдерами (например, книги без Google Books). Статус ключей и провайдеров в вебе — `/settings/providers`.

## Категории

Системные slug: `film`, `series`, `cartoon`, `cartoon-series`, `anime-film`, `anime-series`, `season` («Сезон»), `anime-season` («Сезон аниме»), `episode`, `clip` («Видео-Клип»), `amv` («AMV»), `cartoon-clip` («Мульт-Клип»), `book`, `textbook`, `audiobook`, `artist`, `album`, `song`, `person`, `franchise` (отображается как «Коллекция»; разделы — «Фильмы и клипы», «Книги», «Музыка», «Люди», «Коллекции», «Другое»). Полный список с ID и разделами — `GET /categories`.

Правила выбора:

- «фильм» → `film`; «мультфильм» → `cartoon`; «аниме-фильм» → `anime-film`; «сериал» → `series`; «мультсериал» → `cartoon-series`; «аниме-сериал» → `anime-series`; «сезон» → `season`; «сезон аниме» → `anime-season`;
- «видеоклип», «музыкальный клип», «клип» → `clip` («Видео-Клип», провайдер `itunes`, `clip:{trackId}`); «AMV» → `amv`; «мульт-клип», «мультклип» → `cartoon-clip` (обе также шаблон `clip`, можно импортировать через iTunes);
- «коллекция», «франшиза», «трилогия» (например, «Моана. Коллекция») → `franchise` (внутренний slug; в UI — «Коллекция», источник TMDB `collection:{id}`);
- «книга» → `book`; «учебник» → `textbook`; «аудиокнига» → `audiobook` (создаётся как вариант книги через `variant_of`; для неё провайдер книг не подходит напрямую — сначала книга, затем аудиокнига вручную/через API);
- исполнитель → `artist`, альбом → `album`, песня → `song`, участник группы → `person` (связь `member_of` от `artist`).

## Сценарий 1. Импорт списка названий (видео, книги, музыка)

Пользователь дал список названий (файл/текст): «Начало (2010), Довод, ...».

### Шаг 1. Разбор и классификация

Разобрать строки: название, год (если есть), категория (если следует из формулировки; иначе определить по типу списка — фильмы/книги/альбомы). Уточнить у пользователя, если тип списка неясен (например, «Дюна» может быть фильмом или книгой).

### Шаг 2. Подбор у провайдеров (ничего не пишет)

```bash
curl -sS -X POST "$DWMB_API/import/resolve" \
  -H 'Content-Type: application/json' \
  -d '{
    "provider": "tmdb",
    "items": [
      {"title": "Начало", "year": 2010, "category": "film"},
      {"title": "Довод", "year": 2020, "category": "film"},
      {"title": "Атака титанов", "year": 2013, "category": "anime-series"}
    ]
  }'
```

`provider` можно не указывать — опрашиваются провайдеры шаблона категории (для книг — Open Library и Google Books). Для каждого элемента ответ содержит `candidates` (provider, external_id, title, subtitle, year, image_url, score), `suggested` и `errors`.

### Шаг 3. Выбор кандидатов и вопросы

- Один явный кандидат (название и год совпадают, категория очевидна) → берём `provider` + `external_id`.
- Несколько близких кандидатов, расхождение года > 1, ремейки/экранизации с одинаковым названием, сериал vs фильм, аниме vs мультсериал → **спросить пользователя**, перечислив кандидатов с годами и подзаголовками (автор/исполнитель/тип). Не угадывать.
- `candidates` пуст или `errors` (провайдер не настроен) → сообщить, предложить уточнить название/год или создать сущность вручную через `POST /entities` с предупреждением о дубле.

### Шаг 4. Dry-run

```bash
curl -sS -X POST "$DWMB_API/import/batch" \
  -H 'Content-Type: application/json' \
  -d '{
    "items": [
      {"provider": "tmdb", "external_id": "movie:27205", "category": "film"},
      {"provider": "tmdb", "external_id": "tv:1396", "category": "series"}
    ],
    "mode": "fill_empty",
    "download_media": true,
    "dry_run": true
  }'
```

Ответ — план: для каждого элемента `action` (`create`/`update`), `existing_entity_id`, `title`, `template`, `year`, `external_ids`, `relations`, `related_by_template`, предупреждения. Показать пользователю сводку (сколько создать/обновить, какие связи и люди будут созданы, есть ли обновления существующих). Если элемент уже есть в базе (`action: "update"`) — это нормально (идемпотентность), уточнять не нужно, если только пользователь не просил не трогать существующие.

### Шаг 5. Импорт

До 100 записей — синхронно (можно долго, таймаут клиента держать достаточным):

```bash
curl -sS -X POST "$DWMB_API/import/batch" \
  -H 'Content-Type: application/json' \
  -d '{"items": [...], "mode": "fill_empty", "download_media": true, "dry_run": false}'
```

Большие партии (или когда синхронный запрос может истечь по таймауту) — асинхронно:

```bash
curl -sS -X POST "$DWMB_API/import/batch/async" -H 'Content-Type: application/json' -d '{...}'
# → JobRead {"id": 12, "status": "queued", ...}
curl -sS "$DWMB_API/jobs/12"
```

Worker выполняет задания независимо; опрашивать `GET /jobs/{id}` до `succeeded`/`failed` (с паузой 2–5 с). Если `failed` — прочитать `error`, сообщить пользователю. Для партии > 100 записей разбить на несколько заданий (или синхронных вызовов) по 100 и запускать последовательно для музыкальных партий (MusicBrainz).

Пример элемента для книги:

```json
{"provider": "openlibrary", "external_id": "OL123W", "category": "book"}
```

Для книги можно сначала применить Open Library, затем обогатить из Google Books (страницы, ISBN, издательство) заданием `enrich_batch`:

```bash
curl -sS -X POST "$DWMB_API/providers/enrich" -H 'Content-Type: application/json' \
  -d '{"items": [{"entity_id": 45, "provider": "googlebooks", "query": "Название Автор"}], "mode": "fill_empty", "download_media": true}'
```

(элемент `enrich` может содержать `entity_id`, `provider`, `external_id`, `query`; до 200 элементов).

Для альбома MusicBrainz:

```json
{"provider": "musicbrainz", "external_id": "<release MBID из /providers/search>", "category": "album"}
```

После импорта каждого альбома отчёт содержит `relations_created` (треки, исполнители) и `related_entities_created`. Повторный импорт другого релиза того же трека переиспользует существующую песню (новое ребро `contains` с номерами диска/трека).

### Шаг 6. Отчёт

Из ответа `import_batch` (или `job.result`) взять: `total`, `created`, `updated`, `failed`, `items[].entity_id`, `warnings`, `errors`. Показать пользователю: сколько создано/обновлено/ошибок, ссылки/ID созданных сущностей, предупреждения (`relations_invalid`, `media_action: "failed"`, отсутствие обложки и т. п.). Не скрывать `errors`.

## Сценарий 2. Добавление одного произведения

1. `POST /providers/search` с `query`, `category` (или `template`), `provider` (необязательно) → кандидаты.
   ```bash
   curl -sS -X POST "$DWMB_API/providers/search" -H 'Content-Type: application/json' \
     -d '{"query": "Довод", "category": "film", "provider": "tmdb"}'
   ```
2. При неоднозначности — вопрос пользователю.
3. `POST /providers/apply`:
   ```bash
   curl -sS -X POST "$DWMB_API/providers/apply" -H 'Content-Type: application/json' \
     -d '{"provider": "tmdb", "external_id": "movie:577922", "category": "film", "mode": "fill_empty", "download_media": true}'
   ```
   Если произведение уже есть в базе — передать `entity_id` (обновление существующей) вместо `category`. Ответ: `entity` (полная карточка с ID) и `report`.
4. Показать пользователю `entity.id`, название, год, созданных людей/связи, статус обложки (`media_action`).

## Сценарий 3. Обогащение существующих записей

Когда у сущностей пустые поля (описание, жанры, ключевые слова, обложка, люди) или пользователь просит дополнить:

1. Найти сущности: `GET /search?q=...` или `GET /entities/{id}`.
2. Отправить задание `POST /providers/enrich`:
   ```json
   {"items": [{"entity_id": 10}, {"entity_id": 11, "provider": "googlebooks"}], "mode": "fill_empty", "download_media": true}
   ```
   Для элементов без `external_id` провайдер ищет по названию; при неоднозначном поиске сервис берёт лучшее совпадение — для важных записей лучше заранее указать `provider`, `external_id` (из `/providers/search`). Если сомневаетесь — сначала `POST /providers/search` и подтверждение пользователя.
3. Дождаться завершения задания, отчитаться `succeeded`/`failed` и `reports`/`errors` из `job.result`.

`mode: "overwrite"` — только по явной просьбе. `fill_empty` защищает ручные значения.

## Сценарий 4. Ручное создание и правка

Если провайдер не нашёл произведение, а пользователь просит добавить вручную:

```bash
curl -sS -X POST "$DWMB_API/entities" -H 'Content-Type: application/json' -d '{
  "category": "book",
  "title": "Название",
  "year": 2020,
  "description": "...",
  "meta": {"genres": ["Фантастика"], "keywords": ["космос", "будущее"]},
  "titles": [{"title": "Original Title", "language_code": "en", "title_type": "original"}]
}'
```

- Жанры и ключевые слова хранятся в `meta.genres` и `meta.keywords` как массивы строк (в веб-форме вводятся через запятую); провайдеры заполняют их при импорте и обогащении, поиск учитывает значения `meta`. Отдельной фильтрации по ключевым словам нет — для подбора использовать `meta.genres`/полнотекстовый поиск. Массово дозаполнить жанры и ключевые слова у существующих сущностей можно фоновым заданием через `POST /admin/refresh-missing` `{"scope": "tags", "limit": 25, "retry_failed": false}` (в вебе — `/settings/tags`); заполняются только пустые поля, повторный запуск продолжает с ещё не проверенных записей.

- `409 possible_duplicate` — показать `candidates` пользователю; при подтверждении «это другое произведение» повторить с `"force": true`; если это дубль — обновить существующую сущность (`PATCH /entities/{id}`) или объединить (`POST /entities/merge`).
- `409 conflict` по внешнему ID — ID уже привязан к другой сущности: не создавать дубль, сообщить пользователю и при подтверждении объединить дубли.
- Аудиокнига: создать сущность категории `audiobook` (или при импорте/вручную), связать с книгой `POST /entities/{id}/relations` `{"relation_type": "variant_of", "to_entity_id": <book_id>}`, диктора — `narrated_by` со связью на персону. Описание можно не заполнять — карточка возьмёт его у книги.
- Пересканирование по ID/ссылке: `POST /entities/{id}/rescan/search` принимает `reference` (URL или внешний ID провайдера, приоритетнее `query`) наряду с `query`/`provider`/`category`; в веб-панели «Пересканировать» есть поле «Или ссылка / ID провайдера».
- Импорт по ID/ссылке: в веб-интерфейсе `/import` раздел «Импорт по ID или ссылке» (`POST /import/by-id`, поля `reference`, `provider`, `category_id`, `mode`, `download_media`, `dry_run`) принимает ссылки TMDB/AniList/Open Library/Google Books/MusicBrainz/iTunes и ID (`tmdb tv:57406`, `anilist:2205` и т. п.), если поиск по названию не находит запись.
- Добавление источника без изменения карточки: в веб-интерфейсе импорта/обогащения кнопка «Добавить источник» (`POST /import/add-source` или `/entity/{id}/enrich/add-source` с `provider`, `external_id`, `url`, `entity_ref` — `#ID` или название) дописывает только внешний ID; повтор идемпотентен.
- Связи: `POST /entities/{id}/relations` с `relation_type` из `GET /relation-types` (`contains` для коллекций/сезонов/альбомов, `member_of` artist → person с `roles`/`begin`/`end`/`ended`, `adaptation_of`, `follows`, `spin_off_of`, `starring` с `attributes.character`, `performed_by`, `authored_by`, `directed_by`, `written_by`). Недопустимая пара шаблонов → 422. Правка связи: `PATCH /relations/{relation_id}` `{"position": 5, "attributes": {"roles": ["lead vocals"]}}` (`position: null`/`attributes: {}` очищают; 404 если нет), удаление — `DELETE /relations/{relation_id}`; в вебе — `/settings/relations`.
- Типы связей: `GET /relation-types` возвращает `id`, `code`, подписи, `hierarchical`, `allowed_from`, `allowed_to`, `allowed_pairs`, `description`, `sort_order`, `is_system`, `relations_count`. Если существующих типов не хватает для сочетания шаблонов, создать пользовательский: `POST /relation-types` `{"code": "remade_by", "forward_label": "является ремейком", "reverse_label": "имеет ремейк", "allowed_from": ["movie"], "allowed_to": ["movie"], "description": "..."}`; изменить — `PATCH /relation-types/{id}` (нельзя сузить правила, если уже есть несовместимые рёбра — 409), удалить неиспользуемый пользовательский — `DELETE /relation-types/{id}`. В вебе — `/settings/relation-types`. Описание сущности можно править inline в карточке (`POST /entity/{id}/description`, поле `description`).
- Списки: `GET /lists/{ref}` (`ref` — id, slug или системный код) поддерживает `sort` (`dated_desc` по умолчанию, `dated_asc`, `title_asc`/`title_desc` и псевдоним `title`, `rating_desc`/`rating_asc`, `category_asc`/`category_desc`, `year_desc`/`year_asc`, `to_download_desc`/`to_download_asc`, `downloaded_desc`/`downloaded_asc`) и выборки `title`, `rating` (повтор или через запятую; `1..10`, `none`), `category` (slug, повтор или через запятую), `year_from`/`year_to`, `dated_from`/`dated_to`, `to_download`, `downloaded` (`true`/`false`); в ответе `entity_count` — всего, `filtered_count` — найдено. Добавление: `POST /lists/{id}/items` (`entity_id`, дата членства `dated_at` YYYY-MM-DD). Флаги записи «Скачать»/«Скачано» и дата обновляются через `PATCH /lists/{id}/items/{entity_id}` (`{"dated_at": "...", "to_download": true, "downloaded": false}` — передаются только изменяемые поля; `to_download`/`downloaded` по умолчанию `false`). Пользовательские списки — `POST /lists`.
- Оценка: `PUT /entities/{id}/rating` `{"score": 1..10}` — только по просьбе пользователя.
- Рецензия: `POST /entities/{id}/reviews` (`body` обязателен, `is_spoiler`, `source`, `author`, `url`, `normalized_score`, `published_at`).

## Сценарий 5. Сезоны и эпизоды сериала

Сезоны и эпизоды загружаются только по запросу пользователя:

1. Найти сериал (`GET /search?q=...`), убедиться, что у него есть внешний ID TMDB (`GET /entities/{id}`, `external_ids` с `provider: "tmdb"` и `external_id: "tv:..."`). Если сериал создан вручную без TMDB — предложить импортировать/обновить из TMDB по кандидату.
2. Сначала загрузить сезоны:
   ```bash
   curl -sS -X POST "$DWMB_API/providers/load-seasons/async" -H 'Content-Type: application/json' \
     -d '{"entity_id": 5, "season_numbers": [1, 2], "download_media": false}'
   ```
   Без `season_numbers` берутся все обычные сезоны из `/tv/{id}.seasons` (не более 30). Создаются/переиспользуются карточки сезонов (`season` или `anime-season` для аниме-сериалов) с описанием, постером, датой, кредитами `directed_by`/`written_by`/`starring` и связью `series → season`. При применении отдельного TMDB-сезона (`season:{tv}:{n}`) материнский сериал создаётся/находится автоматически.
3. Затем загрузить эпизоды из карточки нужного сезона (передав `entity_id` сезона; номер определяется по `meta.season_number` или `tmdb season:{tv}:{n}`):
   ```bash
   curl -sS -X POST "$DWMB_API/providers/load-episodes/async" -H 'Content-Type: application/json' \
     -d '{"entity_id": 42, "download_media": false}'
   ```
   Допустим второй режим — `POST /providers/load-episodes/async` с `entity_id` сериала и `season_numbers`: сразу создаются сезоны и эпизоды; в карточке сериала они показываются под спойлерами сезонов. Синхронные варианты — `POST /providers/load-seasons` и `/providers/load-episodes`.
4. Дождаться задания, отчитаться: `seasons_created`, `seasons_existing`, `created`, `existing`, `failed`, `warnings`. Эпизоды — отдельные сущности `episode`; связи `series → season → episode`, дублирующие прямые `series → episode` убираются; в карточке сезона — его эпизоды, в карточке сериала — сезоны под спойлерами.

## Сценарий 6. Музыка: исполнитель, альбомы, треки

1. Найти исполнителя:
   ```bash
   curl -sS -X POST "$DWMB_API/providers/search" -H 'Content-Type: application/json' \
     -d '{"query": "Кино", "category": "artist", "provider": "musicbrainz"}'
   ```
   При неоднозначности (омонимы, несколько исполнителей с одинаковым именем) — спросить пользователя, показав `subtitle` (тип/страна/уточнение).
2. Импортировать исполнителя: `POST /providers/apply` `{"provider":"musicbrainz","external_id":"<artist MBID>","category":"artist"}`.
3. Для каждого **явно указанного** альбома: `/providers/search` с `{"query": "Кино Группа крови", "category": "album", "provider": "musicbrainz"}`, выбрать релиз (студийный альбом, а не сборник/переиздание; при сомнении — спросить), затем `POST /providers/apply` `{"provider":"musicbrainz","external_id":"<release MBID>","category":"album"}` (или пакетом через `import/batch`). Дождаться/учесть rate limit MusicBrainz (не запускать параллельные музыкальные импорты; между вызовами сервис сам выдерживает ~1 с).
4. Проверить результат: `GET /entities/{album_id}` — треки в `relations` (`contains` с `disc_number`, `track_number`), исполнитель в `performed_by`. На карточке исполнителя альбомы показываются спойлерами с треками.
5. Полная дискография — только по явной команде пользователя («добавь всю дискографию X»): для каждого студийного альбома выполнить шаги 3–4 партиями 10–20 альбомов; сборники/синглы/концертники не добавлять без запроса. В веб-интерфейсе для этого есть кнопка «Найти и загрузить альбомы и песни» с выбором провайдера рядом (MusicBrainz по умолчанию, Deezer, Apple Music, Discogs) в карточке исполнителя: список альбомов с чекбоксами и фоновый импорт выбранных с треками (до 100 за задание). Там же кнопка «Найти и загрузить состав группы» с выбором провайдера (MusicBrainz по умолчанию, Discogs) для выборочной загрузки участников (`member_of`). В REST для Discogs укажите `provider: "discogs"` (нужен `DISCOGS_TOKEN`), для Apple Music — `provider: "itunes"`, для Deezer — `provider: "deezer"`.
6. Обложки: если Cover Art Archive вернул 404/ошибку, сервис сам ищет обложку в Deezer, затем в iTunes и сохраняет её локально; при необходимости дозаполнить старую запись — `ensure_music_cover` в сервисе обогащения. В UI битые внешние обложки заменяются заглушкой.

## Сценарий 6а. Коллекция (TMDB)

1. Найти коллекцию:
   ```bash
   curl -sS -X POST "$DWMB_API/providers/search" -H 'Content-Type: application/json' \
     -d '{"query": "Властелин колец", "category": "franchise", "provider": "tmdb"}'
   ```
   Кандидат: `provider: "tmdb"`, `external_id: "collection:{id}"`, название, `image_url`, `template: "franchise"`. Если коллекций несколько — уточнить у пользователя.
2. Импортировать (dry-run и пакет — как в сценарии 1; в элементе пакета можно указать `"template": "franchise"`):
   ```bash
   curl -sS -X POST "$DWMB_API/providers/apply" -H 'Content-Type: application/json' \
     -d '{"provider": "tmdb", "external_id": "collection:{id}", "category": "franchise", "template": "franchise", "mode": "fill_empty", "download_media": true}'
   ```
3. В отчёте/ответе: `entity` коллекции с описанием и обложкой, `related_entities_created`/`relations_created` — части состава (`contains`, `position`), обложки частей скачиваются локально. Пустые заглушки без названия/даты выпуска (например, анонсированная «Моана 3») отбрасываются, позиции перенумеровываются; повторный импорт обновляет коллекцию и переиспользует части.
4. Если коллекция нужна для уже существующей записи (а не импортируется с нуля): `POST /entities/{id}/collections/search` → выбрать `collection:{id}` (при нескольких равноправных — спросить пользователя, показав название, `match_score`, `existing_entity_id`/`in_collection`) → `POST /entities/{id}/collections/apply` с `external_id` и `download_media: true`. В ответе `report`: `collection_created`, `linked_current`, `related_entities_created`, `relations_created`, `relations_existing`, `warnings`; коллекция и части не дублируются, текущая запись входит в состав, если совпадает с частью по `tmdb movie:{id}` или названию/году. Если `linked_current=false` — сообщить пользователю, что запись не входит в выбранную коллекцию (коллекция при этом сохранена).
5. Проверка и поиск коллекций: `POST /admin/collections/check` с `{"limit": 25}` → дождаться/сообщить задание `check_collections` (прогресс — в `result`/`updated_at`); в результате смотреть `processed`, `succeeded`, `unmatched`, `failed`, `remaining`, `linked_relations`, `collections_processed`, `collections_created`, `collections_skipped`, `warnings`. Повторные запуски не обходят уже проверенные коллекции и записи; для повторного обхода — `retry_failed: true`. В веб-интерфейсе это кнопка «Найти коллекцию» в карточке и страница `/settings/collections`.
6. Если в составе не хватает существующей сущности — добавить связь `contains` с её `to_entity_id` (`POST /entities/{collection_id}/relations`), лишнее/несуществующее — удалить (`DELETE /relations/{relation_id}`); в веб-карточке коллекции для этого есть inline-форма «Добавить в коллекцию» и кнопки удаления. Не создавать «несуществующие» части вроде «Моана 3» вручную.

## Сценарий 6б. Клип (iTunes)

1. Поиск: `POST /providers/search` `{"query": "Не сейчас Lumen", "category": "clip", "provider": "itunes"}` → кандидаты `external_id: "clip:{trackId}"`, `subtitle` — исполнитель, `image_url` — обложка. При неоднозначности (несколько версий/клипов) — спросить.
2. Импорт: `POST /providers/apply` `{"provider": "itunes", "external_id": "clip:{trackId}", "category": "clip", "mode": "fill_empty", "download_media": true}`. Создаётся сущность `clip` (`genres`, `release_date`, `duration_seconds`, `preview_url` в `meta`, локальная обложка) и связь `performed_by` с исполнителем — существующий `artist` с тем же названием переиспользуется (дубль не создаётся), при отсутствии обложки исполнителя ищется портрет в Deezer.
3. Проверить: `GET /entities/{id}` — `performed_by` на исполнителя, `preview_url` в `meta` (в веб-карточке ссылка превью не выводится) и обложка; в карточке исполнителя клип виден в связях (ленивый блок по типу) как «Исполняет». Описание клипа при необходимости задать/поправить inline в карточке (`POST /entity/{id}/description`) или через `PATCH /entities/{id}`.

## Сценарий 7. Проверка и исправление

- Поиск: `GET /search?q=...&category=...&section=...&sort=...&page=...` (поддерживает опечатки, ищет по названиям, людям, описанию, жанрам/метаданным, связанным сущностям).
- Дубли: `POST /dedup/check` → `candidates`; объединение `POST /entities/merge` `{"source_id": ..., "target_id": ...}` (транзакционно; объединять только сущности с одинаковым шаблоном; после объединения source удаляется, все данные переносятся в target). Перед объединением показать пользователю обе карточки и получить подтверждение.
- Удаление: `DELETE /entities/{id}` — только по явной просьбе пользователя.
- Исправление ошибочной записи (не то произведение, категория, обложка, связи): `POST /entities/{id}/rescan/search` с `{"query": "<название>", "category": "<категория>", "provider": "tmdb"}` (query можно опустить — возьмётся текущее название) → кандидаты со статусами `new`/`current`/`conflict`, оценкой `match_score`, флагом `recommended` и владельцем при конфликте. Показать пользователю кандидатов; при `conflict` сначала предложить объединить/исправить запись-владельца. Затем `POST /providers/apply` с `{"provider": "...", "external_id": "...", "entity_id": <id>, "template": "...", "mode": "replace", "download_media": true}` (без `category`, чтобы сохранить текущую категорию при совпадении шаблона; при необходимости указать `category` явно). Проверить `report` (`category_changed`, `updated_fields`, `removed_fields`, `relations_removed`, `external_ids_removed`, `media_action`) и `GET /entities/{id}`. В веб-карточке это кнопка «Пересканировать».
- Замена обложки на вариант у провайдера: `POST /entities/{id}/covers/search` с `{}` (или `{"provider": "tmdb", "limit": 20}`; доступны `tmdb`, `anilist`, `openlibrary`, `googlebooks`, `musicbrainz`, `itunes`, а для музыки — фолбэки `deezer`/`itunes` с `external_id: "entity:{id}"`) → `candidates` с `provider`, `external_id`, `image_url`, `source`, `width`/`height`, `language`, `kind` (`poster`/`cover`/`still`/`banner`), `current` и `recommended`; ошибки отдельных провайдеров — в `errors`. Показать пользователю варианты (провайдер, источник, размеры/язык, пометки «текущая»/«рекомендуется»), при неоднозначности спросить. Затем `POST /entities/{id}/covers/apply` с выбранными `provider`, `external_id`, `image_url` и `template` (если был в кандидате). Сервер перепроверяет URL, скачивает и заменяет локальный постер и превью (`poster_url` обновляется, остальные поля сущности не меняются; при ошибке сети/невалидном изображении старый постер сохраняется). В веб-карточке это спойлер «Обложки у провайдеров».
- Переиндексация поиска при необходимости: `POST /admin/reindex` (задание `reindex`).

## Формат ответа пользователю

Кратко и по делу, на русском:

1. Что сделано (по партиям/альбомам/сезонам): создано / обновлено / пропущено / ошибок.
2. Список созданных сущностей: `id`, название, год (и провайдер/внешний ID).
3. Предупреждения и ошибки — полностью, с предложением, как исправить (например, «нет ключа Google Books — страницы/ISBN не заполнены»).
4. Вопросы, если что-то осталось неоднозначным.
