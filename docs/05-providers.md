# Внешние провайдеры

Провайдеры вызываются только приложением (сервис `services/enrichment.py` + `providers/*`). ИИ-агент и веб-интерфейс обращаются к ним через REST API/веб-маршруты. Все ключи задаются в `.env` и не коммитятся.

## Общие правила

- Каждый адаптер реализует `Provider` (`providers/base.py`): `search(query, template, limit)` → `list[ProviderCandidate]`, `fetch(external_id, template)` → `ProviderPayload`. Кандидат `ProviderCandidate` содержит `source_url` — ссылку на исходную карточку записи на сайте провайдера (TMDB `/{movie|tv|collection}/{id}`, AniList `siteUrl` или `/anime/{id}`, Open Library `/works/{id}`, Google Books `books?id={id}`, MusicBrainz `/artist|release|recording/{id}`, iTunes/Apple Music `trackViewUrl`, OMDb/IMDb `/title/{imdbID}/`); поле попадает в REST-ответы поиска/подбора/пересканирования и выводится в веб-интерфейсе ссылкой «Карточка провайдера ↗».
- `ProviderPayload` содержит нормализованные поля (`title`, `description`, `year`, `end_year`, `poster_url`, `meta`, `titles`, `external_ids`), список связанных сущностей `related` (`RelatedEntity`: шаблон, тип связи, позиция, атрибуты, внешние ID, метаданные) и `raw` — исходный ответ.
- Для поиска и замены обложек адаптеры реализуют `Provider.cover_images(external_id, template)` → `list[ProviderCover]` (`provider`, `external_id`, `image_url`, `title`, `subtitle`, `width`, `height`, `language`, `kind`, `source`, `template`, `score`). Базовая реализация в `Provider` возвращает основное изображение из `fetch()`; провайдеры с несколькими обложками переопределяют метод (см. разделы ниже). `Provider._get_json(..., allow_not_found=True)` возвращает `None` при 404 вместо ошибки (используется для JSON Cover Art Archive, где 404 означает отсутствие обложек).
- Жанры и ключевые слова передаются провайдерами в `meta.genres` и `meta.keywords` как списки строк (текстовое представление, без нормализации и отдельных таблиц) и подчиняются общим правилам `fill_empty`/`overwrite`/`replace` для ключей `meta`. Для массового дозаполнения этих полей у существующих сущностей задание `refresh_missing` со `scope=tags` использует те же адаптеры и правила сопоставления, что и для обложек/связей.
- HTTP-клиент — `httpx.AsyncClient` с таймаутом `PROVIDER_REQUEST_TIMEOUT` (по умолчанию 25 с), User-Agent из `MUSICBRAINZ_USER_AGENT`. Ретраи `Provider._get_json`: до 5 попыток (`DEFAULT_RETRIES=5`) при 429, 5xx, таймаутах и сетевых ошибках; экспоненциальная пауза с джиттером (`backoff_delay`, максимум 20 с), для 429/503 учитывается `Retry-After` (число секунд или HTTP-дата, ограничение 30 с). 400/404 и прочие 4xx не повторяются. Сообщения об ошибках понятные: «превышен лимит запросов к провайдеру», «сервер провайдера временно недоступен», «превышено время ожидания ответа», «сетевая ошибка» с номером попытки; если у сетевого исключения пустой текст (например, `ConnectError` при обрыве TLS), в сообщение добавляется причина из цепочки исключений (`SSLEOFError`, `ConnectionResetError` и т. п.).
- Сырые ответы кэшируются в `source_records` (уникальность `entity_id, provider, external_id`), повторный импорт обновляет кэш.
- При импорте `related`-сущности ищутся по внешнему ID, затем по нормализованному названию/шаблону; при отсутствии создаются. Дубли не создаются. Недопустимые связи пропускаются с предупреждением в отчёте.
- `mode=fill_empty` (по умолчанию) не перезаписывает ручные значения и уже заполненные поля; `mode=overwrite` перезаписывает поля провайдера (описание, год, `poster_url`, ключи `meta`, обложку).
- `mode=replace` — исправление ошибочной существующей записи (`entity_id`): до мутаций проверяются пустое название, годы и конфликты новых внешних ID (занятый внешний ID → `409` с владельцем, данные не меняются), после чего полностью заменяются название, описание, годы, `poster_url`, `meta`, названия, внешние ID, `source_records` и managed-связи (`directed_by`, `written_by`, `starring`, `authored_by`, `performed_by`, `member_of`, `narrated_by`, `contains` коллекции), а также связи, несовместимые с новой категорией. Валидные структурные `contains` сериал→сезоны/эпизоды, сезон→эпизоды и альбом→треки сохраняются, затем дополняются/обновляются по составу провайдера. Категория при `replace`: явно указанная в запросе → текущая, если шаблон провайдера совпадает с текущим → категория по умолчанию для `payload.template`. Поисковые документы сущности и затронутых соседей пересобираются.
- Обложка скачивается при `download_media=true`: проверяется Pillow, сохраняется оригинал + превью 420×630, в БД — `media_assets`; при `overwrite` и `replace` заменяется. В `replace` при отсутствии изображения у провайдера старый локальный постер удаляется, а `poster_url` очищается; при `download_media=false` существующие медиафайлы не изменяются. Для связанных сущностей (фото персон из TMDB `profile_path`, постеры частей коллекций, обложки клипов, портреты исполнителей и т. п.) обложки тоже сохраняются локально (`fetch_and_store_image(..., replace=False)`): уже загруженный файл повторно не скачивается, пустая обложка персоны заполняется при следующем импорте/обновлении фильма.
- Фолбэки обложек: у исполнителя без обложки ищется портрет в Deezer (точное совпадение нормализованного имени, при равенстве — больше фанатов/альбомов, `picture_xl`); у альбома/песни при отсутствии или ошибке загрузки основной обложки (например, 404 Cover Art Archive) ищется обложка в Deezer (`/search/track`, затем `/search/album`; проверяются совпадение исполнителя и похожесть названия), затем в iTunes (`/search?media=music&entity=song`; `artworkUrl100` → `600x600bb`). Найденный URL сохраняется локально с `provider=deezer|itunes` и обновляет `poster_url`. У песни без обложки сначала берётся локальный файл обложки альбома (`copy_image_asset`) или скачивается `poster_url` альбома; сохранённая обложка альбома распространяется на все связанные с ним песни без обложек. В веб-интерфейсе битый внешний URL заменяется заглушкой (обработчик `onerror` в макросе постера).
- Дозаполнение существующих обложек: сервис `ensure_music_cover(session, settings, entity_id=...)` в `services/enrichment.py` находит/скачивает локальную обложку для исполнителя, альбома или песни (для альбома дополнительно копирует её песням треклиста); им была выполнена разовая дозагрузка живых записей без локальных файлов.
- Ошибки провайдера не роняют пакет: элемент попадает в `errors` отчёта, остальные продолжают обрабатываться.

