from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_providers import _settings, mock_client, mock_handler

from dwmb.config import get_settings
from dwmb.db.models import EnrichmentAttempt, Entity, EntityRelation, ExternalId, SourceRecord
from dwmb.db.session import get_sessionmaker
from dwmb.schemas import EntityCreate, ExternalIdInput
from dwmb.services import collections as collections_service
from dwmb.services.entities import create_entity, get_entity_detail
from dwmb.services.errors import DomainError, NotFoundError, ValidationError
from dwmb.services.jobs import claim_next_job, execute_job


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _detail(client: AsyncClient, entity_id: int) -> dict[str, Any]:
    response = await client.get(f"/api/v1/entities/{entity_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def _execute_job(client: AsyncClient, job_id: int) -> dict[str, Any]:
    settings = get_settings()
    async with get_sessionmaker()() as worker_session:
        job = await claim_next_job(worker_session)
        assert job is not None
        assert job.id == job_id
        await execute_job(worker_session, settings, job_id)
    response = await client.get(f"/api/v1/jobs/{job_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _query(location: str) -> dict[str, str]:
    parsed = urlparse(location)
    return {key: values[0] for key, values in parse_qs(parsed.query).items()}


def _contains_ids(detail: dict[str, Any]) -> list[int]:
    rows = [
        rel for rel in detail["relations"] if rel["relation_type"] == "contains" and rel["direction"] == "out"
    ]
    rows.sort(key=lambda rel: rel["position"] or 0)
    return [int(rel["entity"]["id"]) for rel in rows]


async def test_collection_search_apply_links_existing_entities_and_is_idempotent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(collections_service, "make_http_client", lambda _settings: mock_client())
    moana = await create_entity(
        db_session,
        EntityCreate(category="cartoon", title="Моана", year=2016),
        check_duplicates=False,
    )
    moana2 = await create_entity(
        db_session,
        EntityCreate(category="cartoon", title="Моана 2", year=2024),
        check_duplicates=False,
    )

    found = await collections_service.collection_search(db_session, settings, moana.id)
    assert found.entity_id == moana.id
    assert found.query == "Моана"
    assert found.errors == []
    assert len(found.candidates) == 1
    candidate = found.candidates[0]
    assert candidate.provider == "tmdb"
    assert candidate.external_id == "collection:10"
    assert candidate.title == "Моана. Коллекция"
    assert candidate.template == "franchise"
    assert candidate.image_url and candidate.image_url.endswith("/moana-collection.jpg")
    assert candidate.recommended is True
    assert candidate.match_score is not None and candidate.match_score >= 0.55
    assert candidate.existing_entity_id is None
    assert candidate.in_collection is False

    current, collection, report = await collections_service.collection_apply(
        db_session,
        settings,
        moana.id,
        external_id="collection:10",
    )
    assert current.id == moana.id
    assert collection.title == "Моана. Коллекция"
    assert collection.category.template == "franchise"
    assert report["collection_created"] is True
    assert report["linked_current"] is True
    assert report["collection_entity_id"] == collection.id
    # Обе части уже существовали — переиспользованы без дублей.
    assert report["related_entities_created"] == 0
    assert report["relations_created"] == 2

    collection_detail = await get_entity_detail(db_session, collection.id)
    assert _contains_ids(collection_detail.model_dump()) == [moana.id, moana2.id]
    assert len(collection_detail.media) == 1
    current_detail = await get_entity_detail(db_session, moana.id)
    assert {e.external_id for e in current_detail.external_ids if e.provider == "tmdb"} == {"movie:1"}
    assert current_detail.meta.get("release_date") == "2016-11-23"
    assert any(
        relation.relation_type == "contains"
        and relation.direction == "in"
        and relation.entity.id == collection.id
        for relation in current_detail.relations
    )
    assert (
        await db_session.scalar(select(func.count(Entity.id)).where(Entity.title.in_(["Моана", "Моана 2"])))
        == 2
    )

    attempts = (
        await db_session.scalars(
            select(EnrichmentAttempt).where(EnrichmentAttempt.entity_id.in_([moana.id, collection.id]))
        )
    ).all()
    by_key = {(row.entity_id, row.scope): row for row in attempts}
    traversal = by_key[(collection.id, collections_service.COLLECTION_TRAVERSAL_SCOPE)]
    assert traversal.status == "matched"
    assert traversal.provider == "tmdb"
    assert traversal.external_id == "collection:10"
    link_attempt = by_key[(moana.id, collections_service.COLLECTION_LINK_SCOPE)]
    assert link_attempt.status == "matched"
    assert link_attempt.external_id == "collection:10"

    again_found = await collections_service.collection_search(db_session, settings, moana.id)
    again_candidate = again_found.candidates[0]
    assert again_candidate.existing_entity_id == collection.id
    assert again_candidate.existing_entity_title == "Моана. Коллекция"
    assert again_candidate.in_collection is True

    current_again, collection_again, report_again = await collections_service.collection_apply(
        db_session,
        settings,
        moana.id,
        external_id="collection:10",
    )
    assert current_again.id == moana.id
    assert collection_again.id == collection.id
    assert report_again["collection_created"] is False
    assert report_again["linked_current"] is True
    assert report_again["link_created"] is False
    assert report_again["related_entities_created"] == 0
    assert report_again["relations_created"] == 0
    assert report_again["relations_existing"] == 2
    assert await db_session.scalar(select(func.count(Entity.id))) == 3
    edge_count = await db_session.scalar(
        select(func.count(EntityRelation.id)).where(EntityRelation.from_entity_id == collection.id)
    )
    assert edge_count == 2


async def test_collection_apply_links_series_not_in_tmdb_parts_manually(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(collections_service, "make_http_client", lambda _settings: mock_client())
    series = await _create(client, category="series", title="Созданный в Бездне", year=2017)
    applied = await client.post(
        f"/entity/{series['id']}/collections/apply",
        data={"provider": "tmdb", "external_id": "collection:10", "download_media": ""},
        headers={"HX-Request": "true"},
    )
    assert applied.status_code == 200
    assert "добавлена в состав вручную" in applied.text
    match = re.search(r'href="/entity/(\d+)"', applied.text)
    assert match
    collection_id = int(match.group(1))
    collection = await _detail(client, collection_id)
    assert any(
        rel["relation_type"] == "contains" and rel["entity"]["id"] == series["id"]
        for rel in collection["relations"]
    )
    series_detail = await _detail(client, series["id"])
    assert any(
        rel["relation_type"] == "contains"
        and rel["direction"] == "in"
        and rel["entity"]["id"] == collection_id
        for rel in series_detail["relations"]
    )

    second = await _create(client, category="series", title="Второй сериал", year=2018)
    response = await client.post(
        f"/api/v1/entities/{second['id']}/collections/apply",
        json={"external_id": "collection:10", "download_media": False},
    )
    assert response.status_code == 200, response.text
    report = response.json()["report"]
    assert report["linked_current"] is True
    assert report["link_created"] is True
    assert report["attached_manually"] is True
    assert report["warnings"] == []
    again = await client.post(
        f"/api/v1/entities/{second['id']}/collections/apply",
        json={"external_id": "collection:10", "download_media": False},
    )
    assert again.status_code == 200, again.text
    assert again.json()["report"]["link_created"] is False
    assert again.json()["report"]["attached_manually"] is False


async def test_collection_search_validation_unconfigured_and_belongs_to_collection(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(collections_service, "make_http_client", lambda _settings: mock_client())
    saved = await create_entity(
        db_session,
        EntityCreate(
            category="franchise",
            title="Сохранённая коллекция",
            external_ids=[ExternalIdInput(provider="tmdb", external_id="collection:77")],
        ),
        check_duplicates=False,
    )
    entity = await create_entity(
        db_session,
        EntityCreate(category="film", title="Неизвестный фильм", year=2020),
        check_duplicates=False,
    )
    db_session.add(
        SourceRecord(
            entity_id=entity.id,
            provider="tmdb",
            external_id="movie:7777",
            payload={
                "id": 7777,
                "title": "Неизвестный фильм",
                "belongs_to_collection": {
                    "id": 77,
                    "name": "Коллекция 77",
                    "poster_path": "/c77.jpg",
                },
            },
        )
    )
    await db_session.commit()

    found = await collections_service.collection_search(db_session, settings, entity.id)
    assert found.errors == []
    assert len(found.candidates) == 1
    candidate = found.candidates[0]
    assert candidate.external_id == "collection:77"
    assert candidate.title == "Коллекция 77"
    assert candidate.image_url == "https://image.tmdb.org/t/p/w500/c77.jpg"
    assert candidate.recommended is True
    assert candidate.existing_entity_id == saved.id
    assert candidate.in_collection is False

    unconfigured = _settings(tmdb_api_key="")
    missing_key = await collections_service.collection_search(db_session, unconfigured, entity.id)
    assert missing_key.candidates == []
    assert any("TMDB не настроен" in error for error in missing_key.errors)

    with pytest.raises(NotFoundError):
        await collections_service.collection_search(db_session, settings, 999999)
    with pytest.raises(DomainError):
        await collections_service.collection_apply(
            db_session, settings, entity.id, provider="other", external_id="collection:10"
        )
    with pytest.raises(ValidationError):
        await collections_service.collection_apply(db_session, settings, entity.id, external_id="movie:1")

    def failing_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.themoviedb.org" and request.url.path == "/3/search/collection":
            return httpx.Response(500, json={"status_message": "boom"})
        return mock_handler(request)

    monkeypatch.setattr(
        collections_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)),
    )
    broken = await collections_service.collection_search(db_session, settings, entity.id)
    assert [candidate.external_id for candidate in broken.candidates] == ["collection:77"]
    assert broken.errors and any("TMDB" in error or "500" in error for error in broken.errors)

    # Сущность-коллекция не может быть перезаписана другой коллекцией через сохранение.
    await create_entity(
        db_session,
        EntityCreate(
            category="franchise",
            title="Владелец коллекции 10",
            external_ids=[ExternalIdInput(provider="tmdb", external_id="collection:10")],
        ),
        check_duplicates=False,
    )
    with pytest.raises(DomainError, match="уже сохранена"):
        await collections_service.collection_apply(
            db_session, settings, saved.id, external_id="collection:10"
        )


async def test_check_collections_links_unlinked_by_title_year_and_external_id(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(collections_service, "make_http_client", lambda _settings: mock_client())
    monkeypatch.setattr(collections_service, "COLLECTION_REQUEST_DELAY", 0)
    moana = await create_entity(
        db_session,
        EntityCreate(category="cartoon", title="Моана", year=2016),
        check_duplicates=False,
    )
    _, saved_collection, _ = await collections_service.collection_apply(
        db_session, settings, moana.id, external_id="collection:10", download_media=False
    )
    # Дубль-кандидат, появившийся после сохранения коллекции: совпадение по названию и году.
    unlinked_title = await create_entity(
        db_session,
        EntityCreate(category="film", title="Моана 2", year=2024),
        check_duplicates=False,
    )
    mismatch = await create_entity(
        db_session,
        EntityCreate(category="film", title="Моана 2", year=1999),
        check_duplicates=False,
    )
    # Сохранённая коллекция без обновления из провайдера: часть известна только из source_records.
    legacy_collection = await create_entity(
        db_session,
        EntityCreate(
            category="franchise",
            title="Коллекция из кэша",
            external_ids=[ExternalIdInput(provider="tmdb", external_id="legacy:77")],
        ),
        check_duplicates=False,
    )
    db_session.add(
        SourceRecord(
            entity_id=legacy_collection.id,
            provider="tmdb",
            external_id="legacy:77",
            payload={
                "id": 77,
                "name": "Коллекция из кэша",
                "parts": [
                    {
                        "id": 555,
                        "title": "Фильм Икс",
                        "original_title": "Movie X",
                        "release_date": "2020-05-01",
                    }
                ],
            },
        )
    )
    unlinked_external = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Совсем другое имя",
            year=2020,
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:555")],
        ),
        check_duplicates=False,
    )
    await db_session.commit()

    result = await collections_service.check_collections(db_session, settings, limit=50)
    assert result["processed"] == 3
    assert result["succeeded"] == 2
    assert result["unmatched"] == 1
    assert result["failed"] == 0
    assert result["errors"] == 0
    assert result["linked_relations"] == 2
    assert result["collections_processed"] == 0
    statuses = {item["entity_id"]: item["status"] for item in result["items"]}
    assert statuses[unlinked_title.id] == "linked"
    assert statuses[unlinked_external.id] == "linked"
    assert statuses[mismatch.id] == "unmatched"
    assert result["remaining"] == 0

    collection_detail = await get_entity_detail(db_session, saved_collection.id)
    assert unlinked_title.id in _contains_ids(collection_detail.model_dump())
    legacy_detail = await get_entity_detail(db_session, legacy_collection.id)
    assert _contains_ids(legacy_detail.model_dump()) == [unlinked_external.id]
    mismatch_detail = await get_entity_detail(db_session, mismatch.id)
    assert not any(
        relation.relation_type == "contains" and relation.direction == "in"
        for relation in mismatch_detail.relations
    )

    attempts = (
        await db_session.scalars(
            select(EnrichmentAttempt).where(
                EnrichmentAttempt.scope == collections_service.COLLECTION_LINK_SCOPE
            )
        )
    ).all()
    attempts_by_entity = {row.entity_id: row for row in attempts}
    assert attempts_by_entity[unlinked_title.id].status == "matched"
    assert attempts_by_entity[unlinked_external.id].status == "matched"
    assert attempts_by_entity[mismatch.id].status == "unmatched"

    repeat = await collections_service.check_collections(db_session, settings, limit=50)
    assert repeat["processed"] == 0
    assert repeat["succeeded"] == 0
    assert repeat["remaining"] == 0
    assert repeat["collections_processed"] == 0

    retried = await collections_service.check_collections(db_session, settings, limit=50, retry_failed=True)
    assert retried["processed"] == 1
    assert retried["unmatched"] == 1
    assert retried["items"][0]["entity_id"] == mismatch.id


async def test_check_collections_skips_repeated_collection_traversal_and_retries_failed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    calls = {"collection": 0}

    def counting_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.themoviedb.org" and request.url.path == "/3/collection/10":
            calls["collection"] += 1
        return mock_handler(request)

    monkeypatch.setattr(
        collections_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(counting_handler)),
    )
    monkeypatch.setattr(collections_service, "COLLECTION_REQUEST_DELAY", 0)
    collection = await create_entity(
        db_session,
        EntityCreate(
            category="franchise",
            title="Моана. Коллекция",
            external_ids=[ExternalIdInput(provider="tmdb", external_id="collection:10")],
        ),
        check_duplicates=False,
    )
    moana = await create_entity(
        db_session,
        EntityCreate(category="cartoon", title="Моана", year=2016),
        check_duplicates=False,
    )

    first = await collections_service.check_collections(db_session, settings, limit=10)
    assert calls["collection"] == 1
    assert first["collections_processed"] == 1
    assert first["collections_related_created"] == 1
    assert first["collections_skipped"] == 0
    collection_detail = await get_entity_detail(db_session, collection.id)
    assert moana.id in _contains_ids(collection_detail.model_dump())
    traversal = await db_session.scalar(
        select(EnrichmentAttempt).where(
            EnrichmentAttempt.entity_id == collection.id,
            EnrichmentAttempt.scope == collections_service.COLLECTION_TRAVERSAL_SCOPE,
        )
    )
    assert traversal is not None and traversal.status == "matched"

    second = await collections_service.check_collections(db_session, settings, limit=10)
    assert calls["collection"] == 1
    assert second["collections_processed"] == 0
    assert second["collections_skipped"] == 1

    retry = await collections_service.check_collections(db_session, settings, limit=10, retry_failed=True)
    assert calls["collection"] == 2
    assert retry["collections_processed"] == 1

    # Ошибка обхода коллекции фиксируется и повторяется в следующем запуске.
    broken = await create_entity(
        db_session,
        EntityCreate(
            category="franchise",
            title="Сломанная коллекция",
            external_ids=[ExternalIdInput(provider="tmdb", external_id="collection:999")],
        ),
        check_duplicates=False,
    )
    broken_id = broken.id
    failed = await collections_service.check_collections(db_session, settings, limit=10)
    assert failed["collections_failed"] == 1
    assert failed["errors"] == 1
    broken_attempt = await db_session.scalar(
        select(EnrichmentAttempt).where(
            EnrichmentAttempt.entity_id == broken_id,
            EnrichmentAttempt.scope == collections_service.COLLECTION_TRAVERSAL_SCOPE,
        )
    )
    assert broken_attempt is not None and broken_attempt.status == "error"


