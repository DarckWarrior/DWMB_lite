# Архитектура DWMB v0.2

## Общий обзор

DWMB v0.2 — монолитное веб-приложение для локального однопользовательского использования. Один образ Python-приложения запускается в Docker Compose в трёх ролях: одноразовые миграции (`migrate`), веб-сервер (`web`) и фоновый обработчик заданий (`worker`). Единственное хранилище состояния — PostgreSQL 17 и локальный каталог медиафайлов.

```text
┌──────────────────────────── Docker Compose ────────────────────────────┐
│                                                                        │
│  Браузер / ИИ-агент / curl                                             │
│        │ 127.0.0.1:8000                                                │
│        ▼                                                               │
│  ┌───────────────┐   SQL (asyncpg)   ┌─────────────────────────────┐   │
│  │ web (uvicorn) │──────────────────▶│ PostgreSQL 17               │   │
│  │ - Jinja2+HTMX │                   │ pg_trgm, unaccent, JSONB,   │   │
│  │ - REST /api/v1│◀──────────────────│ FTS (russian/simple)        │   │
│  │ - /media, /static                  └─────────────┬───────────────┘   │
│  └───────┬───────┘                                  │                   │
│          │ читает/пишет media_data                   │ таблица jobs      │
│          ▼                                           ▼                   │
│  ┌───────────────┐   HTTP к провайдерам     ┌─────────────────────┐    │
│  │ media_data    │◀─────────────────────────│ worker              │    │
│  │ обложки/превью│                          │ enrich_batch        │    │
│  └───────────────┘                          │ import_batch        │    │
│                                             │ load_episodes       │    │
│                                             │ reindex             │    │
│                                             └─────────────────────┘    │
└────────────────────────────────────────────────────────────────────────┘
```

## Стек

| Слой | Технологии |
|---|---|
| Язык | Python 3.12+ |
| Веб/API | FastAPI, Pydantic v2, Uvicorn |
| БД | PostgreSQL 17, SQLAlchemy 2 (async), asyncpg, Alembic |
| Поиск | встроенный FTS PostgreSQL (`russian`, `simple`) + `pg_trgm` + `unaccent` |
| UI | Jinja2, HTMX, Alpine.js, Bootstrap 5 (локальные файлы в `static/vendor`), собственный CSS |
| Изображения | Pillow (проверка, конвертация в JPEG при необходимости, превью 420×630) |
| HTTP-клиент провайдеров | httpx (ретраи, таймауты) |
| Очередь | таблица `jobs` в PostgreSQL + отдельный процесс worker |
| Зависимости | uv, lock-файл `uv.lock` |

Сознательно не используются: Redis/Celery, SPA-сборка, MinIO/S3, внешние CDN (интерфейс работает без интернета).

## Структура репозитория

```text
src/dwmb/
  config.py            настройки из .env (pydantic-settings)
  main.py              FastAPI-приложение, /healthz, /static, /media, подключение роутеров
  domain.py            справочники: разделы, шаблоны, категории, типы связей, поля, системные списки
  normalize.py         нормализация названий (casefold, ё→е, пунктуация), slugify
  schemas.py           Pydantic-схемы API и сервисов
  media.py             LocalMediaStorage: файлы, sha256, превью, защита пути
  worker.py            цикл фонового обработчика
  db/
    base.py            Base, метаданные, naming convention
    models.py          ORM-модели
    session.py         async-движок, get_db, sessionmaker
  services/
    seed.py            системные категории и списки
    entities.py        CRUD сущностей, категории, названия, внешние ID, связи, роллбэк
    dedup.py           поиск дублей, объединение сущностей
    lists.py           списки, членство, оценки, рецензии
    search.py          поисковые документы, поиск, фильтры, сортировки
    stats.py           статистика
    media.py           сохранение и загрузка обложек, привязка MediaAsset
    enrichment.py      поиск/применение провайдеров, импорт, эпизоды, обогащение, reindex
    jobs.py            создание/захват/выполнение заданий
    errors.py          доменные исключения (400/404/409/422)
  providers/
    base.py            контракт провайдера, ProviderPayload, ProviderCandidate
    tmdb.py            TMDB (видео, аниме, эпизоды, люди)
    books.py           Open Library и Google Books
    musicbrainz.py     MusicBrainz + Cover Art Archive
    omdb.py            внешние рейтинги OMDb
    __init__.py        реестр провайдеров, HTTP-клиент, конфигурация
  api/
    routes.py          CRUD, связи, списки, оценки, рецензии, поиск, дедупликация, статистика
    extra.py           провайдеры, импорт, задания, reindex
  web/
    routes.py          серверный рендеринг страниц и обработка HTML-форм
  templates/           Jinja2-шаблоны (страницы и HTMX-партиалы)
  static/              app.css, локальные vendor-библиотеки
alembic/               миграции
tests/                 pytest-тесты (API, сервисы, провайдеры, веб)
docs/                  база знаний
skills/                скилл OpenCode для наполнения через API
scripts/               резервное копирование, нагрузочный тест
```