## TMDB — основной для видео

- **Ключ:** `TMDB_API_KEY`. Поддерживается ключ v3 (параметр `api_key`) и read access token v4 (JWT, начинается с `eyJ`, передаётся в `Authorization: Bearer`).
- **Базовый URL:** `https://api.themoviedb.org/3`.
- **Шаблоны:** `movie` (фильм, мультфильм, аниме-фильм), `series` (сериал, мультсериал, аниме-сериал), `season` (сезон; составной ID `season:{tv_id}:{season_number}`), `episode`, `franchise` (коллекция TMDB).
- **Поиск:** `/search/movie` и/или `/search/tv` (при указании шаблона — только нужный тип), `language=ru-RU`, `include_adult=false`, страница 1; сортировка по популярности. `external_id` кандидата: `movie:{id}` или `tv:{id}`, `source_url` — `https://www.themoviedb.org/{movie|tv}/{id}`. Для шаблона `franchise` — `/search/collection`, кандидат `collection:{id}` (название, `poster_path`, `backdrop_path`, `source_url` — `/collection/{id}`).
- **Загрузка:** 
  - `movie:{id}` — `/movie/{id}?language=ru-RU&append_to_response=credits,alternative_titles,external_ids,keywords`; название, оригинальное название, описание, год, длительность, жанры (`genres`), ключевые слова (`keywords.keywords`, до 20, текст), страны, студия, постер `w500`, внешние ID (`imdb`), связанные люди: режиссёры (`directed_by`), сценаристы (`written_by`), актёры (`starring`, `attributes.character`). У людей из `credits`/`created_by` берётся `profile_path` → `image_url` (обложка персоны).
  - `tv:{id}` — `/tv/{id}?language=ru-RU&append_to_response=credits,alternative_titles,external_ids,keywords`; плюс `seasons_count`, `episodes_count`, статус, сеть, ключевые слова (`keywords.results`, до 20); связанные люди аналогично.
  - `collection:{id}` (шаблон `franchise`, отображается как «Коллекция») — `/collection/{id}?language=ru-RU`: название, описание (`overview`), постер коллекции; `parts` → связанные фильмы (`movie`, связь `contains`, `position` по порядку, год, `meta.release_date` с полной датой выхода, описание, постер `image_url`, внешние ID `tmdb movie:{id}`). Связь коллекция → фильм допустима (`contains`), части создаются/обновляются при импорте. Пустые заглушки без названия или `release_date` (например, анонсированная «Моана 3» с пустой датой) отбрасываются, позиции оставшихся частей перенумеровываются подряд. В карточке коллекции состав можно дополнять существующими сущностями и удалять лишние. Обратите внимание: `parts` коллекции TMDB всегда содержат фильмы (`movie`), телесериалы в коллекции TMDB не входят; поэтому сериал не находится автоматически по `belongs_to_collection` (`tv` его не имеет) и при явном сохранении коллекции из карточки сериала добавляется в локальную коллекцию вручную (`attached_manually`). Для существующих фильмов/сериалов/клипов сервис `services/collections.py` использует те же `/search/collection` и `/collection/{id}`: поиск кандидатов по названию (плюс кэшированный `belongs_to_collection` из `source_records`), сохранение выбранной коллекции без дублей и связывание текущей записи; фоновое задание `check_collections` обходит сохранённые коллекции TMDB не чаще одного раза на коллекцию (отметки в `enrichment_attempts.scope=collection`), локально сопоставляет несвязанные сущности и для фильмов с `tmdb movie:{id}` находит коллекцию через кэшированный `belongs_to_collection` или лёгкий запрос `GET /movie/{id}` (`TmdbProvider.fetch_belongs_to_collection`), сохраняя и связывая найденную коллекцию. Запросы последовательные с паузой 1,5 с, cooldown при ошибке — 5 минут. `meta.imdb_id` сохраняется у сущности для рейтингов OMDb, но в веб-карточке отдельно не выводится: IMDb ID показывается только в блоке «Внешние ID».
  - Сезоны и эпизоды: `fetch_tv_season_bundle(tv_id, season_number)` → `/tv/{id}/season/{n}?append_to_response=credits,external_ids,images`; возвращает `ProviderPayload` шаблона `season` (название, описание, постер, `air_date`, `season_number`, `episodes_count`, кредиты `credits` → `directed_by`/`written_by`/`starring`, внешний ID `tmdb season:{tv}:{n}`) и список эпизодов (`episode:{tv}:{s}:{e}`). `fetch_tv_season` сохраняет совместимый возврат `(kind, season_number, episodes)`; `fetch("season:{tv}:{n}")` и `cover_images` поддерживают сезоны.
