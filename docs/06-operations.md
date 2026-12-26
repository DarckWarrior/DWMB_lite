# Эксплуатация

## Docker Compose

Сервисы (`compose.yaml`):

| Сервис | Назначение | Особенности |
|---|---|---|
| `db` | PostgreSQL 17 (alpine) | том `pgdata`, healthcheck `pg_isready`, порт `127.0.0.1:${DB_PORT:-5433}` (для разработки/тестов; можно убрать в продакшене) |
| `migrate` | одноразовый `alembic upgrade head` | запускается до `web`/`worker`, `restart: "no"` |
| `web` | uvicorn `dwmb.main:app` | том `media_data` в `/data/media`, healthcheck `/healthz`, порт `127.0.0.1:${APP_PORT:-8000}` |
| `worker` | `python -m dwmb.worker` | том `media_data`, обрабатывает таблицу `jobs` |

Все сервисы приложения используют непривилегированного пользователя `appuser` (uid 1000).

Проект Docker Compose называется `dwmb_lite` (`name:` в `compose.yaml`): контейнеры получают имена `dwmb_lite-*`, а тома — `dwmb_lite_pgdata` и `dwmb_lite_media_data`.

### Команды

```bash
cp .env.example .env            # заполнить ключи провайдеров при необходимости
docker compose up -d --build    # собрать и запустить
docker compose ps               # статусы (web должен быть healthy, migrate — exited 0)
docker compose logs -f web worker
docker compose restart web worker
docker compose down             # остановить без удаления данных
docker compose down -v          # остановить и УДАЛИТЬ тома (БД и медиа!)
```

> Переменные окружения из `.env` передаются в контейнеры только при их создании. После правки `.env` (например, добавления `GOOGLE_BOOKS_API_KEY`) выполните `docker compose up -d --build` или `docker compose up -d --force-recreate`, иначе контейнеры продолжат работать со старыми значениями. Статус ключей виден на странице `/settings/providers`.

Проверка после запуска:

```bash
curl -sS http://127.0.0.1:8000/healthz
# {"status":"ok","app":"DWMB lite"}
curl -sS http://127.0.0.1:8000/api/v1/categories
open http://127.0.0.1:8000        # сайт
open http://127.0.0.1:8000/docs   # OpenAPI
```

Запуск на других портах (если порт занят):

```bash
DB_PORT=5434 APP_PORT=8001 docker compose up -d --build
```

> Внимание: если порт `5433` уже занят другим контейнером (например, dev-базой), используйте `DB_PORT=5434` или остановите dev-базу.

## Переменные окружения

| Переменная | По умолчанию | Описание |
|---|---|---|
| `APP_NAME` | `DWMB lite` | название в интерфейсе |
| `APP_ENV` | `development` | окружение |
| `DATABASE_URL` | `postgresql+asyncpg://dwmb:dwmb@127.0.0.1:5433/dwmb` | для локальных команд; в compose переопределяется на `db:5432` |
| `MEDIA_DIR` | `./data/media` | каталог обложек (в compose — `/data/media`) |
| `TZ` | `Europe/Moscow` | часовой пояс отображения дат |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | `dwmb` | учётные данные БД для compose |
| `DB_PORT` / `APP_PORT` | `5433` / `8000` | публикуемые порты на `127.0.0.1` |
| `TMDB_API_KEY` | пусто | ключ TMDB v3 или read token v4 |
| `GOOGLE_BOOKS_API_KEY` | пусто | ключ Google Books (желателен) |
| `OMDB_API_KEY` | пусто | ключ OMDb (внешние рейтинги) |
| `MUSICBRAINZ_USER_AGENT` | `DWMB-lite/0.2 (local-media-library)` | обязательный User-Agent MusicBrainz |
| `HARDCOVER_API_TOKEN`, `DISCOGS_TOKEN` | пусто | зарезервированы для будущих провайдеров |
| `WORKER_POLL_INTERVAL` | `2.0` | период опроса заданий worker-ом, с |
| `PROVIDER_REQUEST_TIMEOUT` | `25.0` | таймаут HTTP-запросов к провайдерам, с |

Секреты и локальные данные не коммитятся: `.env`, `data/`, `backups/` исключены в `.gitignore` и `.dockerignore`.

## Миграции и обслуживание БД

```bash
# локально (dev-база на 127.0.0.1:5433)
uv run alembic upgrade head
uv run alembic check          # сверка моделей и миграций
uv run alembic downgrade -1

# в контейнере
docker compose run --rm migrate
docker compose exec web alembic current
docker compose exec web alembic check   # сверка ORM и миграций (ожидается «No new upgrade operations detected»)
```

Переиндексация поиска (после ручных правок в БД, массовых операций):

```bash
curl -sS -X POST http://127.0.0.1:8000/api/v1/admin/reindex
# или в веб-интерфейсе: /jobs → «Переиндексировать поиск»
```

Обычно переиндексация не нужна: поисковый документ обновляется сервисами при создании/изменении сущностей, названий, связей, импорте и объединении дублей.

