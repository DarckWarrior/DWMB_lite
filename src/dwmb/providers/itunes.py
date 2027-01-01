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
        if template == "album":
            return await self._search_albums(query, limit)
        if template == "song":
            return await self._search_songs(query, limit)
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

    async def _search_albums(self, query: str, limit: int) -> list[ProviderCandidate]:
        data = await self._get_json(
            f"{ITUNES_BASE}/search",
            params={
                "term": query,
                "entity": "album",
                "country": "RU",
                "limit": min(max(limit, 1), 50),
            },
        )
        results: list[ProviderCandidate] = []
        seen: set[str] = set()
        for item in data.get("results") or []:
            collection_id = item.get("collectionId")
            title = (item.get("collectionName") or "").strip()
            if not collection_id or not title:
                continue
            key = str(collection_id)
            if key in seen:
                continue
            seen.add(key)
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=f"album:{collection_id}",
                    title=title,
                    subtitle=(item.get("artistName") or "").strip() or None,
                    year=safe_year(item.get("releaseDate")),
                    image_url=_artwork(item.get("artworkUrl100") or item.get("artworkUrl60")),
                    source_url=item.get("collectionViewUrl")
                    or f"https://music.apple.com/ru/album/{collection_id}",
                    template="album",
                    score=None,
                    raw={
                        "collectionId": collection_id,
                        "artistId": item.get("artistId"),
                        "artistName": item.get("artistName"),
                        "releaseDate": item.get("releaseDate"),
                        "trackCount": item.get("trackCount"),
                        "primaryGenreName": item.get("primaryGenreName"),
                    },
                )
            )
        return results[:limit]

    async def _search_songs(self, query: str, limit: int) -> list[ProviderCandidate]:
        data = await self._get_json(
            f"{ITUNES_BASE}/search",
            params={
                "term": query,
                "entity": "song",
                "country": "RU",
                "limit": min(max(limit, 1), 50),
            },
        )
        results: list[ProviderCandidate] = []
        seen: set[str] = set()
        for item in data.get("results") or []:
            track_id = item.get("trackId")
            title = (item.get("trackName") or "").strip()
            if not track_id or not title:
                continue
            key = str(track_id)
            if key in seen:
                continue
            seen.add(key)
            artist_name = (item.get("artistName") or "").strip() or None
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=f"song:{track_id}",
                    title=title,
                    subtitle=artist_name,
                    year=safe_year(item.get("releaseDate")),
                    image_url=_artwork(item.get("artworkUrl100") or item.get("artworkUrl60")),
                    source_url=item.get("trackViewUrl") or f"https://music.apple.com/ru/song/{track_id}",
                    template="song",
                    score=None,
                    raw={
                        "trackId": track_id,
                        "collectionId": item.get("collectionId"),
                        "collectionName": item.get("collectionName"),
                        "artistId": item.get("artistId"),
                        "artistName": artist_name,
                        "duration": item.get("trackTimeMillis"),
                        "releaseDate": item.get("releaseDate"),
                        "primaryGenreName": item.get("primaryGenreName"),
                        "previewUrl": item.get("previewUrl"),
                    },
                )
            )
        return results[:limit]

    async def search_artist_releases(self, artist_id: str, *, limit: int = 50) -> list[ProviderCandidate]:
        raw_id = artist_id.strip()
        if raw_id.startswith("artist:"):
            raw_id = raw_id.split(":", 1)[1].strip()
        if not raw_id.isdigit():
            raise ProviderError("iTunes: ожидается ID вида artist:123456789")
        data = await self._get_json(
            f"{ITUNES_BASE}/lookup",
            params={
                "id": raw_id,
                "entity": "album",
                "country": "RU",
                "limit": min(max(limit, 1), 200),
            },
        )
        results: list[ProviderCandidate] = []
        seen: set[str] = set()
        for item in data.get("results") or []:
            collection_id = item.get("collectionId")
            title = (item.get("collectionName") or "").strip()
            if not collection_id or not title or item.get("wrapperType") != "collection":
                continue
            key = str(collection_id)
            if key in seen:
                continue
            seen.add(key)
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=f"album:{collection_id}",
                    title=title,
                    subtitle=(item.get("artistName") or "").strip() or None,
                    year=safe_year(item.get("releaseDate")),
                    image_url=_artwork(item.get("artworkUrl100") or item.get("artworkUrl60")),
                    source_url=item.get("collectionViewUrl")
                    or f"https://music.apple.com/ru/album/{collection_id}",
                    template="album",
                    score=None,
                    raw={
                        "collectionId": collection_id,
                        "artistId": item.get("artistId"),
                        "artistName": item.get("artistName"),
                        "releaseDate": item.get("releaseDate"),
                        "trackCount": item.get("trackCount"),
                        "primaryGenreName": item.get("primaryGenreName"),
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

    async def _fetch_album(self, album_id: str) -> ProviderPayload:
        data = await self._get_json(
            f"{ITUNES_BASE}/lookup",
            params={"id": album_id, "entity": "song", "country": "RU"},
        )
        results = [row for row in (data.get("results") or []) if isinstance(row, dict)]
        collection = next(
            (
                row
                for row in results
                if row.get("wrapperType") == "collection" or row.get("collectionId") == int(album_id)
            ),
            None,
        )
        tracks = [row for row in results if row.get("wrapperType") == "track" and row.get("trackId")]
        if collection is None and not tracks:
            raise ProviderError("iTunes: альбом не найден")
        base = collection or tracks[0]
        title = (base.get("collectionName") or f"Альбом {album_id}").strip()
        artist_name = (base.get("artistName") or "").strip()
        artist_id = base.get("artistId")
        release_date = _release_date(base.get("releaseDate"))
        genre = (base.get("primaryGenreName") or "").strip()
        image_url = _artwork(
            base.get("artworkUrl100") or base.get("artworkUrl60") or base.get("artworkUrl30")
        )
        total_ms = sum(
            int(row.get("trackTimeMillis") or 0)
            for row in tracks
            if isinstance(row.get("trackTimeMillis"), int | float)
        )
        meta: dict[str, Any] = {
            "genres": [genre] if genre else [],
            "release_date": release_date,
            "track_count": base.get("trackCount") or len(tracks) or None,
            "duration_minutes": round(total_ms / 60000) if total_ms else None,
        }
        meta = {key: value for key, value in meta.items() if value not in (None, "", [])}
        source_url = base.get("collectionViewUrl") or (f"https://music.apple.com/ru/album/{album_id}")
        related: list[RelatedEntity] = []
        if artist_name:
            artist_ext = (
                [
                    ProviderExternalId(
                        "itunes",
                        f"artist:{artist_id}",
                        base.get("artistViewUrl") or f"https://music.apple.com/ru/artist/{artist_id}",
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
        for index, track in enumerate(tracks):
            track_id = track.get("trackId")
            track_title = (track.get("trackName") or "").strip()
            if not track_id or not track_title:
                continue
            track_number = track.get("trackNumber")
            if not isinstance(track_number, int):
                track_number = index + 1
            disc_number = track.get("discNumber")
            if not isinstance(disc_number, int):
                disc_number = 1
            duration_ms = track.get("trackTimeMillis")
            duration_seconds = (
                round(duration_ms / 1000)
                if isinstance(duration_ms, int | float) and duration_ms > 0
                else None
            )
            attrs: dict[str, Any] = {
                "disc_number": disc_number,
                "track_number": track_number,
            }
            track_meta: dict[str, Any] = {}
            if duration_seconds is not None:
                attrs["duration_seconds"] = duration_seconds
                track_meta["duration_seconds"] = duration_seconds
            track_genre = (track.get("primaryGenreName") or genre or "").strip()
            if track_genre:
                track_meta["genres"] = [track_genre]
            related.append(
                RelatedEntity(
                    title=track_title,
                    template="song",
                    relation_type="contains",
                    external_ids=[
                        ProviderExternalId("itunes", f"song:{track_id}", track.get("trackViewUrl"))
                    ],
                    meta=track_meta,
                    position=track_number,
                    attributes=attrs,
                )
            )
        return ProviderPayload(
            provider=self.name,
            external_id=f"album:{album_id}",
            template="album",
            title=title,
            description=None,
            year=safe_year(release_date),
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=[],
            external_ids=[ProviderExternalId("itunes", f"album:{album_id}", source_url)],
            related=related,
            raw={"collection": base, "tracks": tracks},
        )

    async def _fetch_song(self, song_id: str) -> ProviderPayload:
        data = await self._get_json(
            f"{ITUNES_BASE}/lookup",
            params={"id": song_id, "country": "RU"},
        )
        results = [row for row in (data.get("results") or []) if isinstance(row, dict)]
        if not results:
            raise ProviderError("iTunes: песня не найдена")
        item = results[0]
        title = (item.get("trackName") or f"Песня {song_id}").strip()
        artist_name = (item.get("artistName") or "").strip()
        artist_id = item.get("artistId")
        release_date = _release_date(item.get("releaseDate"))
        genre = (item.get("primaryGenreName") or "").strip()
        duration_ms = item.get("trackTimeMillis")
        duration_seconds: int | None = None
        if isinstance(duration_ms, int | float) and duration_ms > 0:
            duration_seconds = round(duration_ms / 1000)
        meta: dict[str, Any] = {
            "genres": [genre] if genre else [],
            "release_date": release_date,
            "duration_seconds": duration_seconds,
            "preview_url": item.get("previewUrl"),
        }
        meta = {key: value for key, value in meta.items() if value not in (None, "", [])}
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
                        item.get("artistViewUrl") or f"https://music.apple.com/ru/artist/{artist_id}",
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
        source_url = item.get("trackViewUrl") or f"https://music.apple.com/ru/song/{song_id}"
        return ProviderPayload(
            provider=self.name,
            external_id=f"song:{item.get('trackId') or song_id}",
            template="song",
            title=title,
            description=None,
            year=safe_year(release_date),
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=[],
            external_ids=[ProviderExternalId("itunes", f"song:{item.get('trackId') or song_id}", source_url)],
            related=related,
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
        if template == "album" or raw_id.startswith("album:"):
            album_id = raw_id.split(":", 1)[1] if raw_id.startswith("album:") else raw_id
            if not album_id.isdigit():
                raise ProviderError("iTunes: ожидается ID вида album:123456789")
            return await self._fetch_album(album_id)
        if template == "song" or raw_id.startswith("song:"):
            song_id = raw_id.split(":", 1)[1] if raw_id.startswith("song:") else raw_id
            if not song_id.isdigit():
                raise ProviderError("iTunes: ожидается ID вида song:123456789")
            return await self._fetch_song(song_id)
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
