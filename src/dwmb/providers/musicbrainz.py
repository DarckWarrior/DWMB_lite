from __future__ import annotations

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

MB_WEB = "https://musicbrainz.org"
CAA_BASE = "https://coverartarchive.org/release"


def _year_from_date(value: str | None) -> int | None:
    return safe_year(value) if value else None


def _named_items(items: Any, limit: int, *, exclude: set[str] | None = None) -> list[str]:
    entries = [
        item for item in (items or []) if isinstance(item, dict) and str(item.get("name") or "").strip()
    ]
    entries.sort(key=lambda item: int(item.get("count") or 0), reverse=True)
    names = dedupe_strings([str(item["name"]) for item in entries])
    if exclude:
        names = [name for name in names if name.casefold() not in exclude]
    return names[:limit]


def _genres(entity: dict[str, Any], limit: int = 12) -> list[str]:
    genres = _named_items(entity.get("genres"), limit)
    if genres:
        return genres
    return _named_items(entity.get("tags"), limit)


def _keywords(entity: dict[str, Any], *, genres: list[str] | None = None, limit: int = 15) -> list[str]:
    """Свободные теги MusicBrainz как ключевые слова (без повторов жанров)."""
    excluded = {name.casefold() for name in (genres if genres is not None else _genres(entity, 50))}
    return _named_items(entity.get("tags"), limit, exclude=excluded)