- **Обложки (`cover_images`):** для фильма/сериала/коллекции сначала берётся основной постер из `fetch()`, затем запрашивается `/{kind}/{id}/images`: постеры сортируются по `vote_average`, затем ширине, берутся до 40, URL `w500`, в кандидатах заполнены язык/размеры/оценка; ошибка `/images` игнорируется. Для эпизода `episode:{tv}:{s}:{e}` берётся кадр `still_path` из сезона и галерея `/tv/{id}/season/{s}/episode/{e}/images` (до 30 кадров, `kind="still"`, шаблон `episode`).
- **Внешние ID TMDB** всегда с префиксом типа: `movie:27205`, `tv:1396`, `season:1396:1`, `episode:1396:1:1` (для эпизодов при импорте сезона используется `episode:{tv_id}:{season}:{episode}`). У TMDB нет поиска сезонов, поэтому при создании/обогащении сезона с `tmdb` указывается составной ID `season:{tv_id}:{season_number}`.
- **Аниме:** отдельной категории в TMDB нет; при импорте аниме укажите категорию `anime-film`/`anime-series` (она задаёт шаблон `movie`/`series`), и сущность не попадёт в поиск по `film`/`series`.
- **Ограничения:** бесплатный ключ — порядка 40–50 запросов/сек; приложение делает последовательные запросы, для пакетов 30–50 названий безопасно. Язык метаданных — русский, если перевод отсутствует, TMDB вернёт оригинал.

