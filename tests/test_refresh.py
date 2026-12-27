from __future__ import annotations

import io
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import func, select

from dwmb.config import get_settings
from dwmb.db.models import EnrichmentAttempt, EntityRelation, ExternalId
from dwmb.db.session import get_sessionmaker
from dwmb.providers import base as provider_base
from dwmb.services import refresh as refresh_service
from dwmb.services.jobs import claim_next_job, execute_job

PNG_BYTES = io.BytesIO()
Image.new("RGB", (60, 90), (20, 120, 200)).save(PNG_BYTES, "PNG")
PNG_DATA = PNG_BYTES.getvalue()

MOVIE_DATA: dict[str, Any] = {
    "id": 777,
    "title": "Тестовый фильм",
    "original_title": "Test Movie",
    "original_language": "ja",
    "overview": "Описание тестового фильма.",
    "release_date": "2010-07-15",
    "poster_path": "/poster.jpg",
    "vote_average": 8.0,
    "vote_count": 100,
    "runtime": 95,
    "genres": [{"name": "Аниме"}],
    "keywords": {"keywords": [{"name": "test keyword"}]},
    "production_countries": [{"name": "Япония"}],
    "spoken_languages": [{"english_name": "Japanese"}],
    "production_companies": [{"name": "Test Studio"}],
    "external_ids": {"imdb_id": "tt0000777"},
    "alternative_titles": {"titles": []},
    "credits": {
        "crew": [
            {
                "id": 42,
                "name": "Тестовый Режиссёр",
                "department": "Directing",
                "job": "Director",
                "profile_path": None,
            }
        ],
        "cast": [],
    },
}


def _mock_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        if parsed.hostname == "image.tmdb.org":
            return httpx.Response(200, content=PNG_DATA, headers={"content-type": "image/png"})
        if parsed.hostname == "api.themoviedb.org" and parsed.path == "/3/search/movie":
            query = request.url.params.get("query", "")
            if query == "Спорный фильм":
                return httpx.Response(
                    200,
                    json={
                        "page": 1,
                        "results": [
                            {
                                "id": 801,
                                "title": "Спорный фильм",
                                "original_title": "Ambiguous One",
                                "release_date": "2010-01-01",
                                "poster_path": "/one.jpg",
                                "popularity": 10.0,
                            },
                            {
                                "id": 802,
                                "title": "Спорный фильм",
                                "original_title": "Ambiguous Two",
                                "release_date": "2010-01-01",
                                "poster_path": "/two.jpg",
                                "popularity": 10.0,
                            },
                        ],
                    },
                )
            if query != "Тестовый фильм":
                return httpx.Response(200, json={"page": 1, "results": []})
            return httpx.Response(
                200,
                json={
                    "page": 1,
                    "results": [
                        {
                            "id": 777,
                            "title": "Тестовый фильм",
                            "original_title": "Test Movie",
                            "release_date": "2010-07-15",
                            "poster_path": "/poster.jpg",
                            "popularity": 50.0,
                            "vote_average": 8.0,
                            "vote_count": 100,
                        }
                    ],
                },
            )
        if parsed.hostname == "api.themoviedb.org" and parsed.path == "/3/movie/777":
            return httpx.Response(200, json=MOVIE_DATA)
        if parsed.hostname == "graphql.anilist.co":
            return httpx.Response(200, json={"data": {"Page": {"media": []}}})
        return httpx.Response(404, json={"status_message": "not found"})

    return httpx.MockTransport(handler)


def _patch_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "tmdb_api_key", "test-key")
    monkeypatch.setattr(refresh_service, "REFRESH_REQUEST_DELAY", 0)
    monkeypatch.setattr(
        refresh_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=_mock_transport()),
    )


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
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


