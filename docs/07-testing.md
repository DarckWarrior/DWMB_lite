# Тестирование

## Команды

```bash
export PATH="$HOME/.local/bin:$PATH"
uv sync
uv run ruff format --check .
uv run ruff check .
uv run mypy src
uv run pytest -q
```

Тесты требуют PostgreSQL 17 на `127.0.0.1:5433` (dev-контейнер `docker compose up -d db` или отдельный контейнер). По умолчанию используется БД `dwmb_test`; URL переопределяется `TEST_DATABASE_URL`:

```bash
docker run -d --name dwmb-dev-db -p 127.0.0.1:5433:5432 \
  -e POSTGRES_DB=dwmb -e POSTGRES_USER=dwmb -e POSTGRES_PASSWORD=dwmb postgres:17-alpine

TEST_DATABASE_URL=postgresql+asyncpg://dwmb:dwmb@127.0.0.1:5433/dwmb_test uv run pytest -q
```

`tests/conftest.py`:

- пересоздаёт тестовую БД (`DROP DATABASE ... WITH (FORCE)` / `CREATE DATABASE`) и накатывает `alembic upgrade head` один раз за сессию;
- задаёт `DATABASE_URL`, временный `MEDIA_DIR` и `SEED_DEMO_DATA=false` до импорта настроек (демо-наполнение тестируется отдельно);
- сбрасывает кэш движка (`dispose_engine`) после каждого теста;
- очищает таблицы `TRUNCATE ...` (включая `app_state` и `relation_types`) и засеивает системные категории/списки/типы связей (`seed_defaults`);
- предоставляет фикстуры `db_session` и `client` (HTTP-клиент к FastAPI через `httpx.ASGITransport`, без реального сокета).

> Не запускайте тесты одновременно с нагрузочным тестом на той же БД: тесты пересоздают `dwmb_test`.

## Что покрыто (115 тестов)

### `tests/test_core_api.py` (5)

- `test_health` — `/healthz` (`status=ok`, `version=1.0`).
- `test_default_categories_and_lists` — 20 системных категорий (включая `season` → «Сезон», `anime-season` → «Сезон аниме», `clip` → «Видео-Клип», `amv`, `cartoon-clip` и `franchise` → «Коллекция»), 9 обычных системных списков и 7 автосписков, справочник типов связей (включая `member_of`).
- `test_create_entity_dedup_and_detail` — создание сущности, альтернативные названия, внешние ID, 409 `possible_duplicate`, `force=true`, `POST /dedup/check`.
- `test_anime_not_in_film_search` — аниме-фильм не попадает в поиск по категории `film`, но находится по `anime-film` и разделу `video`.
- `test_database_export_import_and_validation` — JSON-экспорт (`format`, версия, 13 таблиц, даты/`Numeric`, `Content-Disposition`, `Cache-Control: no-store`), импорт снимка после изменения БД: сохраняются `id`, сущности, рейтинг, рецензии, метаданные, связи и списки с флагами; пересобирается поиск; последовательности сбрасываются на `max(id)+1`; ошибки пустого/битого JSON, неверного формата, отсутствующей таблицы и типа поля дают `422`; нарушение CHECK-ограничения откатывает импорт целиком и не ломает базу и `id`.

### `tests/test_features.py` (8)

- `test_relations_rules_and_cycles` — допустимые пары шаблонов, запрет самосвязей/недопустимых рёбер/дублей, `related_to`.
- `test_relation_edit_delete_and_category_custom` — пользовательская категория, `PATCH /relations/{id}` (позиция/атрибуты, частичное обновление, 404), удаление связи, защита системной категории.
- `test_clip_member_of_and_collection_renaming` — системные категории «Видео-Клип»/«AMV»/«Мульт-Клип»/«Коллекция», `member_of` (artist → person, обратная подпись «входит в состав»), запрет неверного направления, `performed_by` для клипа, `contains` коллекции с клипом.
- `test_lists_ratings_reviews` — пользовательские списки, bulk-добавление, даты членства, оценки 1..10, рецензии (ручные/внешние/с `external_id`), системные списки.
- `test_list_item_flags_filters_and_sorting` — API списков: флаги `to_download`/`downloaded` при добавлении и `PATCH` (частичное обновление, сброс, `dated_at: null` → 422, 404), выборки по названию, множественным оценкам (повтор и запятая, `none`), категориям, году, дате и флагам, `filtered_count`/`entity_count`, сортировки `title_asc`/`title_desc`, `rating_*`, `year_*`, `dated_asc`, `category_asc`, `to_download_desc`, `downloaded_desc`, неизвестная сортировка.
- `test_search_filters_fuzzy_and_sort` — FTS, фильтры (категория, раздел, годы, жанр, страна, список, оценка, персона), нечёткий поиск (опечатки), сортировки, пагинация.
- `test_merge_entities` — `POST /entities/merge`: перенос связей/названий/внешних ID/рецензий/списков/медиа, удаление источника, пересборка документов.
- `test_editable_relation_types_crud_and_validation` — CRUD `/api/v1/relation-types`, создание пользовательского типа и использование в рёбрах, запрет дубля кода/сужения правил при существующих связях/удаления системного или используемого типа, особые пары `allowed_pairs`.