async def test_check_collections_discovers_collections_via_cache_and_provider(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    calls = {"collection_10": 0, "movie_777": 0, "collection_77": 0}

    def discovery_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.themoviedb.org":
            if request.url.path == "/3/collection/10":
                calls["collection_10"] += 1
            elif request.url.path == "/3/movie/777":
                calls["movie_777"] += 1
                return httpx.Response(
                    200,
                    json={
                        "id": 777,
                        "title": "Новый фильм",
                        "belongs_to_collection": {
                            "id": 77,
                            "name": "Коллекция 77",
                            "poster_path": "/c77.jpg",
                        },
                    },
                )
            elif request.url.path == "/3/collection/77":
                calls["collection_77"] += 1
                return httpx.Response(
                    200,
                    json={
                        "id": 77,
                        "name": "Коллекция 77",
                        "overview": "Описание коллекции 77.",
                        "poster_path": "/c77.jpg",
                        "parts": [
                            {
                                "id": 777,
                                "title": "Новый фильм",
                                "original_title": "New Film",
                                "release_date": "2021-05-01",
                                "poster_path": None,
                            }
                        ],
                    },
                )
        return mock_handler(request)

    monkeypatch.setattr(
        collections_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(discovery_handler)),
    )
    monkeypatch.setattr(collections_service, "COLLECTION_REQUEST_DELAY", 0)
    moana = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Моана",
            year=2016,
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:1")],
        ),
        check_duplicates=False,
    )
    moana2 = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Моана 2",
            year=2024,
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:2")],
        ),
        check_duplicates=False,
    )
    new_film = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Новый фильм",
            year=2021,
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:777")],
        ),
        check_duplicates=False,
    )
    db_session.add(
        SourceRecord(
            entity_id=moana.id,
            provider="tmdb",
            external_id="movie:1",
            payload={
                "id": 1,
                "title": "Моана",
                "belongs_to_collection": {
                    "id": 10,
                    "name": "Моана. Коллекция",
                    "poster_path": "/moana-collection.jpg",
                },
            },
        )
    )
    await db_session.commit()
    snapshots: list[dict[str, Any]] = []

    async def collect_progress(snapshot: dict[str, Any]) -> None:
        snapshots.append(snapshot)

    result = await collections_service.check_collections(
        db_session, settings, limit=10, progress_callback=collect_progress
    )
    assert result["processed"] == 3
    assert result["succeeded"] == 3
    assert result["unmatched"] == 0
    assert result["failed"] == 0
    assert result["errors"] == 0
    assert result["collections_created"] == 2
    assert calls == {"collection_10": 1, "movie_777": 1, "collection_77": 1}
    assert [snapshot["processed"] for snapshot in snapshots][:2] == [0, 0]
    assert [snapshot["processed"] for snapshot in snapshots if snapshot["processed"]] == [1, 2, 3]

    collection_10 = await db_session.scalar(
        select(Entity)
        .join(ExternalId, ExternalId.entity_id == Entity.id)
        .where(ExternalId.provider == "tmdb", ExternalId.external_id == "collection:10")
    )
    collection_77 = await db_session.scalar(
        select(Entity)
        .join(ExternalId, ExternalId.entity_id == Entity.id)
        .where(ExternalId.provider == "tmdb", ExternalId.external_id == "collection:77")
    )
    assert collection_10 is not None and collection_77 is not None
    detail_10 = await get_entity_detail(db_session, collection_10.id)
    assert _contains_ids(detail_10.model_dump()) == [moana.id, moana2.id]
    detail_77 = await get_entity_detail(db_session, collection_77.id)
    assert _contains_ids(detail_77.model_dump()) == [new_film.id]
    attempts = {
        (row.entity_id, row.scope): row
        for row in (
            await db_session.scalars(
                select(EnrichmentAttempt).where(
                    EnrichmentAttempt.entity_id.in_([moana.id, moana2.id, new_film.id])
                )
            )
        ).all()
    }
    for entity_id in (moana.id, moana2.id, new_film.id):
        attempt = attempts[(entity_id, collections_service.COLLECTION_LINK_SCOPE)]
        assert attempt.status == "matched"

    repeat = await collections_service.check_collections(db_session, settings, limit=10)
    assert repeat["processed"] == 0
    assert repeat["collections_created"] == 0
    assert calls == {"collection_10": 1, "movie_777": 1, "collection_77": 1}


