from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from test_providers import _settings, mock_client

from dwmb.config import get_settings
from dwmb.db.session import get_sessionmaker
from dwmb.schemas import EntityCreate, RelationCreate
from dwmb.services import enrichment
from dwmb.services.entities import add_relation, create_entity, get_entity_detail
from dwmb.services.jobs import claim_next_job, execute_job


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _rel(client: AsyncClient, from_id: int, **payload: Any) -> Any:
    return await client.post(f"/api/v1/entities/{from_id}/relations", json=payload)


async def test_season_categories_and_relations(client: AsyncClient) -> None:
    categories = {item["slug"]: item for item in (await client.get("/api/v1/categories")).json()}
    season_category = categories["season"]
    anime_season_category = categories["anime-season"]
    assert season_category["name"] == "Сезон"
    assert season_category["template"] == "season"
    assert season_category["section"] == "video"
    assert season_category["is_system"] is True
    assert anime_season_category["name"] == "Сезон аниме"
    assert anime_season_category["template"] == "season"

    relation_types = {item["code"]: item for item in (await client.get("/api/v1/relation-types")).json()}
    contains_pairs = relation_types["contains"]["allowed_pairs"]
    assert ["series", "season"] in contains_pairs
    assert ["season", "episode"] in contains_pairs
    assert ["series", "episode"] in contains_pairs
    assert "season" in relation_types["starring"]["allowed_from"]
    assert "season" in relation_types["directed_by"]["allowed_from"]
    assert "season" in relation_types["written_by"]["allowed_from"]

    series = await _create(client, category="anime-series", title="Сериал")
    season = await _create(
        client,
        category="anime-season",
        title="Сезон 1",
        meta={"season_number": 1, "episodes_count": 1},
    )
    episode = await _create(client, category="episode", title="Пилот")
    person = await _create(client, category="person", title="Режиссёр")
    collection = await _create(client, category="franchise", title="Коллекция")

    series_season = await _rel(
        client,
        series["id"],
        relation_type="contains",
        to_entity_id=season["id"],
        position=1,
        attributes={"season_number": 1},
    )
    assert series_season.status_code == 200, series_season.text
    season_episode = await _rel(
        client,
        season["id"],
        relation_type="contains",
        to_entity_id=episode["id"],
        position=1,
        attributes={"season_number": 1, "episode_number": 1},
    )
    assert season_episode.status_code == 200, season_episode.text
    for relation_type in ("directed_by", "written_by", "starring"):
        response = await _rel(
            client,
            season["id"],
            relation_type=relation_type,
            to_entity_id=person["id"],
            attributes={"character": "Герой"} if relation_type == "starring" else {},
        )
        assert response.status_code == 200, response.text

    # Сезоны не входят в состав коллекций.
    rejected = await _rel(
        client,
        collection["id"],
        relation_type="contains",
        to_entity_id=season["id"],
        position=1,
    )
    assert rejected.status_code == 422

    # Прямая связь series → episode сохранена для обратной совместимости.
    direct_episode = await _create(client, category="episode", title="Ручной эпизод")
    direct = await _rel(
        client,
        series["id"],
        relation_type="contains",
        to_entity_id=direct_episode["id"],
        position=1001,
        attributes={"season_number": 1, "episode_number": 2},
    )
    assert direct.status_code == 200, direct.text

    season_detail = (await client.get(f"/api/v1/entities/{season['id']}")).json()
    assert season_detail["template"] == "season"
    assert season_detail["category"]["slug"] == "anime-season"
    relation_types_on_season = {
        (rel["relation_type"], rel["entity"]["id"]) for rel in season_detail["relations"]
    }
    assert ("contains", episode["id"]) in relation_types_on_season
    assert ("directed_by", person["id"]) in relation_types_on_season
    assert ("written_by", person["id"]) in relation_types_on_season
    assert ("starring", person["id"]) in relation_types_on_season