### `tests/test_providers.py` (19)

Провайдеры тестируются без сети: `httpx.MockTransport` подменяет `enrichment.make_http_client` (и `covers.make_http_client` для обложек, `collections.make_http_client` для коллекций); фикстуры повторяют ответы TMDB (включая коллекцию «Моана. Коллекция» `/search/collection` + `/collection/10`, пустую часть коллекции «Моана 3» без даты и галереи `/images`), Open Library (включая `covers[]`), Google Books (включая `imageLinks`), MusicBrainz (включая `member of band` и JSON Cover Art Archive), iTunes (исполнители/альбомы/песни/клипы), Deezer (поиск/артист/альбом/трек), Discogs (поиск/артист с составом/релизы) и OMDb, PNG-обложка генерируется Pillow.

- `test_tmdb_provider_mapping` — поиск/загрузка фильма и сериала TMDB, включая жанры и ключевые слова (`keywords.keywords` у фильма и `keywords.results` у сериала), `source_url` кандидатов (`/movie/{id}`, `/tv/{id}`), а также `source_url` AniList/Open Library/Google Books/MusicBrainz/iTunes/TMDB-коллекций.
- `test_apply_tmdb_creates_people_media_and_protects_manual` — создание людей, связей, сохранение обложки и превью; обложки персон (`profile_path`) скачиваются локально; `fill_empty` не перезаписывает ручные поля (включая `meta.keywords`), `overwrite` перезаписывает.
- `test_tmdb_collection_franchise_and_artist_releases` — поиск/загрузка коллекции TMDB (`collection:10`) как коллекции (`franchise`) с описанием/обложкой и связями `contains` на части; части получают `meta.release_date` из `parts`; пустая часть без названия/даты отбрасывается, позиции перенумерованы; идемпотентный повтор; поиск релизов исполнителя MusicBrainz (`arid:{mbid}`) с сортировкой по году.
- `test_apply_album_songs_artist_and_reuse` — альбом, треки, исполнитель; обложка альбома копируется песням; песня без обложки восстанавливает её из альбома при обогащении; повторный импорт переиспользует песни, новый альбом добавляет своё ребро `contains` с номерами.
- `test_apply_book_and_enrich_with_google_books` — книга из Open Library + обогащение из Google Books (страницы, ISBN, издательство).
- `test_openlibrary_and_googlebooks_providers_mapping`, `test_musicbrainz_provider_mapping` — маппинг провайдеров, включая ключевые слова (`subject_places`/`subject_people`/`subject_times` Open Library и `tags` MusicBrainz без повторов жанров); `fetch_artist` возвращает участников `member_of` с ролями/годами и внешними ID.
- `test_itunes_clip_provider_and_apply` — поиск/загрузка клипа iTunes (`clip:1516825825`), метаданные (жанр, дата, длительность, превью), обложка, связь `performed_by` с исполнителем и фолбэк обложки исполнителя из Deezer.
- `test_provider_retry_after_backoff_and_errors` — `_get_json`: `Retry-After` числом и HTTP-датой, 5xx с экспоненциальным backoff, лимит попыток и 30 с, таймауты, сетевые ошибки, 404/400 без повторов, парсинг `parse_retry_after`.
- `test_provider_network_error_reports_cause_with_empty_message` — пустой `ConnectError` дополняется типом и текстом причины из цепочки (`ConnectionResetError`), чтобы в задании было видно, например, обрыв TLS.
- `test_provider_search_api_and_apply_endpoint` — `/providers`, `/providers/search`, `/providers/apply`, `/providers/enrich` (задание), `/providers/load-episodes` и `/providers/load-episodes/async`, OMDb-рейтинги.
- `test_import_batch_dry_run_commit_idempotent_and_resolve` — `dry_run` ничего не пишет, commit создаёт, повторный импорт обновляет, `/import/resolve`, пакетный endpoint и фоновое задание `import_batch`.
- `test_music_cover_fallback_providers_and_import` — выбор обложки Deezer с проверкой исполнителя/названия, фолбэк iTunes (`C-4`/`C4`), импорт альбома с 404 Cover Art Archive и сохранением обложки Deezer + копированием песне, `ensure_music_cover` для отдельной песни.
- `test_itunes_album_and_song_provider_mapping` / `test_deezer_provider_album_song_and_releases` — поиск/загрузка альбомов и песен Apple Music и Deezer, треклисты, метаданные, обложки, связи `performed_by`/`contains`, `search_artist_releases`.
- `test_discogs_provider_artist_members_and_release` — Discogs с токеном: поиск исполнителей/релизов, состав группы (`members[]` → `member_of` с ролями участник/бывший участник), релиз с треклистом и длительностями, запросы `artists/{id}/releases`.
- `test_discogs_artist_members_search_and_load` / `test_artist_releases_provider_selection` — выбор провайдера в сервисах: состав Discogs и загрузка участника в карточку, поиск релизов Deezer с сортировкой по году и применение альбома Deezer с треками/исполнителем.

### `tests/test_web.py` (23)

