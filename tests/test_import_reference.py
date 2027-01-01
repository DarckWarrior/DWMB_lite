from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from test_providers import mock_client

from dwmb.config import get_settings
from dwmb.services import enrichment
from dwmb.services.errors import ValidationError
from dwmb.services.import_reference import ProviderReference, parse_provider_reference


def test_parse_provider_reference_urls_and_ids() -> None:
    assert parse_provider_reference(
        "https://www.themoviedb.org/tv/57406-aoki-hagane-no-arpeggio-ars-nova"
    ) == ProviderReference("tmdb", "tv:57406", "series")
    assert parse_provider_reference(
        "https://www.themoviedb.org/tv/57406/season/2?language=ru-RU"
    ) == ProviderReference("tmdb", "season:57406:2", "season")
    assert parse_provider_reference("https://www.themoviedb.org/movie/27205-inception") == ProviderReference(
        "tmdb", "movie:27205", "movie"
    )
    # Apple Music: ссылка на альбом с треком в ?i= ведёт на конкретную песню.
    assert parse_provider_reference("https://www.themoviedb.org/collection/10-moana") == ProviderReference(
        "tmdb", "collection:10", "franchise"
    )
    assert parse_provider_reference("https://anilist.co/anime/2205/Bakuretsu-Tenshi-Infinity/") == (
        ProviderReference("anilist", "anilist:2205", None)
    )
    assert parse_provider_reference("https://openlibrary.org/works/OL123W") == ProviderReference(
        "openlibrary", "OL123W", "book"
    )
    assert parse_provider_reference("https://books.google.com/books?id=gb1&hl=ru") == ProviderReference(
        "googlebooks", "gb1", "book"
    )
    assert parse_provider_reference(
        "https://musicbrainz.org/release/11111111-2222-3333-4444-555555555555"
    ) == ProviderReference("musicbrainz", "11111111-2222-3333-4444-555555555555", "album")
    assert parse_provider_reference(
        "https://music.apple.com/us/music-video/test/123456789"
    ) == ProviderReference("itunes", "clip:123456789", "clip")
    assert parse_provider_reference(
        "https://music.apple.com/ru/artist/veela/1356574839?uo=4"
    ) == ProviderReference("itunes", "artist:1356574839", "artist")
    assert parse_provider_reference("itunes:artist:1356574839") == ProviderReference(
        "itunes", "artist:1356574839", "artist"
    )
    assert parse_provider_reference(
        "https://music.apple.com/ru/album/prelude-ep/1121840842?uo=4"
    ) == ProviderReference("itunes", "album:1121840842", "album")
    assert parse_provider_reference(
        "https://music.apple.com/ru/album/circa-1620/1121840842?i=1121840847&uo=4"
    ) == ProviderReference("itunes", "song:1121840847", "song")
    assert parse_provider_reference("https://music.apple.com/ru/song/test/1121840847") == (
        ProviderReference("itunes", "song:1121840847", "song")
    )
    assert parse_provider_reference("itunes:album:1121840842") == ProviderReference(
        "itunes", "album:1121840842", "album"
    )
    assert parse_provider_reference("itunes:song:1121840847") == ProviderReference(
        "itunes", "song:1121840847", "song"
    )
    assert parse_provider_reference("https://www.deezer.com/ru/artist/1524940") == (
        ProviderReference("deezer", "artist:1524940", "artist")
    )
    assert parse_provider_reference("https://www.deezer.com/ru/album/917588261") == (
        ProviderReference("deezer", "album:917588261", "album")
    )
    assert parse_provider_reference("https://www.deezer.com/ru/track/53028811") == (
        ProviderReference("deezer", "track:53028811", "song")
    )
    assert parse_provider_reference("deezer:album:917588261") == ProviderReference(
        "deezer", "album:917588261", "album"
    )
    assert parse_provider_reference("1524940", provider_hint="deezer", template_hint="artist") == (
        ProviderReference("deezer", "artist:1524940", "artist")
    )
    assert parse_provider_reference("https://www.discogs.com/artist/100-Daft-Punk") == (
        ProviderReference("discogs", "artist:100", "artist")
    )
    assert parse_provider_reference("https://www.discogs.com/release/500-Random-Access") == (
        ProviderReference("discogs", "release:500", "album")
    )
    assert parse_provider_reference("discogs:release:500") == ProviderReference(
        "discogs", "release:500", "album"
    )
    assert parse_provider_reference("100", provider_hint="discogs", template_hint="artist") == (
        ProviderReference("discogs", "artist:100", "artist")
    )

    assert parse_provider_reference("tmdb tv:57406") == ProviderReference("tmdb", "tv:57406", "series")
    assert parse_provider_reference("tv:57406") == ProviderReference("tmdb", "tv:57406", "series")
    assert parse_provider_reference("tmdb:movie:27205") == ProviderReference("tmdb", "movie:27205", "movie")
    assert parse_provider_reference("anilist:2205") == ProviderReference("anilist", "anilist:2205", None)
    assert parse_provider_reference("57406", template_hint="series") == ProviderReference(
        "tmdb", "tv:57406", "series"
    )
    assert parse_provider_reference(
        "11111111-2222-3333-4444-555555555555", template_hint="artist"
    ) == ProviderReference("musicbrainz", "11111111-2222-3333-4444-555555555555", "artist")
    assert parse_provider_reference("OL123W") == ProviderReference("openlibrary", "OL123W", "book")