## AniList — аниме (дополнительный, без ключа)

- **Ключ:** не требуется. GraphQL POST `https://graphql.anilist.co`, `min_interval = 0.7` с.
- **Шаблоны:** `movie`, `series`, `season`, `clip` (форматы AniList `MOVIE` → `movie`, `MUSIC` → `clip`, остальные `TV`/`TV_SHORT`/`OVA`/`ONA`/`SPECIAL` → `series`; при запросе с шаблоном `season` кандидат и payload получают шаблон `season`, категория по умолчанию — `anime-season`).
- **Поиск:** `Page.media(search: ..., type: ANIME)`; возвращает `id`, `title { romaji english native }`, `synonyms`, `format`, `seasonYear`/`startDate`, `coverImage`, `popularity`. Для русскоязычного запроса при отсутствии результатов дополнительно пробуется транслитерация в латиницу (`slugify`). Кандидат: `anilist:{id}`, `source_url` из `siteUrl` (или `https://anilist.co/anime/{id}`), `raw.title_variants` содержит все варианты названий и синонимы — они учитываются при сопоставлении в `refresh_missing`.
- **Загрузка:** `Media(id: {id}, type: ANIME)`: название, описание (очистка HTML), год/дата, эпизоды, длительность, жанры (`genres`), ключевые слова из `tags` (без спойлеров `isMediaSpoiler`/`isGeneralSpoiler`, без дублей жанров, по убыванию `rank`, до 20), обложка `extraLarge/large`, рейтинг AniList в `meta.external_ratings`, внешний ID `anilist:{id}` и URL `anilist.co/anime/{id}`. Связи: staff с ролями Director/Series Director/Chief Director → `directed_by`, Series Composition/Script/Screenplay/Original Story/Original Creator → `written_by` (остальные роли вроде Animation Director пропускаются), персонажи и японские voice actors → `starring` с `attributes.character`/`role`. Люди создаются/переиспользуются по внешнему ID `anilist staff:{id}`.
- **Обложки (`cover_images`):** `coverImage.extraLarge`, затем `coverImage.large` и `bannerImage` (баннер, `kind="banner"`).
- **Где используется:** в `refresh_missing` для категорий `anime-film`/`anime-series`/`anime-season` (и как фолбэк для `clip`): для названий кириллицей сначала TMDB (русские названия), для латинских/ромадзи — сначала AniList; при сетевой ошибке/таймауте (поиск или применение записи) запросы к провайдеру временно пропускаются на 5 минут, затем он пробуется снова; резервный провайдер используется сразу. Также доступен явно в `/providers/search` (`"provider": "anilist"`).

## Open Library — книги

- **Ключ:** не требуется. `min_interval = 0.25` с.
- **Шаблон:** `book` (и `audiobook`, но аудиокниги библиотека не различает — используйте для книг).
- **Поиск:** `/search.json?q=...&limit=...&fields=key,title,author_name,first_publish_year,cover_i,language`. `external_id` — Work ID (например, `OL123W`).
- **Загрузка:** `/works/{work_id}.json`: название, описание, первая публикация, обложка `covers.openlibrary.org/b/id/{id}-L.jpg`, жанры из `subjects` (первые 25), ключевые слова из `subject_places`/`subject_people`/`subject_times` (до 20, если есть), авторы (`authors/{id}.json`) как `person` со связью `authored_by`.
- **Обложки (`cover_images`):** основной `poster_url` и все положительные ID из `covers[]` → `https://covers.openlibrary.org/b/id/{id}-L.jpg`.
- **Ограничения:** описания и обложки есть не у всех произведений; нет страниц/ISBN в Work API (добираются Google Books).

## Google Books — книги (дополнение)

