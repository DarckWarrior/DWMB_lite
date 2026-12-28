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

OL_WEB = "https://openlibrary.org"


class OpenLibraryProvider(Provider):
    name = "openlibrary"
    min_interval = 0.25
    base_url = OL_WEB

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        data = await self._get_json(
            f"{self.base_url}/search.json",
            params={
                "q": query,
                "limit": max(1, min(limit, 30)),
                "fields": "key,title,author_name,first_publish_year,cover_i,language",
            },
        )
        results: list[ProviderCandidate] = []
        for doc in data.get("docs") or []:
            key = (doc.get("key") or "").strip()
            work_id = key.rsplit("/", 1)[-1]
            if not work_id:
                continue
            cover_id = doc.get("cover_i")
            authors = doc.get("author_name") or []
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=work_id,
                    title=doc.get("title") or work_id,
                    subtitle=", ".join(authors[:3]) if authors else None,
                    year=safe_year(doc.get("first_publish_year")),
                    image_url=f"https://covers.openlibrary.org/b/id/{cover_id}-M.jpg" if cover_id else None,
                    source_url=f"{OL_WEB}/works/{work_id}",
                    template="book",
                    raw={
                        "authors": authors[:5],
                        "first_publish_year": doc.get("first_publish_year"),
                        "language": (doc.get("language") or [])[:3],
                    },
                )
            )
        return results[:limit]

    async def cover_images(self, external_id: str, *, template: str | None = None) -> list[ProviderCover]:
        payload = await self.fetch(external_id, template=template)
        raw = payload.raw if isinstance(payload.raw, dict) else {}
        urls: list[str] = []
        if payload.poster_url:
            urls.append(payload.poster_url)
        for item in raw.get("covers") or []:
            try:
                cover_id = int(item)
            except (TypeError, ValueError):
                continue
            if cover_id > 0:
                urls.append(f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg")
        covers: list[ProviderCover] = []
        seen: set[str] = set()
        for url in urls:
            if url in seen:
                continue
            seen.add(url)
            covers.append(
                ProviderCover(
                    provider=self.name,
                    external_id=payload.external_id,
                    image_url=url,
                    title=payload.title,
                    kind="poster",
                    source="Open Library · обложка",
                    template=payload.template or template,
                )
            )
        return covers

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        work_id = external_id.strip().rsplit("/", 1)[-1]
        if not work_id:
            raise ProviderError("Open Library: пустой ID произведения")
        data = await self._get_json(f"{self.base_url}/works/{work_id}.json")
        title = data.get("title") or work_id
        description = data.get("description")
        if isinstance(description, dict):
            description = description.get("value")
        description = (description or "").strip() or None
        subjects = dedupe_strings([s for s in data.get("subjects") or [] if isinstance(s, str)])
        genres = subjects[:25]
        keywords = dedupe_strings(
            [
                item
                for key in ("subject_places", "subject_people", "subject_times")
                for item in data.get(key) or []
                if isinstance(item, str)
            ]
        )[:20]
        meta: dict[str, Any] = {"genres": genres}
        if keywords:
            meta["keywords"] = keywords
        first_date = data.get("first_publish_date")
        if first_date:
            meta["release_date"] = str(first_date)
        covers = data.get("covers") or []
        cover_id = covers[0] if covers and isinstance(covers[0], int) and covers[0] > 0 else None
        image_url = f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg" if cover_id else None

        related: list[RelatedEntity] = []
        author_refs = data.get("authors") or []
        for index, ref in enumerate(author_refs[:8]):
            author_key = ((ref.get("author") or {}).get("key") or "").strip()
            if not author_key:
                continue
            author_id = author_key.rsplit("/", 1)[-1]
            name = author_id
            try:
                author_data = await self._get_json(f"{self.base_url}{author_key}.json")
                name = author_data.get("name") or author_id
            except ProviderError:
                pass
            related.append(
                RelatedEntity(
                    title=name,
                    template="person",
                    relation_type="authored_by",
                    external_ids=[
                        ProviderExternalId("openlibrary", author_id, f"{OL_WEB}/authors/{author_id}")
                    ],
                    position=index + 1,
                )
            )
        return ProviderPayload(
            provider=self.name,
            external_id=work_id,
            template="book",
            title=title,
            description=description,
            year=safe_year(first_date or data.get("first_publish_date")),
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=[],
            external_ids=[ProviderExternalId("openlibrary", work_id, f"{OL_WEB}/works/{work_id}")],
            related=related,
            raw=data,
        )


class GoogleBooksProvider(Provider):
    name = "googlebooks"
    base_url = "https://www.googleapis.com/books/v1"

    def _params(self, extra: dict[str, Any]) -> dict[str, Any]:
        params = dict(extra)
        key = self.settings.google_books_api_key.strip()
        if key:
            params["key"] = key
        return params

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        data = await self._get_json(
            f"{self.base_url}/volumes",
            params=self._params({"q": query, "maxResults": max(1, min(limit, 40))}),
        )
        results: list[ProviderCandidate] = []
        for item in data.get("items") or []:
            volume_id = item.get("id") or ""
            info = item.get("volumeInfo") or {}
            title = info.get("title") or volume_id
            subtitle_parts = [
                part for part in [info.get("subtitle"), ", ".join(info.get("authors") or [])] if part
            ]
            image = (info.get("imageLinks") or {}).get("thumbnail")
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=volume_id,
                    title=title,
                    subtitle=" — ".join(subtitle_parts) if subtitle_parts else None,
                    year=safe_year(info.get("publishedDate")),
                    image_url=self._upgrade_image(image),
                    source_url=f"https://books.google.com/books?id={volume_id}",
                    template="book",
                    raw={
                        "authors": (info.get("authors") or [])[:5],
                        "publishedDate": info.get("publishedDate"),
                        "language": info.get("language"),
                    },
                )
            )
        return results[:limit]

    @staticmethod
    def _upgrade_image(url: str | None) -> str | None:
        if not url:
            return None
        url = url.replace("http://", "https://")
        return url.replace("&edge=curl", "")

    async def cover_images(self, external_id: str, *, template: str | None = None) -> list[ProviderCover]:
        payload = await self.fetch(external_id, template=template)
        raw = payload.raw if isinstance(payload.raw, dict) else {}
        info = raw.get("volumeInfo") or {}
        links = info.get("imageLinks") or {}
        urls: list[str] = []
        for key in ("extraLarge", "large", "medium", "small", "thumbnail", "smallThumbnail"):
            url = self._upgrade_image(links.get(key))
            if url:
                urls.append(url)
        covers: list[ProviderCover] = []
        seen: set[str] = set()
        language = info.get("language") if isinstance(info.get("language"), str) else None
        for url in urls:
            if url in seen:
                continue
            seen.add(url)
            covers.append(
                ProviderCover(
                    provider=self.name,
                    external_id=payload.external_id,
                    image_url=url,
                    title=payload.title,
                    language=language,
                    kind="poster",
                    source="Google Books · обложка",
                    template=payload.template or template,
                )
            )
        return covers

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        data = await self._get_json(f"{self.base_url}/volumes/{external_id}", params=self._params({}))
        volume_id = data.get("id") or external_id
        info = data.get("volumeInfo") or {}
        title = info.get("title") or volume_id
        authors = dedupe_strings(list(info.get("authors") or []))
        meta: dict[str, Any] = {
            "genres": dedupe_strings(list(info.get("categories") or []))[:15],
            "pages": info.get("pageCount") or None,
            "publisher": info.get("publisher") or None,
            "language": info.get("language") or None,
            "release_date": info.get("publishedDate") or None,
        }
        isbn: str | None = None
        for identifier in info.get("industryIdentifiers") or []:
            if identifier.get("type") == "ISBN_13":
                isbn = identifier.get("identifier")
                break
            if identifier.get("type") == "ISBN_10" and isbn is None:
                isbn = identifier.get("identifier")
        if isbn:
            meta["isbn"] = isbn
        meta = {k: v for k, v in meta.items() if v not in (None, "", [], ())}
        image_url = self._upgrade_image(
            (info.get("imageLinks") or {}).get("large") or (info.get("imageLinks") or {}).get("thumbnail")
        )
        titles: list[ProviderTitle] = []
        if info.get("subtitle"):
            titles.append(ProviderTitle(info["subtitle"], None, "subtitle"))
        related = [
            RelatedEntity(title=name, template="person", relation_type="authored_by", position=index + 1)
            for index, name in enumerate(authors)
        ]
        return ProviderPayload(
            provider=self.name,
            external_id=volume_id,
            template="book",
            title=title,
            description=(info.get("description") or "").strip() or None,
            year=safe_year(info.get("publishedDate")),
            poster_url=image_url,
            image_url=image_url,
            meta=meta,
            titles=titles,
            external_ids=[
                ProviderExternalId("googlebooks", volume_id, f"https://books.google.com/books?id={volume_id}")
            ],
            related=related,
            raw=data,
        )
