---
name: media-catalog
description: Наполнение и ведение локального медиакаталога DWMB v0.2 через REST API: разбор списков фильмов, сериалов, аниме, книг, музыки, франшиз (коллекций TMDB); подбор у провайдеров, dry-run, пакетный импорт, обогащение, загрузка эпизодов; лимиты партий и уточнение неоднозначностей
---

# Наполнение медиакаталога DWMB v0.2

Скилл для ИИ-агента OpenCode: как добавлять и обновлять медиапроизведения в локальной базе DWMB v0.2 **только через REST API**.

Базовый URL по умолчанию: `http://127.0.0.1:8000` (`DWMB_ORIGIN`), REST API — `$DWMB_ORIGIN/api/v1` (`DWMB_API`). Авторизации нет. Если API недоступен — сообщить пользователю и предложить `docker compose up -d --build` (см. `docs/06-operations.md`), не пытаться обходить его.

## Жёсткие правила

1. **Только REST API.** Никогда не подключаться к PostgreSQL и не писать в БД напрямую, не вызывать внешние API провайдеров (TMDB, Open Library, MusicBrainz и т. д.) напрямую из командной строки/скриптов — всё делается через эндпоинты `/providers/*`, `/import/*`, `/search`, `/entities/*`.
2. **Сначала проверить, потом создавать.** Перед созданием искать существующее через `/search` (включая альтернативные названия и внешние ID через импорт); при совпадении — обновлять/обогащать, а не плодить дубль.
3. **Неоднозначность — вопрос пользователю.** Если у названия несколько равноправных кандидатов, не совпадает год/категория или есть сомнения (ремейк, омоним, другое издание) — задать вопрос с вариантами (название, год, провайдер, ID, оценка сходства), не выбирать молча.
4. **Dry-run перед пакетом.** Для партий больше 3–5 названий сначала `dry_run: true`, показать пользователю план (create/update, годы, предупреждения) и выполнить импорт после подтверждения (если пользователь заранее явно не попросил «импортировать без вопросов»).
5. **Не перезаписывать ручные данные.** По умолчанию `mode: "fill_empty"`. `mode: "overwrite"` — только по явной просьбе пользователя.
6. **Аниме — отдельные категории.** Для аниме указывать `anime-film` / `anime-series`; не импортировать аниме как `film`/`series`. Мультфильмы — `cartoon`/`cartoon-series`.
7. **Музыка:** по умолчанию добавлять только явно перечисленные альбомы. Полная дискография исполнителя — только по явной команде. Треки одного альбома берутся из него; плоский список треков (100–200) группировать по альбомам/исполнителям. В веб-карточке исполнителя есть кнопка «Найти и загрузить альбомы и песни» (интерактивный выбор альбомов чекбоксами); агент через REST делает то же через `POST /providers/search` с `category: "album"` и `query: "<исполнитель> <альбом>"`.
8. **Франшизы — коллекции TMDB.** Для франшизы использовать категорию `franchise`: `POST /providers/search` с `category: "franchise"` (или `template: "franchise"`) возвращает кандидатов `external_id: "collection:{id}"`; импорт `{"provider": "tmdb", "external_id": "collection:{id}", "category": "franchise", "template": "franchise"}` создаёт франшизу с описанием/обложкой и связями `contains` на фильмы состава (части создаются/обновляются вместе с постерами). Повторный импорт не дублирует.
9. **Обложки персон и частей** (TMDB `profile_path` у режиссёров/актёров, постеры фильмов коллекции) скачиваются локально автоматически при `download_media: true`; отдельной загрузки не требуют.
10. **Эпизоды сериалов — по запросу.** Не загружать эпизоды автоматически при импорте сериала; только если пользователь попросил (или это нужно для его задачи).
11. **Внешние рейтинги ≠ оценка пользователя.** OMDb/TMDB идут в `meta` (`ratings`, `imdb_rating`); пользовательская оценка (`PUT /entities/{id}/rating`) ставится только по просьбе пользователя.
12. **Отчитываться фактами.** В конце — что создано/обновлено/пропущено, ID сущностей, предупреждения и ошибки; не выдумывать результаты, брать из `report`/`result` API.