def test_parse_provider_reference_errors() -> None:
    with pytest.raises(ValidationError):
        parse_provider_reference("")
    with pytest.raises(ValidationError):
        parse_provider_reference("https://example.com/unknown/123")
    with pytest.raises(ValidationError):
        parse_provider_reference("57406")
    with pytest.raises(ValidationError):
        parse_provider_reference("11111111-2222-3333-4444-555555555555")
    with pytest.raises(ValidationError):
        parse_provider_reference("https://www.themoviedb.org/person/123")


async def test_import_by_id_web_dry_run_and_create(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    hx = {"HX-Request": "true"}
    categories = {item["slug"]: item for item in (await client.get("/api/v1/categories")).json()}
    reference = "https://www.themoviedb.org/tv/1396-breaking-bad"

    dry = await client.post(
        "/import/by-id",
        data={
            "reference": reference,
            "provider": "",
            "category_id": "",
            "mode": "fill_empty",
            "download_media": "0",
            "dry_run": "1",
        },
        headers=hx,
    )
    assert dry.status_code == 200, dry.text
    assert "Проверка без записи" in dry.text
    assert "Во все тяжкие" in dry.text
    assert "tv:1396" in dry.text
    assert "создать" in dry.text

    created = await client.post(
        "/import/by-id",
        data={
            "reference": "tmdb tv:1396",
            "provider": "",
            "category_id": str(categories["anime-series"]["id"]),
            "mode": "fill_empty",
            "download_media": "0",
        },
        headers=hx,
    )
    assert created.status_code == 200, created.text
    assert "создана" in created.text
    match = re.search(r'href="/entity/(\d+)"', created.text)
    assert match
    entity_id = int(match.group(1))
    detail = (await client.get(f"/api/v1/entities/{entity_id}")).json()
    assert detail["title"] == "Во все тяжкие"
    assert detail["category"]["slug"] == "anime-series"
    assert {(item["provider"], item["external_id"]) for item in detail["external_ids"]} >= {
        ("tmdb", "tv:1396"),
        ("imdb", "tt0903747"),
    }

    repeated = await client.post(
        "/import/by-id",
        data={
            "reference": reference,
            "provider": "tmdb",
            "category_id": "",
            "mode": "fill_empty",
            "download_media": "0",
        },
        headers=hx,
    )
    assert repeated.status_code == 200, repeated.text
    assert "обновлена" in repeated.text

    bad = await client.post(
        "/import/by-id",
        data={"reference": "https://example.com/unknown/1", "provider": ""},
        headers=hx,
    )
    assert bad.status_code == 200
    assert "Не удалось распознать ссылку" in bad.text

    page = await client.get("/import")
    assert page.status_code == 200
    assert "Импорт по ID или ссылке" in page.text
    assert 'hx-post="/import/by-id"' in page.text
