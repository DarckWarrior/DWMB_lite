# DWMB lite

**Версия v1.0** · Лицензия [CC BY-NC-SA 4.0](LICENSE) (© 2026 DarckWarrior)

Локальная медиатека на PostgreSQL: карточки фильмов, сериалов, клипов, аниме, книг, музыки и людей; граф связей; коллекции; списки; оценки; рецензии; полнотекстовый поиск с опечатками; REST API и скилл для ИИ-агента OpenCode.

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
- Настройки (связи, типы связей, провайдеры, база данных, постеры, интерфейс): <http://127.0.0.1:8000/settings>
- Проверка живости: <http://127.0.0.1:8000/healthz>

При старте `migrate` применяет миграции, `web` и `worker` засеивают 18 системных категорий, 9 списков и 13 системных типов связей (пользовательские типы и правки системных хранятся в БД и редактируются на `/settings/relation-types`). Если база пуста, при первом запуске дополнительно создаётся демонстрационный набор: 54 сущности во всех 18 категориях, 50 связей, оценки, рецензии и записи списков (открытые произведения и явно помеченные вымышленные демо-записи). Отключить демо-данные можно `SEED_DEMO_DATA=false` в `.env` до первого запуска; на существующую базу они не добавляются. Обложки хранятся в томе `media_data`, БД — в `pgdata`.

Порты можно переопределить: `DB_PORT=5434 APP_PORT=8001 docker compose up -d`.

## Провайдеры

| Провайдер | Переменная | Назначение |
|---|---|---|
| TMDB | `TMDB_API_KEY` | фильмы, сериалы, мультфильмы, аниме, эпизоды, коллекции, обложки людей (ключ v3 или read token v4) |
| Open Library | не требуется | книги |
| Google Books | `GOOGLE_BOOKS_API_KEY` (желателен) | книги: страницы, ISBN, издательство |
| MusicBrainz + Cover Art Archive | `MUSICBRAINZ_USER_AGENT` | исполнители, состав групп, альбомы, песни, обложки |
| iTunes / Apple Music | не требуется | музыкальные клипы (поиск, обложка, превью, исполнитель) и фолбэк обложек песен/альбомов |
| Deezer | не требуется | портрет исполнителя и фолбэк обложек альбомов/песен |
| OMDb | `OMDB_API_KEY` (опционально) | внешние рейтинги IMDb/Metascore в `meta` |

`GET /api/v1/providers` и страница `/settings/providers` показывают, какие провайдеры настроены. Ретраи при 429/5xx/таймаутах/сетевых ошибках — до 5 попыток с экспоненциальной паузой и учётом `Retry-After`.

## Наполнение через OpenCode

Скилл лежит в [`skills/media-catalog/SKILL.md`](skills/media-catalog/SKILL.md). Скопируйте его в каталог скиллов OpenCode:

```bash
mkdir -p ~/.config/opencode/skills/media-catalog
cp skills/media-catalog/SKILL.md ~/.config/opencode/skills/media-catalog/SKILL.md
```

Агент добавляет и обновляет записи только через REST API: подбирает кандидатов у провайдеров (`/import/resolve`), показывает план (`dry_run`), импортирует партиями, обогащает существующие сущности, загружает эпизоды по запросу и спрашивает при неоднозначности.

## Резервное копирование

```bash
./scripts/backup.sh                       # backups/db_*.dump + backups/media_*.tar.gz
./scripts/restore.sh backups/db_*.dump backups/media_*.tar.gz
```

Экспорт/импорт только базы данных в JSON (`dwmb-lite-db`) доступен в меню шестерёнки и на странице `/settings/database`, постеров — ZIP-архивом (`dwmb-lite-posters`) в меню шестерёнки и на `/settings/posters` (включая докачку отсутствующих файлов фоновым заданием). Подробности — в [docs/06-operations.md](docs/06-operations.md).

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
tests/             pytest (49 тестов: API, сервисы, провайдеры без сети, веб, демо-данные)
docs/              база знаний: требования, архитектура, модель данных, API, провайдеры, эксплуатация, тесты, журнал
skills/            скилл OpenCode для наполнения
scripts/           backup.sh, restore.sh, load_test.py
```

## Безопасность

Сервис локальный, однопользовательский, без авторизации, слушает только `127.0.0.1`. Секреты хранятся в `.env`; `.env`, `.env.*` (кроме `.env.example`), `data/` и `backups/` исключены из git и Docker-контекста; в репозитории и истории git нет ключей и локальных данных (аудит перед v1.0 — в [docs/09-release-v1.0.md](docs/09-release-v1.0.md)). Не публикуйте порты в интернет.
