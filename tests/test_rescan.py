from __future__ import annotations

import io
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_providers import PNG_DATA, _settings, mock_client

from dwmb.config import get_settings
from dwmb.db.models import (
    Entity,
    EntityRelation,
    EntitySearchDocument,
    SourceRecord,
)
from dwmb.providers.base import ProviderExternalId, ProviderPayload
from dwmb.providers.musicbrainz import MusicBrainzProvider
from dwmb.providers.tmdb import TmdbProvider
from dwmb.schemas import (
    EntityCreate,
    ExternalIdInput,
    ProviderCandidate,
    ProviderSearchRequest,
    ProviderSearchResponse,
    RelationCreate,
    TitleInput,
)
from dwmb.services import enrichment
from dwmb.services.entities import add_relation, create_entity, get_entity_detail
from dwmb.services.errors import ConflictError
from dwmb.services.media import store_image_bytes
from dwmb.services.rescan import rescan_search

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


async def _post(
    client: AsyncClient,
    url: str,
    data: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> Any:
    return await client.post(url, data=data or {}, headers=headers or {}, follow_redirects=False)


def _query(location: str) -> dict[str, str]:
    parsed = urlparse(location)
    return {key: values[0] for key, values in parse_qs(parsed.query).items()}


async def _categories(client: AsyncClient) -> dict[str, int]:
    response = await client.get("/api/v1/categories")
    assert response.status_code == 200, response.text
    return {item["slug"]: int(item["id"]) for item in response.json()}


async def _search_doc(db_session: AsyncSession, entity_id: int) -> EntitySearchDocument:
    row = await db_session.scalar(
        select(EntitySearchDocument).where(EntitySearchDocument.entity_id == entity_id)
    )
    assert row is not None
    await db_session.refresh(row)
    return row


async def test_replace_replaces_fields_media_ids_relations_and_source(
    db_session: AsyncSession,
) -> None:
    settings = _settings()
    old_author = await create_entity(
        db_session,
        EntityCreate(category="person", title="Старый автор"),
        check_duplicates=False,
    )
    manual_neighbor = await create_entity(
        db_session,
        EntityCreate(category="film", title="Ручная связь"),
        check_duplicates=False,
    )
    franchise = await create_entity(
        db_session,
        EntityCreate(category="franchise", title="Франшиза"),
        check_duplicates=False,
    )
    target = await create_entity(
        db_session,
        EntityCreate(
            category="book",
            title="Ошибочное название",
            description="Старое описание",
            year=1999,
            end_year=2000,
            poster_url="https://old.example/poster.jpg",
            meta={"genres": ["Старый жанр"], "manual": "оставить?"},
            titles=[TitleInput(title="Старый алиас", language_code="ru", title_type="alternative")],
            external_ids=[
                ExternalIdInput(provider="tmdb", external_id="movie:1"),
                ExternalIdInput(provider="olddb", external_id="old-1"),
            ],
        ),
        check_duplicates=False,
    )
    asset = await store_image_bytes(
        db_session,
        target,
        OLD_PNG_DATA,
        provider="manual",
        source_url="https://old.example/poster.jpg",
    )
    assert asset is not None
    old_path, old_thumb = asset.path, asset.thumbnail_path
    db_session.add(
        SourceRecord(
            entity_id=target.id,
            provider="tmdb",
            external_id="movie:1",
            payload={"legacy": True},
        )
    )
    db_session.add(
        SourceRecord(
            entity_id=target.id,
            provider="olddb",
            external_id="old-1",
            payload={"legacy": True},
        )
    )
    await db_session.commit()

    await add_relation(
        db_session,
        target.id,
        RelationCreate(relation_type="authored_by", to_entity_id=old_author.id),
    )
    await add_relation(
        db_session,
        target.id,
        RelationCreate(relation_type="related_to", to_entity_id=manual_neighbor.id),
    )
    await add_relation(
        db_session,
        franchise.id,
        RelationCreate(relation_type="contains", to_entity_id=target.id),
    )
    old_author_doc = await _search_doc(db_session, old_author.id)
    assert "Ошибочное название" in old_author_doc.body_text

    async with mock_client() as client:
        updated, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="tmdb",
            external_id="movie:27205",
            entity_id=target.id,
            mode="replace",
            client=client,
        )

    assert updated.id == target.id
    assert report["mode"] == "replace"
    assert report["action"] == "updated"
    assert report["category_changed"] is True
    for field in ("title", "description", "year", "poster_url", "category"):
        assert field in report["updated_fields"]
    assert "end_year" in report["removed_fields"]
    assert "meta.manual" in report["removed_fields"]
    assert report["relations_removed"] == 1
    assert report["relations_created"] == 4
    assert report["external_ids_removed"] == 2
    assert report["external_ids_added"] == 2
    assert report["media_action"] == "stored"

    detail = await get_entity_detail(db_session, target.id)
    assert detail.title == "Начало"
    assert detail.year == 2010
    assert detail.end_year is None
    assert detail.description and "Кобб" in detail.description
    assert detail.category.slug == "film"
    assert detail.template == "movie"
    assert detail.poster_url and detail.poster_url.endswith("/poster.jpg")
    assert detail.meta["genres"] == ["Боевик", "Фантастика"]
    assert "manual" not in detail.meta
    assert "Старый алиас" not in {title.title for title in detail.titles}
    assert "Inception" in {title.title for title in detail.titles}
    assert {(item.provider, item.external_id) for item in detail.external_ids} == {
        ("tmdb", "movie:27205"),
        ("imdb", "tt1375666"),
    }
    assert len(detail.media) == 1
    assert detail.media[0].path != old_path
    assert (settings.media_dir / detail.media[0].path).read_bytes() == PNG_DATA
    assert not (settings.media_dir / old_path).exists()
    assert old_thumb and not (settings.media_dir / old_thumb).exists()

    relations = {(rel.relation_type, rel.entity.title) for rel in detail.relations}
    assert ("directed_by", "Кристофер Нолан") in relations
    assert ("written_by", "Кристофер Нолан") in relations
    assert ("starring", "Леонардо ДиКаприо") in relations
    assert ("related_to", "Ручная связь") in relations
    assert any(
        rel.relation_type == "contains" and rel.direction == "in" and rel.entity.title == "Франшиза"
        for rel in detail.relations
    )
    assert all(
        not (rel.relation_type == "authored_by" and rel.entity.id == old_author.id)
        for rel in detail.relations
    )
    # Старая несовместимая связь удалена, поисковый документ соседа обновлён.
    assert (
        await db_session.scalar(
            select(func.count(EntityRelation.id)).where(
                EntityRelation.from_entity_id == target.id,
                EntityRelation.to_entity_id == old_author.id,
                EntityRelation.relation_type == "authored_by",
            )
        )
        == 0
    )
    old_author_doc = await _search_doc(db_session, old_author.id)
    assert "Ошибочное название" not in old_author_doc.body_text
    target_doc = await _search_doc(db_session, target.id)
    assert "начало" in target_doc.title_text
    assert "inception" in target_doc.title_text
    assert "Кристофер Нолан" in target_doc.body_text

    records = (
        await db_session.execute(
            select(SourceRecord.provider, SourceRecord.external_id).where(SourceRecord.entity_id == target.id)
        )
    ).all()
    assert [tuple(row) for row in records] == [("tmdb", "movie:27205")]


