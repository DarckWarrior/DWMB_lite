from __future__ import annotations

import io
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession
from test_providers import PNG_DATA, _settings, mock_client, mock_handler

from dwmb.config import get_settings
from dwmb.providers.base import ProviderError
from dwmb.providers.books import GoogleBooksProvider, OpenLibraryProvider
from dwmb.providers.itunes import ItunesProvider
from dwmb.providers.musicbrainz import MusicBrainzProvider
from dwmb.providers.tmdb import TmdbProvider
from dwmb.schemas import EntityCreate, ExternalIdInput, TitleInput
from dwmb.services import covers as covers_service
from dwmb.services.entities import create_entity, get_entity_detail
from dwmb.services.errors import DomainError, ValidationError
from dwmb.services.media import store_image_bytes

OLD_IMAGE = io.BytesIO()
Image.new("RGB", (40, 60), (180, 40, 40)).save(OLD_IMAGE, "PNG")
OLD_PNG_DATA = OLD_IMAGE.getvalue()


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _detail(client: AsyncClient, entity_id: int) -> dict[str, Any]:
    response = await client.get(f"/api/v1/entities/{entity_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _query(location: str) -> dict[str, str]:
    parsed = urlparse(location)
    return {key: values[0] for key, values in parse_qs(parsed.query).items()}


async def test_provider_cover_images_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    monkeypatch.setattr(MusicBrainzProvider, "min_interval", 0)
    async with mock_client() as client:
        tmdb = TmdbProvider(settings, client)
        movie_covers = await tmdb.cover_images("movie:27205", template="movie")
        assert [cover.image_url for cover in movie_covers] == [
            "https://image.tmdb.org/t/p/w500/poster.jpg",
            "https://image.tmdb.org/t/p/w500/gallery-best.jpg",
            "https://image.tmdb.org/t/p/w500/gallery-small.jpg",
        ]
        assert movie_covers[0].source == "TMDB · основной постер"
        assert movie_covers[1].provider == "tmdb"
        assert movie_covers[1].external_id == "movie:27205"
        assert movie_covers[1].width == 1000
        assert movie_covers[1].height == 1500
        assert movie_covers[1].language == "ru"
        assert movie_covers[1].score == 9.2
        assert movie_covers[1].subtitle == "ru · 1000×1500"
        assert movie_covers[1].template == "movie"
        assert movie_covers[2].score == 7.0

        tv_covers = await tmdb.cover_images("tv:1396", template="series")
        assert [cover.image_url for cover in tv_covers] == [
            "https://image.tmdb.org/t/p/w500/tv.jpg",
            "https://image.tmdb.org/t/p/w500/tv-gallery.jpg",
        ]
        assert tv_covers[1].language == "en"

        episode_covers = await tmdb.cover_images("episode:1396:1:1", template="episode")
        assert [cover.image_url for cover in episode_covers] == [
            "https://image.tmdb.org/t/p/w500/still1.jpg",
            "https://image.tmdb.org/t/p/w500/still-gallery.jpg",
        ]
        assert all(cover.kind == "still" for cover in episode_covers)
        assert all(cover.external_id == "episode:1396:1:1" for cover in episode_covers)
        assert all(cover.template == "episode" for cover in episode_covers)
        with pytest.raises(ProviderError):
            await tmdb.cover_images("episode:bad")

        openlibrary = OpenLibraryProvider(settings, client)
        book_covers = await openlibrary.cover_images("OL123W", template="book")
        assert [cover.image_url for cover in book_covers] == [
            "https://covers.openlibrary.org/b/id/42-L.jpg",
            "https://covers.openlibrary.org/b/id/43-L.jpg",
        ]
        assert all(cover.provider == "openlibrary" for cover in book_covers)
        assert all(cover.title == "1984" for cover in book_covers)

        googlebooks = GoogleBooksProvider(settings, client)
        google_covers = await googlebooks.cover_images("gb1", template="book")
        google_urls = [cover.image_url for cover in google_covers]
        assert len(google_urls) == 6
        assert google_urls[0] == "https://books.google.com/books/content?id=gb1&img=1&zoom=6"
        assert all(url.startswith("https://") for url in google_urls)
        assert all("edge=curl" not in url for url in google_urls)
        assert all(cover.language == "en" for cover in google_covers)

        musicbrainz = MusicBrainzProvider(settings, client)
        album_covers = await musicbrainz.cover_images("rel-1", template="album")
        assert [cover.image_url for cover in album_covers] == [
            "https://coverartarchive.org/release/rel-1/front-500",
            "https://coverartarchive.org/release/rel-1/back-1200.jpg",
        ]
        assert [cover.kind for cover in album_covers] == ["poster", "cover"]
        assert album_covers[0].source == "Cover Art Archive · передняя обложка"
        assert album_covers[1].source == "Cover Art Archive · Back"
        assert album_covers[0].external_id == "rel-1"
        assert await musicbrainz.cover_images("rel-2", template="album") == []
        assert await musicbrainz.cover_images("missing-caa", template="album") == []
        assert await musicbrainz.cover_images("artist-1", template="artist") == []
        song_covers = await musicbrainz.cover_images("rec-1", template="song")
        assert [cover.image_url for cover in song_covers] == [
            "https://coverartarchive.org/release/rel-1/front-500",
            "https://coverartarchive.org/release/rel-1/back-1200.jpg",
        ]
        assert all(cover.external_id == "rec-1" for cover in song_covers)
        assert all(cover.template == "song" for cover in song_covers)
        assert all(cover.title == "Give Life Back to Music" for cover in song_covers)
        assert song_covers[0].subtitle == "Random Access Memories"

        itunes = ItunesProvider(settings, client)
        artist_covers = await itunes.cover_images("artist:555", template="artist")
        assert [cover.image_url for cover in artist_covers] == [
            "https://is1-ssl.mzstatic.com/image/artist/600x600bb.jpg"
        ]
        assert artist_covers[0].title == "Lumen"
        assert artist_covers[0].source == "iTunes · портрет"
        clip_covers = await itunes.cover_images("clip:1516825825", template="clip")
        assert [cover.image_url for cover in clip_covers] == [
            "https://is1-ssl.mzstatic.com/image/600x600bb.jpg"
        ]
        assert clip_covers[0].external_id == "clip:1516825825"
        assert clip_covers[0].title == "Не сейчас!"


async def test_cover_search_multiple_providers_current_and_filters(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    current_url = "https://books.google.com/books/content?id=gb1&img=1&zoom=6"
    entity = await create_entity(
        db_session,
        EntityCreate(
            category="book",
            title="1984",
            year=1949,
            poster_url=current_url,
            external_ids=[
                ExternalIdInput(provider="openlibrary", external_id="OL123W"),
                ExternalIdInput(provider="googlebooks", external_id="gb1"),
            ],
        ),
        check_duplicates=False,
    )
    monkeypatch.setattr(covers_service, "make_http_client", lambda _settings: mock_client())

    result = await covers_service.cover_search(db_session, settings, entity.id)
    assert result.entity_id == entity.id
    assert result.template == "book"
    assert result.errors == []
    assert len(result.candidates) == 8
    providers = [candidate.provider for candidate in result.candidates]
    assert providers.count("openlibrary") == 2
    assert providers.count("googlebooks") == 6
    assert len({candidate.image_url for candidate in result.candidates}) == 8
    current = [candidate for candidate in result.candidates if candidate.current]
    assert len(current) == 1
    assert current[0].image_url == current_url
    assert current[0].provider == "googlebooks"
    assert current[0].language == "en"
    assert not any(candidate.recommended for candidate in result.candidates)

    openlibrary_only = await covers_service.cover_search(
        db_session, settings, entity.id, provider="openlibrary"
    )
    assert {candidate.provider for candidate in openlibrary_only.candidates} == {"openlibrary"}
    assert {candidate.image_url for candidate in openlibrary_only.candidates} == {
        "https://covers.openlibrary.org/b/id/42-L.jpg",
        "https://covers.openlibrary.org/b/id/43-L.jpg",
    }
    limited = await covers_service.cover_search(db_session, settings, entity.id, limit=3)
    assert len(limited.candidates) == 3

    with pytest.raises(DomainError):
        await covers_service.cover_search(db_session, settings, entity.id, provider="unknown")
    with pytest.raises(ValidationError):
        await covers_service.cover_search(db_session, settings, entity.id, template="bad")

    missing = await create_entity(
        db_session,
        EntityCreate(category="film", title="Без внешних ID"),
        check_duplicates=False,
    )
    empty = await covers_service.cover_search(db_session, settings, missing.id)
    assert empty.candidates == []
    assert any("внешних ID" in error for error in empty.errors)


async def test_cover_search_collects_provider_errors_and_recommends_without_current(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    entity = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Начало",
            year=2010,
            external_ids=[
                ExternalIdInput(provider="tmdb", external_id="movie:999"),
                ExternalIdInput(provider="tmdb", external_id="movie:27205"),
            ],
        ),
        check_duplicates=False,
    )
    monkeypatch.setattr(covers_service, "make_http_client", lambda _settings: mock_client())
    result = await covers_service.cover_search(db_session, settings, entity.id)
    assert result.errors and any("404" in error or "не найдена" in error for error in result.errors)
    assert len(result.candidates) == 3
    assert result.candidates[0].image_url == "https://image.tmdb.org/t/p/w500/poster.jpg"
    assert result.candidates[0].recommended is True
    assert not any(candidate.current for candidate in result.candidates)

    broken = await create_entity(
        db_session,
        EntityCreate(
            category="book",
            title="Только ошибка",
            external_ids=[ExternalIdInput(provider="openlibrary", external_id="OL404W")],
        ),
        check_duplicates=False,
    )
    failed = await covers_service.cover_search(db_session, settings, broken.id)
    assert failed.candidates == []
    assert failed.errors
    assert any("404" in error or "не найдена" in error for error in failed.errors)


async def test_cover_apply_replaces_poster_files_and_keeps_entity_fields(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    old_url = "https://old.example/poster.jpg"
    entity = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Начало",
            description="Ручное описание",
            year=2010,
            poster_url=old_url,
            meta={"genres": ["Фантастика"], "manual": True},
            titles=[TitleInput(title="Inception", language_code="en")],
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:27205")],
        ),
        check_duplicates=False,
    )
    old_asset = await store_image_bytes(
        db_session,
        entity,
        OLD_PNG_DATA,
        provider="manual",
        source_url=old_url,
    )
    assert old_asset is not None
    old_path, old_thumb = old_asset.path, old_asset.thumbnail_path
    await db_session.commit()

    before = await get_entity_detail(db_session, entity.id)
    before_fields = before.model_dump(exclude={"poster_url", "poster_path", "media", "updated_at"})
    monkeypatch.setattr(covers_service, "make_http_client", lambda _settings: mock_client())
    target_url = "https://image.tmdb.org/t/p/w500/gallery-best.jpg"
    updated, asset = await covers_service.cover_apply(
        db_session,
        settings,
        entity.id,
        provider="tmdb",
        external_id="movie:27205",
        image_url=target_url,
        template="movie",
    )
    assert updated.id == entity.id
    assert updated.poster_url == target_url
    assert asset.provider == "tmdb"
    assert asset.source_url == target_url
    assert asset.role == "poster"
    assert (settings.media_dir / asset.path).read_bytes() == PNG_DATA
    assert asset.thumbnail_path and (settings.media_dir / asset.thumbnail_path).is_file()
    assert not (settings.media_dir / old_path).exists()
    assert not (settings.media_dir / old_thumb).exists()

    after = await get_entity_detail(db_session, entity.id)
    after_fields = after.model_dump(exclude={"poster_url", "poster_path", "media", "updated_at"})
    assert after_fields == before_fields
    assert after.poster_url == target_url
    assert after.poster_path == asset.path
    assert len(after.media) == 1
    assert after.media[0].provider == "tmdb"
    assert after.media[0].source_url == target_url


