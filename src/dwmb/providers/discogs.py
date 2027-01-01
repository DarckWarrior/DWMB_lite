from __future__ import annotations

from typing import Any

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

DISCOGS_API = "https://api.discogs.com"
DISCOGS_WEB = "https://www.discogs.com"


def _discogs_image(images: Any) -> str | None:
    if not isinstance(images, list):
        return None
    primary: str | None = None
    first: str | None = None
    for image in images:
        if not isinstance(image, dict):
            continue
        uri = str(image.get("uri") or image.get("uri150") or "").strip()
        if not uri:
            continue
        if first is None:
            first = uri
        if image.get("type") == "primary":
            primary = uri
            break
    return primary or first


def _duration_seconds(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if not all(part.isdigit() for part in parts) or len(parts) > 3:
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total or None


class DiscogsProvider(Provider):
    """Музыкальная база Discogs (нужен DISCOGS_TOKEN): исполнители, состав групп, релизы и треклисты."""

    name = "discogs"
    requires_key = True
    min_interval = 1.0
    base_url = DISCOGS_API

    def is_configured(self) -> bool:
        return bool(self.settings.discogs_token.strip())

    def _headers(self) -> dict[str, str]:
        token = self.settings.discogs_token.strip()
        if not token:
            raise ProviderError("Discogs: не задан DISCOGS_TOKEN в .env")
        user_agent = self.settings.musicbrainz_user_agent.strip() or "DWMB-lite/1.0"
        return {
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Authorization": f"Discogs token={token}",
        }

    async def _api(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        return await self._get_json(
            f"{DISCOGS_API}/{path.lstrip('/')}",
            params=params,
            headers=self._headers(),
        )

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        text = (query or "").strip()
        if not text or template not in {"artist", "album"}:
            return []
        search_type = "artist" if template == "artist" else "release"
        data = await self._api(
            "database/search",
            params={
                "q": text,
                "type": search_type,
                "per_page": min(max(limit, 1), 50),
            },
        )
        results: list[ProviderCandidate] = []
        for item in (data.get("results") if isinstance(data, dict) else None) or []:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            title = str(item.get("title") or "").strip()
            if not item_id or not title:
                continue
            if template == "artist":
                external_id = f"artist:{item_id}"
                kind = "artist"
                source_url = str(item.get("uri") or f"{DISCOGS_WEB}/artist/{item_id}")
                if source_url.startswith("/"):
                    source_url = f"{DISCOGS_WEB}{source_url}"
            else:
                external_id = f"release:{item_id}"
                kind = "album"
                source_url = str(item.get("uri") or f"{DISCOGS_WEB}/release/{item_id}")
                if source_url.startswith("/"):
                    source_url = f"{DISCOGS_WEB}{source_url}"
            image_url = item.get("cover_image") or item.get("thumb")
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=external_id,
                    title=title,
                    subtitle=None,
                    year=safe_year(item.get("year")),
                    image_url=str(image_url).strip() if image_url else None,
                    source_url=source_url,
                    template=kind,
                    score=None,
                    raw=item,
                )
            )
        return results[:limit]

    async def search_artist_releases(self, artist_id: str, *, limit: int = 50) -> list[ProviderCandidate]:
        raw_id = artist_id.strip()
        if raw_id.startswith("artist:"):
            raw_id = raw_id.split(":", 1)[1].strip()
        if not raw_id.isdigit():
            raise ProviderError("Discogs: ожидается ID вида artist:123456")
        data = await self._api(
            f"artists/{raw_id}/releases",
            params={
                "per_page": min(max(limit, 1), 100),
                "sort": "year",
                "sort_order": "desc",
            },
        )
        releases = (data.get("releases") if isinstance(data, dict) else None) or []
        results: list[ProviderCandidate] = []
        seen: set[str] = set()
        for item in releases:
            if not isinstance(item, dict):
                continue
            release_id = item.get("main_release") or item.get("id")
            title = str(item.get("title") or "").strip()
            if not release_id or not title:
                continue
            key = str(release_id)
            if key in seen:
                continue
            seen.add(key)
            formats = item.get("format")
            subtitle: str | None
            if isinstance(formats, list):
                subtitle = ", ".join(str(value) for value in formats if value)
            else:
                subtitle = str(formats or "").strip() or None
            thumb = item.get("thumb")
            release_type = str(item.get("type") or "").strip() or None
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=f"release:{release_id}",
                    title=title,
                    subtitle=subtitle or release_type,
                    year=safe_year(item.get("year")),
                    image_url=str(thumb).strip() if thumb else None,
                    source_url=f"{DISCOGS_WEB}/release/{release_id}",
                    template="album",
                    score=None,
                    raw=item,
                )
            )
        return results[:limit]

    def _release_payload(self, release_id: str, data: dict[str, Any]) -> ProviderPayload:
        title = str(data.get("title") or f"Релиз {release_id}").strip()
        released = str(data.get("released") or "").strip() or None
        year = safe_year(released) or safe_year(data.get("year"))
        genres = dedupe_strings(
            [
                *[str(value) for value in data.get("genres") or [] if value],
                *[str(value) for value in data.get("styles") or [] if value],
            ]
        )
        labels = [
            str(item.get("name") or "").strip()
            for item in data.get("labels") or []
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        labels = dedupe_strings(labels)
        country = str(data.get("country") or "").strip() or None
        image_url = _discogs_image(data.get("images"))
        tracklist = [item for item in data.get("tracklist") or [] if isinstance(item, dict)]
        tracks = [
            item
            for item in tracklist
            if str(item.get("type_") or "track").casefold() == "track"
            and str(item.get("title") or "").strip()
        ]
        total_seconds = sum(_duration_seconds(item.get("duration")) or 0 for item in tracks)
        meta: dict[str, Any] = {
            "genres": genres,
            "release_date": released,
            "label": ", ".join(labels) if labels else None,
            "countries": [country] if country else None,
            "track_count": len(tracks) or None,
            "duration_minutes": round(total_seconds / 60) if total_seconds else None,
        }
        meta = {key: value for key, value in meta.items() if value not in (None, "", [])}
        related: list[RelatedEntity] = []
        artists = [item for item in data.get("artists") or [] if isinstance(item, dict)]
        for artist in artists:
            name = str(artist.get("name") or "").strip()
            if not name:
                continue
            artist_id = artist.get("id")
            ext = (
                [
                    ProviderExternalId(
                        "discogs",
                        f"artist:{artist_id}",
                        f"{DISCOGS_WEB}/artist/{artist_id}",
                    )
                ]
                if artist_id
                else []
            )
            related.append(
                RelatedEntity(
                    title=name,
                    template="artist",
                    relation_type="performed_by",
                    external_ids=ext,
                )
            )
        for track_number, item in enumerate(tracks, start=1):
            duration_seconds = _duration_seconds(item.get("duration"))
            attributes: dict[str, Any] = {
                "disc_number": 1,
                "track_number": track_number,
            }
            track_meta: dict[str, Any] = {}
            if duration_seconds is not None:
                attributes["duration_seconds"] = duration_seconds
                track_meta["duration_seconds"] = duration_seconds
            related.append(
                RelatedEntity(
                    title=str(item.get("title") or "").strip(),
                    template="song",
                    relation_type="contains",
                    position=track_number,
                    attributes=attributes,
                    meta=track_meta,
                )
            )
        source_url = f"{DISCOGS_WEB}/release/{release_id}"
        return ProviderPayload(
            provider=self.name,
            external_id=f"release:{release_id}",
            template="album",
            title=title,
            description=str(data.get("notes") or "").strip() or None,
            year=year,
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=[],
            external_ids=[ProviderExternalId("discogs", f"release:{release_id}", source_url)],
            related=related,
            raw=data,
        )

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        raw_id = external_id.strip()
        kind: str | None = None
        for prefix, candidate_kind in (
            ("artist:", "artist"),
            ("release:", "album"),
        ):
            if raw_id.startswith(prefix):
                kind = candidate_kind
                raw_id = raw_id[len(prefix) :].strip()
                break
        if kind is None:
            if template == "artist":
                kind = "artist"
            elif template == "album":
                kind = "album"
        if not raw_id.isdigit() or kind is None:
            raise ProviderError("Discogs: ожидается ID вида artist:123 или release:456")
        if kind == "artist":
            data = await self._api(f"artists/{raw_id}")
            if not isinstance(data, dict) or not data.get("name"):
                raise ProviderError("Discogs: исполнитель не найден")
            title = str(data.get("name")).strip()
            profile = str(data.get("profile") or "").strip() or None
            image_url = _discogs_image(data.get("images"))
            source_url = f"{DISCOGS_WEB}/artist/{raw_id}"
            related: list[RelatedEntity] = []
            for member in data.get("members") or []:
                if not isinstance(member, dict):
                    continue
                name = str(member.get("name") or "").strip()
                member_id = member.get("id")
                if not name:
                    continue
                active = member.get("active")
                attrs: dict[str, Any] = {}
                if active is True:
                    attrs["role"] = "участник"
                elif active is False:
                    attrs["role"] = "бывший участник"
                ext = (
                    [
                        ProviderExternalId(
                            "discogs",
                            f"artist:{member_id}",
                            f"{DISCOGS_WEB}/artist/{member_id}",
                        )
                    ]
                    if member_id
                    else []
                )
                related.append(
                    RelatedEntity(
                        title=name,
                        template="person",
                        relation_type="member_of",
                        external_ids=ext,
                        attributes=attrs,
                    )
                )
            meta: dict[str, Any] = {}
            if data.get("namevariations"):
                meta["name_variations"] = data.get("namevariations")
            return ProviderPayload(
                provider=self.name,
                external_id=f"artist:{raw_id}",
                template="artist",
                title=title,
                description=profile,
                year=None,
                poster_url=image_url,
                image_url=image_url,
                meta=meta,
                titles=[],
                external_ids=[ProviderExternalId("discogs", f"artist:{raw_id}", source_url)],
                related=related,
                raw=data,
            )
        data = await self._api(f"releases/{raw_id}")
        if not isinstance(data, dict) or not data.get("title"):
            raise ProviderError("Discogs: релиз не найден")
        return self._release_payload(raw_id, data)