## Потоки запросов

### Веб-интерфейс

Страницы рендерятся на сервере. Маршруты `web/routes.py` вызывают те же сервисные функции, что и REST API, без внутреннего HTTP-обращения. Формы отправляются классическим POST; после успеха — редирект `303` на страницу с `?notice=...` (или `?error=...` при ошибке). HTMX используется точечно: поиск по провайдерам, пакетный импорт, подбор по названиям (партиалы `templates/partials/*`).

### REST API

Все маршруты находятся под `/api/v1`; интерактивная спецификация — `/docs` (OpenAPI). Ошибки возвращаются в едином формате:

```json
{"detail": "текст ошибки", "code": "код"}
```

Для возможного дубля дополнительно приходит `candidates: [...]`. Коды ошибок: `validation_error` (422), `not_found` (404), `conflict` (409), `possible_duplicate` (409), `domain_error` (400).

### Импорт и обогащение

```text
Агент → POST /api/v1/import/resolve  (названия → кандидаты провайдеров, ничего не пишет)
      → POST /api/v1/import/batch {dry_run: true}  (план: create/update, ничего не пишет)
      → POST /api/v1/import/batch              (синхронно, до 100 записей)
        или POST /api/v1/import/batch/async  (фоновое задание)
      → GET  /api/v1/jobs/{id}                 (статус и отчёт)
```

`providers/apply` и `providers/search` доступны и синхронно. `providers/enrich` ставит в очередь `enrich_batch` для существующих сущностей. Дискавери/поиск провайдера всегда выполняет приложение; агент не обращается к провайдерам напрямую и не пишет в БД.

### Фоновая очередь

Задание — строка в `jobs` (`queued → running → succeeded | failed`). Worker раз в `WORKER_POLL_INTERVAL` секунд забирает самое старое задание `queued`, помечает `running` и выполняет. При старте worker возвращает зависшие `running` в `queued`. Типы заданий:

| Тип | Payload | Результат |
|---|---|---|
| `enrich_batch` | `items` (до 200), `mode`, `download_media` | `total, succeeded, failed, reports, errors` |
| `import_batch` | `items` (до 100), `mode`, `download_media`, `dry_run` | отчёт `import_batch` |
| `load_episodes` | `entity_id`, `season_numbers`, `download_media` | `total, created, existing, failed, ...` |
| `reindex` | `{}` | `rebuilt` |

`idempotency_key` у задания уникален (повторный вызов с тем же ключом возвращает существующее задание).

## Граф сущностей

- Любой объект — строка `entities` с ровно одной категорией. Категория определяет `section` и `template` (шаблон карточки).
- Атрибуты (жанры, страны, длительность, ISBN, номера сезона/эпизода) — поля `meta` (JSONB) и колонки `year`, `end_year`, `description`, а не рёбра.
- Связи — направленные типизированные рёбра `entity_relations` с `position` и `attributes` (JSONB).
- Иерархия:
  - `franchise --contains--> franchise | movie | series | book | audiobook | episode` (порядок в `position`);
  - `series --contains--> episode` (`attributes.season_number`, `episode_number`);
  - `album --contains--> song` (`attributes.disc_number`, `track_number`, `duration_seconds`; `position` — резервный порядок);
  - `audiobook --variant_of--> book`.