class MusicBrainzProvider(Provider):
    name = "musicbrainz"
    min_interval = 1.05
    base_url = f"{MB_WEB}/ws/2"

    def _headers(self) -> dict[str, str]:
        agent = self.settings.musicbrainz_user_agent.strip() or "DWMB-lite/1.0 (local-media-library)"
        return {"User-Agent": agent, "Accept": "application/json"}

    async def _mb(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        merged = {"fmt": "json", **(params or {})}
        # Некоторые сети/DPI обрывают TLS-handshake с SNI musicbrainz.org; сертификат
        # *.musicbrainz.org принимает и api.musicbrainz.org при том же Host.
        return await self._get_json(
            f"{self.base_url}/{path}",
            params=merged,
            headers=self._headers(),
            extensions={"sni_hostname": "api.musicbrainz.org"},
        )

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        if template == "artist":
            return await self._search_artist(query, limit)
        if template == "album":
            return await self._search_release(query, limit)
        if template == "song":
            return await self._search_recording(query, limit)
        if template is None:
            combined: list[ProviderCandidate] = []
            per = max(2, limit // 3)
            combined.extend(await self._search_artist(query, per))
            combined.extend(await self._search_release(query, per))
            combined.extend(await self._search_recording(query, per))
            return combined[:limit]
        raise ProviderError("MusicBrainz: поддерживаются категории Исполнитель, Альбом, Песня")

    async def _search_artist(self, query: str, limit: int) -> list[ProviderCandidate]:
        data = await self._mb("artist", params={"query": query, "limit": min(limit, 30)})
        results: list[ProviderCandidate] = []
        for item in data.get("artists") or []:
            mbid = item.get("id")
            if not mbid:
                continue
            kind = item.get("type")
            country = item.get("country")
            details = [part for part in [kind, country, item.get("disambiguation")] if part]
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=mbid,
                    title=item.get("name") or mbid,
                    subtitle=" · ".join(details) or None,
                    year=None,
                    image_url=None,
                    source_url=f"{MB_WEB}/artist/{mbid}",
                    template="artist",
                    score=float(item.get("score") or 0.0) if item.get("score") else None,
                    raw={
                        "type": kind,
                        "country": country,
                        "disambiguation": item.get("disambiguation"),
                        "sort_name": item.get("sort-name"),
                    },
                )
            )
        return results

    def _release_candidates(self, releases: list[dict[str, Any]]) -> list[ProviderCandidate]:
        results: list[ProviderCandidate] = []
        for item in releases:
            mbid = item.get("id")
            if not mbid:
                continue
            artists = self._artist_credit_names(item.get("artist-credit") or [])
            group = item.get("release-group") or {}
            parts = []
            if artists:
                parts.append(artists)
            if group.get("primary-type"):
                parts.append(str(group["primary-type"]))
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=mbid,
                    title=item.get("title") or mbid,
                    subtitle=" · ".join(parts) or None,
                    year=_year_from_date(item.get("date")),
                    image_url=f"{CAA_BASE}/{mbid}/front-500",
                    source_url=f"{MB_WEB}/release/{mbid}",
                    template="album",
                    score=float(item.get("score") or 0.0) if item.get("score") else None,
                    raw={
                        "artist-credit": item.get("artist-credit") or [],
                        "release-group": group,
                        "date": item.get("date"),
                    },
                )
            )
        return results

    async def _search_release(self, query: str, limit: int) -> list[ProviderCandidate]:
        data = await self._mb("release", params={"query": query, "limit": min(limit, 30)})
        return self._release_candidates(data.get("releases") or [])[:limit]

    async def search_artist_releases(self, artist_mbid: str, *, limit: int = 50) -> list[ProviderCandidate]:
        """Возвращает релизы исполнителя по MBID через browse API (без поискового индекса)."""
        data = await self._mb(
            "release",
            params={
                "artist": artist_mbid,
                "inc": "release-groups+artist-credits",
                "limit": min(max(limit, 1), 100),
            },
        )
        results = self._release_candidates(data.get("releases") or [])
        results.sort(key=lambda c: (c.year or 0, (c.title or "").lower()), reverse=True)
        return results[:limit]

    async def _search_recording(self, query: str, limit: int) -> list[ProviderCandidate]:
        data = await self._mb("recording", params={"query": query, "limit": min(limit, 30)})
        results: list[ProviderCandidate] = []
        for item in data.get("recordings") or []:
            mbid = item.get("id")
            if not mbid:
                continue
            artists = self._artist_credit_names(item.get("artist-credit") or [])
            releases = item.get("releases") or []
            album = releases[0].get("title") if releases else None
            details = [part for part in [artists, album] if part]
            length = item.get("length")
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=mbid,
                    title=item.get("title") or mbid,
                    subtitle=" · ".join(details) or None,
                    year=None,
                    image_url=None,
                    source_url=f"{MB_WEB}/recording/{mbid}",
                    template="song",
                    score=float(item.get("score") or 0.0) if item.get("score") else None,
                    raw={
                        "length": length,
                        "artist-credit": item.get("artist-credit") or [],
                    },
                )
            )
        return results

    async def _caa_cover_images(
        self,
        release_mbid: str,
        *,
        external_id: str,
        title: str | None,
        template: str | None,
        release_title: str | None = None,
    ) -> list[ProviderCover]:
        data = await self._get_json(
            f"{CAA_BASE}/{release_mbid}",
            headers=self._headers(),
            allow_not_found=True,
        )
        if not isinstance(data, dict):
            return []
        images = [item for item in data.get("images") or [] if isinstance(item, dict)]
        covers: list[ProviderCover] = []
        seen: set[str] = set()

        def add(
            url: Any,
            *,
            source: str,
            kind: str,
            subtitle: str | None = None,
        ) -> None:
            if not isinstance(url, str) or not url.strip():
                return
            clean = url.strip()
            if clean in seen:
                return
            seen.add(clean)
            covers.append(
                ProviderCover(
                    provider=self.name,
                    external_id=external_id,
                    image_url=clean,
                    title=title or release_title,
                    subtitle=subtitle or release_title,
                    kind=kind,
                    source=source,
                    template=template,
                )
            )

        has_front = any(bool(item.get("front")) for item in images)
        if has_front:
            add(
                f"{CAA_BASE}/{release_mbid}/front-500",
                source="Cover Art Archive · передняя обложка",
                kind="poster",
            )
        for item in images:
            types = [str(value) for value in (item.get("types") or []) if str(value).strip()]
            is_front = bool(item.get("front"))
            if is_front and has_front:
                continue
            url = item.get("image")
            if not isinstance(url, str) or not url.strip():
                thumbnails = item.get("thumbnails") or {}
                if isinstance(thumbnails, dict):
                    for key in ("500", "large", "1200", "small"):
                        candidate = thumbnails.get(key)
                        if isinstance(candidate, str) and candidate.strip():
                            url = candidate
                            break
            label = ", ".join(types) if types else ("Front" if is_front else "Cover")
            add(
                url,
                source=f"Cover Art Archive · {label}",
                kind="poster" if is_front else "cover",
            )
        return covers

    async def cover_images(self, external_id: str, *, template: str | None = None) -> list[ProviderCover]:
        mbid = external_id.strip().rsplit("/", 1)[-1]
        if not mbid:
            raise ProviderError("MusicBrainz: пустой ID")
        if template in {"artist", "person"}:
            return []
        if template == "song":
            data = await self._mb(
                f"recording/{mbid}",
                params={"inc": "releases+artist-credits"},
            )
            release_ids: list[str] = []
            release_titles: dict[str, str] = {}
            for release in data.get("releases") or []:
                if not isinstance(release, dict):
                    continue
                release_id = release.get("id")
                if not isinstance(release_id, str) or not release_id or release_id in release_ids:
                    continue
                release_ids.append(release_id)
                release_titles[release_id] = str(release.get("title") or "").strip()
            release_ids.sort(key=lambda rid: (release_titles.get(rid, "").casefold(),))
            recording_title = str(data.get("title") or "").strip() or None
            for release_id in release_ids[:3]:
                covers = await self._caa_cover_images(
                    release_id,
                    external_id=mbid,
                    title=recording_title,
                    template=template,
                    release_title=release_titles.get(release_id) or None,
                )
                if covers:
                    return covers
            return []
        return await self._caa_cover_images(
            mbid,
            external_id=mbid,
            title=None,
            template=template or "album",
        )

    @staticmethod
    def _artist_credit_names(credit: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        for entry in credit:
            name = entry.get("name") or (entry.get("artist") or {}).get("name") or ""
            join = entry.get("joinphrase") or ""
            parts.append(f"{name}{join}")
        return "".join(parts).strip()

    @staticmethod
    def _artist_relations(credit: list[dict[str, Any]]) -> list[RelatedEntity]:
        related: list[RelatedEntity] = []
        seen: set[str] = set()
        for entry in credit:
            artist = entry.get("artist") or {}
            mbid = artist.get("id")
            if not mbid or mbid in seen:
                continue
            seen.add(mbid)
            related.append(
                RelatedEntity(
                    title=artist.get("name") or mbid,
                    template="artist",
                    relation_type="performed_by",
                    external_ids=[ProviderExternalId("musicbrainz", mbid, f"{MB_WEB}/artist/{mbid}")],
                    titles=(
                        [ProviderTitle(artist["sort-name"], None, "sort_name")]
                        if artist.get("sort-name") and artist.get("sort-name") != artist.get("name")
                        else []
                    ),
                    position=len(related) + 1,
                )
            )
        return related

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        mbid = external_id.strip().rsplit("/", 1)[-1]
        if not mbid:
            raise ProviderError("MusicBrainz: пустой ID")
        if template == "artist":
            return await self.fetch_artist(mbid)
        if template == "person":
            return await self.fetch_person(mbid)
        if template == "album":
            return await self.fetch_release(mbid)
        if template == "song":
            return await self.fetch_recording(mbid)
        raise ProviderError(
            "MusicBrainz: укажите категорию (Исполнитель, Персона, Альбом или Песня) для загрузки по MBID"
        )

    @staticmethod
    def _member_relations(data: dict[str, Any], artist_mbid: str) -> list[RelatedEntity]:
        """Участники группы из artist-rels MusicBrainz (тип «member of band»)."""
        relations: list[RelatedEntity] = []
        seen: set[str] = set()
        for relation in data.get("relations") or []:
            if relation.get("type") != "member of band":
                continue
            other = relation.get("artist") or {}
            member_mbid = other.get("id")
            if not member_mbid or member_mbid == artist_mbid or member_mbid in seen:
                continue
            other_type = other.get("type")
            if other_type and other_type != "Person":
                continue
            seen.add(member_mbid)
            roles = dedupe_strings(
                [str(item).strip() for item in (relation.get("attributes") or []) if str(item).strip()]
            )
            attributes: dict[str, Any] = {}
            if roles:
                attributes["roles"] = roles
            if relation.get("begin"):
                attributes["begin"] = str(relation["begin"])
            if relation.get("end"):
                attributes["end"] = str(relation["end"])
            if relation.get("ended"):
                attributes["ended"] = True
            titles: list[ProviderTitle] = []
            sort_name = (other.get("sort-name") or "").strip()
            if sort_name and sort_name != other.get("name"):
                titles.append(ProviderTitle(sort_name, None, "sort_name"))
            relations.append(
                RelatedEntity(
                    title=(other.get("name") or member_mbid).strip(),
                    template="person",
                    relation_type="member_of",
                    external_ids=[
                        ProviderExternalId("musicbrainz", member_mbid, f"{MB_WEB}/artist/{member_mbid}")
                    ],
                    titles=titles,
                    position=len(relations) + 1,
                    attributes=attributes,
                )
            )
        return relations

    async def fetch_artist(self, mbid: str) -> ProviderPayload:
        data = await self._mb(f"artist/{mbid}", params={"inc": "artist-rels+genres+tags+url-rels"})
        name = data.get("name") or mbid
        lifespan = data.get("life-span") or {}
        begin = _year_from_date(lifespan.get("begin"))
        end = _year_from_date(lifespan.get("end"))
        years_active = f"{begin or '?'}–{end or 'н. в.'}" if begin or end else None
        genres = _genres(data)
        meta: dict[str, Any] = {
            "genres": genres,
            "keywords": _keywords(data, genres=genres),
            "disambiguation": data.get("disambiguation") or None,
            "years_active": years_active,
            "artist_type": data.get("type") or None,
            "countries": [data["country"]] if data.get("country") else [],
        }
        meta = {k: v for k, v in meta.items() if v not in (None, "", [])}
        titles: list[ProviderTitle] = []
        if data.get("sort-name") and data.get("sort-name") != name:
            titles.append(ProviderTitle(data["sort-name"], None, "sort_name"))
        related = self._member_relations(data, mbid)
        return ProviderPayload(
            provider=self.name,
            external_id=mbid,
            template="artist",
            title=name,
            description=None,
            year=begin,
            end_year=end,
            meta=meta,
            titles=titles,
            external_ids=[ProviderExternalId("musicbrainz", mbid, f"{MB_WEB}/artist/{mbid}")],
            related=related,
            raw=data,
        )

    async def fetch_person(self, mbid: str) -> ProviderPayload:
        data = await self._mb(f"artist/{mbid}", params={"inc": "genres+tags+url-rels"})
        name = data.get("name") or mbid
        lifespan = data.get("life-span") or {}
        birth_date = str(lifespan.get("begin") or "").strip() or None
        death_date = str(lifespan.get("end") or "").strip() or None
        genres = _genres(data)
        meta: dict[str, Any] = {
            "genres": genres,
            "keywords": _keywords(data, genres=genres),
            "disambiguation": data.get("disambiguation") or None,
            "birth_date": birth_date,
            "death_date": death_date,
            "countries": [data["country"]] if data.get("country") else [],
        }
        meta = {k: v for k, v in meta.items() if v not in (None, "", [])}
        titles: list[ProviderTitle] = []
        if data.get("sort-name") and data.get("sort-name") != name:
            titles.append(ProviderTitle(data["sort-name"], None, "sort_name"))
        return ProviderPayload(
            provider=self.name,
            external_id=mbid,
            template="person",
            title=name,
            description=None,
            year=_year_from_date(birth_date),
            end_year=_year_from_date(death_date),
            meta=meta,
            titles=titles,
            external_ids=[ProviderExternalId("musicbrainz", mbid, f"{MB_WEB}/artist/{mbid}")],
            related=[],
            raw=data,
        )

    async def fetch_release(self, mbid: str) -> ProviderPayload:
        data = await self._mb(
            f"release/{mbid}",
            params={"inc": "recordings+artist-credits+labels+release-groups+genres+tags"},
        )
        title = data.get("title") or mbid
        group = data.get("release-group") or {}
        date_text = data.get("date") or group.get("first-release-date")
        year = _year_from_date(date_text)
        genres = _genres(data) or _genres(group)
        keywords = _keywords(data, genres=genres) or _keywords(group, genres=genres)
        relations: list[RelatedEntity] = []
        credit = data.get("artist-credit") or []
        relations.extend(self._artist_relations(credit))
        artists_label = self._artist_credit_names(credit)

        media = data.get("media") or []
        total_ms = 0
        track_total = 0
        seen_recordings: set[str] = set()
        for disc_index, medium in enumerate(media, start=1):
            disc_number = medium.get("position") or disc_index
            tracks = medium.get("tracks") or medium.get("recordings") or []
            for track_index, track in enumerate(tracks, start=1):
                recording = track.get("recording") or {}
                recording_id = recording.get("id")
                track_title = track.get("title") or recording.get("title")
                if not track_title:
                    continue
                length = track.get("length") or recording.get("length")
                if length:
                    total_ms += int(length)
                track_total += 1
                if not recording_id or recording_id in seen_recordings:
                    continue
                seen_recordings.add(recording_id)
                track_number = track.get("number") or track.get("position") or track_index
                duration_seconds = round(int(length) / 1000) if length else None
                relations.append(
                    RelatedEntity(
                        title=track_title,
                        template="song",
                        relation_type="contains",
                        year=year,
                        external_ids=[
                            ProviderExternalId(
                                "musicbrainz", recording_id, f"{MB_WEB}/recording/{recording_id}"
                            )
                        ],
                        meta={"duration_seconds": duration_seconds} if duration_seconds else {},
                        position=track_total,
                        attributes={
                            "disc_number": int(disc_number) if str(disc_number).isdigit() else disc_number,
                            "track_number": int(track_number)
                            if str(track_number).isdigit()
                            else track_number,
                            **({"duration_seconds": duration_seconds} if duration_seconds else {}),
                        },
                    )
                )
        labels = data.get("label-info") or []
        label_names = dedupe_strings([(entry.get("label") or {}).get("name") or "" for entry in labels])
        secondary = group.get("secondary-types") or []
        album_type = (
            " / ".join([str(part) for part in [group.get("primary-type"), *secondary] if part]) or None
        )
        meta: dict[str, Any] = {
            "genres": genres,
            "keywords": keywords,
            "release_date": date_text or None,
            "label": ", ".join(label_names) if label_names else None,
            "album_type": album_type,
            "track_count": track_total or None,
            "disc_count": len(media) or None,
            "duration_minutes": round(total_ms / 60000) if total_ms else None,
            "release_status": data.get("status") or None,
            "artists": [artists_label] if artists_label else [],
            "musicbrainz_release_group": group.get("id"),
        }
        meta = {k: v for k, v in meta.items() if v not in (None, "", [])}
        image_url = f"{CAA_BASE}/{mbid}/front-500"
        return ProviderPayload(
            provider=self.name,
            external_id=mbid,
            template="album",
            title=title,
            description=None,
            year=year,
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=[],
            external_ids=[ProviderExternalId("musicbrainz", mbid, f"{MB_WEB}/release/{mbid}")],
            related=relations,
            raw=data,
        )

    async def fetch_recording(self, mbid: str) -> ProviderPayload:
        data = await self._mb(
            f"recording/{mbid}", params={"inc": "artist-credits+releases+genres+tags+isrcs"}
        )
        title = data.get("title") or mbid
        length = data.get("length")
        credit = data.get("artist-credit") or []
        relations = self._artist_relations(credit)
        releases = data.get("releases") or []
        genres = _genres(data)
        meta: dict[str, Any] = {
            "genres": genres,
            "keywords": _keywords(data, genres=genres),
            "duration_seconds": round(int(length) / 1000) if length else None,
            "appears_on": dedupe_strings([r.get("title") or "" for r in releases])[:10] or None,
            "isrcs": data.get("isrcs") or None,
        }
        meta = {k: v for k, v in meta.items() if v not in (None, "", [])}
        return ProviderPayload(
            provider=self.name,
            external_id=mbid,
            template="song",
            title=title,
            description=None,
            year=_year_from_date(data.get("first-release-date")),
            meta=meta,
            titles=[],
            external_ids=[ProviderExternalId("musicbrainz", mbid, f"{MB_WEB}/recording/{mbid}")],
            related=relations,
            raw=data,
        )