async def test_replace_keeps_current_category_when_template_matches(
    db_session: AsyncSession,
) -> None:
    target = await create_entity(
        db_session,
        EntityCreate(category="cartoon", title="Старый мультфильм"),
        check_duplicates=False,
    )
    async with mock_client() as client:
        _, report = await enrichment.apply_provider_item(
            db_session,
            _settings(),
            provider_name="tmdb",
            external_id="movie:27205",
            entity_id=target.id,
            mode="replace",
            client=client,
        )
    assert report["category_changed"] is False
    assert "category" not in report["updated_fields"]
    detail = await get_entity_detail(db_session, target.id)
    assert detail.category.slug == "cartoon"
    assert detail.template == "movie"
    assert detail.title == "Начало"


async def test_replace_uses_explicit_category(db_session: AsyncSession) -> None:
    target = await create_entity(
        db_session,
        EntityCreate(category="cartoon", title="Старый мультфильм"),
        check_duplicates=False,
    )
    async with mock_client() as client:
        _, report = await enrichment.apply_provider_item(
            db_session,
            _settings(),
            provider_name="tmdb",
            external_id="movie:27205",
            entity_id=target.id,
            category="anime-film",
            mode="replace",
            client=client,
        )
    assert report["category_changed"] is True
    assert "category" in report["updated_fields"]
    detail = await get_entity_detail(db_session, target.id)
    assert detail.category.slug == "anime-film"
    assert detail.template == "movie"