async def test_web_season_card_and_series_seasons(client: AsyncClient) -> None:
    series = await _create(client, category="anime-series", title="Сериал с сезоном")
    season = await _create(
        client,
        category="anime-season",
        title="Сезон 1",
        meta={"season_number": 1, "episodes_count": 1},
    )
    episode = await _create(client, category="episode", title="Пилот")
    person = await _create(client, category="person", title="Режиссёр сезона")
    assert (
        await _rel(
            client,
            series["id"],
            relation_type="contains",
            to_entity_id=season["id"],
            position=1,
            attributes={"season_number": 1},
        )
    ).status_code == 200
    assert (
        await _rel(
            client,
            season["id"],
            relation_type="contains",
            to_entity_id=episode["id"],
            position=1,
            attributes={"season_number": 1, "episode_number": 1},
        )
    ).status_code == 200
    assert (
        await _rel(
            client,
            season["id"],
            relation_type="directed_by",
            to_entity_id=person["id"],
        )
    ).status_code == 200

    series_page = await client.get(f"/entity/{series['id']}")
    assert series_page.status_code == 200
    assert f'href="/entity/{season["id"]}"' in series_page.text
    assert "season-spoiler" in series_page.text
    assert "Сезон 1" in series_page.text
    assert "Пилот" in series_page.text
    assert "1x01" in series_page.text
    assert "Загрузить сезоны из TMDB" in series_page.text
    assert f'action="/entity/{series["id"]}/seasons"' in series_page.text
    assert "Загрузить эпизоды из TMDB" in series_page.text
    assert f'action="/entity/{series["id"]}/episodes"' in series_page.text

    season_page = await client.get(f"/entity/{season['id']}")
    assert season_page.status_code == 200
    assert "Сериал с сезоном" in season_page.text
    assert "Пилот" in season_page.text
    assert "1x01" in season_page.text
    assert f'action="/entity/{season["id"]}/episodes"' in season_page.text
    assert "Снят режиссёром" in season_page.text


async def test_entity_breadcrumbs_for_series_season_and_episode(client: AsyncClient) -> None:
    series = await _create(client, category="anime-series", title="Сериал-цепочка")
    season = await _create(
        client,
        category="anime-season",
        title="Сезон 1",
        meta={"season_number": 1},
    )
    episode = await _create(
        client,
        category="episode",
        title="Пилот",
        meta={"season_number": 1, "episode_number": 1},
    )
    film = await _create(client, category="film", title="Отдельный фильм")
    assert (
        await _rel(
            client,
            series["id"],
            relation_type="contains",
            to_entity_id=season["id"],
            position=1,
            attributes={"season_number": 1},
        )
    ).status_code == 200
    assert (
        await _rel(
            client,
            season["id"],
            relation_type="contains",
            to_entity_id=episode["id"],
            position=1,
            attributes={"season_number": 1, "episode_number": 1},
        )
    ).status_code == 200

    series_html = (await client.get(f"/entity/{series['id']}")).text
    assert 'class="entity-breadcrumbs"' in series_html
    assert 'class="entity-breadcrumbs-back"' in series_html
    assert 'href="/search?section=video"' in series_html
    assert 'href="/search?group=anime-series"' in series_html
    assert "Фильмы и клипы" in series_html
    assert "Аниме-сериалы" in series_html
    assert '<span class="entity-breadcrumbs-current" aria-current="page">Сериал-цепочка</span>' in series_html

    season_html = (await client.get(f"/entity/{season['id']}")).text
    assert f'href="/entity/{series["id"]}"' in season_html
    assert 'href="/search?section=video"' in season_html
    assert 'href="/search?group=anime-series"' in season_html
    assert '<span class="entity-breadcrumbs-current" aria-current="page">Сезон 1</span>' in season_html
    assert '<span class="entity-breadcrumbs-current" aria-current="page">Сезон</span>' not in season_html

    episode_html = (await client.get(f"/entity/{episode['id']}")).text
    assert f'href="/entity/{series["id"]}"' in episode_html
    assert f'href="/entity/{season["id"]}"' in episode_html
    assert 'href="/search?group=anime-series"' in episode_html
    assert '<span class="entity-breadcrumbs-current" aria-current="page">1x01 · Пилот</span>' in episode_html

    film_html = (await client.get(f"/entity/{film['id']}")).text
    assert 'href="/search?section=video"' in film_html
    assert 'href="/search?group=films"' in film_html
    assert "Фильмы" in film_html
    assert '<span class="entity-breadcrumbs-current" aria-current="page">Отдельный фильм</span>' in film_html


