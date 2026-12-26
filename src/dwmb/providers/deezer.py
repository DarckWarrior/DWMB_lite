from __future__ import annotations

from dwmb.normalize import normalize_title
from dwmb.providers.base import Provider

DEEZER_API = "https://api.deezer.com"


class DeezerCoverProvider(Provider):
    """Вспомогательный поиск обложки исполнителя в Deezer (без ключа)."""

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
