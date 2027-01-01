from __future__ import annotations

from dataclasses import dataclass

import httpx

from dwmb.config import Settings
from dwmb.providers.anilist import AniListProvider
from dwmb.providers.base import (
    Provider,
    ProviderCandidate,
    ProviderCover,
    ProviderError,
    ProviderPayload,
    ProviderUnavailableError,
)
from dwmb.providers.books import GoogleBooksProvider, OpenLibraryProvider
from dwmb.providers.deezer import DeezerProvider
from dwmb.providers.discogs import DiscogsProvider
from dwmb.providers.itunes import ItunesProvider
from dwmb.providers.musicbrainz import MusicBrainzProvider
from dwmb.providers.omdb import OmdbProvider
from dwmb.providers.tmdb import TmdbProvider

PROVIDER_CLASSES: dict[str, type[Provider]] = {
    "tmdb": TmdbProvider,
    "anilist": AniListProvider,
    "openlibrary": OpenLibraryProvider,
    "googlebooks": GoogleBooksProvider,
    "musicbrainz": MusicBrainzProvider,
    "deezer": DeezerProvider,
    "discogs": DiscogsProvider,
    "omdb": OmdbProvider,
    "itunes": ItunesProvider,
}


@dataclass(frozen=True)
class ProviderInfo:
    code: str
    label: str
    description: str
    env_var: str
    optional_key: bool = False
    searchable: bool = True
    templates: tuple[str, ...] = ()


PROVIDER_INFO: dict[str, ProviderInfo] = {
    "tmdb": ProviderInfo(
        code="tmdb",
        label="TMDB",
        description="Фильмы, сериалы, сезоны, коллекции, мультфильмы, аниме (основной источник для видео)",
        env_var="TMDB_API_KEY",
        templates=("movie", "series", "season", "episode", "franchise"),
    ),
    "anilist": ProviderInfo(
        code="anilist",
        label="AniList",
        description="Аниме: фильмы, сериалы, сезоны, OVA/ONA, постеры, staff и озвучка (без ключа, GraphQL)",
        env_var="",
        templates=("movie", "series", "season", "clip"),
    ),
    "openlibrary": ProviderInfo(
        code="openlibrary",
        label="Open Library",
        description="Книги: авторы, описание, обложки (без ключа)",
        env_var="",
        templates=("book",),
    ),
    "googlebooks": ProviderInfo(
        code="googlebooks",
        label="Google Books",
        description="Книги: уточнение описаний, страниц, ISBN (ключ желателен из-за квот)",
        env_var="GOOGLE_BOOKS_API_KEY",
        optional_key=True,
        templates=("book",),
    ),
    "musicbrainz": ProviderInfo(
        code="musicbrainz",
        label="MusicBrainz + Cover Art Archive",
        description="Исполнители, альбомы, треки (без ключа, ~1 запрос/сек)",
        env_var="MUSICBRAINZ_USER_AGENT",
        templates=("artist", "album", "song"),
    ),
    "deezer": ProviderInfo(
        code="deezer",
        label="Deezer",
        description="Исполнители, альбомы и треки: поиск, треклисты, обложки (без ключа)",
        env_var="",
        templates=("artist", "album", "song"),
    ),
    "discogs": ProviderInfo(
        code="discogs",
        label="Discogs",
        description="Исполнители, состав групп, релизы и треклисты (нужен DISCOGS_TOKEN)",
        env_var="DISCOGS_TOKEN",
        templates=("artist", "album"),
    ),
    "itunes": ProviderInfo(
        code="itunes",
        label="iTunes / Apple Music",
        description="Исполнители, альбомы, песни и клипы: поиск, треклисты, обложки (без ключа)",
        env_var="",
        templates=("artist", "album", "song", "clip"),
    ),
    "omdb": ProviderInfo(
        code="omdb",
        label="OMDb",
        description="Внешние рейтинги IMDb/Rotten Tomatoes/Metacritic (необязательно)",
        env_var="OMDB_API_KEY",
        optional_key=True,
        searchable=False,
        templates=(),
    ),
}

TEMPLATE_PROVIDERS: dict[str, tuple[str, ...]] = {
    "movie": ("tmdb", "anilist"),
    "series": ("tmdb", "anilist"),
    "season": ("tmdb", "anilist"),
    "episode": ("tmdb",),
    "book": ("openlibrary", "googlebooks"),
    "audiobook": ("openlibrary", "googlebooks"),
    "artist": ("musicbrainz", "deezer", "itunes", "discogs"),
    "album": ("musicbrainz", "deezer", "itunes", "discogs"),
    "song": ("musicbrainz", "deezer", "itunes"),
    "franchise": ("tmdb",),
    "clip": ("itunes", "anilist", "tmdb"),
    "person": (),
}

# Провайдеры с поиском релизов исполнителя (по умолчанию в интерфейсе — MusicBrainz).
ARTIST_RELEASE_PROVIDERS: tuple[str, ...] = ("musicbrainz", "deezer", "itunes", "discogs")
# Провайдеры, которые отдают состав группы (участников) в карточке исполнителя.
ARTIST_MEMBER_PROVIDERS: tuple[str, ...] = ("musicbrainz", "discogs")


def providers_for_template(template: str | None) -> list[str]:
    if not template:
        return ["tmdb", "openlibrary", "googlebooks", "musicbrainz", "itunes"]
    return list(TEMPLATE_PROVIDERS.get(template, ()))


def build_provider(name: str, settings: Settings, client: httpx.AsyncClient) -> Provider:
    cls = PROVIDER_CLASSES.get(name)
    if cls is None:
        raise ProviderError(f"Неизвестный провайдер: {name}")
    return cls(settings, client)


def provider_configured(name: str, settings: Settings) -> bool:
    if name == "tmdb":
        return bool(settings.tmdb_api_key.strip())
    if name == "omdb":
        return bool(settings.omdb_api_key.strip())
    if name == "musicbrainz":
        return bool(settings.musicbrainz_user_agent.strip())
    if name == "discogs":
        return bool(settings.discogs_token.strip())
    return name in PROVIDER_CLASSES


def make_http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.provider_request_timeout),
        follow_redirects=True,
        headers={
            "User-Agent": settings.musicbrainz_user_agent.strip() or "DWMB-lite/1.0 (local-media-library)"
        },
    )


__all__ = [
    "ARTIST_MEMBER_PROVIDERS",
    "ARTIST_RELEASE_PROVIDERS",
    "PROVIDER_CLASSES",
    "PROVIDER_INFO",
    "TEMPLATE_PROVIDERS",
    "Provider",
    "ProviderCandidate",
    "ProviderCover",
    "ProviderError",
    "ProviderInfo",
    "ProviderPayload",
    "ProviderUnavailableError",
    "build_provider",
    "make_http_client",
    "provider_configured",
    "providers_for_template",
]