async def test_replace_conflict_raises_before_any_mutations(db_session: AsyncSession) -> None:
    settings = _settings()
    owner = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Владелец записи",
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:27205")],
        ),
        check_duplicates=False,
    )
    person = await create_entity(
        db_session,
        EntityCreate(category="person", title="Старый режиссёр"),
        check_duplicates=False,
    )
    target = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Целевая запись",
            description="Ручное описание",
            year=1999,
            poster_url="https://old.example/poster.jpg",
            meta={"manual": "значение"},
            external_ids=[ExternalIdInput(provider="imdb", external_id="tt0000001")],
        ),
        check_duplicates=False,
    )
    owner_id = owner.id
    target_id = target.id
    person_id = person.id
    asset = await store_image_bytes(
        db_session,
        target,
        OLD_PNG_DATA,
        provider="manual",
        source_url="https://old.example/poster.jpg",
    )
    assert asset is not None
    db_session.add(
        SourceRecord(
            entity_id=target_id,
            provider="tmdb",
            external_id="movie:1",
            payload={"legacy": True},
        )
    )
    await db_session.commit()
    await add_relation(
        db_session,
        target_id,
        RelationCreate(relation_type="directed_by", to_entity_id=person_id),
    )
    entity_count_before = await db_session.scalar(select(func.count(Entity.id)))
    doc_before = await _search_doc(db_session, target_id)
    title_text_before = doc_before.title_text

    async with mock_client() as client:
        with pytest.raises(ConflictError) as exc_info:
            await enrichment.apply_provider_item(
                db_session,
                settings,
                provider_name="tmdb",
                external_id="movie:27205",
                entity_id=target_id,
                mode="replace",
                client=client,
            )

    exc = exc_info.value
    assert exc.status_code == 409
    assert exc.extra["existing_entity_id"] == owner_id
    assert exc.extra["existing_entity_title"] == "Владелец записи"
    assert "Владелец записи" in exc.detail

    detail = await get_entity_detail(db_session, target_id)
    assert detail.title == "Целевая запись"
    assert detail.description == "Ручное описание"
    assert detail.year == 1999
    assert detail.poster_url == "https://old.example/poster.jpg"
    assert detail.meta == {"manual": "значение"}
    assert [(item.provider, item.external_id) for item in detail.external_ids] == [("imdb", "tt0000001")]
    assert len(detail.media) == 1
    assert (settings.media_dir / detail.media[0].path).is_file()
    assert any(rel.relation_type == "directed_by" and rel.entity.id == person_id for rel in detail.relations)
    assert (
        await db_session.scalar(
            select(func.count(EntityRelation.id)).where(
                EntityRelation.from_entity_id == target_id,
                EntityRelation.to_entity_id == person_id,
            )
        )
        == 1
    )
    records = (
        await db_session.execute(
            select(SourceRecord.provider, SourceRecord.external_id).where(SourceRecord.entity_id == target_id)
        )
    ).all()
    assert [tuple(row) for row in records] == [("tmdb", "movie:1")]
    assert await db_session.scalar(select(func.count(Entity.id))) == entity_count_before
    doc_after = await _search_doc(db_session, target_id)
    assert doc_after.title_text == title_text_before


async def test_replace_preserves_series_episode_contains(db_session: AsyncSession) -> None:
    series = await create_entity(
        db_session,
        EntityCreate(category="series", title="Не тот сериал"),
        check_duplicates=False,
    )
    episode = await create_entity(
        db_session,
        EntityCreate(category="episode", title="Пилот"),
        check_duplicates=False,
    )
    await add_relation(
        db_session,
        series.id,
        RelationCreate(
            relation_type="contains",
            to_entity_id=episode.id,
            position=1,
            attributes={"season_number": 1, "episode_number": 1},
        ),
    )
    async with mock_client() as client:
        _, report = await enrichment.apply_provider_item(
            db_session,
            _settings(),
            provider_name="tmdb",
            external_id="tv:1396",
            entity_id=series.id,
            mode="replace",
            client=client,
        )
    assert report["relations_removed"] == 0
    detail = await get_entity_detail(db_session, series.id)
    assert detail.title == "Во все тяжкие"
    assert detail.category.slug == "series"
    contained = [rel for rel in detail.relations if rel.relation_type == "contains"]
    assert len(contained) == 1
    assert contained[0].entity.id == episode.id
    assert contained[0].attributes == {"season_number": 1, "episode_number": 1}
    episode_doc = await _search_doc(db_session, episode.id)
    assert "Во все тяжкие" in episode_doc.body_text
    assert "Не тот сериал" not in episode_doc.body_text


