from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from dwmb.normalize import normalize_title
from dwmb.providers.base import (
    Provider,
    ProviderCandidate,
    ProviderError,
    ProviderExternalId,
    ProviderPayload,
    RelatedEntity,
    dedupe_strings,
    safe_year,
)

DEEZER_API = "https://api.deezer.com"


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _compact(value: str) -> str:
    return re.sub(r"[^0-9a-zа-я]+", "", normalize_title(value))


def _title_similarity(candidate: str, target: str) -> float:
    norm_candidate = normalize_title(candidate)
    norm_target = normalize_title(target)
    if not norm_candidate or not norm_target:
        return 0.0
    if norm_candidate == norm_target:
        return 1.0
    if _compact(candidate) == _compact(target):
        return 0.97
    return SequenceMatcher(None, norm_candidate, norm_target).ratio()


def _year_value(value: Any) -> int | None:
    text = str(value or "").strip()
    if len(text) >= 4 and text[:4].isdigit():
        year = int(text[:4])
        return year if 0 <= year <= 3000 else None
    return None


def _pick_best(
    items: list[dict[str, Any]], *, artist: str, title: str, year: int | None
) -> dict[str, Any] | None:
    target_artist = normalize_title(artist)
    scored: list[tuple[float, dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_artist = item.get("artist") or {}
        artist_name = str(item_artist.get("name") or "")
        if normalize_title(artist_name) != target_artist:
            continue
        item_title = str(item.get("title") or (item.get("album") or {}).get("title") or "")
        similarity = _title_similarity(item_title, title)
        if similarity < 0.8:
            continue
        album_raw = item.get("album")
        album: dict[str, Any] = album_raw if isinstance(album_raw, dict) else item
        if not (album.get("cover_xl") or album.get("cover_big") or album.get("cover_medium")):
            continue
        item_year = _year_value(item.get("release_date") or album.get("release_date"))
        year_bonus = 0.0
        if year is not None and item_year is not None:
            diff = abs(year - item_year)
            if diff == 0:
                year_bonus = 0.25
            elif diff <= 1:
                year_bonus = 0.1
            else:
                year_bonus = -0.15
        scored.append((similarity + year_bonus, item))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


def _cover_url(item: dict[str, Any]) -> str | None:
    album_raw = item.get("album")
    album: dict[str, Any] = album_raw if isinstance(album_raw, dict) else item
    for key in ("cover_xl", "cover_big", "cover_medium"):
        url = album.get(key)
        if url:
            return str(url)
    return None


def _picture_url(item: dict[str, Any], *, album: bool = False) -> str | None:
    keys = (
        ("cover_xl", "cover_big", "cover_medium", "cover")
        if album
        else ("picture_xl", "picture_big", "picture_medium", "picture")
    )
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _deezer_duration(value: Any) -> int | None:
    if isinstance(value, int | float) and value > 0:
        return round(value)
    return None


def _artist_related(artist: dict[str, Any]) -> list[RelatedEntity]:
    artist_name = str(artist.get("name") or "").strip()
    if not artist_name:
        return []
    artist_id = artist.get("id")
    external_ids = (
        [
            ProviderExternalId(
                "deezer",
                f"artist:{artist_id}",
                str(artist.get("link") or f"https://www.deezer.com/artist/{artist_id}"),
            )
        ]
        if artist_id
        else []
    )
    return [
        RelatedEntity(
            title=artist_name,
            template="artist",
            relation_type="performed_by",
            external_ids=external_ids,
        )
    ]


class DeezerProvider(Provider):
    """Музыкальный каталог Deezer (без ключа): исполнители, альбомы, треки."""

    name = "deezer"
    requires_key = False
    base_url = DEEZER_API

    async def _api(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        data = await self._get_json(
            f"{DEEZER_API}/{path}",
            params=params,
            headers={"Accept": "application/json"},
        )
        if isinstance(data, dict) and data.get("error"):
            error = data["error"]
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise ProviderError(f"Deezer: {message or 'ошибка API'}")
        return data

    def _artist_candidate(self, item: dict[str, Any]) -> ProviderCandidate | None:
        artist_id = item.get("id")
        title = str(item.get("name") or "").strip()
        if not artist_id or not title:
            return None
        return ProviderCandidate(
            provider=self.name,
            external_id=f"artist:{artist_id}",
            title=title,
            subtitle=None,
            year=None,
            image_url=_picture_url(item),
            source_url=str(item.get("link") or f"https://www.deezer.com/artist/{artist_id}"),
            template="artist",
            score=float(item.get("nb_fan") or 0.0) if item.get("nb_fan") is not None else None,
            raw=item,
        )

    def _album_candidate(self, item: dict[str, Any]) -> ProviderCandidate | None:
        album_id = item.get("id")
        title = str(item.get("title") or "").strip()
        if not album_id or not title:
            return None
        artist = _as_dict(item.get("artist"))
        return ProviderCandidate(
            provider=self.name,
            external_id=f"album:{album_id}",
            title=title,
            subtitle=str(artist.get("name") or "").strip() or None,
            year=safe_year(item.get("release_date")),
            image_url=_picture_url(item, album=True),
            source_url=str(item.get("link") or f"https://www.deezer.com/album/{album_id}"),
            template="album",
            score=None,
            raw=item,
        )

    def _track_candidate(self, item: dict[str, Any]) -> ProviderCandidate | None:
        track_id = item.get("id")
        title = str(item.get("title") or "").strip()
        if not track_id or not title:
            return None
        artist = _as_dict(item.get("artist"))
        album = _as_dict(item.get("album"))
        release_date = item.get("release_date") or album.get("release_date")
        return ProviderCandidate(
            provider=self.name,
            external_id=f"track:{track_id}",
            title=title,
            subtitle=str(artist.get("name") or "").strip() or None,
            year=safe_year(release_date),
            image_url=_picture_url(album, album=True) or _picture_url(album),
            source_url=str(item.get("link") or f"https://www.deezer.com/track/{track_id}"),
            template="song",
            score=None,
            raw=item,
        )

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        text = (query or "").strip()
        if not text:
            return []
        bounded_limit = min(max(limit, 1), 50)
        if template == "artist":
            data = await self._api("search/artist", params={"q": text, "limit": bounded_limit})
            items = data.get("data") if isinstance(data, dict) else []
            candidates = [
                candidate
                for item in (items or [])
                if isinstance(item, dict) and (candidate := self._artist_candidate(item)) is not None
            ]
            return candidates[:limit]
        if template == "album":
            data = await self._api("search/album", params={"q": text, "limit": bounded_limit})
            items = data.get("data") if isinstance(data, dict) else []
            candidates = [
                candidate
                for item in (items or [])
                if isinstance(item, dict) and (candidate := self._album_candidate(item)) is not None
            ]
            return candidates[:limit]
        if template == "song":
            data = await self._api("search/track", params={"q": text, "limit": bounded_limit})
            items = data.get("data") if isinstance(data, dict) else []
            candidates = [
                candidate
                for item in (items or [])
                if isinstance(item, dict) and (candidate := self._track_candidate(item)) is not None
            ]
            return candidates[:limit]
        return []

    async def search_artist_releases(self, artist_id: str, *, limit: int = 50) -> list[ProviderCandidate]:
        raw_id = artist_id.strip()
        if raw_id.startswith("artist:"):
            raw_id = raw_id.split(":", 1)[1].strip()
        if not raw_id.isdigit():
            raise ProviderError("Deezer: ожидается ID вида artist:123456")
        data = await self._api(
            f"artist/{raw_id}/albums",
            params={"limit": min(max(limit, 1), 100)},
        )
        items = data.get("data") if isinstance(data, dict) else []
        results: list[ProviderCandidate] = []
        seen: set[str] = set()
        for item in items or []:
            if not isinstance(item, dict):
                continue
            album_id = item.get("id")
            if not album_id or str(album_id) in seen:
                continue
            seen.add(str(album_id))
            candidate = self._album_candidate(item)
            if candidate is not None:
                results.append(candidate)
        return results[:limit]

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        raw_id = external_id.strip()
        kind: str | None = None
        for prefix, candidate_kind in (
            ("artist:", "artist"),
            ("album:", "album"),
            ("track:", "song"),
            ("song:", "song"),
        ):
            if raw_id.startswith(prefix):
                kind = candidate_kind
                raw_id = raw_id[len(prefix) :].strip()
                break
        if kind is None and template == "artist":
            kind = "artist"
        elif kind is None and template == "album":
            kind = "album"
        elif kind is None and template == "song":
            kind = "song"
        if not raw_id.isdigit() or kind is None:
            raise ProviderError("Deezer: ожидается ID вида artist:123, album:456 или track:789")
        if kind == "artist":
            data = await self._api(f"artist/{raw_id}")
            if not isinstance(data, dict) or not data.get("name"):
                raise ProviderError("Deezer: исполнитель не найден")
            title = str(data.get("name")).strip()
            image_url = _picture_url(data)
            source_url = str(data.get("link") or f"https://www.deezer.com/artist/{raw_id}")
            artist_meta: dict[str, Any] = {}
            if data.get("nb_album") is not None:
                artist_meta["albums_count"] = data.get("nb_album")
            if data.get("nb_fan") is not None:
                artist_meta["fans_count"] = data.get("nb_fan")
            return ProviderPayload(
                provider=self.name,
                external_id=f"artist:{raw_id}",
                template="artist",
                title=title,
                description=None,
                year=None,
                poster_url=image_url,
                image_url=image_url,
                meta=artist_meta,
                titles=[],
                external_ids=[ProviderExternalId("deezer", f"artist:{raw_id}", source_url)],
                related=[],
                raw=data,
            )
        if kind == "album":
            data = await self._api(f"album/{raw_id}")
            if not isinstance(data, dict) or not data.get("title"):
                raise ProviderError("Deezer: альбом не найден")
            title = str(data.get("title")).strip()
            release_date = str(data.get("release_date") or "").strip() or None
            artist = _as_dict(data.get("artist"))
            image_url = _picture_url(data, album=True)
            source_url = str(data.get("link") or f"https://www.deezer.com/album/{raw_id}")
            genre_items = _as_dict(data.get("genres")).get("data")
            genres = dedupe_strings(
                [
                    str(item.get("name") or "").strip()
                    for item in (genre_items or [])
                    if isinstance(item, dict) and str(item.get("name") or "").strip()
                ]
            )
            raw_tracks = _as_dict(data.get("tracks")).get("data")
            track_items = [item for item in (raw_tracks or []) if isinstance(item, dict)]
            total_seconds = sum(
                int(item.get("duration") or 0)
                for item in track_items
                if isinstance(item.get("duration"), int | float)
            )
            album_meta: dict[str, Any] = {
                "genres": genres,
                "release_date": release_date,
                "label": data.get("label"),
                "track_count": data.get("nb_tracks") or len(track_items) or None,
                "duration_minutes": round(total_seconds / 60) if total_seconds else None,
            }
            album_meta = {key: value for key, value in album_meta.items() if value not in (None, "", [])}
            album_related = _artist_related(artist)
            for index, item in enumerate(track_items):
                track_id = item.get("id")
                track_title = str(item.get("title") or "").strip()
                if not track_id or not track_title:
                    continue
                track_number = index + 1
                disc_number = item.get("disk_number") if isinstance(item.get("disk_number"), int) else 1
                duration_seconds = _deezer_duration(item.get("duration"))
                attributes: dict[str, Any] = {
                    "disc_number": disc_number,
                    "track_number": track_number,
                }
                song_meta: dict[str, Any] = {}
                if duration_seconds is not None:
                    attributes["duration_seconds"] = duration_seconds
                    song_meta["duration_seconds"] = duration_seconds
                if release_date:
                    song_meta["release_date"] = release_date
                if item.get("preview"):
                    song_meta["preview_url"] = item.get("preview")
                album_related.append(
                    RelatedEntity(
                        title=track_title,
                        template="song",
                        relation_type="contains",
                        external_ids=[
                            ProviderExternalId(
                                "deezer",
                                f"track:{track_id}",
                                item.get("link") or f"https://www.deezer.com/track/{track_id}",
                            )
                        ],
                        meta=song_meta,
                        position=track_number,
                        attributes=attributes,
                    )
                )
            return ProviderPayload(
                provider=self.name,
                external_id=f"album:{raw_id}",
                template="album",
                title=title,
                description=None,
                year=safe_year(release_date),
                poster_url=image_url,
                image_url=image_url,
                meta=album_meta,
                titles=[],
                external_ids=[ProviderExternalId("deezer", f"album:{raw_id}", source_url)],
                related=album_related,
                raw=data,
            )
        data = await self._api(f"track/{raw_id}")
        if not isinstance(data, dict) or not data.get("title"):
            raise ProviderError("Deezer: трек не найден")
        title = str(data.get("title")).strip()
        artist = _as_dict(data.get("artist"))
        album = _as_dict(data.get("album"))
        release_date = str(data.get("release_date") or album.get("release_date") or "").strip() or None
        image_url = _picture_url(album, album=True) or _picture_url(album)
        source_url = str(data.get("link") or f"https://www.deezer.com/track/{raw_id}")
        duration_seconds = _deezer_duration(data.get("duration"))
        track_payload_meta: dict[str, Any] = {
            "duration_seconds": duration_seconds,
            "release_date": release_date,
            "preview_url": data.get("preview"),
        }
        track_payload_meta = {
            key: value for key, value in track_payload_meta.items() if value not in (None, "", [])
        }
        return ProviderPayload(
            provider=self.name,
            external_id=f"track:{raw_id}",
            template="song",
            title=title,
            description=None,
            year=safe_year(release_date),
            poster_url=image_url,
            image_url=image_url,
            meta=track_payload_meta,
            titles=[],
            external_ids=[ProviderExternalId("deezer", f"track:{raw_id}", source_url)],
            related=_artist_related(artist),
            raw=data,
        )


class DeezerCoverProvider(Provider):
    """Вспомогательный поиск обложек исполнителя, альбомов и песен в Deezer (без ключа)."""

    name = "deezer"

    async def find_artist_image(self, name: str) -> str | None:
        target = normalize_title(name)
        if not target:
            return None
        data = await self._get_json(
            f"{DEEZER_API}/search/artist",
            params={"q": name, "limit": 10},
        )
        items = [item for item in data.get("data") or [] if isinstance(item, dict)]
        matches = [
            item for item in items if item.get("name") and normalize_title(str(item["name"])) == target
        ]
        if not matches:
            return None
        best = max(
            matches,
            key=lambda item: (int(item.get("nb_fan") or 0), int(item.get("nb_album") or 0)),
        )
        for key in ("picture_xl", "picture_big", "picture_medium"):
            url = best.get(key)
            if url:
                return str(url)
        return None

    async def find_music_cover(self, artist: str, title: str, year: int | None = None) -> str | None:
        """Ищет обложку трека/альбома в Deezer по исполнителю и названию."""
        artist_name = (artist or "").strip()
        title_text = (title or "").strip()
        if not artist_name or not title_text:
            return None
        query = f"{artist_name} {title_text}"
        for path in ("search/track", "search/album"):
            data = await self._get_json(
                f"{DEEZER_API}/{path}",
                params={"q": query, "limit": 25},
            )
            items = [item for item in data.get("data") or [] if isinstance(item, dict)]
            best = _pick_best(items, artist=artist_name, title=title_text, year=year)
            if best is not None:
                url = _cover_url(best)
                if url:
                    return url
        return None

    async def find_album_cover(self, artist: str, title: str, year: int | None = None) -> str | None:
        try:
            return await self.find_music_cover(artist, title, year)
        except ProviderError:
            raise

    async def find_track_cover(self, artist: str, title: str, year: int | None = None) -> str | None:
        return await self.find_music_cover(artist, title, year)