async def test_rescan_season_category_finds_tmdb_seasons(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    categories = {item["slug"]: item for item in (await client.get("/api/v1/categories")).json()}
    assert categories["anime-season"]["template"] == "season"
    entity = await _create(client, category="anime-series", title="Во все тяжкие 2", year=2009)
    response = await client.post(
        f"/api/v1/entities/{entity['id']}/rescan/search",
        json={
            "query": "Во все тяжкие 2",
            "category": "anime-season",
            "provider": "tmdb",
            "limit": 5,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["errors"] == []
    assert [candidate["external_id"] for candidate in data["candidates"]] == [
        "season:1396:2",
        "season:1396:1",
    ]
    assert all(candidate["template"] == "season" for candidate in data["candidates"])
    top = data["candidates"][0]
    assert top["title"] == "Во все тяжкие — Сезон 2"
    assert top["source_url"] == "https://www.themoviedb.org/tv/1396/season/2"
    assert top["match_status"] == "new"
    assert top["recommended"] is True


async def test_tmdb_season_apply_credits_and_replace_preserves_episodes(
    db_session: AsyncSession,
) -> None:
    settings = _settings()
    async with mock_client() as client:
        season, report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="tmdb",
            external_id="season:1396:1",
            category="anime-season",
            client=client,
        )
    assert report["action"] == "created"
    detail = await get_entity_detail(db_session, season.id)
    assert detail.template == "season"
    assert detail.category.slug == "anime-season"
    assert detail.title == "Сезон 1"
    assert detail.description == "Первый сезон."
    assert detail.meta["season_number"] == 1
    assert detail.meta["episodes_count"] == 2
    assert {(item.provider, item.external_id) for item in detail.external_ids} == {("tmdb", "season:1396:1")}
    relations = {(rel.relation_type, rel.entity.title) for rel in detail.relations}
    assert ("written_by", "Винс Гиллиган") in relations
    assert ("starring", "Брайан Крэнстон") in relations
    parent_relations = [
        rel
        for rel in detail.relations
        if rel.relation_type == "contains" and rel.direction == "in" and rel.entity.template == "series"
    ]
    assert len(parent_relations) == 1
    assert parent_relations[0].entity.title == "Во все тяжкие"
    assert parent_relations[0].attributes == {"season_number": 1}
    parent_detail = await get_entity_detail(db_session, parent_relations[0].entity.id)
    assert parent_detail.template == "series"
    assert parent_detail.description and "наркобароном" in parent_detail.description
    assert parent_detail.meta["seasons_count"] == 5
    assert {(item.provider, item.external_id) for item in parent_detail.external_ids} == {
        ("tmdb", "tv:1396"),
        ("imdb", "tt0903747"),
    }
    assert report["parent_series_created"] is True
    assert report["parent_series_link_created"] is True

    episode = await create_entity(
        db_session,
        EntityCreate(category="episode", title="Пилот сезона"),
        check_duplicates=False,
    )
    await add_relation(
        db_session,
        season.id,
        RelationCreate(
            relation_type="contains",
            to_entity_id=episode.id,
            position=1,
            attributes={"season_number": 1, "episode_number": 1},
        ),
    )
    async with mock_client() as client:
        _, replace_report = await enrichment.apply_provider_item(
            db_session,
            settings,
            provider_name="tmdb",
            external_id="season:1396:1",
            entity_id=season.id,
            mode="replace",
            client=client,
        )
    assert replace_report["action"] == "updated"
    replaced = await get_entity_detail(db_session, season.id)
    contained = [
        rel for rel in replaced.relations if rel.relation_type == "contains" and rel.entity.id == episode.id
    ]
    assert len(contained) == 1
    assert contained[0].attributes == {"season_number": 1, "episode_number": 1}
    assert replace_report["parent_series_id"] == report["parent_series_id"]
    assert replace_report["parent_series_created"] is False
    assert replace_report["parent_series_link_created"] is False


async def test_season_load_episodes_auto_creates_parent_series(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    season = await _create(
        client,
        category="anime-season",
        title="Сезон 1",
        meta={"season_number": 1},
        external_ids=[
            {
                "provider": "tmdb",
                "external_id": "season:1396:1",
                "url": "https://www.themoviedb.org/tv/1396/season/1",
            }
        ],
    )
    loaded = await client.post("/api/v1/providers/load-episodes", json={"entity_id": season["id"]})
    assert loaded.status_code == 200, loaded.text
    result = loaded.json()
    assert result["created"] == 2
    assert result["seasons"] == [1]
    assert result["parent_series_id"] is not None
    season_detail = (await client.get(f"/api/v1/entities/{season['id']}")).json()
    parent_edges = [
        rel
        for rel in season_detail["relations"]
        if rel["relation_type"] == "contains" and rel["direction"] == "in"
    ]
    assert len(parent_edges) == 1
    assert parent_edges[0]["entity"]["template"] == "series"
    assert parent_edges[0]["entity"]["title"] == "Во все тяжкие"
    assert parent_edges[0]["attributes"] == {"season_number": 1}
    episode_edges = [
        rel
        for rel in season_detail["relations"]
        if rel["relation_type"] == "contains" and rel["direction"] == "out"
    ]
    assert sorted(rel["entity"]["title"] for rel in episode_edges) == ["Кот в мешке", "Пилот"]


async def test_load_seasons_creates_season_entities_without_episodes(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    series_resp = await client.post(
        "/api/v1/providers/apply",
        json={"provider": "tmdb", "external_id": "tv:1396", "category": "series"},
    )
    assert series_resp.status_code == 200, series_resp.text
    series_id = series_resp.json()["entity"]["id"]
    loaded = await client.post(
        "/api/v1/providers/load-seasons",
        json={"entity_id": series_id, "season_numbers": [1]},
    )
    assert loaded.status_code == 200, loaded.text
    result = loaded.json()
    assert result["seasons"] == [1]
    assert result["seasons_created"] == 1
    assert result["seasons_existing"] == 0
    assert len(result["items"]) == 1
    season_id = result["items"][0]["id"]
    series_detail = (await client.get(f"/api/v1/entities/{series_id}")).json()
    season_edges = [
        rel
        for rel in series_detail["relations"]
        if rel["relation_type"] == "contains" and rel["direction"] == "out"
    ]
    assert len(season_edges) == 1
    assert season_edges[0]["entity"]["id"] == season_id
    assert season_edges[0]["attributes"] == {"season_number": 1}
    season_detail = (await client.get(f"/api/v1/entities/{season_id}")).json()
    assert season_detail["template"] == "season"
    assert season_detail["description"] == "Первый сезон."
    assert any(
        item["provider"] == "tmdb" and item["external_id"] == "season:1396:1"
        for item in season_detail["external_ids"]
    )
    season_relations = {(rel["relation_type"], rel["entity"]["title"]) for rel in season_detail["relations"]}
    assert ("written_by", "Винс Гиллиган") in season_relations
    assert not any(
        rel["relation_type"] == "contains" and rel["direction"] == "out" for rel in season_detail["relations"]
    )

    repeat = await client.post(
        "/api/v1/providers/load-seasons",
        json={"entity_id": series_id, "season_numbers": [1]},
    )
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["seasons_created"] == 0
    assert repeat.json()["seasons_existing"] == 1

    async_resp = await client.post(
        "/api/v1/providers/load-seasons/async",
        json={"entity_id": series_id, "season_numbers": [1]},
    )
    assert async_resp.status_code == 202, async_resp.text
    job = async_resp.json()
    assert job["type"] == "load_seasons"
    async with get_sessionmaker()() as worker_session:
        claimed = await claim_next_job(worker_session)
        assert claimed is not None and claimed.id == job["id"]
        finished = await execute_job(worker_session, settings, job["id"])
    assert finished.status == "succeeded", finished.error
    assert finished.result and finished.result["seasons_existing"] == 1