- Люди (`person`, `artist`) — полноценные сущности: `directed_by`, `written_by`, `starring` (`attributes.character`), `narrated_by`, `authored_by`, `performed_by`.
- Полный список типов связей и допустимых шаблонов: `GET /api/v1/relation-types` и `domain.py`.

### Визуализация в карточке

Шаблон карточки (`entity.html`) показывает специальные блоки:

- **Сериал**: загруженные эпизоды группируются по сезонам, сортируются по `(season_number, episode_number)`; кнопка постановки задания `load_episodes`.
- **Альбом**: треклист из `contains` с номером диска/трека и длительностью (из атрибутов ребра или `meta.duration_seconds` песни).
- **Исполнитель**: входящие `performed_by` от альбомов — список `<details>`-спойлеров «Альбомы» с вложенным треклистом.
- **Франшиза**: секция «Состав» из исходящих `contains` по порядку `position`, с кнопкой удаления элемента.
- **Аудиокнига**: блок «Вариант книги»; если своего описания нет — показывается описание книги-первоисточника с пометкой.
- **Песня**: блок «Входит в» со списком альбомов.

Съеденные специальными блоками рёбра не дублируются в общих группах связей.

## Хранилище медиа

`LocalMediaStorage` хранит файлы в `MEDIA_DIR` (в Docker — том `media_data`, `/data/media`):

- `posters/{entity_id}/{sha256[:20]}.{ext}` — оригинал (JPEG/PNG/WebP/GIF; прочие корректные форматы конвертируются в JPEG);
- `thumbs/{entity_id}/{sha256[:20]}.jpg` — превью до 420×630.

В БД — только метаданные `media_assets` (роль, относительные пути, mime, размеры, sha256, источник). Ограничения: 15 МБ, 40 Мп, проверка Pillow, защита от path traversal. Раздача — `/media/{path}` с кешированием. При замене обложки старые файлы удаляются. Интерфейс хранилища изолирован, чтобы позже можно было добавить другое хранилище.

## Поиск

- `entity_search_documents` хранит `tsvector` (`title` + `body`), `title_text`, `body_text`.
- В `title` входят основное и альтернативные названия (нормализованные); в `body` — описание, название категории, метка шаблона, значения `meta` (жанры, страны, люди и т. д.), названия связанных сущностей (люди — отдельно).
- Пересборка документа — `refresh_search_document` после создания/изменения сущности, названий, связей, импорта. Связи обновляют документы соседей (`refresh_neighbors`).
- При поиске: `websearch_to_tsquery('russian')` и `'simple'` + нечёткий поиск по триграммам названий (`%` / `%>` с `SET LOCAL pg_trgm.word_similarity_threshold = 0.5`), ILIKE-фолбэк для коротких/смешанных запросов. Фильтры — точные (`category`, `section`, `template`, годы, жанр, страна, язык, список, оценка, человек).
- Важно: фильтр по категории «Фильм» исключает аниме-категории; раздел `video` объединяет все видеокатегории.

## Безопасность и границы

- Сервис слушает `127.0.0.1` (в Docker порт публикуется только на loopback), авторизации нет по условиям задачи.
- PostgreSQL наружу опубликован на `127.0.0.1:5433` для разработки/тестов; в продакшен-сценарии его можно не публиковать.
- Секреты хранятся только в `.env` (не коммитится; `.env.example` — шаблон).
- Файлы и данные (`.env`, `data/`, `backups/`) исключены из git и Docker-контекста.
- Загружаемые изображения валидируются Pillow и лимитами; имена файлов не используются в путях.
- Приложение работает в контейнере под непривилегированным пользователем `appuser`.