- `test_web_pages_and_not_found` — главная, поиск, списки, статистика, категории, импорт, задания, настройки (`/settings`, `/settings/relations`, `/settings/providers`, `/settings/interface`, `/settings/database`, `/settings/posters`, `/settings/tags`), статика (`Cache-Control: no-cache`), 404; меню шестерёнки с экспортом/импортом БД и постеров.
- `test_web_entity_create_duplicate_warning_and_edit` — создание через форму, предупреждение о дубле и `force`, редактирование (включая `genres` и `keywords` через запятую и их отображение в карточке), ошибки валидации.
- `test_web_entity_card_actions` — рейтинг, рецензии, списки, связи (ленивый блок и партиал, добавление/редактирование/удаление через UI), загрузка постера, удаление.
- `test_web_music_cards` — карточка исполнителя (спойлеры альбомов с треками), альбома, песни (ленивые связи «Входит в»).
- `test_web_series_franchise_audiobook_cards` — сериал (загрузка эпизодов заданием и отображение по сезонам), коллекция (состав, сортировка по дате выхода по умолчанию, переключатели сортировки и inline-добавление существующей сущности), аудиокнига (вариант книги, описание первоисточника).
- `test_collection_composition_release_sort_and_watch_order` — состав коллекции: сортировка по дате выхода по умолчанию (полная дата, год как начало, запись без даты в конце, tie-break по `position`), переключение на «Порядок просмотра» (fallback `position`), режим редактирования с drag-and-drop/стрелками, сохранение `watch_position` 1..N через веб-форму, независимость от даты выхода, добавление новой связи в конец порядка, REST `PUT /entities/{id}/composition/order` и ошибки `422` для дублей/неполного состава/не-коллекции.
- `test_web_import_and_jobs` — HTMX-импорт (`/import/search`, `/import/apply`, `/import/batch` dry-run и commit, `/import/resolve`), ссылки «Карточка провайдера ↗» на исходные карточки, отсутствие дублирующей строки `IMDb ID` в карточке при сохранении `meta.imdb_id` и ссылки IMDb в «Внешних ID», enrich-задание, `load_episodes`, reindex, удаление задания.
- `test_web_lists_categories_and_stats` — создание/переименование/удаление списков, даты членства, раздельные столбцы категории и года, сортировка по оценке одной кнопкой (`rating_desc`/`rating_asc`), категории, статистика и ссылки на поиск.
- `test_web_list_sorting_filters_flags_numbering` — страница списка: нумерация строк, порядок заголовков сортировки и полей выборок (Название, Оценка, Категория, Год, Дата, Скачать, Скачано), CSS-классы полей сетки выборок и компактных флагов, переключение направления сортировки по названию и оценке одной кнопкой со стрелкой, псевдоним `sort=title`, чекбоксы «Скачать»/«Скачано» (`POST .../flags`, снятие флага, ошибка неизвестного поля), выборки по всем полям, мультивыбор оценок/категорий, счётчик «Найдено X из Y», сохранение сортировки и выборок в ссылках и редиректах (`notice` через `&`, без второго `?`), HTMX-партиал результатов.
- `test_web_search_filters_fuzzy_and_pagination` — поиск через UI, фильтры, сортировки, пагинация.
- `test_web_merge_route` — объединение дублей из UI.
- `test_web_header_and_relation_order` — выпадающие меню «Видео» (`group=films|series|cartoons|cartoon-series|anime-films|anime-series|video-clips|amv|cartoon-clips`), «Музыка» (`category=artist|album|song`), «Коллекции», шестерёнка с «Заданиями»/«Категориями», единый контейнер шапки/тела (`.container` вложен в `.navbar`, а `.main-nav` распределяет пункты по ширине), бренд-ссылка «DWMB lite» на `/`, версионированные URL статики, футер без `DWMB v0.2`, единый порядок групп связей (связанные, режиссёры, актёры) в полном партиале.
- `test_web_import_htmx_bulk_and_franchise` — поиск коллекций TMDB для категории «Коллекция», HTMX-импорт без перехода на карточку (ссылка в новом окне), массовый импорт отмеченных чекбоксов заданием `import_batch`, опрос `/jobs/{id}/status`, локальные обложки персон.
- `test_web_artist_album_search_and_bulk_load` — карточка исполнителя: поиск альбомов (`/artist-releases`), загрузка выбранных альбомов с треками (`/load-releases` → `import_batch`), статус задания со ссылками.
- `test_web_settings_hub_relations_and_providers` — хаб настроек (включая карточку «Жанры и теги»), `/settings/relations` (фильтры, создание/ошибки/редактирование/удаление связи), `/settings/providers` (статус ключей без раскрытия значения, «без ключа»/«задана»), `/settings/interface`; карточка «База данных» в хабе.
- `test_web_database_export_import_page` — `/settings/database`: форма импорта и скачивание экспорта, счётчики таблиц, импорт через веб-форму с редиректом и уведомлением, восстановление поиска и удаление лишних данных, ошибки пустого файла/битого JSON/неверного формата без изменения базы.
- `test_web_artist_members_clip_card_and_lazy_relations` — блок «Состав» исполнителя (`member_of` с ролями/годами), обратная сторона у персоны, карточка клипа (`release_date`, длительность, жанры, отсутствие `preview_url` в HTML при сохранении в `meta`, inline-редактирование описания, `performed_by`), ленивые связи и 404 партиала.
- `test_web_relation_types_page` — страница `/settings/relation-types`: создание/редактирование/удаление типа через формы, ошибки валидации.
- `test_web_group_search_no_descriptions_and_alt_titles` — фильтры меню по всем видеокатегориям, включая раздельные `cartoon-series`, `anime-films`, `anime-series`, `video-clips`, `amv`, `cartoon-clips` (UI и API), совместимые объединённые группы `anime`/`clips`, отсутствие описаний в плитках выдачи, альтернативные названия под `<details>`; в `test_web_lists_categories_and_stats` — сортировка списка `rating_desc`/`rating_asc` (UI и API) и неоценённые в конце.
- `test_web_lazy_relation_groups_load_separately` — отдельные спойлеры по типам связей, отсутствие имён соседей и datalist в основном HTML, независимая загрузка только выбранной группы, 400 при неверном направлении.
- `test_web_artist_members_search_and_bulk_load` — поиск состава (`/artist-members`), чекбоксы и пометка «уже в базе», загрузка выбранных (`/load-members` → задание `load_members`), переиспользование персоны, связи `member_of` с ролями, повторная загрузка без дублей.
- В `test_web_entity_card_actions` проверяются: блок «Загрузить обложку» сразу под постером (выше рейтинга), списки одной строкой с tooltip даты и без формы даты в карточке (даты редактируются только на странице списка), отсутствие групп связей и datalist в первичном HTML карточки, ленивая форма добавления связи, блок «Описание» с inline-формой.