async def test_check_collections_rechecks_legacy_unmatched_attempts(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(collections_service, "make_http_client", lambda _settings: mock_client())
    monkeypatch.setattr(collections_service, "COLLECTION_REQUEST_DELAY", 0)
    moana = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Моана",
            year=2016,
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:1")],
        ),
        check_duplicates=False,
    )
    db_session.add(
        SourceRecord(
            entity_id=moana.id,
            provider="tmdb",
            external_id="movie:1",
            payload={
                "id": 1,
                "title": "Моана",
                "belongs_to_collection": {"id": 10, "name": "Моана. Коллекция"},
            },
        )
    )
    db_session.add(
        EnrichmentAttempt(
            entity_id=moana.id,
            scope=collections_service.COLLECTION_LINK_SCOPE,
            status="unmatched",
            provider="tmdb",
            message="Не найдено в сохранённых коллекциях",
        )
    )
    await db_session.commit()

    result = await collections_service.check_collections(db_session, settings, limit=10)
    assert result["processed"] == 1
    assert result["succeeded"] == 1
    assert result["collections_created"] == 1
    attempt = await db_session.scalar(
        select(EnrichmentAttempt).where(
            EnrichmentAttempt.entity_id == moana.id,
            EnrichmentAttempt.scope == collections_service.COLLECTION_LINK_SCOPE,
        )
    )
    assert attempt is not None and attempt.status == "matched"
    repeat = await collections_service.check_collections(db_session, settings, limit=10)
    assert repeat["processed"] == 0