- **Ключ:** `GOOGLE_BOOKS_API_KEY` желателен (без ключа — жёсткие квоты, возможны 429). Провайдер помечается как `optional_key`.
- **Шаблон:** `book`.
- **Поиск:** `/volumes?q=...&maxResults=...`; `external_id` — ID тома.
- **Загрузка:** `/volumes/{id}`: название, подзаголовок, описание, авторы (`authored_by`), издательство, страницы, язык, ISBN (ISBN-13, иначе ISBN-10), категории → `genres`, дата публикации, обложка (https, без `edge=curl`). Отдельных ключевых слов Google Books не отдаёт.
- **Обложки (`cover_images`):** все `imageLinks` (`extraLarge`, `large`, `medium`, `small`, `thumbnail`, `smallThumbnail`) с апгрейдом до `https://` и без `edge=curl`, с языком тома.
- **Когда используется:** для шаблона `book`/`audiobook` опрашиваются `openlibrary` и `googlebooks` (в `resolve` — оба); для `apply`/`batch` указывайте провайдера явно (`openlibrary` или `googlebooks`).

## MusicBrainz + Cover Art Archive — музыка

- **Ключ:** не нужен, но обязателен осмысленный `User-Agent` (`MUSICBRAINZ_USER_AGENT`, например `DWMB-lite/1.0 (local-media-library)`). Провайдер считается настроенным, если User-Agent не пуст.
- **Ограничение скорости:** `min_interval = 1.05` с (не чаще ~1 запроса/сек), как требует MusicBrainz.
- **Шаблоны:** `artist`, `person`, `album`, `song`.
- **Поиск:**
  - `artist` → `/artist?query=...` (кандидат: MBID, имя, тип/страна);
  - `album` → `/release-group?query=...` (кандидат: release-group MBID, название, исполнитель, год, обложка CAA `front-500`);
  - `song` → `/recording?query=...` (кандидат: recording MBID, название, исполнитель).
- **Загрузка (`fetch` требует `template`!):**
  - `artist` → `/artist/{mbid}?inc=artist-rels+genres+tags+url-rels`: имя, годы активности, страна, жанры (`genres`, при отсутствии — `tags`), ключевые слова из свободных `tags` без повторов жанров (до 15), уточнение; состав группы — отношения MusicBrainz `member of band` (`artist` типа Person) преобразуются в связанные сущности `person` со связью `member_of` (`attributes`: `roles` из `attributes`, `begin`, `end`, `ended`) и внешним ID MusicBrainz. Несколько участников создаются/переиспользуются без дублей. Обложка: Cover Art Archive (если у исполнителя она есть), иначе портрет из Deezer.
  - `person` → `/artist/{mbid}?inc=genres+tags+url-rels` (используется при загрузке состава группы): имя, `sort-name` как альтернативное название, `life-span` → `birth_date`/`death_date` и годы, страна, жанры, ключевые слова из `tags`, уточнение, внешний ID MusicBrainz.
  - `album` → `/release/{mbid}?inc=recordings+artist-credits+labels+release-groups+genres+tags`: название, дата, лейбл, тип релиза, жанры (`genres` релиза или группы, при отсутствии — `tags`), ключевые слова из `tags` релиза/группы без повторов жанров, длительность, `track_count`/`disc_count`; связанные: исполнитель (`performed_by`) и треки (`contains` с `disc_number`, `track_number`, `duration_seconds`, `position`). Обложка — Cover Art Archive `https://coverartarchive.org/release/{mbid}/front-500`; при 404/ошибке срабатывает фолбэк Deezer → iTunes.
  - `song` → `/recording/{mbid}?inc=artist-credits+releases+genres+tags+isrcs`: название, длительность, жанры, ключевые слова из `tags`, исполнитель (`performed_by`), список релизов в `meta.appears_on`. Если у песни нет своей обложки, берётся обложка альбома, в который она входит, затем фолбэк Deezer → iTunes по названию и исполнителю; при сохранении обложки альбома она копируется всем его песням без обложки.