async def test_cover_apply_rejects_foreign_url_and_keeps_poster_on_download_errors(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    old_url = "https://old.example/poster.jpg"
    entity = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Начало",
            poster_url=old_url,
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:27205")],
        ),
        check_duplicates=False,
    )
    old_asset = await store_image_bytes(
        db_session,
        entity,
        OLD_PNG_DATA,
        provider="manual",
        source_url=old_url,
    )
    assert old_asset is not None
    entity_id = entity.id
    old_asset_id = old_asset.id
    old_path, old_thumb = old_asset.path, old_asset.thumbnail_path
    await db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "image.tmdb.org":
            if "gallery-best" in request.url.path:
                return httpx.Response(200, content=b"not an image", headers={"content-type": "text/plain"})
            if "gallery-small" in request.url.path:
                raise httpx.ConnectError("network down", request=request)
        return mock_handler(request)

    monkeypatch.setattr(
        covers_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    async def assert_old_poster_intact() -> None:
        detail = await get_entity_detail(db_session, entity_id)
        assert detail.poster_url == old_url
        assert len(detail.media) == 1
        assert detail.media[0].id == old_asset_id
        assert detail.poster_path == old_path
        assert (settings.media_dir / old_path).is_file()
        assert (settings.media_dir / old_thumb).is_file()

    with pytest.raises(ValidationError, match="не найдено среди обложек"):
        await covers_service.cover_apply(
            db_session,
            settings,
            entity_id,
            provider="tmdb",
            external_id="movie:27205",
            image_url="http://127.0.0.1:9/evil.png",
            template="movie",
        )
    await assert_old_poster_intact()

    with pytest.raises(DomainError, match="не изображение"):
        await covers_service.cover_apply(
            db_session,
            settings,
            entity_id,
            provider="tmdb",
            external_id="movie:27205",
            image_url="https://image.tmdb.org/t/p/w500/gallery-best.jpg",
            template="movie",
        )
    await assert_old_poster_intact()

    with pytest.raises(DomainError, match="Не удалось скачать обложку"):
        await covers_service.cover_apply(
            db_session,
            settings,
            entity_id,
            provider="tmdb",
            external_id="movie:27205",
            image_url="https://image.tmdb.org/t/p/w500/gallery-small.jpg",
            template="movie",
        )
    await assert_old_poster_intact()

    with pytest.raises(DomainError):
        await covers_service.cover_apply(
            db_session,
            settings,
            entity_id,
            provider="tmdb",
            external_id="movie:27205",
            image_url="https://image.tmdb.org/t/p/w500/file-not-in-list.jpg",
            template="movie",
        )
    await assert_old_poster_intact()


async def test_cover_artist_and_album_fallback_search_and_apply(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(MusicBrainzProvider, "min_interval", 0)
    monkeypatch.setattr(covers_service, "make_http_client", lambda _settings: mock_client())
    artist = await create_entity(
        db_session,
        EntityCreate(
            category="artist",
            title="Lumen",
            external_ids=[ExternalIdInput(provider="musicbrainz", external_id="artist-lumen")],
        ),
        check_duplicates=False,
    )
    found = await covers_service.cover_search(db_session, settings, artist.id)
    assert found.template == "artist"
    assert found.errors == []
    deezer_candidates = [candidate for candidate in found.candidates if candidate.provider == "deezer"]
    assert len(deezer_candidates) == 1
    deezer_candidate = deezer_candidates[0]
    assert deezer_candidate.image_url == "https://cdn-images.deezer.com/artist/lumen.jpg"
    assert deezer_candidate.external_id == f"entity:{artist.id}"
    assert deezer_candidate.recommended is True
    updated, asset = await covers_service.cover_apply(
        db_session,
        settings,
        artist.id,
        provider="deezer",
        external_id=deezer_candidate.external_id,
        image_url=deezer_candidate.image_url,
        template="artist",
    )
    assert updated.poster_url == deezer_candidate.image_url
    assert asset.provider == "deezer"
    assert (settings.media_dir / asset.path).read_bytes() == PNG_DATA

    album = await create_entity(
        db_session,
        EntityCreate(
            category="album",
            title="Тихий альбом",
            year=2020,
            meta={"artists": ["Lumen"]},
            external_ids=[ExternalIdInput(provider="musicbrainz", external_id="missing-caa")],
        ),
        check_duplicates=False,
    )
    album_found = await covers_service.cover_search(db_session, settings, album.id)
    assert album_found.errors == []
    deezer_only = await covers_service.cover_search(db_session, settings, album.id, provider="deezer")
    assert {candidate.provider for candidate in deezer_only.candidates} == {"deezer"}
    album_candidate = next(
        candidate
        for candidate in deezer_only.candidates
        if candidate.image_url == "https://cdn-images.deezer.com/cover/tihiy.jpg"
    )
    updated_album, album_asset = await covers_service.cover_apply(
        db_session,
        settings,
        album.id,
        provider="deezer",
        external_id=album_candidate.external_id,
        image_url=album_candidate.image_url,
        template="album",
    )
    assert updated_album.poster_url == album_candidate.image_url
    assert album_asset.provider == "deezer"
    assert (settings.media_dir / album_asset.path).read_bytes() == PNG_DATA


async def test_cover_api_search_apply_and_validation(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(covers_service, "make_http_client", lambda _settings: mock_client())
    entity = await _create(
        client,
        category="film",
        title="Начало",
        description="Описание",
        year=2010,
        poster_url="https://image.tmdb.org/t/p/w500/poster.jpg",
        meta={"genres": ["Фантастика"]},
        titles=[{"title": "Inception", "language_code": "en"}],
        external_ids=[{"provider": "tmdb", "external_id": "movie:27205"}],
    )
    entity_id = entity["id"]

    found = await client.post(
        f"/api/v1/entities/{entity_id}/covers/search", json={"provider": "tmdb", "limit": 10}
    )
    assert found.status_code == 200, found.text
    data = found.json()
    assert data["entity_id"] == entity_id
    assert data["template"] == "movie"
    assert data["errors"] == []
    candidates = data["candidates"]
    assert len(candidates) == 3
    assert candidates[0]["image_url"] == "https://image.tmdb.org/t/p/w500/poster.jpg"
    assert candidates[0]["current"] is True
    assert candidates[0]["recommended"] is False
    target = next(item for item in candidates if item["image_url"].endswith("/gallery-best.jpg"))
    assert target["provider"] == "tmdb"
    assert target["external_id"] == "movie:27205"
    assert target["current"] is False
    assert target["kind"] == "poster"
    assert target["width"] == 1000
    assert target["height"] == 1500
    assert target["language"] == "ru"
    assert target["score"] == 9.2
    assert target["source"] == "TMDB · постеры"

    applied = await client.post(
        f"/api/v1/entities/{entity_id}/covers/apply",
        json={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "image_url": target["image_url"],
            "template": "movie",
        },
    )
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["provider"] == "tmdb"
    assert body["entity"]["poster_url"] == target["image_url"]
    assert body["entity"]["poster_path"] == body["media"]["path"]
    assert body["entity"]["title"] == "Начало"
    assert body["entity"]["description"] == "Описание"
    assert body["entity"]["year"] == 2010
    assert body["entity"]["meta"]["genres"] == ["Фантастика"]
    assert [title["title"] for title in body["entity"]["titles"]] == ["Начало", "Inception"]
    assert [(item["provider"], item["external_id"]) for item in body["entity"]["external_ids"]] == [
        ("tmdb", "movie:27205")
    ]
    assert body["media"]["provider"] == "tmdb"
    assert body["media"]["source_url"] == target["image_url"]
    assert body["media"]["thumbnail_path"]
    assert (settings.media_dir / body["media"]["path"]).is_file()
    assert (settings.media_dir / body["media"]["thumbnail_path"]).is_file()

    again = await client.post(f"/api/v1/entities/{entity_id}/covers/search", json={})
    assert again.status_code == 200
    assert any(
        item["current"] and item["image_url"] == target["image_url"] for item in again.json()["candidates"]
    )

    foreign = await client.post(
        f"/api/v1/entities/{entity_id}/covers/apply",
        json={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "image_url": "http://127.0.0.1/evil.png",
        },
    )
    assert foreign.status_code == 422, foreign.text
    assert "не найдено среди обложек" in foreign.json()["detail"]
    unchanged = await _detail(client, entity_id)
    assert unchanged["poster_url"] == target["image_url"]
    assert len(unchanged["media"]) == 1
    assert unchanged["media"][0]["source_url"] == target["image_url"]

    unknown = await client.post(f"/api/v1/entities/{entity_id}/covers/search", json={"provider": "unknown"})
    assert unknown.status_code == 400
    assert "Неизвестный провайдер" in unknown.json()["detail"]
    invalid_limit = await client.post(f"/api/v1/entities/{entity_id}/covers/search", json={"limit": 0})
    assert invalid_limit.status_code == 422
    missing = await client.post("/api/v1/entities/999999/covers/search", json={})
    assert missing.status_code == 404

    broken = await _create(
        client,
        category="film",
        title="Ошибка провайдера",
        external_ids=[{"provider": "tmdb", "external_id": "movie:999"}],
    )
    failed = await client.post(f"/api/v1/entities/{broken['id']}/covers/search", json={})
    assert failed.status_code == 200, failed.text
    assert failed.json()["candidates"] == []
    assert any("404" in error or "не найдена" in error for error in failed.json()["errors"])
    bad_apply = await client.post(
        f"/api/v1/entities/{broken['id']}/covers/apply",
        json={
            "provider": "tmdb",
            "external_id": "movie:999",
            "image_url": "https://image.tmdb.org/t/p/w500/poster.jpg",
        },
    )
    assert bad_apply.status_code == 400
    broken_detail = await _detail(client, broken["id"])
    assert broken_detail["poster_url"] is None
    assert broken_detail["media"] == []


async def test_cover_web_panel_search_apply_and_errors(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(covers_service, "make_http_client", lambda _settings: mock_client())
    entity = await _create(
        client,
        category="film",
        title="Начало",
        description="Ручное описание",
        year=2010,
        poster_url="https://image.tmdb.org/t/p/w500/poster.jpg",
        meta={"genres": ["Фантастика"]},
        external_ids=[{"provider": "tmdb", "external_id": "movie:27205"}],
    )
    entity_id = entity["id"]
    upload = await client.post(
        f"/entity/{entity_id}/poster",
        files={"file": ("old.png", OLD_PNG_DATA, "image/png")},
        follow_redirects=False,
    )
    assert upload.status_code == 303
    before = await _detail(client, entity_id)
    old_path = before["poster_path"]
    old_thumb = before["media"][0]["thumbnail_path"]
    hx = {"HX-Request": "true"}

    card = await client.get(f"/entity/{entity_id}")
    assert card.status_code == 200
    assert f'hx-get="/entity/{entity_id}/covers"' in card.text
    assert 'hx-trigger="toggle once"' in card.text
    assert 'hx-target="this"' in card.text
    assert "Обложки у провайдеров" in card.text
    assert 'href="#covers-panel"' in card.text

    panel = await client.get(f"/entity/{entity_id}/covers", headers=hx)
    assert panel.status_code == 200
    assert "<!doctype" not in panel.text.lower()
    assert "Обложки у провайдеров" in panel.text
    assert f'hx-post="/entity/{entity_id}/covers"' in panel.text
    assert 'name="provider"' in panel.text
    assert "TMDB" in panel.text
    page = await client.get(f"/entity/{entity_id}/covers")
    assert page.status_code == 200
    assert "<!doctype html>" in page.text.lower()
    assert f"/entity/{entity_id}" in page.text

    results = await client.post(
        f"/entity/{entity_id}/covers", data={"provider": "tmdb", "limit": "10"}, headers=hx
    )
    assert results.status_code == 200
    assert "<!doctype" not in results.text.lower()
    assert "gallery-best.jpg" in results.text
    assert "Заменить обложку" in results.text
    assert "текущая обложка" in results.text

    full_search = await client.post(f"/entity/{entity_id}/covers", data={"provider": "tmdb", "limit": "10"})
    assert full_search.status_code == 200
    assert "<!doctype html>" in full_search.text.lower()
    assert "gallery-best.jpg" in full_search.text

    target_url = "https://image.tmdb.org/t/p/w500/gallery-best.jpg"
    applied = await client.post(
        f"/entity/{entity_id}/covers/apply",
        data={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "image_url": target_url,
            "template": "movie",
        },
        headers=hx,
    )
    assert applied.status_code == 200
    assert "Обложка заменена: tmdb" in applied.text
    assert f"/entity/{entity_id}" in applied.text
    after = await _detail(client, entity_id)
    assert after["poster_url"] == target_url
    assert after["title"] == "Начало"
    assert after["description"] == "Ручное описание"
    assert after["year"] == 2010
    assert after["meta"]["genres"] == ["Фантастика"]
    assert len(after["media"]) == 1
    new_asset = after["media"][0]
    assert new_asset["provider"] == "tmdb"
    assert new_asset["source_url"] == target_url
    assert after["poster_path"] == new_asset["path"]
    assert (settings.media_dir / new_asset["path"]).is_file()
    assert (settings.media_dir / new_asset["thumbnail_path"]).is_file()
    assert not (settings.media_dir / old_path).exists()
    assert not (settings.media_dir / old_thumb).exists()

    target2_url = "https://image.tmdb.org/t/p/w500/gallery-small.jpg"
    redirected = await client.post(
        f"/entity/{entity_id}/covers/apply",
        data={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "image_url": target2_url,
            "template": "movie",
        },
        follow_redirects=False,
    )
    assert redirected.status_code == 303
    assert _query(redirected.headers["location"]).get("notice") == "Обложка заменена: tmdb"

    bad = await client.post(
        f"/entity/{entity_id}/covers/apply",
        data={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "image_url": "http://127.0.0.1/evil.png",
        },
        headers=hx,
    )
    assert bad.status_code == 200
    assert "alert-danger" in bad.text
    assert "Изображение не найдено среди обложек выбранного провайдера" in bad.text
    bad_redirect = await client.post(
        f"/entity/{entity_id}/covers/apply",
        data={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "image_url": "http://127.0.0.1/evil.png",
        },
        follow_redirects=False,
    )
    assert bad_redirect.status_code == 303
    assert "не найдено среди обложек" in _query(bad_redirect.headers["location"]).get("error", "")
    bad_search = await client.post(f"/entity/{entity_id}/covers", data={"provider": "unknown"}, headers=hx)
    assert bad_search.status_code == 200
    assert "Неизвестный провайдер обложек" in bad_search.text

    final = await _detail(client, entity_id)
    assert final["poster_url"] == target2_url
    assert len(final["media"]) == 1
    assert (settings.media_dir / final["media"][0]["path"]).is_file()

    missing_panel = await client.get("/entity/999999/covers", headers=hx)
    assert missing_panel.status_code == 404
    missing_page = await client.get("/entity/999999/covers")
    assert missing_page.status_code == 404
