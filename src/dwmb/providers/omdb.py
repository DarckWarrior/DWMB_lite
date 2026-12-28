from __future__ import annotations

from typing import Any

from dwmb.providers.base import (
    Provider,
    ProviderCandidate,
    ProviderError,
    ProviderPayload,
)

_OMDB_LABELS = {
    "Internet Movie Database": "IMDb",
    "Rotten Tomatoes": "Rotten Tomatoes",
    "Metacritic": "Metacritic",
}


class OmdbProvider(Provider):
    """Дополнительный источник внешних рейтингов (IMDb и др.). Не создаёт сущности."""

    name = "omdb"
    requires_key = True
    base_url = "https://www.omdbapi.com/"

    def is_configured(self) -> bool:
        return bool(self.settings.omdb_api_key.strip())

    def _key(self) -> str:
        key = self.settings.omdb_api_key.strip()
        if not key:
            raise ProviderError("OMDb: не задан OMDB_API_KEY в .env")
        return key

    async def _request(self, params: dict[str, Any]) -> dict[str, Any]:
        data = await self._get_json(self.base_url, params={"apikey": self._key(), **params})
        if str(data.get("Response")).lower() != "true":
            raise ProviderError(f"OMDb: {data.get('Error') or 'запись не найдена'}")
        return data

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        data = await self._request({"s": query, "type": "movie"})
        results: list[ProviderCandidate] = []
        for item in (data.get("Search") or [])[:limit]:
            results.append(
                ProviderCandidate(
                    provider=self.name,
                    external_id=item.get("imdbID") or "",
                    title=item.get("Title") or "",
                    subtitle=item.get("Type"),
                    year=int(item["Year"][:4]) if str(item.get("Year") or "")[:4].isdigit() else None,
                    image_url=item.get("Poster") if item.get("Poster") not in (None, "N/A") else None,
                    source_url=(
                        f"https://www.imdb.com/title/{item.get('imdbID')}/" if item.get("imdbID") else None
                    ),
                    template="movie",
                    raw=item,
                )
            )
        return [r for r in results if r.external_id]

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        raise ProviderError("OMDb используется только для обогащения рейтингами (fetch_ratings)")

    async def fetch_ratings(self, imdb_id: str) -> dict[str, Any]:
        data = await self._request({"i": imdb_id, "plot": "short"})
        ratings: list[str] = []
        imdb_rating = self._to_float(data.get("imdbRating"))
        imdb_votes = self._to_int(data.get("imdbVotes"))
        if imdb_rating is not None:
            votes_text = f" ({self._format_votes(imdb_votes)} голосов)" if imdb_votes else ""
            ratings.append(f"IMDb: {imdb_rating:g}/10{votes_text}")
        for entry in data.get("Ratings") or []:
            source = _OMDB_LABELS.get(entry.get("Source") or "", entry.get("Source") or "")
            if source == "IMDb":
                continue
            value = entry.get("Value")
            if source and value:
                ratings.append(f"{source}: {value}")
        result: dict[str, Any] = {"ratings": ratings}
        if imdb_rating is not None:
            result["imdb_rating"] = imdb_rating
        if imdb_votes:
            result["imdb_votes"] = imdb_votes
        metascore = self._to_int(data.get("Metascore"))
        if metascore:
            result["metascore"] = metascore
        if data.get("Awards") and data.get("Awards") != "N/A":
            result["awards"] = data["Awards"]
        return result

    @staticmethod
    def _to_float(value: Any) -> float | None:
        try:
            return float(str(value).replace(",", "."))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _to_int(value: Any) -> int | None:
        if value in (None, "", "N/A"):
            return None
        digits = str(value).replace(",", "").strip()
        try:
            return int(digits)
        except ValueError:
            return None

    @staticmethod
    def _format_votes(votes: int | None) -> str:
        if not votes:
            return ""
        if votes >= 1_000_000:
            return f"{votes / 1_000_000:.1f} млн".replace(".0", "")
        if votes >= 1_000:
            return f"{votes // 1000} тыс."
        return str(votes)
