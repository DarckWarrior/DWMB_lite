from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from dwmb.normalize import normalize_title
from dwmb.providers.base import Provider, ProviderError

DEEZER_API = "https://api.deezer.com"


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
