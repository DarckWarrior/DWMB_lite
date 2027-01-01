from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from dwmb.normalize import normalize_title, slugify
from dwmb.providers.base import (
    Provider,
    ProviderCandidate,
    ProviderCover,
    ProviderError,
    ProviderExternalId,
    ProviderPayload,
    RelatedEntity,
    safe_year,
)

ITUNES_BASE = "https://itunes.apple.com"


def _artwork(url: str | None) -> str | None:
    if not url:
        return None
    return url.replace("100x100bb", "600x600bb")


def _release_date(value: Any) -> str | None:
    text = str(value or "").strip()
    return text[:10] if text else None


def _compact(value: str) -> str:
    return re.sub(r"[^0-9a-zа-я]+", "", normalize_title(value))


def _title_similarity(candidate: str, target: str) -> float:
    norm_candidate = normalize_title(candidate)
    norm_target = normalize_title(target)
    if not norm_candidate or not norm_target:
        return 0.0
    if norm_candidate == norm_target or _compact(candidate) == _compact(target):
        return 1.0
    direct = SequenceMatcher(None, norm_candidate, norm_target).ratio()
    latin_candidate = slugify(candidate).replace("-", " ")
    latin_target = slugify(target).replace("-", " ")
    translit = SequenceMatcher(None, latin_candidate, latin_target).ratio()
    return max(direct, translit)