### `tests/test_posters.py` (2)

- `test_posters_export_import_roundtrip_and_validation` — ZIP-экспорт постеров (`format`, `format_version`, манифест, оригинал и превью, `Content-Disposition`, `Cache-Control: no-store`, `X-Poster-Assets`), восстановление файлов после удаления при сохранённых `media_assets` (счётчики `updated`/`skipped_existing`), замена постера (`replace=true/false`, удаление старого файла), фильтр по диапазону ID и ошибка неверного диапазона, пропуск отсутствующей сущности, ошибки пустого/не-ZIP файла, неверного формата, path traversal и SHA-256 без порчи текущих файлов.
- `test_web_posters_page_export_import_and_reload` — страница `/settings/posters`, карточка хаба и меню шестерёнки, скачивание и импорт архива через веб-форму, предупреждение об отсутствующих файлах, ошибки формы, фоновая докачка отсутствующих постеров (`POST /settings/posters/reload`, `POST /api/v1/admin/posters/reload`) с мок-HTTP: скачивание по `poster_url`/`source_url`, восстановление после удаления файла, отсутствие дублей `media_assets`.

### `tests/test_demo_seed.py` (2)

- `test_demo_seed_populates_all_categories_and_is_idempotent` — демо-набор создаёт 58 сущностей во всех 20 категориях (минимум по 2), 54 связи, оценки, рецензии, записи списков и поисковые документы для всех сущностей; проверяет открытые произведения и связи (`Прибытие поезда`, «Дракула» → «Носферату»), маркер `app_state`, идемпотентность повторного запуска.
- `test_demo_seed_skips_non_empty_database_and_does_not_reseed_after_clear` — непустая БД не дополняется демо-данными (ставится маркер `seeded=false`), а после ручной очистки повторное заполнение не происходит.

### `tests/test_covers.py` (8)

- `test_provider_cover_images_sources` — `cover_images` всех провайдеров на мок-HTTP: TMDB (фильм/сериал/эпизод, сортировка и лимиты галереи), Open Library (`covers[]`), Google Books (`imageLinks` с апгрейдом URL), MusicBrainz/Cover Art Archive (JSON `images[]`, `front-500`, 404/пусто, песня через релизы), iTunes (клип и портрет `artist:{id}`), плюс `AniList` в `test_anilist.py`.
- `test_cover_search_multiple_providers_current_and_filters` — кандидаты от двух провайдеров с дедупликацией URL, пометка `current` по `poster_url`, фильтры `provider`/`limit`, ошибки неизвестного провайдера и шаблона, отсутствие внешних ID.
- `test_cover_search_collects_provider_errors_and_recommends_without_current` — ошибка одного внешнего ID попадает в `errors`, остальные кандидаты возвращаются; без текущей обложки первый постер получает `recommended`; при полном отказе `candidates=[]`.
- `test_cover_apply_replaces_poster_files_and_keeps_entity_fields` — замена постера: новый локальный файл и превью, удаление старых файлов, обновление `poster_url`/`media_assets`, остальные поля `EntityDetail` не меняются.
- `test_cover_apply_rejects_foreign_url_and_keeps_poster_on_download_errors` — произвольный URL отклоняется до скачивания, сетевая ошибка и невалидное изображение не трогают старый постер и его файлы.
- `test_cover_artist_and_album_fallback_search_and_apply` — музыкальные фолбэки Deezer для исполнителя и альбома (`external_id = "entity:{id}"`) и их применение.
- `test_cover_api_search_apply_and_validation` — REST `POST /entities/{id}/covers/search` и `/covers/apply`, свежий `EntityDetail` и `MediaAssetRead`, `current` после замены, `422` на чужой URL, `400` на неизвестного провайдера и ошибку провайдера, `404` для несуществующей сущности, валидация `limit`.
- `test_cover_web_panel_search_apply_and_errors` — ленивая панель в карточке и fallback-страница, HTMX-поиск и полный рендер, чипы текущей/рекомендуемой обложки, применение через HTMX и редирект `303`, ошибки поиска/применения, сохранение остальных полей, удаление старых файлов, `404` для несуществующей сущности.