## Фоновый worker

- Забирает самое старое задание `queued`, переводит в `running`, выполняет, пишет `result`/`error` и `finished_at`.
- При старте возвращает зависшие `running` в `queued`.
- Задания: `enrich_batch`, `import_batch`, `load_episodes`, `load_members`, `reindex`, `reload_posters`. Статус — `GET /api/v1/jobs/{id}` или страница `/jobs` (доступна из меню шестерёнки).
- Незавершённое задание `running` можно вернуть в очередь перезапуском worker-а.

## Экспорт и импорт базы данных через веб-интерфейс

Помимо полного резервного копирования (БД + медиа), доступен перенос только базы данных в JSON-формате `dwmb-lite-db` версии 1. В интерфейсе он находится в меню шестерёнки («Экспорт базы данных», «Импорт базы данных») и на странице `/settings/database`.

- **Экспорт** (`GET /settings/database/export` или `GET /api/v1/admin/database/export`) скачивает согласованный снимок 13 таблиц с сохранением `id` и дат. Производный поисковый индекс и файлы обложек в файл не входят: медиа остаётся в томе `media_data`.
- **Импорт** (`POST /settings/database/import`, поле `file`, или `POST /api/v1/admin/database/import`) проверяет формат и типы полей (файл до 100 МБ), затем одной транзакцией заменяет данные всех таблиц, сохраняет `id`, пересобирает поисковый индекс и сбрасывает identity-последовательности на `max(id)+1`. При любой ошибке транзакция откатывается и текущая база остаётся без изменений.
- Импорт заменяет **все** данные, включая категории, типы связей, списки, оценки, рецензии, задания и кэш провайдеров. Перед импортом сохраните экспорт текущей базы. Не запускайте импорт во время активных фоновых заданий, чтобы не оборвать работу worker-а.

```bash
# скачать JSON-экспорт базы
curl -sS -o dwmb-lite-db.json http://127.0.0.1:8000/api/v1/admin/database/export

# загрузить экспорт (полная замена данных БД)
curl -sS -X POST http://127.0.0.1:8000/api/v1/admin/database/import \
  -F 'file=@dwmb-lite-db.json;type=application/json'
```

Для полной резервной копии базы вместе с медиафайлами по-прежнему используйте `scripts/backup.sh` и `scripts/restore.sh`.

## Экспорт и импорт постеров

Файлы постеров можно переносить отдельно от базы, не скачивая их заново из интернета: в меню шестерёнки («Экспорт постеров», «Импорт постеров») и на странице `/settings/posters`.

- **Экспорт** (`GET /settings/posters/export` или `GET /api/v1/admin/posters/export`) отдаёт ZIP `dwmb-lite-posters` v1: `manifest.json` с метаданными `media_assets` и SHA-256, оригиналы `posters/...` и превью `thumbs/...`. ZIP формируется потоково (`ZIP_STORED`, без пересжатия уже сжатых изображений) и не занимает всю память. Файлы, отсутствующие на диске, пропускаются.
- **Импорт** (`POST /settings/posters/import`, поле `file`, флаг `replace=1`, или `POST /api/v1/admin/posters/import`) сначала проверяет манифест, пути, размеры и SHA-256, затем атомарно записывает файлы и обновляет/создаёт `media_assets` в одной транзакции. Постеры сопоставляются по `entity_id`; сущности, отсутствующие в БД, пропускаются; существующие файлы по умолчанию не перезаписываются (для замены включите «Заменять существующие постеры»). При ошибке изменения БД откатываются, созданные в этом импорте файлы удаляются.
- **Объём и огромные базы:** ограничения одного архива — до 200 000 постеров, 8 ГБ (архив и распакованный объём), 15 МБ на оригинал, 5 МБ на превью, 64 МБ на манифест. Память не растёт пропорционально архиву (потоковый экспорт, чтение ZIP из временного файла загрузки), но браузеру и диску всё равно нужен размер архива. Для очень больших коллекций (десятки тысяч постеров, гигабайты) выгружайте части по диапазону ID (`?from_id=1&to_id=5000`, на странице есть поля диапазона) и импортируйте части по очереди — импорт аддитивный и не заменяет базу. Для полного резервного копирования всего тома `media_data` без HTTP по-прежнему удобнее `scripts/backup.sh`/`restore.sh`.
- **Докачка отсутствующих постеров:** если архива нет, на `/settings/posters` можно поставить фоновое задание `reload_posters` (или `POST /api/v1/admin/posters/reload` с `{"limit": 100}`, до 1000 сущностей за запуск). Worker скачивает только файлы, отсутствующие на диске, по сохранённым `media_assets.source_url` или `entities.poster_url` — без поисковых запросов к API провайдеров и без повторной загрузки уже имеющихся постеров. Это легче полной перезаливки через обогащение; запускайте задание повторно, пока `remaining` в результате не станет 0 либо пока ошибки не будут разобраны.

