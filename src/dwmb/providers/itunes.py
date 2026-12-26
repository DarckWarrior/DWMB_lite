from __future__ import annotations

from typing import Any

from dwmb.providers.base import (
    Provider,
    ProviderCandidate,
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


class ItunesProvider(Provider):
    """Клипы (music videos) через публичный iTunes Search API (без ключа)."""

    name = "itunes"
    requires_key = False

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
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

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        raw_id = external_id.strip()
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