### `tests/test_auto_lists.py` (2)

- `test_auto_lists_counts_search_stats_and_lock` — 9 сущностей (две полные и по одной с пропуском обложки, связей, внешнего ID, жанров/тегов, описания, рецензий, списков): проверяет `is_auto`, вычисляемые `entity_count`/элементы и `ListDetail` для всех 7 автосписков, фильтр `/search?list=...` и `list_id`, `StatsResponse.incomplete` (счётчики, `list_id`, `list_slug`, `search_url`) и отсутствие автосписков в `by_list`, полные сущности не попадают в выборки; API-запреты `POST/PATCH/DELETE` для автосписка и его элементов (`409`); пересчёт после заполнения описания.
- `test_auto_lists_web_pages_filters_and_readonly` — страница `/lists` с блоком «Автосписки», страница автосписка только для чтения (без формы добавления и POST-форм, пояснение), фильтры/сортировки и HTMX-партиал, поиск `/search?list=missing-poster`, блок статистики «Не полностью заполненные сущности» со ссылками на списки и поиск, отклонение веб-форм изменения автосписка, отсутствие автосписков в форме добавления в карточке.

### `tests/test_collections.py` (10)

- `test_collection_search_apply_links_existing_entities_and_is_idempotent` — поиск коллекции TMDB по существующей записи (`collection:10`, рекомендация, `match_score`), сохранение с переиспользованием существующих частей «Моана»/«Моана 2» без дублей, связывание текущей записи, попытки `scope=collection`/`scope=collections`, повторный поиск (`existing_entity_id`, `in_collection`) и идемпотентное повторное применение.
- `test_collection_apply_links_series_not_in_tmdb_parts_manually` — сериал, которого нет в `parts` коллекции TMDB, при явном сохранении коллекции добавляется в неё вручную (`linked_current=true`, `link_created=true`, `attached_manually=true`, без предупреждений), отчёт содержит флаг, HTMX-уведомление «добавлена в состав вручную»; повторное применение не дублирует связь.
- `test_collection_search_validation_unconfigured_and_belongs_to_collection` — рекомендация и добавление коллекции из кэшированного `belongs_to_collection` (`source_records`), владелец внешнего ID, сообщение при отсутствии ключа TMDB, валидация `provider`/`external_id`, ошибка провайдера с сохранением кэшированного кандидата, конфликт при попытке перезаписать сущность-коллекцию.
- `test_check_collections_links_unlinked_by_title_year_and_external_id` — фоновая проверка: привязка новых несвязанных дублей по названию и году и по `tmdb movie:{id}` из `source_records.payload.parts` сохранённой коллекции, пропуск при несовпадении года (`unmatched`), попытки `scope=collections`, повторный запуск без обработки и `retry_failed`.
- `test_check_collections_skips_repeated_collection_traversal_and_retries_failed` — обход сохранённой коллекции TMDB один раз с записью попытки, пропуск при следующем запуске (счётчик HTTP-запросов), повторный обход с `retry_failed=true`, фиксация ошибки обхода (`status=error`) и повтор в следующем запуске.
- `test_check_collections_discovers_collections_via_cache_and_provider` — поиск коллекций в фоновом скане: фильм с кэшированным `belongs_to_collection` сохраняет коллекцию через `collection_apply` (один запрос `/collection/10`), вторая часть привязывается из обновлённого снимка без повторного запроса, фильм без кэша получает коллекцию через `GET /movie/{id}` и `/collection/{id}`; проверяются `collections_created`, привязка, попытки, прогресс-callback и отсутствие повторной обработки.
- `test_check_collections_rechecks_legacy_unmatched_attempts` — старая отметка `unmatched` с текстом «Не найдено в сохранённых коллекциях» перепроверяется автоматически и заменяется на `matched`; новая отметка без проверки TMDB защищает запись от повторного скана.
- `test_check_collections_discovery_provider_failure_cooldown` — ошибка `GET /movie/{id}` фиксируется (`error`), после 5 повторов провайдер пропускается для оставшихся записей пакета по cooldown (счётчик HTTP-запросов остаётся 5).
- `test_collections_api_search_apply_and_background_job` — REST `collections/search`, `collections/apply` (сущность, коллекция, отчёт, связи), ошибки `422`/`400`/`404`, `POST /admin/collections/check` и выполнение задания `check_collections` с привязкой новой записи.
- `test_collections_web_panel_apply_settings_and_jobs` — кнопка «Найти коллекцию» и ленивая HTMX-панель/fallback-страница, HTMX-поиск и полный рендер, применение через HTMX и редирект `303` с уведомлением, отображение состава коллекции и связи «Входит в», ошибки, `/settings/collections` (счётчики, валидация лимита, постановка задания, подпись в `/jobs`).

### `tests/test_refresh.py` (7)