```bash
# скачать все постеры
curl -sS -o dwmb-lite-posters.zip http://127.0.0.1:8000/api/v1/admin/posters/export

# скачать диапазон ID сущностей (для больших баз)
curl -sS -o dwmb-posters-1-5000.zip \
  'http://127.0.0.1:8000/api/v1/admin/posters/export?from_id=1&to_id=5000'

# импортировать постеры (без замены существующих; добавьте -F replace=true для замены)
curl -sS -X POST http://127.0.0.1:8000/api/v1/admin/posters/import \
  -F 'file=@dwmb-lite-posters.zip;type=application/zip'

# поставить в очередь докачку до 100 отсутствующих постеров
curl -sS -X POST http://127.0.0.1:8000/api/v1/admin/posters/reload \
  -H 'Content-Type: application/json' -d '{"limit": 100}'
```

Сценарий переноса медиатеки целиком: экспорт БД (`dwmb-lite-db`) + экспорт постеров (`dwmb-lite-posters.zip`); на новом экземпляре импорт БД, затем импорт постеров (файлы восстановятся по `entity_id`). Медиа без постеров (будущие роли) и прочие файлы тома переносятся полным бэкапом `media_data`.

## Резервное копирование и восстановление

Скрипты (`scripts/backup.sh`, `scripts/restore.sh`) работают с запущенным стеком Docker Compose из корня проекта и сохраняют полную копию БД и тома `media_data` (в отличие от JSON-экспорта, который содержит только базу).

```bash
./scripts/backup.sh
# создаёт backups/db_YYYYmmdd_HHMMSS.dump (pg_dump --format=custom)
# и      backups/media_YYYYmmdd_HHMMSS.tar.gz (архив тома media_data)
```

Восстановление:

```bash
./scripts/restore.sh backups/db_YYYYmmdd_HHMMSS.dump backups/media_YYYYmmdd_HHMMSS.tar.gz
```

Скрипт останавливает `web` и `worker`, делает `pg_restore --clean --if-exists --no-owner`, распаковывает медиа в `/data/media`, запускает `web`/`worker` обратно. Рекомендуется сначала проверить восстановление на отдельном стенде (`docker compose -p dwmb-restore ...`).

Ручной вариант без скриптов:

```bash
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' > backup.dump
docker compose run --rm -T --no-deps --entrypoint tar worker -czf - -C /data/media . > media.tar.gz
```

Храните копии вне каталога проекта (например, синхронизируемый диск) — `backups/` в `.gitignore`.

## Обновление приложения

```bash
git pull
docker compose build
docker compose up -d            # migrate применит новые миграции, затем перезапустятся web и worker
docker compose ps
```

## Типовые проблемы

| Симптом | Причина / решение |
|---|---|
| `web` не стартует, в логах ошибка подключения к БД | `db` ещё не готова или неверные `POSTGRES_*`; `docker compose ps`, `docker compose logs db` |
| `migrate` завершился с ошибкой | смотрите `docker compose logs migrate`; исправьте БД/миграцию, затем `docker compose up -d` |
| `providers` показывает `configured: false` | не задан ключ/токен в `.env`; после правки `.env` нужен `docker compose up -d` (пересоздаст контейнеры) |
| 409 `possible_duplicate` при создании | найден похожий объект; проверьте `candidates` (веб покажет предупреждение), при необходимости `force=true` |
| 409 `conflict` по внешнему ID | этот ID уже привязан к другой сущности; объедините дубли через `POST /api/v1/entities/merge` |
| Задание висит в `queued` | не запущен `worker`: `docker compose ps worker`, `docker compose logs worker` |
| Поиск не находит новую сущность | документ пересобирается сервисом; если данные менялись вручную — `POST /api/v1/admin/reindex` |
| MusicBrainz отвечает 503/429 | сработали ретраи; проверьте `MUSICBRAINZ_USER_AGENT` (осмысленный контакт) и не запускайте несколько импортов параллельно |
| У музыкальной записи нет обложки / битый URL | при импорте срабатывают фолбэки Cover Art Archive → Deezer → iTunes; для старых записей вызовите `services.enrichment.ensure_music_cover(session, settings, entity_id=...)` (альбом копирует обложку песням треклиста). В интерфейсе битый внешний URL скрывается обработчиком `onerror` и заменяется заглушкой |
| Нельзя изменить/удалить тип связи | системные типы (`is_system=true`) не удаляются; используемый тип нельзя удалить, а сужение допустимых шаблонов при существующих несовместимых рёбрах возвращает 409 — сначала поправьте/удалите рёбра на `/settings/relations` |

## Разработка без Docker для приложения

```bash
export PATH="$HOME/.local/bin:$PATH"
docker compose up -d db                 # только PostgreSQL (127.0.0.1:5433)
uv sync
uv run alembic upgrade head
uv run uvicorn dwmb.main:app --reload   # сайт на 127.0.0.1:8000
uv run python -m dwmb.worker            # в отдельном терминале
```

Для тестов используется отдельная БД `dwmb_test` на том же сервере (создаётся автоматически, см. `docs/07-testing.md`).
