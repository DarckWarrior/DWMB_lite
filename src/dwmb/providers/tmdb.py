from __future__ import annotations

import asyncio
import re
from typing import Any

from dwmb.providers.base import (
    Provider,
    ProviderCandidate,
    ProviderCover,
    ProviderError,
    ProviderExternalId,
    ProviderPayload,
    ProviderTitle,
    RelatedEntity,
    dedupe_strings,
    safe_year,
)

TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"
TMDB_WEB_BASE = "https://www.themoviedb.org"
_MOVIE_TEMPLATES = {"movie", "episode"}
_SERIES_TEMPLATES = {"series"}
_SEASON_QUERY_RE = re.compile(r"(?i)(?:^|\s)(?:(?:сезон|season)\s+)?(\d{1,2})\s*$")
_SEASON_QUERY_REVERSED_RE = re.compile(r"(?i)(?:^|\s)(\d{1,2})\s*(?:сезон|season)\s*$")
_SEASON_SEARCH_TV_LIMIT = 5
_SEASON_SEARCH_DELAY = 0.05


def _image_url(path: str | None) -> str | None:
    return f"{TMDB_IMAGE_BASE}{path}" if path else None


def _season_hint(query: str) -> int | None:
    text = query.strip()
    for pattern in (_SEASON_QUERY_REVERSED_RE, _SEASON_QUERY_RE):
        match = pattern.search(text)
        if match:
            number = int(match.group(1))
            if number >= 1:
                return number
    return None


def _strip_season_hint(query: str) -> str:
    text = query.strip()
    for pattern in (_SEASON_QUERY_REVERSED_RE, _SEASON_QUERY_RE):
        candidate = pattern.sub("", text).strip(" :-–—")
        if candidate and candidate.casefold() != text.casefold():
            return candidate
    return text


def _is_generic_season_name(name: str, season_number: int) -> bool:
    normalized = name.strip().casefold()
    return normalized in {
        "",
        str(season_number),
        f"сезон {season_number}",
        f"season {season_number}",
    }


def _season_candidate_title(tv_title: str, season_number: int, season_name: str) -> str:
    if _is_generic_season_name(season_name, season_number):
        return f"{tv_title} — Сезон {season_number}"
    return f"{tv_title} — {season_name.strip()}"


def _keywords(data: dict[str, Any], limit: int = 20) -> list[str]:
    """Ключевые слова TMDB: у фильма блок keywords.keywords, у сериала keywords.results."""
    block = data.get("keywords")
    items: Any = block
    if isinstance(block, dict):
        items = block.get("keywords")
        if not isinstance(items, list):
            items = block.get("results")
    if not isinstance(items, list):
        return []
    names = [str(item.get("name") or "") for item in items if isinstance(item, dict)]
    return dedupe_strings(names)[:limit]