- `test_refresh_missing_posters_and_relations_via_api` — страницы настроек с кнопками и счётчиками, API `POST /admin/refresh-missing`, задание `refresh_missing` для `scope=posters` (поиск TMDB по названию/году, создание обложки, внешнего ID и связи `directed_by`), следующая запись для `scope=relations` с мок-HTTP, запись попытки `unmatched`, повторный запуск с `retry_failed=true`.
- `test_refresh_missing_tags_via_web_and_api` — страница `/settings/tags` и карточка в хабе, валидация лимита, форма `/settings/tags/enrich` с заданием `refresh_missing` (`scope=tags`): выбираются сущности без жанров/ключевых слов, ручные жанры сохраняются (`fill_empty`), добавляются ключевые слова TMDB и внешний ID, считаются `tags_updated` и попытки `scope=tags`; полностью заполненные сущности, персоны и клипы с заполненными жанрами пропускаются; повторный запуск через API с `scope=tags` ничего не обрабатывает.
- `test_refresh_via_web_forms_and_relation_scope` — веб-форма `/settings/relations/enrich`, валидация лимита, обновление связей без замены существующей загруженной обложки, создание внешнего ID и попытки.
- `test_refresh_retries_provider_after_cooldown_without_duplicate_prefix` — сетевая ошибка TMDB на первой записи кэшируется только на время cooldown (вторая запись в пределах заданного в тесте 30 с пропускает провайдера), после истечения паузы провайдер пробуется снова и третья запись успешно сопоставляется; префикс провайдера в сообщении не дублируется.
- `test_refresh_missing_applies_cooldown_after_apply_failure_and_reports_progress` — сбой `GET /movie/{id}` при применении уже найденного внешнего ID включает cooldown: вторая запись того же провайдера не делает HTTP-запросов; проверяются 5 повторов первой записи, сообщения без двойного префикса и snapshots `progress_callback` после каждой записи.
- `test_execute_job_persists_intermediate_progress` — `execute_job` сохраняет в `jobs.result` промежуточный срез с `in_progress: true` без `items` во время выполнения, а после завершения заменяет его полным результатом; `JobRead` содержит `updated_at`.
- `test_refresh_missing_skips_ambiguous_candidates` — при двух равнозначных кандидатах сущность не изменяется (нет обложки/связей/внешних ID), попытка помечается `ambiguous`.

### `tests/test_anilist.py` (3)

- `test_anilist_provider_search_and_fetch` — поиск и загрузка AniList через GraphQL-мок: варианты названий и синонимы, `TV_SHORT` → `series`, обложка, описание с очисткой HTML, жанры и ключевые слова из `tags` (без спойлеров и дублей жанров, по убыванию ранга), студии из `studios.edges` (`meta.studio`), staff (`directed_by`/`written_by` только для значимых ролей), озвучка (`starring`), внешние ID и метаданные; `cover_images` возвращает `extraLarge`, `large` и `bannerImage`.
- `test_anilist_provider_season_template` — поиск и загрузка с шаблоном `season`: кандидат и payload получают шаблон `season`, сохраняются эпизоды, staff и озвучка.
- `test_refresh_falls_back_to_anilist_with_exact_year` — при ошибке TMDB задание переходит к AniList, принимает единственного кандидата с точным годом при кросс-языковом названии (`match_strategy=exact_year`), сохраняет обложку, связи и внешний ID AniList.

### `tests/test_rescan.py` (14)

- `test_rescan_reference_web_and_api` — поле `reference` в панели пересканирования, поиск кандидата по TMDB-ссылке и по URL, вставленному в поле запроса, REST `rescan/search` с `reference` (`tmdb movie:27205`), кнопки «Сравнить поля»/«Добавить источник», ошибка нераспознанной ссылки.

- `test_replace_replaces_fields_media_ids_relations_and_source` — `replace` у существующей сущности: смена названия/категории/описания/годов/`meta`, замена названий, внешних ID, обложки (старые файлы удаляются), managed- и несовместимых связей, `source_records`; поисковые документы сущности и соседа пересобираются.
- `test_replace_keeps_current_category_when_template_matches` — при совпадении шаблона провайдера текущая категория сохраняется (`cartoon` остаётся `cartoon` при шаблоне `movie`).
- `test_replace_uses_explicit_category` — явно переданная категория (`anime-film`) применяется и отражается в `category_changed`.
- `test_replace_conflict_raises_before_any_mutations` — занятый внешний ID даёт `ConflictError` с `existing_entity_id`/`existing_entity_title`; поля, медиа, связи, `source_records` и поисковый документ не изменяются, новые сущности не создаются.
- `test_replace_preserves_series_episode_contains` — валидная структурная связь `series → episode` с атрибутами сезона/эпизода сохраняется после смены данных сериала.

### `tests/test_providers.py` дополнительно

- `test_itunes_artist_provider_search_and_apply` — поиск исполнителя через Apple (`entity=musicArtist`), загрузка `artist:555` в шаблон `artist` (жанр, внешний ID, URL), применение через `apply_provider_item` и фолбэк обложки Deezer.

### Дополнительно по музыкальным провайдерам в `tests/test_web.py`

