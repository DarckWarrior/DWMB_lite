from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from dwmb.config import Settings

logger = logging.getLogger(__name__)


class ProviderError(Exception):
    """Ошибка внешнего провайдера, пригодная для показа пользователю."""


class ProviderUnavailableError(ProviderError):
    """Провайдер не настроен (нет ключа/токена)."""


class RateLimiter:
    """Простой ограничитель частоты запросов (не чаще одного в interval секунд)."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = self.interval - (now - self._last)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


@dataclass
class ProviderCandidate:
    provider: str
    external_id: str
    title: str
    subtitle: str | None = None
    year: int | None = None
    image_url: str | None = None
    template: str | None = None
    score: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderTitle:
    title: str
    language_code: str | None = None
    title_type: str = "alternative"


@dataclass
class ProviderExternalId:
    provider: str
    external_id: str
    url: str | None = None


@dataclass
class RelatedEntity:
    title: str
    template: str
    relation_type: str
    year: int | None = None
    description: str | None = None
    external_ids: list[ProviderExternalId] = field(default_factory=list)
    titles: list[ProviderTitle] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    position: int | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    image_url: str | None = None


@dataclass
class ProviderPayload:
    provider: str
    external_id: str
    template: str
    title: str
    description: str | None = None
    year: int | None = None
    end_year: int | None = None
    poster_url: str | None = None
    image_url: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    titles: list[ProviderTitle] = field(default_factory=list)
    external_ids: list[ProviderExternalId] = field(default_factory=list)
    related: list[RelatedEntity] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def all_external_ids(self) -> list[ProviderExternalId]:
        seen: set[tuple[str, str]] = set()
        result: list[ProviderExternalId] = []
        for item in self.external_ids:
            key = (item.provider, item.external_id)
            if key not in seen:
                seen.add(key)
                result.append(item)
        return result


class Provider:
    name: str = ""
    requires_key: bool = False
    min_interval: float = 0.0

    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self.client = client
        self.log = logging.getLogger(f"dwmb.providers.{self.name}")
        self._limiter = RateLimiter(self.min_interval) if self.min_interval else None

    def is_configured(self) -> bool:
        return True

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        retries: int = 3,
    ) -> Any:
        last_error: Exception | None = None
        for attempt in range(1, retries + 1):
            if self._limiter is not None:
                await self._limiter.wait()
            try:
                response = await self.client.get(url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < retries:
                    await asyncio.sleep(0.6 * attempt)
                    continue
                raise ProviderError(f"{self.name}: сетевая ошибка ({exc})") from exc
            if response.status_code == 404:
                raise ProviderError(f"{self.name}: запись не найдена (404)")
            if response.status_code == 429 or response.status_code >= 500:
                last_error = ProviderError(
                    f"{self.name}: HTTP {response.status_code} (попытка {attempt} из {retries})"
                )
                if attempt < retries:
                    retry_after = response.headers.get("retry-after")
                    try:
                        delay = min(float(retry_after), 10.0) if retry_after else 1.2 * attempt
                    except ValueError:
                        delay = 1.2 * attempt
                    await asyncio.sleep(delay)
                    continue
                raise last_error
            if response.status_code >= 400:
                raise ProviderError(f"{self.name}: HTTP {response.status_code}: {response.text[:300]}")
            try:
                return response.json()
            except ValueError as exc:
                raise ProviderError(f"{self.name}: некорректный JSON в ответе") from exc
        raise ProviderError(f"{self.name}: не удалось выполнить запрос ({last_error})")

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        raise NotImplementedError

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        raise NotImplementedError


def safe_year(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) < 4:
        return None
    try:
        year = int(text[:4])
    except ValueError:
        return None
    if 0 <= year <= 3000:
        return year
    return None


def dedupe_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        item = (value or "").strip()
        if not item:
            continue
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