async def test_refresh_missing_posters_and_relations_via_api(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_http(monkeypatch)
    settings = get_settings()
    film = await _create(client, category="anime-film", title="Тестовый фильм", year=2010)
    unknown = await _create(client, category="anime-film", title="Неизвестный фильм", year=2000)

    posters_page = await client.get("/settings/posters")
    assert posters_page.status_code == 200
    assert "Найти и загрузить обложки (фон)" in posters_page.text
    assert 'action="/settings/posters/enrich"' in posters_page.text
    assert "2 без локальной обложки" in posters_page.text
    relations_page = await client.get("/settings/relations")
    assert relations_page.status_code == 200
    assert "Найти и обновить связи (фон)" in relations_page.text
    assert 'action="/settings/relations/enrich"' in relations_page.text
    assert "2 без связей" in relations_page.text

    created = await client.post(
        "/api/v1/admin/refresh-missing",
        json={"scope": "posters", "limit": 1},
    )
    assert created.status_code == 202, created.text
    job_id = created.json()["id"]
    job = await _execute_job(client, job_id)
    assert job["status"] == "succeeded", job
    result = job["result"]
    assert result["scope"] == "posters"
    assert result["processed"] == 1
    assert result["succeeded"] == 1
    assert result["posters_stored"] == 1
    assert result["relations_created"] >= 1
    assert result["unmatched"] == 0
    assert result["remaining"] == 1
    assert result["items"][0]["entity_id"] == film["id"]
    assert result["items"][0]["provider"] == "tmdb"
    assert result["items"][0]["external_id"] == "movie:777"

    detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    assert detail["poster_path"]
    assert detail["meta"]["genres"] == ["Аниме"]
    assert detail["meta"]["keywords"] == ["test keyword"]
    assert (settings.media_dir / detail["poster_path"]).read_bytes() == PNG_DATA
    assert any(
        item["provider"] == "tmdb" and item["external_id"] == "movie:777" for item in detail["external_ids"]
    )
    assert any(
        rel["relation_type"] == "directed_by" and rel["entity"]["title"] == "Тестовый Режиссёр"
        for rel in detail["relations"]
    )

    # Следующий запуск (relations) берёт следующую ещё не проверенную запись — неизвестный фильм.
    created_relations = await client.post(
        "/api/v1/admin/refresh-missing",
        json={"scope": "relations", "limit": 10},
    )
    assert created_relations.status_code == 202
    job = await _execute_job(client, created_relations.json()["id"])
    assert job["status"] == "succeeded", job
    rel_result = job["result"]
    assert rel_result["processed"] == 1
    assert rel_result["unmatched"] == 1
    assert rel_result["succeeded"] == 0
    assert rel_result["items"][0]["entity_id"] == unknown["id"]
    assert rel_result["remaining"] == 0
    async with get_sessionmaker()() as session:
        attempts = (
            await session.scalars(
                select(EnrichmentAttempt).where(EnrichmentAttempt.entity_id == unknown["id"])
            )
        ).all()
        assert len(attempts) == 1
        assert attempts[0].scope == "relations"
        assert attempts[0].status == "unmatched"

    # С retry_failed=true запись снова попадает в выборку.
    retry = await client.post(
        "/api/v1/admin/refresh-missing",
        json={"scope": "relations", "limit": 10, "retry_failed": True},
    )
    assert retry.status_code == 202
    retry_job = await _execute_job(client, retry.json()["id"])
    assert retry_job["status"] == "succeeded", retry_job
    assert retry_job["result"]["processed"] == 1
    assert retry_job["result"]["unmatched"] == 1


async def test_refresh_missing_tags_via_web_and_api(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_http(monkeypatch)
    film = await _create(
        client,
        category="anime-film",
        title="Тестовый фильм",
        year=2010,
        meta={"genres": ["Ручной жанр"], "keywords": []},
    )
    complete = await _create(
        client,
        category="film",
        title="Полный фильм",
        year=2010,
        meta={"genres": ["Драма"], "keywords": ["тег"]},
    )
    person = await _create(client, category="person", title="Человек без тегов")
    clip = await _create(client, category="clip", title="Клип с жанром", meta={"genres": ["Рок"]})

    hub = await client.get("/settings")
    assert 'href="/settings/tags"' in hub.text
    page = await client.get("/settings/tags")
    assert page.status_code == 200
    assert "Найти и обновить жанры и теги (фон)" in page.text
    assert 'action="/settings/tags/enrich"' in page.text
    assert "1 без жанров или ключевых слов" in page.text
    assert "1 ещё не проверялись" in page.text

    invalid = await client.post("/settings/tags/enrich", data={"limit": "0"}, follow_redirects=False)
    assert invalid.status_code == 303
    invalid_query = parse_qs(urlparse(str(invalid.headers["location"])).query)
    assert "от 1 до 200" in invalid_query.get("error", [""])[0]

    queued = await client.post("/settings/tags/enrich", data={"limit": "25"}, follow_redirects=False)
    assert queued.status_code == 303
    queued_query = parse_qs(urlparse(str(queued.headers["location"])).query)
    assert "жанров и тегов" in queued_query.get("notice", [""])[0]
    jobs = (await client.get("/api/v1/jobs?limit=10")).json()
    job_row = next(item for item in jobs if item["type"] == "refresh_missing")
    assert job_row["payload"] == {"scope": "tags", "limit": 25, "retry_failed": False}
    job = await _execute_job(client, job_row["id"])
    assert job["status"] == "succeeded", job
    result = job["result"]
    assert result["scope"] == "tags"
    assert result["total"] == 1
    assert result["processed"] == 1
    assert result["succeeded"] == 1
    assert result["tags_updated"] == 1
    assert result["remaining"] == 0
    assert result["items"][0]["entity_id"] == film["id"]
    assert result["items"][0]["tags_updated"] is True

    detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    assert detail["meta"]["genres"] == ["Ручной жанр"]
    assert detail["meta"]["keywords"] == ["test keyword"]
    assert any(item["provider"] == "tmdb" for item in detail["external_ids"])
    full_detail = (await client.get(f"/api/v1/entities/{complete['id']}")).json()
    assert full_detail["meta"] == {"genres": ["Драма"], "keywords": ["тег"]}
    person_detail = (await client.get(f"/api/v1/entities/{person['id']}")).json()
    assert person_detail["meta"] == {}
    clip_detail = (await client.get(f"/api/v1/entities/{clip['id']}")).json()
    assert clip_detail["meta"] == {"genres": ["Рок"]}
    async with get_sessionmaker()() as session:
        attempt = await session.scalar(
            select(EnrichmentAttempt).where(
                EnrichmentAttempt.entity_id == film["id"],
                EnrichmentAttempt.scope == "tags",
            )
        )
        assert attempt is not None and attempt.status == "matched"

    created = await client.post("/api/v1/admin/refresh-missing", json={"scope": "tags", "limit": 10})
    assert created.status_code == 202, created.text
    repeat_job = await _execute_job(client, created.json()["id"])
    assert repeat_job["status"] == "succeeded", repeat_job
    assert repeat_job["result"]["scope"] == "tags"
    assert repeat_job["result"]["processed"] == 0
    assert repeat_job["result"]["remaining"] == 0

    page_after = await client.get("/settings/tags")
    assert "0 без жанров или ключевых слов" in page_after.text
    assert "0 ещё не проверялись" in page_after.text


async def test_refresh_via_web_forms_and_relation_scope(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_http(monkeypatch)
    film = await _create(client, category="anime-film", title="Тестовый фильм", year=2010)
    # Загрузим обложку вручную, чтобы проверить именно обновление связей без замены постера.
    upload = await client.post(
        f"/api/v1/entities/{film['id']}/poster",
        files={"file": ("poster.png", PNG_DATA, "image/png")},
    )
    assert upload.status_code == 200
    before_detail = upload.json()
    poster_path = before_detail["media"][0]["path"]

    page = await client.get("/settings/relations")
    assert page.status_code == 200
    assert "1 без связей" in page.text
    invalid = await client.post("/settings/relations/enrich", data={"limit": "0"}, follow_redirects=False)
    assert invalid.status_code == 303
    invalid_query = parse_qs(urlparse(str(invalid.headers["location"])).query)
    assert "от 1 до 200" in invalid_query.get("error", [""])[0]

    queued = await client.post(
        "/settings/relations/enrich",
        data={"limit": "25"},
        follow_redirects=False,
    )
    assert queued.status_code == 303
    queued_query = parse_qs(urlparse(str(queued.headers["location"])).query)
    assert "поиск недостающих связей" in queued_query.get("notice", [""])[0]
    jobs = (await client.get("/api/v1/jobs?limit=10")).json()
    job_row = next(item for item in jobs if item["type"] == "refresh_missing")
    assert job_row["payload"] == {"scope": "relations", "limit": 25, "retry_failed": False}
    job = await _execute_job(client, job_row["id"])
    assert job["status"] == "succeeded", job
    result = job["result"]
    assert result["scope"] == "relations"
    assert result["processed"] == 1
    assert result["succeeded"] == 1
    assert result["relations_created"] >= 1
    assert result["posters_stored"] == 0

    detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    assert detail["poster_path"] == poster_path  # существующая обложка не заменена
    assert any(rel["relation_type"] == "directed_by" for rel in detail["relations"])
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count(EntityRelation.id))) >= 1
        assert await session.scalar(select(func.count(EnrichmentAttempt.entity_id))) == 1
        ext = await session.scalar(
            select(ExternalId).where(ExternalId.entity_id == film["id"], ExternalId.provider == "tmdb")
        )
        assert ext is not None and ext.external_id == "movie:777"


async def test_refresh_retries_provider_after_cooldown_without_duplicate_prefix(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "tmdb_api_key", "test-key")
    monkeypatch.setattr(refresh_service, "REFRESH_REQUEST_DELAY", 0)
    monkeypatch.setattr(refresh_service, "PROVIDER_FAILURE_COOLDOWN", 30.0)
    clock = {"now": 1000.0}
    monkeypatch.setattr(refresh_service, "_monotonic", lambda: clock["now"])

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(provider_base, "_sleep", no_sleep)

    state: dict[str, Any] = {"fail": True, "tmdb_calls": [], "tmdb_failures": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        if parsed.hostname == "api.themoviedb.org" and parsed.path == "/3/search/movie":
            query = request.url.params.get("query", "")
            state["tmdb_calls"].append(("search", query))
            if state["fail"]:
                state["tmdb_failures"] += 1
                raise httpx.ConnectError("")
            if query == "Третий фильм":
                return httpx.Response(
                    200,
                    json={
                        "page": 1,
                        "results": [
                            {
                                "id": 703,
                                "title": "Третий фильм",
                                "original_title": "Third Film",
                                "release_date": "2003-05-01",
                                "poster_path": None,
                                "popularity": 50.0,
                                "vote_average": 8.0,
                                "vote_count": 100,
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"page": 1, "results": []})
        if parsed.hostname == "api.themoviedb.org" and parsed.path == "/3/movie/703":
            state["tmdb_calls"].append(("fetch", "703"))
            return httpx.Response(
                200,
                json={
                    "id": 703,
                    "title": "Третий фильм",
                    "original_title": "Third Film",
                    "original_language": "ru",
                    "overview": "Описание третьего фильма.",
                    "release_date": "2003-05-01",
                    "poster_path": None,
                    "vote_average": 8.0,
                    "vote_count": 100,
                    "runtime": 90,
                    "genres": [],
                    "production_countries": [],
                    "spoken_languages": [],
                    "production_companies": [],
                    "external_ids": {},
                    "alternative_titles": {"titles": []},
                    "credits": {"crew": [], "cast": []},
                },
            )
        return httpx.Response(404, json={"status_message": "not found"})

    monkeypatch.setattr(
        refresh_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    sleep_calls = {"count": 0}

    class FakeAsyncio:
        @staticmethod
        async def sleep(_delay: float) -> None:
            sleep_calls["count"] += 1
            if sleep_calls["count"] == 1:
                clock["now"] += 5.0
                state["fail"] = False
            elif sleep_calls["count"] == 2:
                clock["now"] += 31.0

    monkeypatch.setattr(refresh_service, "asyncio", FakeAsyncio)

    first = await _create(client, category="film", title="Первый фильм", year=2001)
    second = await _create(client, category="film", title="Второй фильм", year=2002)
    third = await _create(client, category="film", title="Третий фильм", year=2003)

    created = await client.post(
        "/api/v1/admin/refresh-missing",
        json={"scope": "posters", "limit": 10},
    )
    assert created.status_code == 202, created.text
    job = await _execute_job(client, created.json()["id"])
    assert job["status"] == "succeeded", job
    result = job["result"]
    assert result["processed"] == 3
    assert result["succeeded"] == 1
    assert result["errors"] == 2
    items = {item["entity_id"]: item for item in result["items"]}
    for entity_id in (first["id"], second["id"]):
        assert items[entity_id]["status"] == "error"
        message = items[entity_id]["message"]
        assert message.startswith("tmdb: сетевая ошибка")
        assert not message.startswith("tmdb: tmdb:")
    assert items[third["id"]]["status"] == "matched"
    assert items[third["id"]]["provider"] == "tmdb"
    assert items[third["id"]]["external_id"] == "movie:703"
    assert state["tmdb_failures"] == 5
    queries = [value for kind, value in state["tmdb_calls"] if kind == "search"]
    assert queries == ["Первый фильм"] * 5 + ["Третий фильм"]
    assert ("fetch", "703") in state["tmdb_calls"]


async def test_refresh_missing_skips_ambiguous_candidates(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_http(monkeypatch)
    film = await _create(client, category="anime-film", title="Спорный фильм", year=2010)
    created = await client.post(
        "/api/v1/admin/refresh-missing",
        json={"scope": "posters", "limit": 10},
    )
    assert created.status_code == 202
    job = await _execute_job(client, created.json()["id"])
    assert job["status"] == "succeeded", job
    result = job["result"]
    assert result["processed"] == 1
    assert result["succeeded"] == 0
    assert result["ambiguous"] == 1
    assert result["posters_stored"] == 0
    assert result["unmatched"] == 0
    detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    assert detail["media"] == []
    assert detail["relations"] == []
    assert detail["external_ids"] == []
    async with get_sessionmaker()() as session:
        attempt = await session.scalar(
            select(EnrichmentAttempt).where(
                EnrichmentAttempt.entity_id == film["id"],
                EnrichmentAttempt.scope == "posters",
            )
        )
        assert attempt is not None and attempt.status == "ambiguous"
