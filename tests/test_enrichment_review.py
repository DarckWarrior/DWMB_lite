from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from test_providers import _settings, mock_client

from dwmb.config import get_settings
from dwmb.schemas import EntityCreate
from dwmb.services import enrichment, enrichment_review
from dwmb.services.entities import create_entity, get_entity_detail


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _query(location: str) -> dict[str, str]:
    parsed = urlparse(location)
    return {key: values[0] for key, values in parse_qs(parsed.query).items()}


async def test_review_preview_and_merge_mode(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(enrichment_review, "make_http_client", lambda _settings: mock_client())
    entity = await create_entity(
        db_session,
        EntityCreate(
            category="film",
            title="Старое название",
            description="Старое описание.",
            year=2010,
            meta={
                "genres": ["Драма"],
                "keywords": [],
                "studio": "GONZO",
            },
            external_ids=[{"provider": "imdb", "external_id": "tt999"}],
        ),
        check_duplicates=False,
    )
    preview = await enrichment_review.build_enrichment_preview(
        db_session,
        settings,
        entity_id=entity.id,
        provider_name="tmdb",
        external_id="movie:27205",
        template="movie",
    )
    rows = {row["key"]: row for row in preview["rows"]}
    assert rows["title"]["current_text"] == "Старое название"
    assert rows["title"]["new_text"] == "Начало"
    assert rows["meta:studio"]["current_text"] == "GONZO"
    assert rows["meta:studio"]["new_text"] == "Warner Bros."
    assert rows["meta:studio"]["changed"] is True
    assert rows["meta:genres"]["current_text"] == "Драма"
    assert rows["meta:genres"]["new_text"] == "Боевик, Фантастика"
    assert "imdb: tt999" in rows["external_ids"]["current_text"]
    assert "tmdb: movie:27205" in rows["external_ids"]["new_text"]
    assert rows["relations"]["new_text"]

    current_values = {key: row["current_text"] for key, row in rows.items()}
    new_values = {key: row["new_text"] for key, row in rows.items()}
    report = await enrichment_review.apply_reviewed_enrichment(
        db_session,
        settings,
        entity_id=entity.id,
        provider_name="tmdb",
        external_id="movie:27205",
        template="movie",
        mode="merge",
        selected_fields=[
            "title",
            "titles",
            "description",
            "meta:genres",
            "meta:keywords",
            "meta:studio",
            "external_ids",
            "relations",
        ],
        current_values=current_values,
        new_values=new_values,
        download_media=False,
    )
    detail = await get_entity_detail(db_session, entity.id)
    assert detail.title == "Старое название"
    assert "Начало" in {title.title for title in detail.titles}
    assert detail.description and "Старое описание." in detail.description
    assert "Кобб" in detail.description
    assert detail.meta["genres"] == ["Драма", "Боевик", "Фантастика"]
    assert detail.meta["keywords"] == ["dreams", "heist"]
    assert detail.meta["studio"] == "GONZO, Warner Bros."
    assert {(item.provider, item.external_id) for item in detail.external_ids} == {
        ("imdb", "tt999"),
        ("imdb", "tt1375666"),
        ("tmdb", "movie:27205"),
    }
    assert report["relations_created"] == 4
    relation_types = {(rel.relation_type, rel.entity.title) for rel in detail.relations}
    assert ("directed_by", "Кристофер Нолан") in relation_types
    assert ("starring", "Леонардо ДиКаприо") in relation_types

    # Режим «Дополнить» не перезаписывает непустые поля.
    await enrichment_review.apply_reviewed_enrichment(
        db_session,
        settings,
        entity_id=entity.id,
        provider_name="tmdb",
        external_id="movie:27205",
        template="movie",
        mode="fill_empty",
        selected_fields=["title", "meta:studio"],
        current_values={"title": "Старое название", "meta:studio": "GONZO, Warner Bros."},
        new_values={"title": "Начало", "meta:studio": "Warner Bros."},
        download_media=False,
    )
    unchanged = await get_entity_detail(db_session, entity.id)
    assert unchanged.title == "Старое название"
    assert unchanged.meta["studio"] == "GONZO, Warner Bros."


async def test_enrich_page_preview_apply_and_add_source(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment_review, "make_http_client", lambda _settings: mock_client())
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    entity = await _create(
        client,
        category="film",
        title="Ручная карточка",
        description="Ручное описание.",
        year=2010,
        meta={"genres": ["Драма"], "studio": "GONZO"},
    )
    entity_id = entity["id"]
    page = await client.get(f"/entity/{entity_id}/enrich")
    assert page.status_code == 200
    assert "Дополнить из провайдера" in page.text
    assert 'name="provider"' in page.text
    assert f'action="/entity/{entity_id}/enrich/search"' in page.text

    hx = {"HX-Request": "true"}
    found = await client.post(
        f"/entity/{entity_id}/enrich/search",
        data={"query": "Начало", "provider": "tmdb", "limit": "5"},
        headers=hx,
    )
    assert found.status_code == 200, found.text
    assert "movie:27205" in found.text
    assert "Сравнить и применить" in found.text
    assert "Добавить источник" in found.text
    assert f"/entity/{entity_id}/enrich/preview" in found.text

    preview = await client.get(
        f"/entity/{entity_id}/enrich/preview",
        params={"provider": "tmdb", "external_id": "movie:27205", "template": "movie"},
    )
    assert preview.status_code == 200, preview.text
    assert "Текущее значение" in preview.text
    assert "Новое значение" in preview.text
    assert "GONZO" in preview.text
    assert "Warner Bros." in preview.text
    assert 'name="fields"' in preview.text
    assert f'action="/entity/{entity_id}/enrich/apply"' in preview.text

    applied = await client.post(
        f"/entity/{entity_id}/enrich/apply",
        data={
            "provider": "tmdb",
            "external_id": "movie:27205",
            "template": "movie",
            "mode": "merge",
            "download_media": "",
            "fields": ["meta:studio", "meta:genres", "external_ids"],
            "current__meta:studio": "GONZO",
            "new__meta:studio": "Warner Bros.",
            "current__meta:genres": "Драма",
            "new__meta:genres": "Боевик, Фантастика",
            "current__external_ids": "",
            "new__external_ids": "tmdb: movie:27205 | https://www.themoviedb.org/movie/27205",
        },
        follow_redirects=False,
    )
    assert applied.status_code == 303, applied.text
    location = applied.headers["location"]
    assert location.startswith(f"/entity/{entity_id}")
    assert "Сложить" in _query(location).get("notice", "")
    detail = (await client.get(f"/api/v1/entities/{entity_id}")).json()
    assert detail["meta"]["studio"] == "GONZO, Warner Bros."
    assert detail["meta"]["genres"] == ["Драма", "Боевик", "Фантастика"]
    assert [(item["provider"], item["external_id"]) for item in detail["external_ids"]] == [
        ("tmdb", "movie:27205")
    ]

    # «Добавить источник» дописывает только внешний ID и не меняет поля.
    source_entity = await _create(client, category="film", title="Ангелы смерти: Бесконечность")
    added = await client.post(
        "/import/add-source",
        data={
            "provider": "anilist",
            "external_id": "anilist:2205",
            "url": "https://anilist.co/anime/2205",
            "entity_ref": f"#{source_entity['id']}",
        },
        headers=hx,
    )
    assert added.status_code == 200, added.text
    assert "Источник добавлен" in added.text
    source_detail = (await client.get(f"/api/v1/entities/{source_entity['id']}")).json()
    assert source_detail["title"] == "Ангелы смерти: Бесконечность"
    assert [(item["provider"], item["external_id"]) for item in source_detail["external_ids"]] == [
        ("anilist", "anilist:2205")
    ]
    # Повторное добавление идемпотентно.
    repeated = await client.post(
        "/import/add-source",
        data={
            "provider": "anilist",
            "external_id": "anilist:2205",
            "entity_ref": f"#{source_entity['id']}",
        },
        headers=hx,
    )
    assert repeated.status_code == 200
    assert "Источник уже привязан" in repeated.text

    import_search = await client.post(
        "/import/search",
        data={"query": "Начало", "provider": "tmdb", "limit": "5"},
        headers=hx,
    )
    assert import_search.status_code == 200
    assert "Добавить источник" in import_search.text
    assert 'action="/import/add-source"' in import_search.text