- `test_web_artist_album_search_and_bulk_load` — выбор провайдера рядом с кнопкой «Найти и загрузить альбомы и песни» (MusicBrainz выбран по умолчанию, доступны Deezer/Apple Music/Discogs), поиск альбомов MusicBrainz и Deezer, загрузка выбранного альбома с треками.
- `test_web_artist_members_discogs_provider` — выбор Discogs для состава группы, кандидаты с ролями, задание `load_members` и создание связи `member_of` с атрибутом роли.
- `test_web_rescan_music_providers` — панель пересканирования предлагает MusicBrainz/Deezer/Apple Music/Discogs, поиск новых кандидатов у каждого провайдера для исполнителя и альбома.

### `tests/test_import_reference.py` (3)

- `test_parse_provider_reference_urls_and_ids` — разбор ссылок TMDB (фильм, сериал со slug, сезон, коллекция), AniList, Open Library, Google Books, MusicBrainz, iTunes/Apple Music (клип, исполнитель, альбом, песня и `?i=`), Deezer (artist/album/track), Discogs (artist/release), `itunes:artist:...`, `itunes:album:...`, `itunes:song:...`, `deezer:album:...`, `discogs:release:...` и внешних ID (`tmdb tv:57406`, `anilist:2205`, raw ID с подсказкой шаблона).
- `test_parse_provider_reference_errors` — пустая ссылка, неизвестный домен, неоднозначный числовой ID/MBID, неподдерживаемая ссылка TMDB person.
- `test_import_by_id_web_dry_run_and_create` — страница `/import` с формой импорта по ID/ссылке, dry-run план `tv:1396`, создание сериала в категории `anime-series` по `tmdb tv:1396`, идемпотентное обновление по TMDB-ссылке и ошибка нераспознанной ссылки.

### `tests/test_enrichment_review.py` (2)

- `test_review_preview_and_merge_mode` — предпросмотр различий TMDB (название, другие названия, описание, жанры, ключевые слова, студия, внешние ID, связи) и режим `merge`: объединение списков/студий (`GONZO, Warner Bros.`), добавление варианта названия, внешних ID, связей и абзаца описания; режим `fill_empty` не перезаписывает непустые поля.
- `test_enrich_page_preview_apply_and_add_source` — страница `/entity/{id}/enrich` с выбором провайдера и HTMX-поиском, открытие таблицы сравнения, сохранение выбранных полей в режиме «Сложить», кнопка «Добавить источник» в импорте и обогащении (только внешний ID, идемпотентность, неизменность полей).

### `tests/test_seasons.py` (7)

- `test_season_categories_and_relations` — системные категории `season`/`anime-season`, пары `contains` (`series → season`, `season → episode`, совместимость `series → episode`), кредиты сезона `directed_by`/`written_by`/`starring`, запрет добавления сезона в коллекцию.
- `test_entity_breadcrumbs_for_series_season_and_episode` — хлебные крошки для сериала, сезона, эпизода и простой сущности: ссылки на раздел `/search?section=video` и категорию `/search?category=...`, родительские сущности `/entity/{id}`, кнопка «Назад», текущая сущность без ссылки с `aria-current="page"`; для сезона/эпизода используется категория сериала и цепочка `сериал → сезон → эпизод`.
- `test_web_season_card_and_series_seasons` — карточка сериала показывает сезон под спойлером `season-spoiler` и вложенные эпизоды, формы загрузки сезонов и эпизодов; карточка сезона — родительский сериал, эпизоды, форму загрузки и группу кредитов.
- `test_rescan_season_category_finds_tmdb_seasons` — пересканирование с категорией `anime-season` и провайдером TMDB находит отдельные сезонные кандидаты `season:{tv}:{n}` с отдельными названиями, датами, постерами и приоритетом сезона по номеру в запросе.
- `test_season_load_episodes_auto_creates_parent_series` — загрузка эпизодов из сезона без родителя автоматически создаёт материнский сериал `tv:1396`, связывает его с сезоном и создаёт эпизоды.
- `test_load_seasons_creates_season_entities_without_episodes` — `POST /providers/load-seasons` создаёт только карточки сезонов с описанием/кредитами/внешним ID и связью `series → season`, без эпизодов; повтор идемпотентен; асинхронное задание `load_seasons` выполняется worker-ом.
- `test_tmdb_season_apply_credits_and_replace_preserves_episodes` — применение TMDB `season:1396:1` создаёт сезон категории `anime-season` с описанием, метаданными, внешним ID и кредитами, автоматически создаёт и связывает материнский сериал; `replace` сохраняет структурную связь `season → episode` и не дублирует сериал.
- `test_replace_preserves_album_tracks_and_reuses_song` — `replace` альбома сохраняет/обновляет связи `contains` на треки, переиспользует существующую песню по внешнему ID, создаёт новую и не дублирует старую.
- `test_replace_removes_stale_poster_when_provider_has_no_image` — при отсутствии `image_url` старый локальный постер и превью удаляются, `poster_url` очищается (`media_action="removed"`).
- `test_replace_without_download_media_keeps_local_poster` — при `download_media=False` существующее медиа не затрагивается.
- `test_rescan_search_statuses_scores_and_provider_request` — `rescan_search`: статусы `current`/`new`/`conflict`, владельцы, проброс `source_url`, `match_score` с учётом года, сортировка, порог рекомендации, проброс query/provider/template/limit.
- `test_rescan_api_search_apply_and_conflict` — REST `POST /entities/{id}/rescan/search` (включая `source_url` кандидата), `POST /providers/apply` с `mode=replace`, статусы после применения, `409` с полями владельца без мутаций, валидация провайдера/поиска/лимита.
- `test_rescan_web_panel_search_apply_and_fallbacks` — кнопка и HTMX-панель в карточке, поиск (найдено/пустой запрос/ничего/fallback-страница, ссылка «Карточка провайдера ↗»), применение через HTMX и редиректы `303` без HTMX, 404 для несуществующей сущности, конфликт в форме не показывается.
- `test_import_apply_with_entity_id_and_replace_mode` — веб-форма `/import/apply` с `entity_id` и `mode=replace`.
- `test_import_batch_replace_mode_with_entity_id` — `POST /import/batch` с `mode=replace` и `entity_id` в элементе.