class ItunesProvider(Provider):
    """Клипы (music videos) через публичный iTunes Search API (без ключа)."""

    name = "itunes"
    requires_key = False

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        if template == "artist":
            return await self._search_artists(query, limit)
        if template not in (None, "clip"):
            return []
        data = await self._get_json(
            f"{ITUNES_BASE}/search",
            params={
                "term": query,
                "media": "musicVideo",
                "entity": "musicVideo",
                "country": "RU",
                "limit": min(max(limit, 1), 50),
            },
        )
        results: list[ProviderCandidate] = []
        for item in data.get("results") or []:
            track_id = item.get("trackId")
            title = (item.get("trackName") or item.get("collectionName") or "").strip()
            if not track_id or not title:
                continue
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=f"clip:{track_id}",
                    title=title,
                    subtitle=(item.get("artistName") or "").strip() or None,
                    year=safe_year(item.get("releaseDate")),
                    image_url=_artwork(item.get("artworkUrl100") or item.get("artworkUrl60")),
                    source_url=item.get("trackViewUrl")
                    or f"https://music.apple.com/ru/music-video/{track_id}",
                    template="clip",
                    score=None,
                    raw={
                        "artistName": item.get("artistName"),
                        "trackViewUrl": item.get("trackViewUrl"),
                        "previewUrl": item.get("previewUrl"),
                        "trackTimeMillis": item.get("trackTimeMillis"),
                        "primaryGenreName": item.get("primaryGenreName"),
                    },
                )
            )
        return results[:limit]

    async def _search_artists(self, query: str, limit: int) -> list[ProviderCandidate]:
        text = (query or "").strip()
        if not text:
            return []
        data = await self._get_json(
            f"{ITUNES_BASE}/search",
            params={
                "term": text,
                "entity": "musicArtist",
                "country": "RU",
                "limit": min(max(limit, 1), 50),
            },
        )
        results: list[ProviderCandidate] = []
        for item in data.get("results") or []:
            artist_id = item.get("artistId")
            title = (item.get("artistName") or "").strip()
            if not artist_id or not title:
                continue
            if item.get("wrapperType") not in (None, "artist"):
                continue
            genre = (item.get("primaryGenreName") or "").strip() or None
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=f"artist:{artist_id}",
                    title=title,
                    subtitle=genre,
                    year=None,
                    image_url=_artwork(item.get("artworkUrl100") or item.get("artworkUrl60")),
                    source_url=item.get("artistLinkUrl") or f"https://music.apple.com/ru/artist/{artist_id}",
                    template="artist",
                    score=None,
                    raw={
                        "artistId": artist_id,
                        "artistLinkUrl": item.get("artistLinkUrl"),
                        "primaryGenreName": item.get("primaryGenreName"),
                        "artistType": item.get("artistType"),
                    },
                )
            )
        return results[:limit]

    async def find_music_cover(self, artist: str, title: str, year: int | None = None) -> str | None:
        """Ищет обложку песни/альбома в iTunes Search API (без ключа)."""
        artist_name = (artist or "").strip()
        title_text = (title or "").strip()
        if not artist_name or not title_text:
            return None
        target_artist = normalize_title(artist_name)
        data = await self._get_json(
            f"{ITUNES_BASE}/search",
            params={
                "term": f"{artist_name} {title_text}",
                "media": "music",
                "entity": "song",
                "country": "RU",
                "limit": 25,
            },
        )
        scored: list[tuple[float, int, str]] = []
        for index, item in enumerate(data.get("results") or []):
            if not isinstance(item, dict):
                continue
            if normalize_title(str(item.get("artistName") or "")) != target_artist:
                continue
            item_title = str(item.get("trackName") or item.get("collectionName") or "")
            similarity = _title_similarity(item_title, title_text)
            if similarity < 0.2:
                continue
            artwork = _artwork(item.get("artworkUrl100") or item.get("artworkUrl60"))
            if not artwork:
                continue
            item_year = safe_year(item.get("releaseDate"))
            year_bonus = 0.0
            if year is not None and item_year is not None:
                diff = abs(year - item_year)
                if diff == 0:
                    year_bonus = 0.25
                elif diff <= 1:
                    year_bonus = 0.1
                else:
                    year_bonus = -0.1
            scored.append((similarity + year_bonus, -index, artwork))
        if not scored:
            return None
        scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return scored[0][2]

    async def cover_images(self, external_id: str, *, template: str | None = None) -> list[ProviderCover]:
        raw_id = external_id.strip()
        if raw_id.startswith("artist:"):
            artist_id = raw_id.split(":", 1)[1].strip()
            if not artist_id.isdigit():
                raise ProviderError("iTunes: ожидается ID вида artist:123456789")
            data = await self._get_json(
                f"{ITUNES_BASE}/lookup",
                params={"id": artist_id, "entity": "musicArtist", "country": "RU"},
            )
            covers: list[ProviderCover] = []
            seen: set[str] = set()
            for item in data.get("results") or []:
                if not isinstance(item, dict):
                    continue
                url = _artwork(
                    item.get("artworkUrl100") or item.get("artworkUrl60") or item.get("artworkUrl30")
                )
                if not url or url in seen:
                    continue
                seen.add(url)
                covers.append(
                    ProviderCover(
                        provider=self.name,
                        external_id=f"artist:{artist_id}",
                        image_url=url,
                        title=item.get("artistName") or item.get("collectionName"),
                        kind="poster",
                        source="iTunes · портрет",
                        template=template,
                    )
                )
            return covers
        payload = await self.fetch(external_id, template=template)
        urls: list[str] = []
        for url in (payload.poster_url, payload.image_url):
            if url and url not in urls:
                urls.append(url)
        return [
            ProviderCover(
                provider=self.name,
                external_id=payload.external_id,
                image_url=url,
                title=payload.title,
                subtitle=payload.related[0].title if payload.related else None,
                kind="poster",
                source="iTunes · обложка",
                template=payload.template or template,
            )
            for url in urls
        ]

    async def _fetch_artist(self, artist_id: str) -> ProviderPayload:
        data = await self._get_json(
            f"{ITUNES_BASE}/lookup",
            params={"id": artist_id, "entity": "musicArtist", "country": "RU"},
        )
        results = [row for row in (data.get("results") or []) if isinstance(row, dict)]
        if not results:
            raise ProviderError("iTunes: исполнитель не найден")
        item = results[0]
        title = (item.get("artistName") or f"Исполнитель {artist_id}").strip()
        genre = (item.get("primaryGenreName") or "").strip()
        source_url = item.get("artistLinkUrl") or f"https://music.apple.com/ru/artist/{artist_id}"
        image_url = _artwork(item.get("artworkUrl100") or item.get("artworkUrl60"))
        meta: dict[str, Any] = {}
        if genre:
            meta["genres"] = [genre]
        return ProviderPayload(
            provider=self.name,
            external_id=f"artist:{artist_id}",
            template="artist",
            title=title,
            description=None,
            year=None,
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=[],
            external_ids=[ProviderExternalId("itunes", f"artist:{artist_id}", source_url)],
            related=[],
            raw=item,
        )

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        if template == "person":
            raise ProviderError("iTunes: загрузка персон не поддерживается")
        raw_id = external_id.strip()
        if template == "artist" or raw_id.startswith("artist:"):
            artist_id = raw_id.split(":", 1)[1] if raw_id.startswith("artist:") else raw_id
            if not artist_id.isdigit():
                raise ProviderError("iTunes: ожидается ID вида artist:123456789")
            return await self._fetch_artist(artist_id)
        if raw_id.startswith("clip:"):
            raw_id = raw_id.split(":", 1)[1]
        if not raw_id.isdigit():
            raise ProviderError("iTunes: ожидается ID вида clip:123456789")
        data = await self._get_json(
            f"{ITUNES_BASE}/lookup",
            params={"id": raw_id, "entity": "musicVideo", "country": "RU"},
        )
        results = data.get("results") or []
        if not results:
            raise ProviderError("iTunes: клип не найден")
        item = next(
            (
                row
                for row in results
                if str(row.get("trackId") or "") == raw_id or row.get("kind") == "music-video"
            ),
            results[0],
        )
        track_id = item.get("trackId") or raw_id
        title = (item.get("trackName") or item.get("collectionName") or f"Клип {track_id}").strip()
        artist_name = (item.get("artistName") or "").strip()
        artist_id = item.get("artistId")
        release_date = _release_date(item.get("releaseDate"))
        duration_ms = item.get("trackTimeMillis")
        duration_seconds: int | None = None
        if isinstance(duration_ms, int | float) and duration_ms > 0:
            duration_seconds = round(duration_ms / 1000)
        genre = (item.get("primaryGenreName") or "").strip()
        meta: dict[str, Any] = {
            "genres": [genre] if genre else [],
            "release_date": release_date,
            "duration_seconds": duration_seconds,
            "preview_url": item.get("previewUrl"),
        }
        meta = {k: v for k, v in meta.items() if v not in (None, "", [])}
        image_url = _artwork(
            item.get("artworkUrl100") or item.get("artworkUrl60") or item.get("artworkUrl30")
        )
        related: list[RelatedEntity] = []
        if artist_name:
            artist_ext = (
                [
                    ProviderExternalId(
                        "itunes",
                        f"artist:{artist_id}",
                        item.get("artistViewUrl"),
                    )
                ]
                if artist_id
                else []
            )
            related.append(
                RelatedEntity(
                    title=artist_name,
                    template="artist",
                    relation_type="performed_by",
                    external_ids=artist_ext,
                )
            )
        description = (
            item.get("longDescription") or item.get("shortDescription") or item.get("description") or ""
        ).strip() or None
        return ProviderPayload(
            provider=self.name,
            external_id=f"clip:{track_id}",
            template="clip",
            title=title,
            description=description,
            year=safe_year(release_date),
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=[],
            external_ids=[
                ProviderExternalId(
                    "itunes",
                    f"clip:{track_id}",
                    item.get("trackViewUrl"),
                )
            ],
            related=related,
            raw=item,
        )