class TmdbProvider(Provider):
    name = "tmdb"
    requires_key = True
    base_url = "https://api.themoviedb.org/3"

    def is_configured(self) -> bool:
        return bool(self.settings.tmdb_api_key.strip())

    def _auth(self) -> tuple[dict[str, Any], dict[str, str]]:
        key = self.settings.tmdb_api_key.strip()
        if not key:
            raise ProviderError("TMDB: не задан TMDB_API_KEY в .env")
        if key.startswith("eyJ"):
            return {}, {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        return {"api_key": key}, {"Accept": "application/json"}

    async def _request(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        auth_params, headers = self._auth()
        merged = {**auth_params, **(params or {})}
        return await self._get_json(f"{self.base_url}{path}", params=merged, headers=headers)

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        if not self.is_configured():
            raise ProviderError("TMDB: не задан TMDB_API_KEY в .env")
        if template == "franchise":
            return await self._search_collections(query, limit)
        if template == "season":
            return await self._search_seasons(query, limit)
        kinds: list[str]
        if template in _SERIES_TEMPLATES:
            kinds = ["tv"]
        elif template in _MOVIE_TEMPLATES:
            kinds = ["movie"]
        else:
            kinds = ["movie", "tv"]
        results: list[ProviderCandidate] = []
        for kind in kinds:
            data = await self._request(
                f"/search/{kind}",
                params={"query": query, "language": "ru-RU", "include_adult": "false", "page": 1},
            )
            for item in (data.get("results") or [])[:limit]:
                if kind == "movie":
                    original = item.get("original_title")
                    title = item.get("title") or original or ""
                    date = item.get("release_date")
                    cand_template = "movie"
                else:
                    original = item.get("original_name")
                    title = item.get("name") or original or ""
                    date = item.get("first_air_date")
                    cand_template = "series"
                subtitle = original if original and original != title else None
                results.append(
                    ProviderCandidate(
                        provider=self.name,
                        external_id=f"{kind}:{item['id']}",
                        title=title,
                        subtitle=subtitle,
                        year=safe_year(date),
                        image_url=_image_url(item.get("poster_path")),
                        source_url=f"{TMDB_WEB_BASE}/{kind}/{item['id']}",
                        template=cand_template,
                        score=float(item.get("popularity") or 0.0),
                        raw={
                            "overview": item.get("overview"),
                            "original_title": original,
                            "vote_average": item.get("vote_average"),
                            "popularity": item.get("popularity"),
                        },
                    )
                )
        results.sort(key=lambda c: c.score or 0.0, reverse=True)
        return results[:limit]

    async def _search_collections(self, query: str, limit: int) -> list[ProviderCandidate]:
        data = await self._request(
            "/search/collection",
            params={"query": query, "language": "ru-RU", "page": 1},
        )
        results: list[ProviderCandidate] = []
        for item in (data.get("results") or [])[:limit]:
            collection_id = item.get("id")
            if not collection_id:
                continue
            name = item.get("name") or f"Коллекция {collection_id}"
            original = (item.get("original_name") or "").strip() or None
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=f"collection:{collection_id}",
                    title=name,
                    subtitle=original if original and original != name else None,
                    year=None,
                    image_url=_image_url(item.get("poster_path")),
                    source_url=f"{TMDB_WEB_BASE}/collection/{collection_id}",
                    template="franchise",
                    score=float(item.get("popularity") or 0.0)
                    if item.get("popularity") is not None
                    else None,
                    raw={
                        "overview": item.get("overview"),
                        "original_name": original,
                        "backdrop_path": item.get("backdrop_path"),
                    },
                )
            )
        results.sort(key=lambda c: c.score or 0.0, reverse=True)
        return results[:limit]

    async def _search_seasons(self, query: str, limit: int) -> list[ProviderCandidate]:
        """Ищет сезоны через поиск сериалов TMDB и список сезонов в карточке TV."""
        text = (query or "").strip()
        if not text:
            return []
        hint = _season_hint(text)
        search_queries = [text]
        stripped = _strip_season_hint(text)
        if stripped.casefold() != text.casefold():
            search_queries.append(stripped)
        tv_items: list[dict[str, Any]] = []
        for search_query in search_queries:
            data = await self._request(
                "/search/tv",
                params={
                    "query": search_query,
                    "language": "ru-RU",
                    "include_adult": "false",
                    "page": 1,
                },
            )
            tv_items = [
                item for item in (data.get("results") or []) if isinstance(item, dict) and item.get("id")
            ]
            if tv_items:
                break
        max_tv = min(len(tv_items), max(1, _SEASON_SEARCH_TV_LIMIT))
        results: list[ProviderCandidate] = []
        for index, item in enumerate(tv_items[:max_tv]):
            tv_id = item["id"]
            try:
                details = await self._request(f"/tv/{tv_id}", params={"language": "ru-RU"})
            except ProviderError:
                details = {}
            finally:
                if index + 1 < max_tv:
                    await asyncio.sleep(_SEASON_SEARCH_DELAY)
            if not isinstance(details, dict):
                details = {}
            tv_name = (
                details.get("name") or item.get("name") or details.get("original_name") or ""
            ).strip() or f"TMDB {tv_id}"
            original_name = (details.get("original_name") or item.get("original_name") or "").strip() or None
            popularity = float(item.get("popularity") or details.get("popularity") or 0.0)
            seasons_value = details.get("seasons")
            if isinstance(seasons_value, list):
                seasons: list[Any] = seasons_value
            else:
                fallback_seasons = item.get("seasons")
                seasons = fallback_seasons if isinstance(fallback_seasons, list) else []
            for season in seasons:
                if not isinstance(season, dict):
                    continue
                season_number = season.get("season_number")
                if not isinstance(season_number, int) or season_number < 1:
                    continue
                season_name = str(season.get("name") or "").strip()
                air_date = season.get("air_date")
                candidate_title = _season_candidate_title(tv_name, season_number, season_name)
                subtitle: str | None
                if not _is_generic_season_name(season_name, season_number):
                    subtitle = f"Сезон {season_number}"
                elif original_name and original_name.casefold() != tv_name.casefold():
                    subtitle = original_name
                else:
                    subtitle = None
                variants: list[str] = [tv_name, candidate_title, season_name]
                if original_name:
                    variants.append(original_name)
                for base in (tv_name, original_name):
                    if not base:
                        continue
                    variants.extend(
                        [
                            f"{base} сезон {season_number}",
                            f"{base} season {season_number}",
                            f"{base} {season_number}",
                        ]
                    )
                score = popularity + (1000.0 if hint == season_number else 0.0)
                results.append(
                    ProviderCandidate(
                        provider=self.name,
                        external_id=f"season:{tv_id}:{season_number}",
                        title=candidate_title,
                        subtitle=subtitle,
                        year=safe_year(air_date),
                        image_url=_image_url(season.get("poster_path")),
                        source_url=f"{TMDB_WEB_BASE}/tv/{tv_id}/season/{season_number}",
                        template="season",
                        score=score,
                        raw={
                            "overview": (season.get("overview") or "").strip() or None,
                            "season_number": season_number,
                            "air_date": air_date,
                            "episode_count": season.get("episode_count"),
                            "parent_tv_id": tv_id,
                            "parent_title": tv_name,
                            "title_variants": dedupe_strings(variants),
                        },
                    )
                )
        results.sort(
            key=lambda candidate: (
                -(candidate.score or 0.0),
                int(candidate.raw.get("season_number") or 0),
                candidate.external_id,
            )
        )
        return results[: max(1, limit)]

    async def fetch_belongs_to_collection(self, external_id: str) -> dict[str, Any] | None:
        """Лёгкий запрос карточки фильма TMDB: возвращает belongs_to_collection или None."""
        kind, raw_id = self._parse_id(external_id, "movie")
        if kind != "movie":
            return None
        data = await self._request(f"/movie/{raw_id}", params={"language": "ru-RU"})
        btc = data.get("belongs_to_collection") if isinstance(data, dict) else None
        if isinstance(btc, dict) and btc.get("id"):
            return btc
        return None

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        kind, raw_id = self._parse_id(external_id, template)
        if kind == "collection":
            return await self._fetch_collection(raw_id)
        if kind == "movie":
            return await self._fetch_movie(raw_id)
        if kind == "season":
            raw_tv_id, season_part = raw_id.split(":", 1)
            return (await self.fetch_tv_season_bundle(f"tv:{raw_tv_id}", int(season_part)))[0]
        return await self._fetch_tv(raw_id)

    async def cover_images(self, external_id: str, *, template: str | None = None) -> list[ProviderCover]:
        value = external_id.strip()
        if value.startswith("episode:"):
            return await self._episode_cover_images(value)
        kind, raw_id = self._parse_id(value, template)
        payload = await self.fetch(value, template=template)
        covers: list[ProviderCover] = []
        seen: set[str] = set()

        def add(
            url: str | None,
            *,
            source: str,
            kind_name: str = "poster",
            width: int | None = None,
            height: int | None = None,
            language: str | None = None,
            tooltip: str | None = None,
            score: float | None = None,
        ) -> None:
            if not url or url in seen:
                return
            seen.add(url)
            covers.append(
                ProviderCover(
                    provider=self.name,
                    external_id=payload.external_id,
                    image_url=url,
                    title=payload.title,
                    subtitle=tooltip,
                    width=width,
                    height=height,
                    language=language,
                    kind=kind_name,
                    source=source,
                    template=payload.template or template,
                    score=score,
                )
            )

        add(payload.poster_url, source="TMDB · основной постер")
        try:
            if kind == "season":
                tv_id, season_number = raw_id.split(":", 1)
                data = await self._request(f"/tv/{tv_id}/season/{season_number}/images")
            else:
                data = await self._request(f"/{kind}/{raw_id}/images")
        except ProviderError:
            data = {}
        posters = data.get("posters") if isinstance(data, dict) else None
        if isinstance(posters, list):
            entries = [
                item
                for item in posters
                if isinstance(item, dict)
                and isinstance(item.get("file_path"), str)
                and item["file_path"].strip()
            ]
            entries.sort(
                key=lambda item: (
                    float(item.get("vote_average") or 0.0),
                    int(item.get("width") or 0),
                ),
                reverse=True,
            )
            for item in entries[:40]:
                url = _image_url(item["file_path"])
                lang = item.get("iso_639_1")
                language = lang.strip() if isinstance(lang, str) and lang.strip() else None
                width = item.get("width") if isinstance(item.get("width"), int) else None
                height = item.get("height") if isinstance(item.get("height"), int) else None
                vote = item.get("vote_average")
                score = float(vote) if isinstance(vote, int | float) else None
                parts: list[str] = []
                if language:
                    parts.append(language)
                if width and height:
                    parts.append(f"{width}×{height}")
                add(
                    url,
                    source="TMDB · постеры",
                    width=width,
                    height=height,
                    language=language,
                    tooltip=" · ".join(parts) or None,
                    score=score,
                )
        return covers

    async def _episode_cover_images(self, external_id: str) -> list[ProviderCover]:
        parts = external_id.split(":")
        if len(parts) != 4 or not all(part.isdigit() for part in parts[1:]):
            raise ProviderError("TMDB: ожидается ID вида episode:1396:1:1")
        _, tv_id, season, episode = parts
        data = await self._request(f"/tv/{tv_id}/season/{season}", params={"language": "ru-RU"})
        item = next(
            (
                row
                for row in data.get("episodes") or []
                if isinstance(row, dict) and str(row.get("episode_number")) == episode
            ),
            None,
        )
        if item is None:
            raise ProviderError(f"TMDB: эпизод {season}x{episode} не найден")
        title = item.get("name") or f"Эпизод {episode}"
        covers: list[ProviderCover] = []
        seen: set[str] = set()

        def add(url: str | None, *, source: str, **extra: Any) -> None:
            if not url or url in seen:
                return
            seen.add(url)
            covers.append(
                ProviderCover(
                    provider=self.name,
                    external_id=external_id,
                    image_url=url,
                    title=title,
                    kind="still",
                    source=source,
                    template="episode",
                    **extra,
                )
            )

        add(_image_url(item.get("still_path")), source="TMDB · кадр эпизода")
        try:
            images = await self._request(f"/tv/{tv_id}/season/{season}/episode/{episode}/images")
        except ProviderError:
            images = {}
        stills = images.get("stills") if isinstance(images, dict) else None
        if isinstance(stills, list):
            entries = [
                row
                for row in stills
                if isinstance(row, dict)
                and isinstance(row.get("file_path"), str)
                and row["file_path"].strip()
            ]
            entries.sort(
                key=lambda row: (
                    float(row.get("vote_average") or 0.0),
                    int(row.get("width") or 0),
                ),
                reverse=True,
            )
            for row in entries[:30]:
                lang = row.get("iso_639_1")
                language = lang.strip() if isinstance(lang, str) and lang.strip() else None
                add(
                    _image_url(row["file_path"]),
                    source="TMDB · кадры эпизода",
                    width=row.get("width") if isinstance(row.get("width"), int) else None,
                    height=row.get("height") if isinstance(row.get("height"), int) else None,
                    language=language,
                )
        return covers

    def _parse_id(self, external_id: str, template: str | None) -> tuple[str, str]:
        value = external_id.strip()
        if ":" in value:
            parts = value.split(":")
            if len(parts) == 2 and parts[0] in {"movie", "tv", "collection"} and parts[1].isdigit():
                return parts[0], parts[1]
            if len(parts) == 3 and parts[0] == "season" and parts[1].isdigit() and parts[2].isdigit():
                return "season", f"{parts[1]}:{parts[2]}"
        if not value.isdigit():
            raise ProviderError("TMDB: ожидается ID вида movie:123, tv:456, collection:789 или season:456:1")
        if template == "season":
            raise ProviderError("TMDB: для сезона ожидается ID вида season:tv_id:season_number")
        if template in _SERIES_TEMPLATES:
            return "tv", value
        if template == "franchise":
            return "collection", value
        if template in _MOVIE_TEMPLATES:
            return "movie", value
        return "movie", value

    async def _fetch_movie(self, movie_id: str) -> ProviderPayload:
        data = await self._request(
            f"/movie/{movie_id}",
            params={
                "language": "ru-RU",
                "append_to_response": "credits,alternative_titles,external_ids,keywords",
            },
        )
        title = data.get("title") or data.get("original_title") or f"TMDB {movie_id}"
        original = data.get("original_title")
        original_lang = data.get("original_language")
        titles: list[ProviderTitle] = []
        seen_titles = {title.casefold(), (original or "").casefold()}
        if original and original != title:
            titles.append(ProviderTitle(original, original_lang, "original"))
        for alt in (data.get("alternative_titles") or {}).get("titles") or []:
            alt_title = (alt.get("title") or "").strip()
            if alt_title and alt_title.casefold() not in seen_titles:
                seen_titles.add(alt_title.casefold())
                iso = (alt.get("iso_3166_1") or "").lower() or None
                titles.append(ProviderTitle(alt_title, iso, "alternative"))

        genres = dedupe_strings([g.get("name", "") for g in data.get("genres") or []])
        countries = dedupe_strings([c.get("name", "") for c in data.get("production_countries") or []])
        languages = dedupe_strings(
            [lang.get("english_name") or lang.get("name", "") for lang in data.get("spoken_languages") or []]
        )
        studios = dedupe_strings([c.get("name", "") for c in data.get("production_companies") or []])
        meta: dict[str, Any] = {
            "genres": genres,
            "keywords": _keywords(data),
            "countries": countries,
            "languages": languages,
            "runtime_minutes": data.get("runtime") or None,
            "studio": ", ".join(studios) if studios else None,
            "release_date": data.get("release_date") or None,
            "tagline": data.get("tagline") or None,
            "tmdb_rating": data.get("vote_average"),
            "tmdb_votes": data.get("vote_count"),
        }
        meta = {k: v for k, v in meta.items() if v not in (None, "", [])}
        external_ids: list[ProviderExternalId] = [
            ProviderExternalId("tmdb", f"movie:{movie_id}", f"{TMDB_WEB_BASE}/movie/{movie_id}")
        ]
        imdb_id = (data.get("external_ids") or {}).get("imdb_id") or data.get("imdb_id")
        if imdb_id:
            external_ids.append(ProviderExternalId("imdb", imdb_id, f"https://www.imdb.com/title/{imdb_id}/"))
            meta["imdb_id"] = imdb_id
        if data.get("vote_average"):
            meta["external_ratings"] = [
                f"TMDB: {float(data['vote_average']):.1f}/10 ({int(data.get('vote_count') or 0)} голосов)"
            ]
        credits = data.get("credits") or {}
        related = self._credits_to_relations(credits)
        return ProviderPayload(
            provider=self.name,
            external_id=f"movie:{movie_id}",
            template="movie",
            title=title,
            description=(data.get("overview") or "").strip() or None,
            year=safe_year(data.get("release_date")),
            poster_url=_image_url(data.get("poster_path")),
            image_url=_image_url(data.get("poster_path")),
            meta=meta,
            titles=titles,
            external_ids=external_ids,
            related=related,
            raw=data,
        )

    async def _fetch_tv(self, tv_id: str) -> ProviderPayload:
        data = await self._request(
            f"/tv/{tv_id}",
            params={
                "language": "ru-RU",
                "append_to_response": "credits,alternative_titles,external_ids,keywords",
            },
        )
        title = data.get("name") or data.get("original_name") or f"TMDB {tv_id}"
        original = data.get("original_name")
        original_lang = data.get("original_language")
        titles: list[ProviderTitle] = []
        seen_titles = {title.casefold(), (original or "").casefold()}
        if original and original != title:
            titles.append(ProviderTitle(original, original_lang, "original"))
        for alt in (data.get("alternative_titles") or {}).get("results") or []:
            alt_title = (alt.get("title") or "").strip()
            if alt_title and alt_title.casefold() not in seen_titles:
                seen_titles.add(alt_title.casefold())
                iso = (alt.get("iso_3166_1") or "").lower() or None
                titles.append(ProviderTitle(alt_title, iso, "alternative"))

        genres = dedupe_strings([g.get("name", "") for g in data.get("genres") or []])
        countries = dedupe_strings(list(data.get("origin_country") or []))
        languages = dedupe_strings(
            [lang.get("english_name") or lang.get("name", "") for lang in data.get("spoken_languages") or []]
        )
        networks = dedupe_strings([n.get("name", "") for n in data.get("networks") or []])
        runtimes = data.get("episode_run_time") or []
        meta: dict[str, Any] = {
            "genres": genres,
            "keywords": _keywords(data),
            "countries": countries,
            "languages": languages,
            "seasons_count": data.get("number_of_seasons"),
            "episodes_count": data.get("number_of_episodes"),
            "status": data.get("status"),
            "network": ", ".join(networks[:2]) if networks else None,
            "runtime_minutes": runtimes[0] if runtimes else None,
            "tmdb_rating": data.get("vote_average"),
            "tmdb_votes": data.get("vote_count"),
        }
        meta = {k: v for k, v in meta.items() if v not in (None, "", [])}
        external_ids: list[ProviderExternalId] = [
            ProviderExternalId("tmdb", f"tv:{tv_id}", f"{TMDB_WEB_BASE}/tv/{tv_id}")
        ]
        imdb_id = (data.get("external_ids") or {}).get("imdb_id") or data.get("imdb_id")
        if imdb_id:
            external_ids.append(ProviderExternalId("imdb", imdb_id, f"https://www.imdb.com/title/{imdb_id}/"))
            meta["imdb_id"] = imdb_id
        if data.get("vote_average"):
            meta["external_ratings"] = [
                f"TMDB: {float(data['vote_average']):.1f}/10 ({int(data.get('vote_count') or 0)} голосов)"
            ]
        related: list[RelatedEntity] = []
        seen_people: set[tuple[str, ...]] = set()
        for creator in data.get("created_by") or []:
            key = (str(creator.get("id")), "written_by")
            if key not in seen_people:
                seen_people.add(key)
                related.append(
                    RelatedEntity(
                        title=creator.get("name") or "Без имени",
                        template="person",
                        relation_type="written_by",
                        external_ids=[ProviderExternalId("tmdb", f"person:{creator['id']}")],
                        attributes={"role": "Создатель"},
                        image_url=_image_url(creator.get("profile_path")),
                    )
                )
        related.extend(self._credits_to_relations(data.get("credits") or {}, seen_people))
        return ProviderPayload(
            provider=self.name,
            external_id=f"tv:{tv_id}",
            template="series",
            title=title,
            description=(data.get("overview") or "").strip() or None,
            year=safe_year(data.get("first_air_date")),
            end_year=safe_year(data.get("last_air_date"))
            if data.get("status") in {"Ended", "Canceled"}
            else None,
            poster_url=_image_url(data.get("poster_path")),
            image_url=_image_url(data.get("poster_path")),
            meta=meta,
            titles=titles,
            external_ids=external_ids,
            related=related,
            raw=data,
        )

    async def _fetch_collection(self, collection_id: str) -> ProviderPayload:
        data = await self._request(f"/collection/{collection_id}", params={"language": "ru-RU"})
        title = (data.get("name") or "").strip() or f"Коллекция TMDB {collection_id}"
        related: list[RelatedEntity] = []
        for part in data.get("parts") or []:
            part_id = part.get("id")
            part_title = (part.get("title") or part.get("original_title") or "").strip()
            release_date = str(part.get("release_date") or "").strip()
            # В TMDB встречаются анонсированные/пустые заглушки без названия или даты
            # (например «Моана 3» без release_date) — такие части не импортируем.
            if not part_id or not part_title or not safe_year(release_date):
                continue
            original = (part.get("original_title") or "").strip()
            titles: list[ProviderTitle] = []
            if original and original.casefold() != part_title.casefold():
                titles.append(ProviderTitle(original, (part.get("original_language") or None), "original"))
            related.append(
                RelatedEntity(
                    title=part_title,
                    template="movie",
                    relation_type="contains",
                    year=safe_year(release_date),
                    description=(part.get("overview") or "").strip() or None,
                    external_ids=[
                        ProviderExternalId("tmdb", f"movie:{part_id}", f"{TMDB_WEB_BASE}/movie/{part_id}")
                    ],
                    titles=titles,
                    meta={"release_date": release_date} if release_date else {},
                    position=len(related) + 1,
                    image_url=_image_url(part.get("poster_path")),
                )
            )
        return ProviderPayload(
            provider=self.name,
            external_id=f"collection:{collection_id}",
            template="franchise",
            title=title,
            description=(data.get("overview") or "").strip() or None,
            year=None,
            poster_url=_image_url(data.get("poster_path")),
            image_url=_image_url(data.get("poster_path")),
            meta={},
            titles=[],
            external_ids=[
                ProviderExternalId(
                    "tmdb", f"collection:{collection_id}", f"{TMDB_WEB_BASE}/collection/{collection_id}"
                )
            ],
            related=related,
            raw=data,
        )

    def _credits_to_relations(
        self, credits: dict[str, Any], seen_people: set[tuple[str, ...]] | None = None
    ) -> list[RelatedEntity]:
        related: list[RelatedEntity] = []
        seen: set[tuple[str, ...]] = seen_people if seen_people is not None else set()

        def add_person(
            person: dict[str, Any],
            relation_type: str,
            attributes: dict[str, Any],
            position: int | None = None,
        ) -> None:
            person_id = person.get("id")
            name = (person.get("name") or "").strip()
            if not person_id or not name:
                return
            key = (
                str(person_id),
                relation_type,
                str(attributes.get("character") or attributes.get("job") or ""),
            )
            if key in seen:
                return
            seen.add(key)
            related.append(
                RelatedEntity(
                    title=name,
                    template="person",
                    relation_type=relation_type,
                    external_ids=[ProviderExternalId("tmdb", f"person:{person_id}")],
                    position=position,
                    attributes={k: v for k, v in attributes.items() if v},
                    image_url=_image_url(person.get("profile_path")),
                )
            )

        crew = credits.get("crew") or []
        seen_directors: set[str] = set()
        for member in crew:
            job = member.get("job") or ""
            person_id = member.get("id")
            if (member.get("department") == "Directing" or job == "Director") and str(
                person_id
            ) not in seen_directors:
                seen_directors.add(str(person_id))
                add_person(member, "directed_by", {"job": job or "Director"})
            if member.get("department") == "Writing" or job in {"Writer", "Screenplay", "Story", "Teleplay"}:
                add_person(member, "written_by", {"job": job or "Writer"})
        for index, member in enumerate(credits.get("cast") or []):
            attrs: dict[str, Any] = {}
            if member.get("character"):
                attrs["character"] = member["character"]
            add_person(member, "starring", attrs, position=index + 1)
        return related

    async def list_tv_seasons(self, tv_id: str) -> list[int]:
        """Возвращает номера обычных сезонов сериала из карточки TMDB."""
        kind, raw_tv_id = self._parse_id(tv_id, "series")
        if kind != "tv":
            raise ProviderError("TMDB: сезоны можно загружать только для сериала (tv:ID)")
        data = await self._request(f"/tv/{raw_tv_id}", params={"language": "ru-RU"})
        numbers = sorted(
            {
                int(season["season_number"])
                for season in data.get("seasons") or []
                if isinstance(season, dict)
                and isinstance(season.get("season_number"), int)
                and season["season_number"] >= 1
            }
        )
        if numbers:
            return numbers
        count = data.get("number_of_seasons")
        if isinstance(count, int) and count > 0:
            return list(range(1, min(count, 30) + 1))
        return []

    async def _fetch_season_data(self, raw_tv_id: str, season_number: int) -> dict[str, Any]:
        return await self._request(
            f"/tv/{raw_tv_id}/season/{season_number}",
            params={
                "language": "ru-RU",
                "append_to_response": "credits,external_ids,images",
            },
        )

    def _season_payload(
        self,
        raw_tv_id: str,
        season_number: int,
        data: dict[str, Any],
    ) -> ProviderPayload:
        air_date = data.get("air_date") or None
        episodes = data.get("episodes") or []
        runtimes = [
            int(item["runtime"])
            for item in episodes
            if isinstance(item, dict) and isinstance(item.get("runtime"), int) and item["runtime"] > 0
        ]
        title = (data.get("name") or "").strip() or f"Сезон {season_number}"
        meta: dict[str, Any] = {
            "season_number": int(season_number),
            "episodes_count": len(episodes) if episodes else None,
            "air_date": air_date,
            "runtime_minutes": runtimes[0] if runtimes else None,
            "tmdb_rating": data.get("vote_average"),
            "tmdb_votes": data.get("vote_count"),
        }
        if data.get("vote_average"):
            meta["external_ratings"] = [
                f"TMDB: {float(data['vote_average']):.1f}/10 ({int(data.get('vote_count') or 0)} голосов)"
            ]
        meta = {key: value for key, value in meta.items() if value not in (None, "", [])}
        related = self._credits_to_relations(data.get("credits") or {})
        return ProviderPayload(
            provider=self.name,
            external_id=f"season:{raw_tv_id}:{season_number}",
            template="season",
            title=title,
            description=(data.get("overview") or "").strip() or None,
            year=safe_year(air_date),
            poster_url=_image_url(data.get("poster_path")),
            image_url=_image_url(data.get("poster_path")),
            meta=meta,
            external_ids=[
                ProviderExternalId(
                    "tmdb",
                    f"season:{raw_tv_id}:{season_number}",
                    f"{TMDB_WEB_BASE}/tv/{raw_tv_id}/season/{season_number}",
                )
            ],
            related=related,
            raw=data,
        )

    @staticmethod
    def _episode_payloads(raw_tv_id: str, season_number: int, data: dict[str, Any]) -> list[ProviderPayload]:
        episodes: list[ProviderPayload] = []
        for item in data.get("episodes") or []:
            number = item.get("episode_number")
            if number is None:
                continue
            meta: dict[str, Any] = {
                "season_number": season_number,
                "episode_number": number,
                "air_date": item.get("air_date") or None,
                "runtime_minutes": item.get("runtime") or None,
                "tmdb_rating": item.get("vote_average"),
            }
            meta = {k: v for k, v in meta.items() if v is not None}
            episodes.append(
                ProviderPayload(
                    provider="tmdb",
                    external_id=f"episode:{raw_tv_id}:{season_number}:{number}",
                    template="episode",
                    title=item.get("name") or f"Эпизод {number}",
                    description=(item.get("overview") or "").strip() or None,
                    year=safe_year(item.get("air_date")),
                    poster_url=_image_url(item.get("still_path")),
                    image_url=_image_url(item.get("still_path")),
                    meta=meta,
                    external_ids=[
                        ProviderExternalId("tmdb", f"episode:{raw_tv_id}:{season_number}:{number}", None)
                    ],
                    raw=item,
                )
            )
        return episodes

    async def fetch_tv_season_bundle(
        self, tv_id: str, season_number: int
    ) -> tuple[ProviderPayload, list[ProviderPayload]]:
        """Возвращает payload сезона (с кредитами/внешними ID/обложками) и список эпизодов."""
        kind, raw_tv_id = self._parse_id(tv_id, "series")
        if kind != "tv":
            raise ProviderError("TMDB: эпизоды можно загружать только для сериала (tv:ID)")
        data = await self._fetch_season_data(raw_tv_id, season_number)
        return (
            self._season_payload(raw_tv_id, season_number, data),
            self._episode_payloads(raw_tv_id, season_number, data),
        )

    async def fetch_tv_season(self, tv_id: str, season_number: int) -> tuple[str, int, list[ProviderPayload]]:
        kind, raw_tv_id = self._parse_id(tv_id, "series")
        if kind != "tv":
            raise ProviderError("TMDB: эпизоды можно загружать только для сериала (tv:ID)")
        data = await self._fetch_season_data(raw_tv_id, season_number)
        return kind, season_number, self._episode_payloads(raw_tv_id, season_number, data)