- **Обложки:** сохранённая обложка альбома копируется песням треклиста (локальный файл, без повторного скачивания); если Cover Art Archive отдаёт 404/ошибку, альбом/песня получают локальную обложку из Deezer или iTunes, а `poster_url` обновляется на рабочий URL. Для промо-синглов без официальной обложки это позволяет избежать значка ошибки загрузки в интерфейсе.
- **Варианты обложек (`cover_images`):** для альбома/релиза запрашивается JSON `https://coverartarchive.org/release/{mbid}` (`images[]`): при наличии `front` первым добавляется `front-500` (`kind="poster"`), остальные изображения берутся из `image` (или `thumbnails` 500/large/1200/small) с `kind="cover"` и подписью из `types`. 404 или пустой список → `[]`; для `artist`/`person` → `[]`; для `song` запрашивается `recording/{mbid}?inc=releases+artist-credits`, релизы сортируются по названию и проверяются до трёх, пока не найдётся обложка (внешний ID кандидата остаётся исходным recording MBID, подзаголовок — название релиза).
- **Важно:** для альбома `external_id` — MBID релиза (`release`); поиск альбомов (`/release`) возвращает именно его. Для песен — MBID записи (`recording`). Один и тот же `recording` может входить в несколько альбомов: при импорте трек ищется по внешнему ID и не дублируется, а ребро `contains` добавляется к каждому альбому с собственными `disc_number`/`track_number`.
- **Автопоиск альбомов исполнителя:** `services.enrichment.search_artist_releases(session, settings, entity_id=..., limit=50)` находит MBID исполнителя из `external_ids` (`provider="musicbrainz"`) либо ищет артиста в MusicBrainz (порог сходства названия ≥ 0.8) и запрашивает `/release?query=arid:{artist_mbid}`; кандидаты сортируются по году (новые сверху) и названию. В веб-карточке исполнителя кнопка «Найти и загрузить альбомы и песни» показывает список с чекбоксами, а `POST /entity/{id}/load-releases` ставит фоновое задание `import_batch` на выбранные альбомы (каждый альбом — вместе со всеми треками).
- **Поиск и загрузка состава:** `search_artist_members` получает `fetch_artist` и отдаёт кандидатов `person` с ролями/годами и пометкой уже существующих персон; в веб-карточке — `POST /entity/{id}/artist-members` и `POST /entity/{id}/load-members`. Задание `load_members` для выбранных MBID пытается загрузить `person` через `fetch_person`, при недоступности использует данные связи `member_of`, переиспользует существующие персоны по MusicBrainz ID и создаёт недостающие связи `member_of` с атрибутами из MusicBrainz.
- **Правило наполнения:** по умолчанию добавляются только явно перечисленные альбомы; полная дискография — только по явной команде пользователя. Плоские списки треков (100–200) лучше группировать по альбомам/исполнителям, чтобы не терять связи.

## iTunes / Apple Music — клипы

- **Ключ:** не требуется.
- **Шаблон:** `clip` (системные категории «Видео-Клип» (`clip`), «AMV» (`amv`) и «Мульт-Клип» (`cartoon-clip`), раздел «Фильмы и клипы»).
- **Поиск:** `GET https://itunes.apple.com/search?term=...&media=musicVideo&entity=musicVideo&country=RU&limit=...`; `external_id` кандидата — `clip:{trackId}`, `subtitle` — исполнитель, `year` из `releaseDate`, `image_url` — обложка (`artworkUrl100` заменяется на `600x600bb`), `source_url` — `trackViewUrl` (или `https://music.apple.com/ru/music-video/{trackId}`).
- **Загрузка:** `GET /lookup?id={trackId}&entity=musicVideo&country=RU`: название (`trackName`), описание (`longDescription`/`shortDescription`), год и `meta.release_date` (`YYYY-MM-DD`), `meta.duration_seconds` из `trackTimeMillis`, `meta.genres` из `primaryGenreName` (ключевые слова iTunes не отдаёт), `meta.preview_url` (`previewUrl`), обложка; внешний ID `itunes clip:{trackId}` + URL `trackViewUrl`. Связанная сущность — исполнитель (`related`, шаблон `artist`, связь `performed_by`, внешний ID `itunes artist:{artistId}` + `artistViewUrl`), при совпадении названия переиспользуется существующий `artist` (например, Lumen), без дубля.
- **Обложка** клипа скачивается локально (`posters/{id}/...`); у исполнителя без обложки срабатывает фолбэк Deezer. `meta.preview_url` сохраняется в сущности, но в веб-карточке клипа не выводится.
- **Фолбэк обложек:** метод `ItunesProvider.find_music_cover(artist, title, year)` ищет обложку песни/альбома (`/search?media=music&entity=song`), фильтруя по точному совпадению исполнителя и похожести названия (с учётом транслитерации) и предпочитая ближайший год.
- **Варианты обложек (`cover_images`):** для `clip:{id}` и других обычных загрузок — основное изображение из `fetch()`; для `artist:{id}` — `/lookup?id=...&entity=musicArtist`, портрет `artworkUrl*` апгрейдится до `600x600bb`, `source="iTunes · портрет"`.

