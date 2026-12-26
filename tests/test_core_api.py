from __future__ import annotations

from httpx import AsyncClient


async def test_health(client: AsyncClient) -> None:
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_default_categories_and_lists(client: AsyncClient) -> None:
    categories = (await client.get("/api/v1/categories")).json()
    slugs = {c["slug"] for c in categories}
    assert {
        "film",
        "series",
        "cartoon",
        "cartoon-series",
        "anime-film",
        "anime-series",
        "clip",
        "amv",
        "cartoon-clip",
        "book",
        "audiobook",
        "artist",
        "album",
        "song",
    } <= slugs
    by_slug = {c["slug"]: c for c in categories}
    assert by_slug["clip"]["name"] == "Видео-Клип"
    assert by_slug["amv"]["name"] == "AMV"
    assert by_slug["cartoon-clip"]["name"] == "Мульт-Клип"
    lists = (await client.get("/api/v1/lists")).json()
    assert len([item for item in lists if item["is_system"]]) == 9
    assert {item["system_code"] for item in lists} >= {"planned", "completed", "collection"}


async def test_create_entity_dedup_and_detail(client: AsyncClient) -> None:
    payload = {
        "category": "film",
        "title": "Начало",
        "year": 2010,
        "description": "Фильм о снах.",
        "meta": {"genres": ["Фантастика", "Триллер"], "runtime_minutes": 148},
        "titles": [{"title": "Inception", "language_code": "en", "title_type": "original"}],
        "external_ids": [{"provider": "tmdb", "external_id": "27205"}],
    }
    created = await client.post("/api/v1/entities", json=payload)
    assert created.status_code == 201, created.text
    entity = created.json()
    assert entity["title"] == "Начало"
    assert {t["title"] for t in entity["titles"]} == {"Начало", "Inception"}
    assert entity["template"] == "movie"

    duplicate = await client.post(
        "/api/v1/entities", json={"category": "film", "title": "inception", "year": 2010}
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "possible_duplicate"

    forced = await client.post(
        "/api/v1/entities", json={"category": "film", "title": "Начало", "year": 2010, "force": True}
    )
    assert forced.status_code == 201

    check = await client.post(
        "/api/v1/dedup/check",
        json={"category": "film", "title": "Inception", "year": 2010, "titles": ["Начало"]},
    )
    assert check.status_code == 200
    assert check.json()["candidates"]


async def test_anime_not_in_film_search(client: AsyncClient) -> None:
    await client.post("/api/v1/entities", json={"category": "film", "title": "Обычный фильм"})
    await client.post("/api/v1/entities", json={"category": "anime-film", "title": "Аниме фильм"})
    film_results = (await client.get("/api/v1/search", params={"q": "фильм", "category": "film"})).json()
    assert [item["title"] for item in film_results["items"]] == ["Обычный фильм"]
    anime_results = (
        await client.get("/api/v1/search", params={"q": "фильм", "category": "anime-film"})
    ).json()
    assert [item["title"] for item in anime_results["items"]] == ["Аниме фильм"]
    video_results = (await client.get("/api/v1/search", params={"q": "фильм", "section": "video"})).json()
    assert video_results["total"] == 2