async def test_replace_preserves_album_tracks_and_reuses_song(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(MusicBrainzProvider, "min_interval", 0)
    album = await create_entity(
        db_session,
        EntityCreate(category="album", title="Старый альбом"),
        check_duplicates=False,
    )
    existing_song = await create_entity(
        db_session,
        EntityCreate(
            category="song",
            title="Give Life Back to Music",
            external_ids=[ExternalIdInput(provider="musicbrainz", external_id="rec-1")],
        ),
        check_duplicates=False,
    )
    manual_song = await create_entity(
        db_session,
        EntityCreate(category="song", title="Ручная песня"),
        check_duplicates=False,
    )
    await add_relation(
        db_session,
        album.id,
        RelationCreate(
            relation_type="contains",
            to_entity_id=existing_song.id,
            position=5,
            attributes={"track_number": 5},
        ),
    )
    await add_relation(
        db_session,
        album.id,
        RelationCreate(
            relation_type="contains",
            to_entity_id=manual_song.id,
            position=6,
            attributes={"track_number": 6},
        ),
    )
    async with mock_client() as client:
        _, report = await enrichment.apply_provider_item(
            db_session,
            _settings(),
            provider_name="musicbrainz",
            external_id="rel-1",
            entity_id=album.id,
            template="album",
            mode="replace",
            download_media=False,
            client=client,
        )
    assert report["relations_removed"] == 0
    detail = await get_entity_detail(db_session, album.id)
    assert detail.title == "Random Access Memories"
    assert detail.category.slug == "album"
    assert detail.meta["genres"] == ["electronic", "funk"]
    assert [(item.provider, item.external_id) for item in detail.external_ids] == [("musicbrainz", "rel-1")]
    contained = {rel.entity.id: rel for rel in detail.relations if rel.relation_type == "contains"}
    assert existing_song.id in contained
    assert manual_song.id in contained
    assert contained[existing_song.id].position == 1
    assert contained[existing_song.id].attributes["track_number"] == 1
    assert any(rel.entity.title == "The Game of Love" for rel in contained.values())
    assert (
        await db_session.scalar(
            select(func.count(Entity.id)).where(Entity.title == "Give Life Back to Music")
        )
        == 1
    )


async def test_replace_removes_stale_poster_when_provider_has_no_image(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_fetch(
        self: TmdbProvider, external_id: str, *, template: str | None = None
    ) -> ProviderPayload:
        return ProviderPayload(
            provider="tmdb",
            external_id=external_id,
            template="movie",
            title="Новая запись",
            poster_url=None,
            image_url=None,
            meta={"genres": ["Драма"]},
            external_ids=[ProviderExternalId("tmdb", external_id)],
            raw={"id": 1},
        )

    monkeypatch.setattr(TmdbProvider, "fetch", fake_fetch)
    target = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Старая запись",
            poster_url="https://old.example/poster.jpg",
        ),
        check_duplicates=False,
    )
    asset = await store_image_bytes(
        db_session,
        target,
        OLD_PNG_DATA,
        provider="manual",
        source_url="https://old.example/poster.jpg",
    )
    assert asset is not None
    old_path, old_thumb = asset.path, asset.thumbnail_path
    await db_session.commit()

    async with mock_client() as client:
        _, report = await enrichment.apply_provider_item(
            db_session,
            _settings(),
            provider_name="tmdb",
            external_id="movie:27205",
            entity_id=target.id,
            mode="replace",
            client=client,
        )
    assert report["media_action"] == "removed"
    assert report["media_removed"] == 1
    assert "poster_url" in report["removed_fields"]
    detail = await get_entity_detail(db_session, target.id)
    assert detail.title == "Новая запись"
    assert detail.poster_url is None
    assert detail.media == []
    assert not (get_settings().media_dir / old_path).exists()
    assert old_thumb and not (get_settings().media_dir / old_thumb).exists()