## Deezer — фолбэк обложек музыки (вспомогательный)

- **Ключ:** не требуется. Не участвует в `/providers` и поиске кандидатов; используется сервисом обогащения `DeezerCoverProvider`.
- **Портрет исполнителя:** `GET https://api.deezer.com/search/artist?q={name}&limit=10`; выбирается только точное совпадение нормализованного имени (при равенстве — максимум `nb_fan`, затем `nb_album`), берётся `picture_xl` (запасные `picture_big`/`picture_medium`).
- **Обложки:** `find_music_cover(artist, title, year)` запрашивает `GET /search/track?q={artist} {title}&limit=25`, затем при отсутствии подходящего трека `GET /search/album`; кандидат должен иметь точное нормализованное имя исполнителя, похожее название (≥ 0.8, с учётом пунктуации/дефисов), выбирается обложка `cover_xl`/`cover_big`/`cover_medium`, при равенстве предпочитается совпадающий год.
- **Когда:** портрет исполнителя при отсутствии обложки после MusicBrainz/CAA; обложка альбома или песни при отсутствии/ошибке основной обложки. Сохраняется в `media_assets` с `provider=deezer`, URL — в `poster_url`. Если Deezer не нашёл совпадения, используется iTunes.

## OMDb — внешние рейтинги (опционально)

- **Ключ:** `OMDB_API_KEY`. Без ключа провайдер не используется.
- **Назначение:** после импорта/обновления из TMDB, если у сущности есть `meta.imdb_id` (или внешний ID `imdb`), запрашивается OMDb и в `meta` добавляются `ratings` (словарь источников), `imdb_rating`, `imdb_votes`, `metascore`. Пользовательская оценка не затрагивается.
- В `providers/search` не участвует (`searchable=false`).

## Запланированы / не реализованы

| Провайдер | Статус | Комментарий |
|---|---|---|
| Hardcover | не реализован | зарезервирован `HARDCOVER_API_TOKEN`; при подключении — как дополнительный книжный провайдер |
| Discogs | позже | зарезервирован `DISCOGS_TOKEN`; нужен для редких изданий/винила |
| IMDb | не парсится напрямую | данные IMDb приходят через TMDB (`imdb_id`) и OMDb (рейтинги) |

## Проверка конфигурации

```bash
curl -sS http://127.0.0.1:8000/api/v1/providers | python -m json.tool
```

Поле `configured` показывает, готов ли провайдер к работе. В веб-интерфейсе `/import` выводит карточки провайдеров с подсказкой, какой ключ указать в `.env`.

## Тестирование без сети

В тестах HTTP-транспорт подменяется: `monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())`, где `mock_client()` использует `httpx.MockTransport` с обработчиком из `tests/test_providers.py` (фикстуры TMDB с `keywords` и галереей `/images`, Open Library с `subject_*` и `covers[]`, Google Books с `imageLinks`, MusicBrainz с `artist-rels`/`member of band`/`tags` и JSON Cover Art Archive, iTunes, Deezer, OMDb, PNG-обложка). Тесты `cover_images` и сервиса обложек вынесены в `tests/test_covers.py`. Для провайдеров с ключом в тестах задаётся `settings.tmdb_api_key = "test-key"` и т. п. Ретраи проверяются отдельным тестом с подменой `provider_base._sleep` и `backoff_delay` (429 + `Retry-After`, 5xx, таймауты, сетевые ошибки, 400/404).

## Проверка конфигурации в интерфейсе

Страница `/settings/providers` показывает провайдеров, переменные окружения и статус ключа (`задана` / `не задана`, «без ключа» для опционального ключа) без раскрытия значений; там же подсказки, какие переменные добавить в `.env` и пересобрать контейнеры (`docker compose up -d --build`).

## Добавление нового провайдера

1. Создайте класс в `src/dwmb/providers/<name>.py` (наследник `Provider`), реализуйте `search`/`fetch` и при необходимости `min_interval`, `is_configured`.
2. Зарегистрируйте класс в `PROVIDER_CLASSES` и опишите в `PROVIDER_INFO` (`providers/__init__.py`), добавьте шаблоны в `TEMPLATE_PROVIDERS`.
3. Добавьте ключ в `Settings`, `.env.example`, `compose.yaml` и документацию.
4. Напишите тесты с `httpx.MockTransport` по образцу `tests/test_providers.py`.
