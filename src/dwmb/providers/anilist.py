from __future__ import annotations

import re
from datetime import date
from typing import Any

from dwmb.normalize import slugify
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

ANILIST_URL = "https://graphql.anilist.co"
ANILIST_SITE = "https://anilist.co"

_SEARCH_QUERY = """
query ($search: String, $perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(search: $search, type: ANIME) {
      id
      title { romaji english native }
      synonyms
      format
      seasonYear
      startDate { year month day }
      episodes
      coverImage { extraLarge large }
      description(asHtml: false)
      genres
      averageScore
      popularity
      siteUrl
    }
  }
}
"""

_FETCH_QUERY = """
query ($id: Int) {
  Media(id: $id, type: ANIME) {
    id
    siteUrl
    format
    seasonYear
    startDate { year month day }
    endDate { year month day }
    episodes
    duration
    description(asHtml: false)
    genres
    tags { name rank isGeneralSpoiler isMediaSpoiler }
    averageScore
    popularity
    coverImage { extraLarge large }
    bannerImage
    studios { edges { isMain node { id name } } }
    title { romaji english native }
    synonyms
    staff(perPage: 12, sort: RELEVANCE) {
      edges {
        role
        node { id name { full native } image { large } }
      }
    }
    characters(perPage: 8) {
      edges {
        role
        node { name { full native } }
        voiceActors(language: JAPANESE) {
          id
          name { full native }
          image { large }
        }
      }
    }
  }
}
"""

_DIRECTOR_ROLES = {"director", "series director", "chief director"}
_WRITER_ROLES = {
    "series composition",
    "script",
    "screenplay",
    "original story",
    "original creator",
}
_FORMAT_TEMPLATE = {"MOVIE": "movie", "MUSIC": "clip"}