## CI

`.github/workflows/ci.yml` поднимает `postgres:17-alpine` на порту 5433 (БД `dwmb_test`) и выполняет:

1. `uv sync --frozen`
2. `uv run ruff format --check .`
3. `uv run ruff check .`
4. `uv run mypy src`
5. `uv run alembic upgrade head` и `uv run alembic check` (сверка моделей с миграциями)
6. `uv run pytest -q`

## Ручная проверка Docker-стенда

```bash
docker compose -p dwmb-smoke build
DB_PORT=5434 APP_PORT=8000 docker compose -p dwmb-smoke up -d
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:8000/api/v1/categories | python -m json.tool | head
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/docs
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/static/app.css
docker compose -p dwmb-smoke ps
docker compose -p dwmb-smoke logs migrate
docker compose -p dwmb-smoke down -v
```

Ожидаемо: `web` — `healthy`, `migrate` — `exited (0)` с применённой ревизией `c6f8a2b4d1e3`, `worker` запущен; `/healthz` → `{"status":"ok","app":"DWMB lite","version":"1.0"}`; на чистом томе создаются демо-данные (58 сущностей во всех 20 категориях, 54 связи).

## Нагрузочный тест

Скрипт `scripts/load_test.py` создаёт синтетические сущности (категория `load-test`, шаблон `movie`) с двумя названиями и поисковыми документами, чистит pending list GIN-индексов, делает `ANALYZE`, замеряет `search_entities` (прогрев + `--iters` повторов на запрос) и по умолчанию удаляет тестовые данные.

```bash
uv run python scripts/load_test.py --count 150000 --iters 5 \
  --database-url postgresql+asyncpg://dwmb:dwmb@127.0.0.1:5433/dwmb_test
```

Результат на 150 000 сущностях (300 000 названий, PostgreSQL 17 в контейнере, dev-машина):

| Запрос | Найдено | Мин, мс | Медиана, мс | Макс, мс |
|---|---:|---:|---:|---:|
| FTS: точная фраза («синтетическое описание 77819») | 1 | 6.4 | 6.7 | 7.3 |
| FTS: частое слово («Нагрузочный») — совпадают все | 150 000 | 2577.2 | 2597.0 | 2630.7 |
| Fuzzy: опечатка («Нагрузочный филмь») — совпадают все | 150 000 | 2102.0 | 2127.1 | 2136.6 |
| Фильтр категории + сортировка по году | 150 000 | 229.3 | 230.5 | 238.8 |
| Фильтр жанра | 75 000 | 159.0 | 162.0 | 171.7 |
| Категория + сортировка по названию | 150 000 | 251.1 | 253.6 | 270.6 |

Заполнение: ~17–21 с (7–9 тыс. сущностей/с). Выводы:

- Избирательный полнотекстовый запрос обслуживается GIN-индексом за единицы миллисекунд.
- Худший случай — запрос, совпадающий со всеми 150 тыс. записей: около 2–2,6 с, из которых основное время уходит на вычисление триграмм/ранжирования по всем строкам и сортировку. В реальных данных такие запросы редки; результат ограничен страницей (`per_page`), но `total` и релевантность считаются по всем совпадениям.
- Фильтры и сортировки без текста — 160–270 мс на 75–150 тыс. записей.

Что было оптимизировано в `services/search.py` по итогам теста:

- текстовый поиск переписан с коррелированного `EXISTS`/`JOIN` с `OR` на CTE `UNION` идентификаторов из `entity_search_documents` и `entity_titles` (планировщик использует GIN/trgm-индексы);
- `ts_rank_cd` заменён на `ts_rank`; подсчёт total и выборка страницы выполняются одним запросом с `count(*) OVER()`;
- `services/search.py` использует сортировку по `id DESC` для выдачи без ранжирования;
- в `db/session.py` включён `plan_cache_mode=force_custom_plan`, чтобы параметризованные поисковые запросы не переключались на неудачный generic-план;
- в нагрузочном скрипте после массовой вставки очищается pending list GIN-индексов (`gin_clean_pending_list`) — без этого первые запросы после загрузки сканировали бы несвёрнутый список (разовый эффект, который в обычной работе снимает autovacuum).

## Проверки перед коммитом

```bash
uv run ruff format --check . && uv run ruff check . && uv run mypy src && uv run pytest -q
```