## Лимиты партий

| Операция | Эндпоинт | Лимит |
|---|---|---|
| Подбор названий (`resolve`) | `POST /import/resolve` | 100 строк за вызов, ничего не пишет |
| Синхронный импорт | `POST /import/batch` | 100 записей; для больших партий — `POST /import/batch/async` |
| Фоновый импорт | `POST /import/batch/async` | 100 записей на задание (дробить на задания) |
| Обогащение | `POST /providers/enrich` | 200 записей на задание |
| Поиск у провайдеров | `POST /providers/search` | `limit` 1..50 |
| Загрузка эпизодов | `POST /providers/load-episodes/async` | список сезонов до 50 |
| Франшиза (TMDB-коллекция) | `POST /providers/apply` | одна коллекция за вызов; части создаются/обновляются автоматически |
| Выбранные альбомы (веб-карточка исполнителя) | «Найти и загрузить альбомы и песни» | до 100 альбомов за задание (каждый с треками) |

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

- `tmdb` — нужен `TMDB_API_KEY` (видео/аниме/эпизоды);
- `openlibrary` — работает без ключа; `googlebooks` — желателен `GOOGLE_BOOKS_API_KEY`;
- `musicbrainz` — работает без ключа, важен `MUSICBRAINZ_USER_AGENT`;
- `omdb` — опционально, `OMDB_API_KEY` (внешние рейтинги).

Если ключ не задан — сказать пользователю, какой параметр добавить в `.env`, и продолжить с доступными провайдерами (например, книги без Google Books).

## Категории

Системные slug: `film`, `series`, `cartoon`, `cartoon-series`, `anime-film`, `anime-series`, `episode`, `book`, `textbook`, `audiobook`, `artist`, `album`, `song`, `person`, `franchise`. Полный список с ID и разделами — `GET /categories`.

Правила выбора:

- «фильм» → `film`; «мультфильм» → `cartoon`; «аниме-фильм» → `anime-film`; «сериал» → `series`; «мультсериал» → `cartoon-series`; «аниме-сериал» → `anime-series`;
- «франшиза», «коллекция», «трилогия» (например, «Властелин колец. коллекция») → `franchise` (коллекция TMDB);
- «книга» → `book`; «учебник» → `textbook`; «аудиокнига» → `audiobook` (создаётся как вариант книги через `variant_of`; для неё провайдер книг не подходит напрямую — сначала книга, затем аудиокнига вручную/через API);
- исполнитель → `artist`, альбом → `album`, песня → `song`.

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