async def test_check_collections_discovery_provider_failure_cooldown(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(collections_service, "COLLECTION_REQUEST_DELAY", 0)
    monkeypatch.setattr(collections_service, "PROVIDER_FAILURE_COOLDOWN", 300.0)
    monkeypatch.setattr(collections_service, "_monotonic", lambda: 1000.0)

    async def no_sleep(_delay: float) -> None:
        return None

    from dwmb.providers import base as provider_base

    monkeypatch.setattr(provider_base, "_sleep", no_sleep)
    calls: list[str] = []

    def failing_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.themoviedb.org" and request.url.path in {
            "/3/movie/601",
            "/3/movie/602",
        }:
            calls.append(request.url.path)
            raise httpx.ConnectError("")
        return httpx.Response(404, json={"status_message": "not found"})

    monkeypatch.setattr(
        collections_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)),
    )
    first = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Фильм 601",
            year=2021,
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:601")],
        ),
        check_duplicates=False,
    )
    second = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Фильм 602",
            year=2022,
            external_ids=[ExternalIdInput(provider="tmdb", external_id="movie:602")],
        ),
        check_duplicates=False,
    )

    result = await collections_service.check_collections(db_session, settings, limit=10)
    assert result["processed"] == 2
    assert result["succeeded"] == 0
    assert result["failed"] == 2
    assert result["errors"] == 2
    assert calls == ["/3/movie/601"] * 5
    statuses = {item["entity_id"]: item["status"] for item in result["items"]}
    assert statuses[first.id] == "error"
    assert statuses[second.id] == "error"
    for item in result["items"]:
        assert item["message"].startswith("tmdb: сетевая ошибка")