def _clean_description(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text or None


def _clean_image(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    url = value.strip()
    if "default" in url.rsplit("/", 1)[-1].lower():
        return None
    return url


def _start_year(data: dict[str, Any]) -> int | None:
    start = data.get("startDate") or {}
    year = start.get("year")
    if isinstance(year, int) and 0 <= year <= 3000:
        return year
    return safe_year(data.get("seasonYear"))


def _start_date(data: dict[str, Any]) -> str | None:
    start = data.get("startDate") or {}
    year, month, day = start.get("year"), start.get("month"), start.get("day")
    if not (isinstance(year, int) and isinstance(month, int) and isinstance(day, int)):
        return None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _format_template(value: Any) -> str:
    return _FORMAT_TEMPLATE.get(str(value or "").upper(), "series")


def _keywords(data: dict[str, Any], *, exclude: list[str] | None = None, limit: int = 20) -> list[str]:
    """Теги AniList как ключевые слова: без спойлеров и повторов жанров, по убыванию ранга."""
    entries: list[tuple[int, str]] = []
    seen: set[str] = {name.casefold() for name in (exclude or [])}
    for tag in data.get("tags") or []:
        if not isinstance(tag, dict):
            continue
        if tag.get("isMediaSpoiler") or tag.get("isGeneralSpoiler"):
            continue
        name = str(tag.get("name") or "").strip()
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        rank = tag.get("rank")
        rank_value = int(rank) if isinstance(rank, int | float) else 0
        entries.append((rank_value, name))
    entries.sort(key=lambda item: item[0], reverse=True)
    return [name for _, name in entries[:limit]]


def _title_variants(data: dict[str, Any]) -> list[str]:
    title = data.get("title") or {}
    raw_values: list[Any] = [
        title.get("english"),
        title.get("romaji"),
        title.get("native"),
        *(data.get("synonyms") or []),
    ]
    return dedupe_strings([str(value) for value in raw_values if isinstance(value, str)])


def _display_title(data: dict[str, Any]) -> str:
    title = data.get("title") or {}
    return (
        (title.get("english") or "").strip()
        or (title.get("romaji") or "").strip()
        or (title.get("native") or "").strip()
        or f"AniList {data.get('id', '')}"
    ).strip()


def _subtitle(data: dict[str, Any], primary: str) -> str | None:
    title = data.get("title") or {}
    for value in (title.get("romaji"), title.get("native"), title.get("english")):
        text = (value or "").strip()
        if text and text.casefold() != primary.casefold():
            return text
    return None


class AniListProvider(Provider):
    """Аниме-каталог AniList (GraphQL, без ключа): постеры, описания, staff и озвучка."""

    name = "anilist"
    requires_key = False
    base_url = ANILIST_URL
    min_interval = 0.7

    def is_configured(self) -> bool:
        return True

    async def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        data = await self._post_json(
            self.base_url,
            payload={"query": query, "variables": variables},
            headers={"Accept": "application/json"},
        )
        if not isinstance(data, dict):
            raise ProviderError("AniList: некорректный ответ API")
        return data

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        if template not in (None, "movie", "series", "season", "clip"):
            return []
        text = (query or "").strip()
        if not text:
            return []
        queries = [text]
        if re.search(r"[а-яё]", text, re.I):
            transliterated = slugify(text).replace("-", " ").strip()
            if transliterated and transliterated.casefold() != text.casefold():
                queries.append(transliterated)
        media: list[dict[str, Any]] = []
        for candidate_query in queries:
            data = await self._graphql(
                _SEARCH_QUERY,
                {"search": candidate_query, "perPage": min(max(limit, 1), 50)},
            )
            media = list(((data.get("data") or {}).get("Page") or {}).get("media") or [])
            if media:
                break
        results: list[ProviderCandidate] = []
        for item in media[: max(1, min(limit, 50))]:
            anilist_id = item.get("id")
            if not anilist_id:
                continue
            if template == "season" and _format_template(item.get("format")) != "series":
                continue
            variants = _title_variants(item)
            title = _display_title(item)
            cover = item.get("coverImage") or {}
            image_url = _clean_image(cover.get("extraLarge") or cover.get("large"))
            site_url = str(item.get("siteUrl") or f"{ANILIST_SITE}/anime/{anilist_id}")
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=f"anilist:{anilist_id}",
                    title=title,
                    subtitle=_subtitle(item, title),
                    year=_start_year(item),
                    image_url=image_url,
                    source_url=site_url,
                    template="season" if template == "season" else _format_template(item.get("format")),
                    score=float(item.get("popularity") or 0.0),
                    raw={
                        "anilist_format": item.get("format"),
                        "title_variants": variants,
                        "synonyms": item.get("synonyms") or [],
                        "description": item.get("description"),
                        "cover": cover,
                        "site_url": item.get("siteUrl"),
                        "popularity": item.get("popularity"),
                        "average_score": item.get("averageScore"),
                        "episodes": item.get("episodes"),
                    },
                )
            )
        results.sort(key=lambda candidate: candidate.score or 0.0, reverse=True)
        return results[:limit]

    async def cover_images(self, external_id: str, *, template: str | None = None) -> list[ProviderCover]:
        payload = await self.fetch(external_id, template=template)
        media = payload.raw if isinstance(payload.raw, dict) else {}
        cover = media.get("coverImage") or {}
        covers: list[ProviderCover] = []
        seen: set[str] = set()

        def add(url: Any, *, source: str, kind: str = "poster") -> None:
            clean = _clean_image(url)
            if not clean or clean in seen:
                return
            seen.add(clean)
            covers.append(
                ProviderCover(
                    provider=self.name,
                    external_id=payload.external_id,
                    image_url=clean,
                    title=payload.title,
                    kind=kind,
                    source=source,
                    template=payload.template or template,
                )
            )

        add(cover.get("extraLarge"), source="AniList · постер")
        add(cover.get("large"), source="AniList · постер (копия меньше)")
        add(media.get("bannerImage"), source="AniList · баннер", kind="banner")
        return covers

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        raw_id = external_id.strip()
        if raw_id.startswith("anilist:"):
            raw_id = raw_id.split(":", 1)[1]
        if not raw_id.isdigit():
            raise ProviderError("AniList: ожидается ID вида anilist:123")
        data = await self._graphql(_FETCH_QUERY, {"id": int(raw_id)})
        media = (data.get("data") or {}).get("Media")
        if not isinstance(media, dict):
            raise ProviderError(f"AniList: аниме id={raw_id} не найдено")
        anime_id = int(media.get("id") or raw_id)
        title = _display_title(media)
        titles: list[ProviderTitle] = []
        title_obj = media.get("title") or {}
        for value, lang, kind in (
            (title_obj.get("english"), "en", "alternative"),
            (title_obj.get("romaji"), "ja-Latn", "original"),
            (title_obj.get("native"), "ja", "original"),
        ):
            if isinstance(value, str) and value.strip() and value.strip().casefold() != title.casefold():
                titles.append(ProviderTitle(value.strip(), lang, kind))
        for synonym in media.get("synonyms") or []:
            text = str(synonym).strip()
            if (
                text
                and text.casefold() != title.casefold()
                and all(existing.title.casefold() != text.casefold() for existing in titles)
            ):
                titles.append(ProviderTitle(text, None, "alternative"))
        cover = media.get("coverImage") or {}
        image_url = _clean_image(cover.get("extraLarge") or cover.get("large"))
        start_date = _start_date(media)
        end_year = safe_year((media.get("endDate") or {}).get("year"))
        year = _start_year(media)
        description = _clean_description(media.get("description"))
        genres = dedupe_strings([str(item) for item in (media.get("genres") or []) if item])
        meta: dict[str, Any] = {
            "genres": genres,
            "keywords": _keywords(media, exclude=genres),
            "anilist_format": media.get("format"),
        }
        studio_edges = ((media.get("studios") or {}).get("edges")) or []
        main_studios: list[str] = []
        other_studios: list[str] = []
        for edge in studio_edges:
            if not isinstance(edge, dict):
                continue
            studio_name = str((edge.get("node") or {}).get("name") or "").strip()
            if not studio_name:
                continue
            if edge.get("isMain"):
                main_studios.append(studio_name)
            else:
                other_studios.append(studio_name)
        studios = dedupe_strings([*main_studios, *other_studios])
        if studios:
            meta["studio"] = ", ".join(studios)
        episodes = media.get("episodes")
        if isinstance(episodes, int) and episodes > 0:
            meta["episodes_count"] = episodes
        duration = media.get("duration")
        if isinstance(duration, int) and duration > 0:
            meta["runtime_minutes"] = duration
        if start_date:
            meta["release_date"] = start_date
        average_score = media.get("averageScore")
        if isinstance(average_score, int) and average_score > 0:
            meta["external_ratings"] = [f"AniList: {average_score}/100"]
        meta = {key: value for key, value in meta.items() if value not in (None, "", [])}
        site_url = str(media.get("siteUrl") or f"{ANILIST_SITE}/anime/{anime_id}")
        related: list[RelatedEntity] = []
        seen_people: set[tuple[str, str]] = set()
        staff_edges = ((media.get("staff") or {}).get("edges")) or []
        for edge in staff_edges:
            role = str(edge.get("role") or "").strip()
            role_key = role.casefold()
            relation_type = (
                "directed_by"
                if role_key in _DIRECTOR_ROLES
                else "written_by"
                if role_key in _WRITER_ROLES
                else None
            )
            if relation_type is None:
                continue
            node = edge.get("node") or {}
            staff_id = node.get("id")
            name_obj = node.get("name") or {}
            name = str(name_obj.get("full") or name_obj.get("native") or "").strip()
            if not staff_id or not name:
                continue
            key = (str(staff_id), relation_type)
            if key in seen_people:
                continue
            seen_people.add(key)
            image = _clean_image((node.get("image") or {}).get("large"))
            related.append(
                RelatedEntity(
                    title=name,
                    template="person",
                    relation_type=relation_type,
                    external_ids=[
                        ProviderExternalId("anilist", f"staff:{staff_id}", f"{ANILIST_SITE}/staff/{staff_id}")
                    ],
                    attributes={"role": role},
                    image_url=image,
                )
            )
        character_edges = ((media.get("characters") or {}).get("edges")) or []
        for index, edge in enumerate(character_edges):
            character = ((edge.get("node") or {}).get("name") or {}).get("full")
            character_name = str(character or (edge.get("role") or "")).strip()
            for voice_actor in (edge.get("voiceActors") or [])[:2]:
                va_id = voice_actor.get("id")
                va_name_obj = voice_actor.get("name") or {}
                va_name = str(va_name_obj.get("full") or va_name_obj.get("native") or "").strip()
                if not va_id or not va_name:
                    continue
                key = (str(va_id), f"starring:{character_name}")
                if key in seen_people:
                    continue
                seen_people.add(key)
                attrs: dict[str, Any] = {"role": "voice"}
                if character_name:
                    attrs["character"] = character_name
                related.append(
                    RelatedEntity(
                        title=va_name,
                        template="person",
                        relation_type="starring",
                        external_ids=[
                            ProviderExternalId("anilist", f"staff:{va_id}", f"{ANILIST_SITE}/staff/{va_id}")
                        ],
                        position=index + 1,
                        attributes=attrs,
                        image_url=_clean_image((voice_actor.get("image") or {}).get("large")),
                    )
                )
        return ProviderPayload(
            provider=self.name,
            external_id=f"anilist:{anime_id}",
            template="season" if template == "season" else _format_template(media.get("format")),
            title=title,
            description=description,
            year=year,
            end_year=end_year if end_year and year and end_year != year else None,
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=titles,
            external_ids=[ProviderExternalId("anilist", f"anilist:{anime_id}", site_url)],
            related=related,
            raw=media,
        )