Когда у сущностей пустые поля (описание, жанры, обложка, люди) или пользователь просит дополнить:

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
  "meta": {"genres": ["Фантастика"]},
  "titles": [{"title": "Original Title", "language_code": "en", "title_type": "original"}]
}'
```

- `409 possible_duplicate` — показать `candidates` пользователю; при подтверждении «это другое произведение» повторить с `"force": true`; если это дубль — обновить существующую сущность (`PATCH /entities/{id}`) или объединить (`POST /entities/merge`).
- `409 conflict` по внешнему ID — ID уже привязан к другой сущности: не создавать дубль, сообщить пользователю и при подтверждении объединить дубли.
- Аудиокнига: создать сущность категории `audiobook` (или при импорте/вручную), связать с книгой `POST /entities/{id}/relations` `{"relation_type": "variant_of", "to_entity_id": <book_id>}`, диктора — `narrated_by` со связью на персону. Описание можно не заполнять — карточка возьмёт его у книги.
- Связи: `POST /entities/{id}/relations` с `relation_type` из `GET /relation-types` (`contains` для франшиз/сезонов/альбомов, `adaptation_of`, `follows`, `spin_off_of`, `starring` с `attributes.character`, `performed_by`, `authored_by`, `directed_by`, `written_by`). Недопустимая пара шаблонов → 422.
- Списки: `POST /lists/{id}/items` (id, slug или системный код: `planned`, `in_progress`, `completed`, `collection`, `dropped`, `disliked`, `once`, `downloaded`, `want_download`), дата членства — `dated_at` (YYYY-MM-DD). Пользовательские списки — `POST /lists`.
- Оценка: `PUT /entities/{id}/rating` `{"score": 1..10}` — только по просьбе пользователя.
- Рецензия: `POST /entities/{id}/reviews` (`body` обязателен, `is_spoiler`, `source`, `author`, `url`, `normalized_score`, `published_at`).

## Сценарий 5. Эпизоды сериала

Эпизоды загружаются только по запросу пользователя:

1. Найти сериал (`GET /search?q=...`), убедиться, что у него есть внешний ID TMDB (`GET /entities/{id}`, `external_ids` с `provider: "tmdb"` и `external_id: "tv:..."`). Если сериал создан вручную без TMDB — предложить импортировать/обновить из TMDB по кандидату.
2. Поставить задание:
   ```bash
   curl -sS -X POST "$DWMB_API/providers/load-episodes/async" -H 'Content-Type: application/json' \
     -d '{"entity_id": 5, "season_numbers": [1], "download_media": false}'
   ```
   Без `season_numbers` берутся все сезоны по `meta.seasons_count` (не более 30). Для одного сезона/быстрой проверки можно синхронный `POST /providers/load-episodes` тем же телом.
3. Дождаться задания, отчитаться: `total`, `created`, `existing`, `failed`, `warnings`. Эпизоды появляются в карточке сериала, сгруппированные по сезонам; каждый эпизод — отдельная сущность категории `episode` со связью `contains`.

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
5. Полная дискография — только по явной команде пользователя («добавь всю дискографию X»): для каждого студийного альбома выполнить шаги 3–4 партиями 10–20 альбомов; сборники/синглы/концертники не добавлять без запроса. В веб-интерфейсе для этого есть кнопка «Найти и загрузить альбомы и песни» в карточке исполнителя: список альбомов с чекбоксами и фоновый импорт выбранных с треками (до 100 за задание).

## Сценарий 6а. Франшиза (коллекция TMDB)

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
3. В отчёте/ответе: `entity` франшизы с описанием и обложкой, `related_entities_created`/`relations_created` — фильмы состава (`contains`, `position`), обложки частей скачиваются локально. Повторный импорт обновляет существующую франшизу и переиспользует части.

## Сценарий 7. Проверка и исправление

- Поиск: `GET /search?q=...&category=...&section=...&sort=...&page=...` (поддерживает опечатки, ищет по названиям, людям, описанию, жанрам/метаданным, связанным сущностям).
- Дубли: `POST /dedup/check` → `candidates`; объединение `POST /entities/merge` `{"source_id": ..., "target_id": ...}` (транзакционно; объединять только сущности с одинаковым шаблоном; после объединения source удаляется, все данные переносятся в target). Перед объединением показать пользователю обе карточки и получить подтверждение.
- Удаление: `DELETE /entities/{id}` — только по явной просьбе пользователя.
- Переиндексация поиска при необходимости: `POST /admin/reindex` (задание `reindex`).

## Формат ответа пользователю

Кратко и по делу, на русском:

1. Что сделано (по партиям/альбомам/сезонам): создано / обновлено / пропущено / ошибок.
2. Список созданных сущностей: `id`, название, год (и провайдер/внешний ID).
3. Предупреждения и ошибки — полностью, с предложением, как исправить (например, «нет ключа Google Books — страницы/ISBN не заполнены»).
4. Вопросы, если что-то осталось неоднозначным.