async def test_collections_api_search_apply_and_background_job(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(collections_service, "make_http_client", lambda _settings: mock_client())
    entity = await _create(client, category="cartoon", title="Моана", year=2016)
    entity_id = entity["id"]

    found = await client.post(
        f"/api/v1/entities/{entity_id}/collections/search",
        json={"limit": 5},
    )
    assert found.status_code == 200, found.text
    found_body = found.json()
    assert found_body["entity_id"] == entity_id
    assert found_body["query"] == "Моана"
    assert found_body["errors"] == []
    assert len(found_body["candidates"]) == 1
    candidate = found_body["candidates"][0]
    assert candidate["external_id"] == "collection:10"
    assert candidate["title"] == "Моана. Коллекция"
    assert candidate["recommended"] is True
    assert candidate["in_collection"] is False

    applied = await client.post(
        f"/api/v1/entities/{entity_id}/collections/apply",
        json={"external_id": "collection:10", "download_media": False},
    )
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["entity"]["id"] == entity_id
    collection_id = body["collection"]["id"]
    assert body["collection"]["title"] == "Моана. Коллекция"
    assert body["collection"]["template"] == "franchise"
    assert body["report"]["linked_current"] is True
    assert body["report"]["collection_created"] is True
    assert body["report"]["collection_entity_id"] == collection_id
    assert any(
        rel["relation_type"] == "contains"
        and rel["direction"] == "in"
        and rel["entity"]["id"] == collection_id
        for rel in body["entity"]["relations"]
    )
    assert _contains_ids(body["collection"]) == [
        entity_id,
        int(
            next(
                rel["entity"]["id"]
                for rel in body["collection"]["relations"]
                if rel["entity"]["title"] == "Моана 2"
            )
        ),
    ]

    bad_external = await client.post(
        f"/api/v1/entities/{entity_id}/collections/apply",
        json={"external_id": "bad"},
    )
    assert bad_external.status_code == 422
    bad_provider = await client.post(
        f"/api/v1/entities/{entity_id}/collections/apply",
        json={"provider": "other", "external_id": "collection:10"},
    )
    assert bad_provider.status_code == 400
    missing = await client.post("/api/v1/entities/999999/collections/search", json={})
    assert missing.status_code == 404

    unlinked = await _create(
        client,
        category="film",
        title="Моана 2",
        year=2024,
        force=True,
    )
    created = await client.post("/api/v1/admin/collections/check", json={"limit": 10})
    assert created.status_code == 202, created.text
    job_id = created.json()["id"]
    assert created.json()["type"] == "check_collections"
    job = await _execute_job(client, job_id)
    assert job["status"] == "succeeded", job
    result = job["result"]
    assert result["scope"] == "collections"
    assert result["succeeded"] == 1
    assert result["linked_relations"] == 1
    assert result["collections_processed"] == 0
    detail = await _detail(client, unlinked["id"])
    assert any(
        rel["relation_type"] == "contains"
        and rel["direction"] == "in"
        and rel["entity"]["id"] == collection_id
        for rel in detail["relations"]
    )


async def test_collections_web_panel_apply_settings_and_jobs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(collections_service, "make_http_client", lambda _settings: mock_client())
    entity = await _create(client, category="cartoon", title="Моана", year=2016)
    entity_id = entity["id"]
    hx = {"HX-Request": "true"}

    card = await client.get(f"/entity/{entity_id}")
    assert card.status_code == 200
    assert "Найти коллекцию" in card.text
    assert f'hx-get="/entity/{entity_id}/collections"' in card.text
    assert 'hx-target="#collections-panel"' in card.text
    assert 'id="collections-panel"' in card.text

    panel = await client.get(f"/entity/{entity_id}/collections", headers=hx)
    assert panel.status_code == 200
    assert "<!doctype" not in panel.text.lower()
    assert "Коллекции у провайдеров" in panel.text
    assert f'hx-post="/entity/{entity_id}/collections"' in panel.text
    assert 'name="query"' in panel.text
    assert "Моана" in panel.text
    page = await client.get(f"/entity/{entity_id}/collections")
    assert page.status_code == 200
    assert "<!doctype html>" in page.text.lower()

    results = await client.post(
        f"/entity/{entity_id}/collections",
        data={"query": "Моана", "limit": "5"},
        headers=hx,
    )
    assert results.status_code == 200
    assert "<!doctype" not in results.text.lower()
    assert "Моана. Коллекция" in results.text
    assert "collection:10" in results.text
    assert "Сохранить коллекцию" in results.text
    assert "рекомендуется" in results.text
    full_results = await client.post(
        f"/entity/{entity_id}/collections",
        data={"query": "Моана", "limit": "5"},
    )
    assert full_results.status_code == 200
    assert "<!doctype html>" in full_results.text.lower()
    assert "Моана. Коллекция" in full_results.text

    empty_query = await client.post(
        f"/entity/{entity_id}/collections",
        data={"query": ""},
        headers=hx,
    )
    assert empty_query.status_code == 200
    assert "Введите запрос для поиска коллекций" in empty_query.text

    applied = await client.post(
        f"/entity/{entity_id}/collections/apply",
        data={"provider": "tmdb", "external_id": "collection:10", "download_media": "1"},
        headers=hx,
    )
    assert applied.status_code == 200
    assert "Коллекция «Моана. Коллекция» сохранена" in applied.text
    assert "текущая запись входит в состав" in applied.text
    match = re.search(r'href="/entity/(\d+)"', applied.text)
    assert match
    collection_id = int(match.group(1))
    assert collection_id != entity_id
    collection_card = await client.get(f"/entity/{collection_id}")
    assert collection_card.status_code == 200
    assert "Моана. Коллекция" in collection_card.text
    assert "Моана 2" in collection_card.text
    current_card = await client.get(f"/entity/{entity_id}")
    assert "Входит в" in current_card.text

    bad = await client.post(
        f"/entity/{entity_id}/collections/apply",
        data={"provider": "tmdb", "external_id": "bad"},
        headers=hx,
    )
    assert bad.status_code == 200
    assert "alert-danger" in bad.text
    assert "collection:{id}" in bad.text
    redirected = await client.post(
        f"/entity/{entity_id}/collections/apply",
        data={"provider": "tmdb", "external_id": "collection:10"},
        follow_redirects=False,
    )
    assert redirected.status_code == 303
    assert "Коллекция «Моана. Коллекция» сохранена" in _query(redirected.headers["location"]).get(
        "notice", ""
    )
    bad_redirect = await client.post(
        f"/entity/{entity_id}/collections/apply",
        data={"provider": "tmdb", "external_id": "bad"},
        follow_redirects=False,
    )
    assert bad_redirect.status_code == 303
    assert "collection:{id}" in _query(bad_redirect.headers["location"]).get("error", "")

    missing_panel = await client.get("/entity/999999/collections", headers=hx)
    assert missing_panel.status_code == 404
    missing_page = await client.get("/entity/999999/collections")
    assert missing_page.status_code == 404

    settings_hub = await client.get("/settings")
    assert 'href="/settings/collections"' in settings_hub.text
    settings_page = await client.get("/settings/collections")
    assert settings_page.status_code == 200
    assert "Проверить связи с коллекциями (фон)" in settings_page.text
    assert 'action="/settings/collections/check"' in settings_page.text
    assert "1 сохранённых коллекций" in settings_page.text

    invalid = await client.post("/settings/collections/check", data={"limit": "0"}, follow_redirects=False)
    assert invalid.status_code == 303
    assert "от 1 до 200" in _query(invalid.headers["location"]).get("error", "")
    queued = await client.post(
        "/settings/collections/check",
        data={"limit": "25", "retry_failed": "1"},
        follow_redirects=False,
    )
    assert queued.status_code == 303
    assert "связей с коллекциями" in _query(queued.headers["location"]).get("notice", "")
    jobs = (await client.get("/api/v1/jobs?limit=10")).json()
    job_row = next(item for item in jobs if item["type"] == "check_collections")
    assert job_row["payload"] == {"limit": 25, "retry_failed": True}
    jobs_page = await client.get("/jobs")
    assert "Проверка связей с коллекциями" in jobs_page.text
