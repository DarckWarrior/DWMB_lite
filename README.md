# DWMB lite

[![License: CC BY-NC-SA 4.0](https://img.shields.io/badge/License-CC_BY--NC--SA_4.0-lightgrey.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-v1.0-blue.svg)](docs/09-release-v1.0.md)
[![CI](https://github.com/DarckWarrior/DWMB_lite/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/DarckWarrior/DWMB_lite/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Docker Compose](https://img.shields.io/badge/Docker_Compose-ready-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)

**Версия v1.0** · Лицензия [CC BY-NC-SA 4.0](LICENSE) (© 2026 DarckWarrior)

Локальная медиатека на PostgreSQL: карточки фильмов, сериалов, клипов, аниме, книг, музыки и людей; граф связей; коллекции; списки; оценки; рецензии; полнотекстовый поиск с опечатками; подбор и замена обложек у провайдеров; поиск и привязка коллекций к существующим записям; REST API и скилл для ИИ-агента OpenCode.

Проект в значительной степени создан с помощью ИИ — подробности в разделе [«Об использовании ИИ»](#об-использовании-ии).

Подробности — в [docs/README.md](docs/README.md), статус релиза — в [docs/09-release-v1.0.md](docs/09-release-v1.0.md).

## Быстрый старт

```bash
cp .env.example .env
# заполните ключи провайдеров в .env (минимум TMDB_API_KEY для видео)
docker compose up -d --build
```

> После изменения `.env` пересоберите контейнеры (`docker compose up -d --build`): переменные окружения попадают в контейнеры только при их создании.

- Сайт: <http://127.0.0.1:8000>
- REST API и Swagger: <http://127.0.0.1:8000/docs>, база API — `/api/v1`
- Настройки (связи, типы связей, провайдеры, база данных, постеры, жанры и теги, коллекции, интерфейс): <http://127.0.0.1:8000/settings>
- Проверка живости: <http://127.0.0.1:8000/healthz>

При старте `migrate` применяет миграции, `web` и `worker` засеивают 18 системных категорий, 9 системных списков, 7 автосписков неполных сущностей и 13 системных типов связей (пользовательские типы и правки системных хранятся в БД и редактируются на `/settings/relation-types`). Автосписки («Без обложек», «Без связей», «Без привязки к ID», «Без жанров и тегов», «Без описаний», «Без рецензий», «Без списков») пересчитываются автоматически, доступны в `/search?list=...` и заблокированы для ручного изменения; их счётчики показаны отдельным блоком на `/stats`. Если база пуста, при первом запуске дополнительно создаётся демонстрационный набор: 54 сущности во всех 18 категориях, 50 связей, оценки, рецензии и записи списков (открытые произведения и явно помеченные вымышленные демо-записи). Отключить демо-данные можно `SEED_DEMO_DATA=false` в `.env` до первого запуска; на существующую базу они не добавляются. Обложки хранятся в томе `media_data`, БД — в `pgdata`.

Порты можно переопределить: `DB_PORT=5434 APP_PORT=8001 docker compose up -d`.

## Провайдеры

| Провайдер | Переменная | Назначение |
|---|---|---|
| TMDB | `TMDB_API_KEY` | фильмы, сериалы, мультфильмы, аниме, эпизоды, коллекции, обложки людей (ключ v3 или read token v4) |
| AniList | не требуется | аниме: фильмы, сериалы, OVA/ONA, постеры, описания, staff и озвучка (GraphQL, без ключа) |
| Open Library | не требуется | книги |
| Google Books | `GOOGLE_BOOKS_API_KEY` (желателен) | книги: страницы, ISBN, издательство |
| MusicBrainz + Cover Art Archive | `MUSICBRAINZ_USER_AGENT` | исполнители, состав групп, альбомы, песни, обложки |
| iTunes / Apple Music | не требуется | музыкальные клипы (поиск, обложка, превью, исполнитель) и фолбэк обложек песен/альбомов |
| Deezer | не требуется | портрет исполнителя и фолбэк обложек альбомов/песен |
| OMDb | `OMDB_API_KEY` (опционально) | внешние рейтинги IMDb/Metascore в `meta` |

`GET /api/v1/providers` и страница `/settings/providers` показывают, какие провайдеры настроены. Ретраи при 429/5xx/таймаутах/сетевых ошибках — до 5 попыток с экспоненциальной паузой и учётом `Retry-After`. Провайдеры также заполняют жанры и ключевые слова (`meta.genres`, `meta.keywords` — текстовые списки, отображаются в карточке через запятую и участвуют в поиске).

В карточке сущности спойлер **«Обложки у провайдеров»** (или REST `POST /api/v1/entities/{id}/covers/search` и `/covers/apply`) показывает варианты обложек от всех привязанных провайдеров и музыкальных фолбэков (Deezer/iTunes) с превью и пометками «текущая»/«рекомендуется». Выбранный вариант перепроверяется у провайдера, скачивается и заменяет локальный постер с превью; остальные поля сущности не меняются.

Кнопка **«Найти коллекцию»** в карточке фильма, сериала, клипа или коллекции (или REST `POST /api/v1/entities/{id}/collections/search` и `/collections/apply`) ищет коллекции TMDB (учитывая и кэшированный `belongs_to_collection`), сохраняет выбранную коллекцию без дублей и связывает с ней запись и уже существующие части. На странице `/settings/collections` (или `POST /api/v1/admin/collections/check`) доступно фоновое задание `check_collections`: оно однократно обходит сохранённые коллекции TMDB (повторные обходы защищены попытками в `enrichment_attempts`, флажок `retry_failed` снимает защиту) и локально привязывает к ним несвязанные сущности по `tmdb movie:{id}` или названию и году.

## Наполнение через OpenCode

Скилл лежит в [`skills/media-catalog/SKILL.md`](skills/media-catalog/SKILL.md). Скопируйте его в каталог скиллов OpenCode:

```bash
mkdir -p ~/.config/opencode/skills/media-catalog
cp skills/media-catalog/SKILL.md ~/.config/opencode/skills/media-catalog/SKILL.md
```

Агент добавляет и обновляет записи только через REST API: подбирает кандидатов у провайдеров (`/import/resolve`), показывает план (`dry_run`), импортирует партиями, обогащает существующие сущности, пересканирует и исправляет ошибочные записи (`/entities/{id}/rescan/search`, `mode: "replace"`), подбирает и заменяет обложки у провайдеров (`/entities/{id}/covers/search` и `/covers/apply`), находит и привязывает коллекции к существующим записям (`/entities/{id}/collections/search` и `/collections/apply`, фоновая проверка `/admin/collections/check`), загружает эпизоды по запросу и спрашивает при неоднозначности. В веб-карточке для этого есть кнопки «Пересканировать», «Найти коллекцию» и спойлер «Обложки у провайдеров».

## Резервное копирование

```bash
./scripts/backup.sh                       # backups/db_*.dump + backups/media_*.tar.gz
./scripts/restore.sh backups/db_*.dump backups/media_*.tar.gz
```

Экспорт/импорт только базы данных в JSON (`dwmb-lite-db`) доступен в меню шестерёнки и на странице `/settings/database`, постеров — ZIP-архивом (`dwmb-lite-posters`) в меню шестерёнки и на `/settings/posters` (включая докачку отсутствующих файлов фоновым заданием). Массовый поиск недостающих обложек, связей, жанров и ключевых слов у провайдеров — кнопки на `/settings/posters`, `/settings/relations` и `/settings/tags` (фоновое задание `refresh_missing`, небольшими партиями); проверка и привязка существующих записей к сохранённым коллекциям — на `/settings/collections` (задание `check_collections`). Подробности — в [docs/06-operations.md](docs/06-operations.md).

## Разработка

```bash
export PATH="$HOME/.local/bin:$PATH"
docker compose up -d db                   # PostgreSQL на 127.0.0.1:5433
uv sync
uv run alembic upgrade head
uv run uvicorn dwmb.main:app --reload
uv run python -m dwmb.worker              # в отдельном терминале

uv run ruff format --check .
uv run ruff check .
uv run mypy src
uv run pytest -q
```

Нагрузочный тест и тестовые фикстуры — в [docs/07-testing.md](docs/07-testing.md).

## Структура

```text
src/dwmb/          приложение: api/, web/, services/, providers/, db/, templates/, static/
alembic/           миграции
tests/             pytest (86 тестов: API, сервисы, автоподборки, провайдеры без сети, веб, демо-данные)
docs/              база знаний: требования, архитектура, модель данных, API, провайдеры, эксплуатация, тесты, журнал
skills/            скилл OpenCode для наполнения
scripts/           backup.sh, restore.sh, load_test.py
```

## Об использовании ИИ

Проект примерно на 99% сгенерирован ИИ: **DeepSeek V4.1 Flash 1214** в режиме **max** (через ИИ-агента OpenCode). Постановка задач, проверка результата на живом сайте, замечания, приёмка, выбор лицензии и решение о публикации — за автором.

С помощью ИИ создавались:

- код приложения, миграции Alembic, тесты и конфигурация Docker/CI;
- веб-интерфейс, шаблоны, стили и REST API;
- скрипты резервного копирования и демонстрационные данные;
- документация в `docs/`, README и скилл `skills/media-catalog/SKILL.md` для ИИ-агентов, наполняющих медиатеку через API.

Проектные скиллы при разработке отдельно не применялись; в `skills/media-catalog/SKILL.md` лежит готовый скилл для наполнения каталога через REST API.

Код проверялся тестами, линтерами, миграциями и на живом Docker-стенде, однако возможные ошибки не исключены. Перед использованием на важных данных рекомендуется самостоятельное ревью и резервные копии. Проект распространяется «как есть», без гарантий.

Делал базу для себя. Issues и предложения приветствуются, поддержка возможна, но без SLA и гарантий — «как получится» =)

## Безопасность

Сервис локальный, однопользовательский, без авторизации, слушает только `127.0.0.1`. Секреты хранятся в `.env`; `.env`, `.env.*` (кроме `.env.example`), `data/` и `backups/` исключены из git и Docker-контекста; в репозитории и истории git нет ключей и локальных данных (аудит перед v1.0 — в [docs/09-release-v1.0.md](docs/09-release-v1.0.md)). Не публикуйте порты в интернет.