async def test_replace_without_download_media_keeps_local_poster(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_fetch(
        self: TmdbProvider, external_id: str, *, template: str | None = None
    ) -> ProviderPayload:
        return ProviderPayload(
            provider="tmdb",
            external_id=external_id,
            template="movie",
            title="Новая запись",
            external_ids=[ProviderExternalId("tmdb", external_id)],
            raw={"id": 1},
        )

    monkeypatch.setattr(TmdbProvider, "fetch", fake_fetch)
    target = await create_entity(
        db_session,
        EntityCreate(category="film", title="Старая запись"),
        check_duplicates=False,
    )
    asset = await store_image_bytes(db_session, target, OLD_PNG_DATA, provider="manual")
    assert asset is not None
    await db_session.commit()

    async with mock_client() as client:
        _, report = await enrichment.apply_provider_item(
            db_session,
            _settings(),
            provider_name="tmdb",
            external_id="movie:27205",
            entity_id=target.id,
            mode="replace",
            download_media=False,
            client=client,
        )
    assert "media_action" not in report
    detail = await get_entity_detail(db_session, target.id)
    assert len(detail.media) == 1
    assert (get_settings().media_dir / detail.media[0].path).is_file()


async def test_rescan_search_statuses_scores_and_provider_request(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Начало",
            year=2010,
            titles=[TitleInput(title="Inception")],
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:111")],
        ),
        check_duplicates=False,
    )
    owner = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Другой владелец",
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:999")],
        ),
        check_duplicates=False,
    )
    calls: list[ProviderSearchRequest] = []

    async def fake_provider_search(
        session: AsyncSession, settings: Any, data: ProviderSearchRequest
    ) -> ProviderSearchResponse:
        calls.append(data)
        return ProviderSearchResponse(
            query=data.query,
            candidates=[
                ProviderCandidate(
                    provider="tmdb",
                    external_id="movie:111",
                    title="Inception",
                    year=2010,
                    template="movie",
                ),
                ProviderCandidate(
                    provider="tmdb",
                    external_id="movie:222",
                    title="Начало",
                    year=2010,
                    source_url="https://www.themoviedb.org/movie/222",
                    template="movie",
                ),
                ProviderCandidate(
                    provider="tmdb",
                    external_id="movie:999",
                    title="Начало",
                    year=2010,
                    template="movie",
                ),
                ProviderCandidate(
                    provider="tmdb",
                    external_id="movie:333",
                    title="Совсем другое",
                    year=1990,
                    template="movie",
                ),
            ],
            errors=["warning"],
        )

    monkeypatch.setattr(enrichment, "provider_search", fake_provider_search)
    result = await rescan_search(db_session, get_settings(), target.id, limit=7)
    assert calls[0].query == "Начало"
    assert calls[0].template == "movie"
    assert calls[0].provider is None
    assert calls[0].limit == 7
    assert result.entity_id == target.id
    assert result.query == "Начало"
    assert result.errors == ["warning"]
    by_id = {item.external_id: item for item in result.candidates}
    assert by_id["movie:111"].match_status == "current"
    assert by_id["movie:111"].existing_entity_id == target.id
    assert by_id["movie:111"].existing_entity_title == "Начало"
    assert by_id["movie:111"].match_score == 1.12
    assert by_id["movie:222"].match_status == "new"
    assert by_id["movie:222"].source_url == "https://www.themoviedb.org/movie/222"
    assert by_id["movie:999"].match_status == "conflict"
    assert by_id["movie:999"].existing_entity_id == owner.id
    assert by_id["movie:999"].existing_entity_title == "Другой владелец"
    assert by_id["movie:333"].match_score is not None
    assert by_id["movie:333"].match_score < 0.55
    assert by_id["movie:333"].recommended is False
    recommended = [item.external_id for item in result.candidates if item.recommended]
    assert recommended == ["movie:111"]
    scores = [item.match_score or 0.0 for item in result.candidates]
    assert scores == sorted(scores, reverse=True)

    selected = await rescan_search(
        db_session,
        get_settings(),
        target.id,
        query="Inception",
        provider="tmdb",
        category="cartoon",
        limit=3,
    )
    assert calls[1].query == "Inception"
    assert calls[1].provider == "tmdb"
    assert calls[1].template == "movie"
    assert calls[1].limit == 3
    assert selected.query == "Inception"


