from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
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
    source_url: str | None = None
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
class ProviderCover:
    """Изображение-обложка, полученное у провайдера для внешнего ID."""

    provider: str
    external_id: str
    image_url: str
    title: str | None = None
    subtitle: str | None = None
    width: int | None = None
    height: int | None = None
    language: str | None = None
    kind: str = "poster"
    source: str = ""
    template: str | None = None
    score: float | None = None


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


MAX_RETRY_AFTER = 30.0
MAX_BACKOFF = 20.0
DEFAULT_RETRIES = 5


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Разбирает Retry-After: число секунд или HTTP-дату. Возвращает паузу 0..MAX_RETRY_AFTER."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            target = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if target is None:
            return None
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        current = now or datetime.now(UTC)
        seconds = (target - current).total_seconds()
    if seconds < 0:
        return 0.0
    return min(seconds, MAX_RETRY_AFTER)


def backoff_delay(attempt: int, *, base: float = 0.8) -> float:
    """Экспоненциальная пауза с небольшим джиттером для попытки attempt (с 1)."""
    raw = min(base * (2 ** (attempt - 1)), MAX_BACKOFF)
    jitter = random.uniform(0.0, max(0.05, raw * 0.25))
    return min(raw + jitter, MAX_BACKOFF + 1.0)


async def _sleep(delay: float) -> None:
    await asyncio.sleep(delay)


def _http_error_detail(exc: BaseException) -> str:
    """Текст сетевой ошибки; для пустого сообщения добавляет причину из цепочки (например, TLS EOF)."""
    text = str(exc).strip()
    if text:
        return text
    labels: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        label = type(current).__name__
        if not labels or labels[-1] != label:
            labels.append(label)
        current_text = str(current).strip()
        if current_text:
            labels[-1] = f"{label}: {current_text}"
            break
        current = current.__cause__ or current.__context__
    return " / ".join(labels) if labels else type(exc).__name__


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
        retries: int = DEFAULT_RETRIES,
        allow_not_found: bool = False,
        extensions: dict[str, Any] | None = None,
    ) -> Any:
        last_error: str | None = None
        for attempt in range(1, retries + 1):
            if self._limiter is not None:
                await self._limiter.wait()
            try:
                response = await self.client.get(url, params=params, headers=headers, extensions=extensions)
            except httpx.TimeoutException as exc:
                last_error = (
                    f"{self.name}: превышено время ожидания ответа (таймаут, попытка {attempt} из {retries})"
                )
                if attempt < retries:
                    await _sleep(backoff_delay(attempt))
                    continue
                raise ProviderError(last_error) from exc
            except httpx.HTTPError as exc:
                detail = _http_error_detail(exc)
                last_error = f"{self.name}: сетевая ошибка ({detail}, попытка {attempt} из {retries})"
                if attempt < retries:
                    await _sleep(backoff_delay(attempt))
                    continue
                raise ProviderError(last_error) from exc
            if response.status_code == 404:
                if allow_not_found:
                    return None
                raise ProviderError(f"{self.name}: запись не найдена (404)")
            if response.status_code == 429 or response.status_code >= 500:
                if response.status_code == 429:
                    reason = "превышен лимит запросов к провайдеру"
                else:
                    reason = "сервер провайдера временно недоступен"
                last_error = (
                    f"{self.name}: HTTP {response.status_code} — {reason} (попытка {attempt} из {retries})"
                )
                if attempt < retries:
                    retry_after = parse_retry_after(response.headers.get("retry-after"))
                    delay = retry_after if retry_after is not None else backoff_delay(attempt)
                    await _sleep(delay)
                    continue
                raise ProviderError(last_error)
            if response.status_code >= 400:
                raise ProviderError(f"{self.name}: HTTP {response.status_code}: {response.text[:300]}")
            try:
                return response.json()
            except ValueError as exc:
                raise ProviderError(f"{self.name}: некорректный JSON в ответе") from exc
        raise ProviderError(last_error or f"{self.name}: не удалось выполнить запрос")

    async def _post_json(
        self,
        url: str,
        *,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        retries: int = DEFAULT_RETRIES,
    ) -> Any:
        last_error: str | None = None
        for attempt in range(1, retries + 1):
            if self._limiter is not None:
                await self._limiter.wait()
            try:
                response = await self.client.post(url, json=payload, headers=headers)
            except httpx.TimeoutException as exc:
                last_error = (
                    f"{self.name}: превышено время ожидания ответа (таймаут, попытка {attempt} из {retries})"
                )
                if attempt < retries:
                    await _sleep(backoff_delay(attempt))
                    continue
                raise ProviderError(last_error) from exc
            except httpx.HTTPError as exc:
                detail = _http_error_detail(exc)
                last_error = f"{self.name}: сетевая ошибка ({detail}, попытка {attempt} из {retries})"
                if attempt < retries:
                    await _sleep(backoff_delay(attempt))
                    continue
                raise ProviderError(last_error) from exc
            if response.status_code == 404:
                raise ProviderError(f"{self.name}: запись не найдена (404)")
            if response.status_code == 429 or response.status_code >= 500:
                if response.status_code == 429:
                    reason = "превышен лимит запросов к провайдеру"
                else:
                    reason = "сервер провайдера временно недоступен"
                last_error = (
                    f"{self.name}: HTTP {response.status_code} — {reason} (попытка {attempt} из {retries})"
                )
                if attempt < retries:
                    retry_after = parse_retry_after(response.headers.get("retry-after"))
                    delay = retry_after if retry_after is not None else backoff_delay(attempt)
                    await _sleep(delay)
                    continue
                raise ProviderError(last_error)
            if response.status_code >= 400:
                raise ProviderError(f"{self.name}: HTTP {response.status_code}: {response.text[:300]}")
            try:
                data = response.json()
            except ValueError as exc:
                raise ProviderError(f"{self.name}: некорректный JSON в ответе") from exc
            if isinstance(data, dict) and data.get("errors"):
                messages = []
                for error in data.get("errors") or []:
                    if isinstance(error, dict) and error.get("message"):
                        messages.append(str(error["message"]))
                raise ProviderError(f"{self.name}: ошибка API: {'; '.join(messages)[:300]}")
            return data
        raise ProviderError(last_error or f"{self.name}: не удалось выполнить запрос")

    async def search(
        self, query: str, *, template: str | None = None, limit: int = 10
    ) -> list[ProviderCandidate]:
        raise NotImplementedError

    async def fetch(self, external_id: str, *, template: str | None = None) -> ProviderPayload:
        raise NotImplementedError

    async def search_artist_releases(
        self, artist_external_id: str, *, limit: int = 50
    ) -> list[ProviderCandidate]:
        """Релизы исполнителя по его внешнему ID; поддерживается музыкальными провайдерами."""
        raise ProviderError(f"{self.name}: поиск альбомов исполнителя не поддерживается")

    async def cover_images(self, external_id: str, *, template: str | None = None) -> list[ProviderCover]:
        """Все доступные обложки записи провайдера. По умолчанию — основная из fetch()."""
        payload = await self.fetch(external_id, template=template)
        urls: list[str] = []
        for url in (payload.poster_url, payload.image_url):
            if url and url not in urls:
                urls.append(url)
        return [
            ProviderCover(
                provider=self.name,
                external_id=payload.external_id,
                image_url=url,
                title=payload.title,
                kind="poster",
                source=f"{self.name} · основное изображение",
                template=payload.template or template,
            )
            for url in urls
        ]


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