async def test_rescan_api_search_apply_and_conflict(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    cats = await _categories(client)
    target = await _create(client, category="film", title="Неверное название")

    found = await client.post(
        f"/api/v1/entities/{target['id']}/rescan/search",
        json={
            "query": "Начало",
            "provider": "tmdb",
            "category_id": cats["film"],
            "limit": 5,
        },
    )
    assert found.status_code == 200, found.text
    data = found.json()
    assert data["entity_id"] == target["id"]
    assert data["query"] == "Начало"
    assert data["errors"] == []
    candidate = next(item for item in data["candidates"] if item["external_id"] == "movie:27205")
    assert candidate["match_status"] == "new"
    assert candidate["existing_entity_id"] is None
    assert candidate["recommended"] is True
    assert candidate["match_score"] >= 0.9
    assert candidate["template"] == "movie"
    assert candidate["source_url"] == "https://www.themoviedb.org/movie/27205"

    applied = await client.post(
        "/api/v1/providers/apply",
        json={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "entity_id": target["id"],
            "template": "movie",
            "mode": "replace",
            "download_media": True,
        },
    )
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["report"]["mode"] == "replace"
    assert body["report"]["action"] == "updated"
    assert body["report"]["category_changed"] is False
    assert body["entity"]["title"] == "Начало"
    assert body["entity"]["category"]["slug"] == "film"
    assert body["entity"]["poster_path"]
    assert {(item["provider"], item["external_id"]) for item in body["entity"]["external_ids"]} == {
        ("tmdb", "movie:27205"),
        ("imdb", "tt1375666"),
    }

    current = await client.post(
        f"/api/v1/entities/{target['id']}/rescan/search",
        json={"query": "Начало", "provider": "tmdb"},
    )
    assert current.status_code == 200, current.text
    current_candidate = next(
        item for item in current.json()["candidates"] if item["external_id"] == "movie:27205"
    )
    assert current_candidate["match_status"] == "current"
    assert current_candidate["existing_entity_id"] == target["id"]
    assert current_candidate["existing_entity_title"] == "Начало"

    other = await _create(client, category="film", title="Другое ошибочное")
    conflict = await client.post(
        f"/api/v1/entities/{other['id']}/rescan/search",
        json={"query": "Начало", "provider": "tmdb"},
    )
    assert conflict.status_code == 200, conflict.text
    conflict_candidate = next(
        item for item in conflict.json()["candidates"] if item["external_id"] == "movie:27205"
    )
    assert conflict_candidate["match_status"] == "conflict"
    assert conflict_candidate["existing_entity_id"] == target["id"]
    assert conflict_candidate["existing_entity_title"] == "Начало"
    assert conflict_candidate["recommended"] is False

    rejected = await client.post(
        "/api/v1/providers/apply",
        json={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "entity_id": other["id"],
            "template": "movie",
            "mode": "replace",
            "download_media": False,
        },
    )
    assert rejected.status_code == 409, rejected.text
    error = rejected.json()
    assert error["code"] == "conflict"
    assert error["existing_entity_id"] == target["id"]
    assert error["existing_entity_title"] == "Начало"
    assert "уже привязан" in error["detail"]
    other_detail = await _detail(client, other["id"])
    assert other_detail["title"] == "Другое ошибочное"
    assert other_detail["external_ids"] == []

    default_query = await client.post(
        f"/api/v1/entities/{other['id']}/rescan/search",
        json={"provider": "tmdb", "limit": 3},
    )
    assert default_query.status_code == 200, default_query.text
    assert default_query.json()["query"] == "Другое ошибочное"

    unknown = await client.post(
        f"/api/v1/entities/{other['id']}/rescan/search",
        json={"query": "Начало", "provider": "unknown"},
    )
    assert unknown.status_code == 400
    assert "Неизвестный провайдер" in unknown.json()["detail"]
    not_searchable = await client.post(
        f"/api/v1/entities/{other['id']}/rescan/search",
        json={"query": "Начало", "provider": "omdb"},
    )
    assert not_searchable.status_code == 400
    assert "не поддерживает поиск" in not_searchable.json()["detail"]
    invalid_limit = await client.post(
        f"/api/v1/entities/{other['id']}/rescan/search",
        json={"query": "Начало", "limit": 0},
    )
    assert invalid_limit.status_code == 422


async def test_rescan_web_panel_search_apply_and_fallbacks(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    cats = await _categories(client)
    target = await _create(
        client,
        category="film",
        title="Старое название",
        description="Ручное описание",
    )
    entity_id = target["id"]
    hx = {"HX-Request": "true"}

    card = await client.get(f"/entity/{entity_id}")
    assert card.status_code == 200
    assert "Пересканировать" in card.text
    assert f'hx-get="/entity/{entity_id}/rescan"' in card.text
    assert 'hx-target="#rescan-panel"' in card.text
    assert 'id="rescan-panel"' in card.text

    panel = await client.get(f"/entity/{entity_id}/rescan", headers=hx)
    assert panel.status_code == 200
    assert "<!doctype" not in panel.text.lower()
    assert "Пересканировать у провайдеров" in panel.text
    assert f'hx-post="/entity/{entity_id}/rescan"' in panel.text
    assert 'name="provider"' in panel.text
    assert "TMDB" in panel.text
    assert "Старое название" in panel.text

    page = await client.get(f"/entity/{entity_id}/rescan")
    assert page.status_code == 200
    assert "<!doctype" in page.text.lower()
    assert "К карточке" in page.text
    assert "Пересканировать у провайдеров" in page.text

    assert (await client.get("/entity/999999/rescan", headers=hx)).status_code == 404
    assert (await client.get("/entity/999999/rescan")).status_code == 404

    found = await _post(
        client,
        f"/entity/{entity_id}/rescan",
        {"query": "Начало", "provider": "tmdb", "limit": "5"},
        headers=hx,
    )
    assert found.status_code == 200
    assert "<!doctype" not in found.text.lower()
    assert "movie:27205" in found.text
    assert "ещё не в базе" in found.text
    assert "рекомендуется" in found.text
    assert 'href="https://www.themoviedb.org/movie/27205"' in found.text
    assert "Карточка провайдера" in found.text
    assert f'action="/entity/{entity_id}/rescan/apply"' in found.text
    assert 'value="replace"' in found.text
    assert "Заменить запись" in found.text

    empty = await _post(
        client,
        f"/entity/{entity_id}/rescan",
        {"query": "", "provider": "tmdb"},
        headers=hx,
    )
    assert empty.status_code == 200
    assert "Введите запрос для поиска" in empty.text

    nothing = await _post(
        client,
        f"/entity/{entity_id}/rescan",
        {"query": "Ничего", "provider": "tmdb"},
        headers=hx,
    )
    assert nothing.status_code == 200
    assert "ничего не найдено" in nothing.text.lower()

    fallback_search = await _post(
        client,
        f"/entity/{entity_id}/rescan",
        {"query": "Начало", "provider": "tmdb"},
    )
    assert fallback_search.status_code == 200
    assert "<!doctype" in fallback_search.text.lower()
    assert "movie:27205" in fallback_search.text
    assert "Найти кандидатов" in fallback_search.text

    applied = await _post(
        client,
        f"/entity/{entity_id}/rescan/apply",
        {
            "provider": "tmdb",
            "external_id": "movie:27205",
            "template": "movie",
            "category_id": str(cats["film"]),
            "mode": "replace",
            "download_media": "1",
        },
        headers=hx,
    )
    assert applied.status_code == 200
    assert "<!doctype" not in applied.text.lower()
    assert "Сущность «Начало» заменена данными провайдера" in applied.text
    assert "Открыть карточку" in applied.text
    assert f"/entity/{entity_id}" in applied.text
    assert 'target="_blank"' in applied.text

    detail = await _detail(client, entity_id)
    assert detail["title"] == "Начало"
    assert detail["description"] != "Ручное описание"
    assert detail["poster_path"]
    assert {(item["provider"], item["external_id"]) for item in detail["external_ids"]} == {
        ("tmdb", "movie:27205"),
        ("imdb", "tt1375666"),
    }
    assert f"/entity/{entity_id}" in applied.text

    missing = await _post(
        client,
        f"/entity/{entity_id}/rescan/apply",
        {"provider": "tmdb"},
        headers=hx,
    )
    assert missing.status_code == 200
    assert "Не выбрана запись провайдера" in missing.text
    assert "<!doctype" not in missing.text.lower()

    fallback_error = await _post(
        client,
        f"/entity/{entity_id}/rescan/apply",
        {"mode": "fill_empty"},
    )
    assert fallback_error.status_code == 303
    location = str(fallback_error.headers["location"])
    assert location.startswith(f"/entity/{entity_id}")
    assert _query(location)["error"] == "Не выбрана запись провайдера"

    fallback_success = await _post(
        client,
        f"/entity/{entity_id}/rescan/apply",
        {
            "provider": "tmdb",
            "external_id": "movie:27205",
            "template": "movie",
            "mode": "fill_empty",
        },
    )
    assert fallback_success.status_code == 303
    location = str(fallback_success.headers["location"])
    assert location.startswith(f"/entity/{entity_id}")
    assert "notice" in _query(location)


async def test_rescan_reference_web_and_api(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    target = await _create(client, category="film", title="Старое название")
    hx = {"HX-Request": "true"}

    panel = await client.get(f"/entity/{target['id']}/rescan", headers=hx)
    assert panel.status_code == 200
    assert 'name="reference"' in panel.text
    assert "Или ссылка / ID провайдера" in panel.text

    found = await _post(
        client,
        f"/entity/{target['id']}/rescan",
        {
            "reference": "https://www.themoviedb.org/movie/27205-inception",
            "provider": "tmdb",
            "limit": "5",
        },
        headers=hx,
    )
    assert found.status_code == 200
    assert "<!doctype" not in found.text.lower()
    assert "movie:27205" in found.text
    assert "ещё не в базе" in found.text
    assert "рекомендуется" in found.text
    assert "Сравнить поля" in found.text
    assert "/enrich/add-source" in found.text
    assert f'action="/entity/{target["id"]}/rescan/apply"' in found.text

    # Ссылку можно вставить и в основное поле запроса.
    pasted = await _post(
        client,
        f"/entity/{target['id']}/rescan",
        {"query": "https://www.themoviedb.org/movie/27205-inception", "provider": "tmdb"},
        headers=hx,
    )
    assert pasted.status_code == 200
    assert "movie:27205" in pasted.text

    api = await client.post(
        f"/api/v1/entities/{target['id']}/rescan/search",
        json={"reference": "tmdb movie:27205", "provider": "tmdb"},
    )
    assert api.status_code == 200, api.text
    data = api.json()
    assert len(data["candidates"]) == 1
    candidate = data["candidates"][0]
    assert candidate["external_id"] == "movie:27205"
    assert candidate["provider"] == "tmdb"
    assert candidate["template"] == "movie"
    assert candidate["match_status"] == "new"
    assert candidate["recommended"] is True
    assert candidate["source_url"] == "https://www.themoviedb.org/movie/27205"

    bad = await _post(
        client,
        f"/entity/{target['id']}/rescan",
        {"reference": "https://example.com/unknown/1"},
        headers=hx,
    )
    assert bad.status_code == 200
    assert "Не удалось распознать ссылку" in bad.text


async def test_import_apply_with_entity_id_and_replace_mode(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    target = await _create(client, category="book", title="Ошибочная книга")

    response = await _post(
        client,
        "/import/apply",
        {
            "provider": "tmdb",
            "external_id": "movie:27205",
            "entity_id": str(target["id"]),
            "template": "movie",
            "mode": "replace",
        },
    )
    assert response.status_code == 303
    location = str(response.headers["location"])
    assert location.startswith(f"/entity/{target['id']}")
    assert "notice" in _query(location)
    detail = await _detail(client, target["id"])
    assert detail["title"] == "Начало"
    assert detail["category"]["slug"] == "film"
    assert detail["poster_url"] and detail["poster_url"].endswith("/poster.jpg")
    assert detail["media"] == []


async def test_import_batch_replace_mode_with_entity_id(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    target = await _create(client, category="book", title="Ошибочная книга")

    response = await client.post(
        "/api/v1/import/batch",
        json={
            "items": [
                {
                    "provider": "tmdb",
                    "external_id": "movie:27205",
                    "entity_id": target["id"],
                    "template": "movie",
                }
            ],
            "mode": "replace",
            "download_media": False,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == 1
    assert data["created"] == 0
    assert data["updated"] == 1
    assert data["failed"] == 0
    assert data["mode"] == "replace"
    assert data["items"][0]["mode"] == "replace"
    detail = await _detail(client, target["id"])
    assert detail["title"] == "Начало"
    assert detail["category"]["slug"] == "film"
    assert detail["poster_url"] and detail["poster_url"].endswith("/poster.jpg")
