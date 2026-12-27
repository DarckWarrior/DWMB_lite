from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

from httpx import AsyncClient

AUTO_CODES = (
    "missing-poster",
    "missing-relations",
    "missing-external-ids",
    "missing-genres",
    "missing-description",
    "missing-reviews",
    "missing-lists",
)


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    payload.setdefault("force", True)
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _add_relation(client: AsyncClient, from_id: int, to_id: int) -> None:
    response = await client.post(
        f"/api/v1/entities/{from_id}/relations",
        json={"relation_type": "related_to", "to_entity_id": to_id},
    )
    assert response.status_code == 200, response.text


async def _add_review(client: AsyncClient, entity_id: int) -> None:
    response = await client.post(
        f"/api/v1/entities/{entity_id}/reviews",
        json={"body": "Рецензия", "source": "local"},
    )
    assert response.status_code == 201, response.text


async def _build_incomplete_fixture(client: AsyncClient) -> dict[str, int]:
    full = await _create(
        client,
        category="film",
        title="Полная карточка",
        year=2020,
        description="Описание",
        poster_url="https://example.invalid/poster.jpg",
        meta={"genres": ["Драма"], "keywords": ["тест"]},
        external_ids=[{"provider": "tmdb", "external_id": "movie:9001"}],
    )
    full2 = await _create(
        client,
        category="film",
        title="Вторая полная карточка",
        year=2021,
        description="Описание",
        poster_url="https://example.invalid/poster2.jpg",
        meta={"genres": ["Комедия"], "keywords": ["тест"]},
        external_ids=[{"provider": "tmdb", "external_id": "movie:9002"}],
    )
    base: dict[str, Any] = {
        "category": "film",
        "year": 2022,
        "description": "Описание",
        "poster_url": "https://example.invalid/poster.jpg",
        "meta": {"genres": ["Драма"], "keywords": ["тест"]},
    }

    async def create_missing(kind: str, *, ext_id: str, **overrides: Any) -> dict[str, Any]:
        payload = {**base, **overrides, "title": f"Без: {kind}"}
        if ext_id:
            payload["external_ids"] = [{"provider": "tmdb", "external_id": ext_id}]
        return await _create(client, **payload)

    no_poster = await create_missing(
        "обложки",
        ext_id="movie:9010",
        poster_url=None,
        description="Описание",
        meta={"genres": ["Драма"], "keywords": ["тест"]},
    )
    no_relations = await create_missing(
        "связей",
        ext_id="movie:9011",
        poster_url="https://example.invalid/poster.jpg",
    )
    no_external = await create_missing(
        "ID",
        ext_id="",
        poster_url="https://example.invalid/poster.jpg",
    )
    no_genres = await create_missing(
        "жанров",
        ext_id="movie:9013",
        poster_url="https://example.invalid/poster.jpg",
        meta={},
    )
    no_description = await create_missing(
        "описания",
        ext_id="movie:9014",
        poster_url="https://example.invalid/poster.jpg",
        description=None,
    )
    no_reviews = await create_missing(
        "рецензий",
        ext_id="movie:9015",
        poster_url="https://example.invalid/poster.jpg",
    )
    no_lists = await create_missing(
        "списков",
        ext_id="movie:9016",
        poster_url="https://example.invalid/poster.jpg",
    )
    entities = {
        "full": full["id"],
        "full2": full2["id"],
        "no_poster": no_poster["id"],
        "no_relations": no_relations["id"],
        "no_external": no_external["id"],
        "no_genres": no_genres["id"],
        "no_description": no_description["id"],
        "no_reviews": no_reviews["id"],
        "no_lists": no_lists["id"],
    }
    # Полные карточки связаны друг с другом; все неполные, кроме «без связей», — с первой полной.
    await _add_relation(client, full["id"], full2["id"])
    for key, eid in entities.items():
        if key not in {"full", "full2", "no_relations"}:
            await _add_relation(client, eid, full["id"])
    # Рецензии есть у всех, кроме «без рецензий».
    for key, eid in entities.items():
        if key != "no_reviews":
            await _add_review(client, eid)
    # Членство в списке есть у всех, кроме «без списков».
    lists = (await client.get("/api/v1/lists")).json()
    planned = next(item for item in lists if item["system_code"] == "planned")
    member_ids = [eid for key, eid in entities.items() if key != "no_lists"]
    bulk = await client.post(f"/api/v1/lists/{planned['id']}/items/bulk", json={"entity_ids": member_ids})
    assert bulk.status_code == 200, bulk.text
    return entities


async def test_auto_lists_counts_search_stats_and_lock(client: AsyncClient) -> None:
    entities = await _build_incomplete_fixture(client)

    lists = (await client.get("/api/v1/lists")).json()
    auto_lists = {item["system_code"]: item for item in lists if item.get("is_auto")}
    assert set(auto_lists) == set(AUTO_CODES)
    assert all(item["is_system"] for item in auto_lists.values())
    assert len([item for item in lists if item["is_system"] and not item["is_auto"]]) == 9
    expected_by_code = {
        "missing-poster": entities["no_poster"],
        "missing-relations": entities["no_relations"],
        "missing-external-ids": entities["no_external"],
        "missing-genres": entities["no_genres"],
        "missing-description": entities["no_description"],
        "missing-reviews": entities["no_reviews"],
        "missing-lists": entities["no_lists"],
    }
    for code, target_id in expected_by_code.items():
        auto = auto_lists[code]
        assert auto["entity_count"] == 1, (code, auto)
        # API списка возвращает вычисленные элементы.
        detail = (await client.get(f"/api/v1/lists/{code}")).json()
        assert detail["is_auto"] is True
        assert detail["entity_count"] == 1
        assert [item["entity_id"] for item in detail["items"]] == [target_id]
        assert detail["items"][0]["entity"]["title"].startswith("Без:")
        # Поиск по списку поддерживает и slug, и id автосписка.
        by_slug = await client.get("/api/v1/search", params={"list": code})
        assert by_slug.status_code == 200, by_slug.text
        assert [item["id"] for item in by_slug.json()["items"]] == [target_id]
        by_id = await client.get("/api/v1/search", params={"list_id": auto["id"]})
        assert by_id.status_code == 200, by_id.text
        assert [item["id"] for item in by_id.json()["items"]] == [target_id]

    # Полные сущности не попадают в автосписки, настройки/счётчики доступны в статистике.
    stats = (await client.get("/api/v1/stats")).json()
    incomplete = {item["code"]: item for item in stats["incomplete"]}
    assert set(incomplete) == set(AUTO_CODES)
    for code in expected_by_code:
        item = incomplete[code]
        assert item["count"] == 1
        assert item["list_id"] == auto_lists[code]["id"]
        assert item["list_slug"] == code
        assert item["search_url"] == f"/search?list={code}"
        assert item["label"]
    assert all(item["system_code"] not in AUTO_CODES for item in stats["by_list"])
    # Все 7 автосписков не содержат полных карточек.
    for code in AUTO_CODES:
        search = await client.get("/api/v1/search", params={"list": code})
        ids = {item["id"] for item in search.json()["items"]}
        assert entities["full"] not in ids and entities["full2"] not in ids

    # Автосписки заблокированы для изменений через API.
    auto_id = auto_lists["missing-poster"]["id"]
    add = await client.post(f"/api/v1/lists/{auto_id}/items", json={"entity_id": entities["full"]})
    assert add.status_code == 409
    assert "Автосписок" in add.json()["detail"]
    bulk = await client.post(f"/api/v1/lists/{auto_id}/items/bulk", json={"entity_ids": [entities["full"]]})
    assert bulk.status_code == 409
    patch_list = await client.patch(f"/api/v1/lists/{auto_id}", json={"name": "Другое имя"})
    assert patch_list.status_code == 409
    delete_list = await client.delete(f"/api/v1/lists/{auto_id}")
    assert delete_list.status_code == 409
    patch_item = await client.patch(
        f"/api/v1/lists/{auto_id}/items/{entities['no_poster']}", json={"to_download": True}
    )
    assert patch_item.status_code == 409
    delete_item = await client.delete(f"/api/v1/lists/{auto_id}/items/{entities['no_poster']}")
    assert delete_item.status_code == 409

    # Изменение состояния сущности сразу пересчитывает автосписок.
    filled = await client.patch(
        f"/api/v1/entities/{entities['no_description']}", json={"description": "Появилось описание"}
    )
    assert filled.status_code == 200, filled.text
    updated_auto = (await client.get("/api/v1/lists")).json()
    updated_missing = next(item for item in updated_auto if item["system_code"] == "missing-description")
    assert updated_missing["entity_count"] == 0
    updated_stats = (await client.get("/api/v1/stats")).json()
    updated_incomplete = {item["code"]: item for item in updated_stats["incomplete"]}
    assert updated_incomplete["missing-description"]["count"] == 0
    empty_search = await client.get("/api/v1/search", params={"list": "missing-description"})
    assert empty_search.json()["total"] == 0


async def test_auto_lists_web_pages_filters_and_readonly(client: AsyncClient) -> None:
    entities = await _build_incomplete_fixture(client)

    lists_page = await client.get("/lists")
    assert lists_page.status_code == 200
    assert "Автосписки" in lists_page.text
    for code in AUTO_CODES:
        assert f'href="/lists/{code}"' in lists_page.text
    assert "Без обложек" in lists_page.text
    assert "Без привязки к ID" in lists_page.text

    detail_page = await client.get("/lists/missing-poster")
    assert detail_page.status_code == 200
    assert "Автосписок формируется автоматически" in detail_page.text
    assert "Без: обложки" in detail_page.text
    assert "Полная карточка" not in detail_page.text
    assert "Добавить сущность" not in detail_page.text
    assert 'method="post" action="/lists/' not in detail_page.text
    assert "автосписок" in detail_page.text
    assert "Открыть в поиске" in detail_page.text

    # Фильтр внутри автосписка и сортировка работают без изменения состава.
    filtered = await client.get("/lists/missing-poster", params={"title": "обложки"})
    assert "Без: обложки" in filtered.text
    filtered_out = await client.get("/lists/missing-poster", params={"title": "нет такой"})
    assert "По выбранным условиям ничего не найдено." in filtered_out.text
    sorted_page = await client.get("/lists/missing-poster", params={"sort": "title_desc"})
    assert "Без: обложки" in sorted_page.text
    # Ссылка «в поиске».
    search_page = await client.get("/search", params={"list": "missing-poster"})
    assert search_page.status_code == 200
    assert "Без: обложки" in search_page.text
    assert "Полная карточка" not in search_page.text
    assert '<option value="missing-poster"' in search_page.text
    # HTMX-партиал автосписка — только для чтения.
    hx = await client.get(
        "/lists/missing-poster", params={"title": "обложки"}, headers={"HX-Request": "true"}
    )
    assert hx.status_code == 200
    assert "Без: обложки" in hx.text
    assert 'method="post" action="/lists/' not in hx.text

    stats_page = await client.get("/stats")
    assert stats_page.status_code == 200
    assert "Не полностью заполненные сущности" in stats_page.text
    assert 'href="/search?section=video"' in stats_page.text
    assert 'href="/lists/missing-poster"' in stats_page.text
    assert 'href="/search?list=missing-poster"' in stats_page.text
    assert (
        stats_page.text.index("Популярные жанры")
        < stats_page.text.index("Не полностью заполненные сущности")
        < stats_page.text.index("По годам")
        < stats_page.text.index("Недавно добавленные")
    )
    for label in (
        "Без обложек",
        "Без связей",
        "Без привязки к ID",
        "Без жанров и тегов",
        "Без описаний",
        "Без рецензий",
        "Без списков",
    ):
        assert label in stats_page.text

    # Веб-формы изменения автосписка отклоняются.
    auto_lists = (await client.get("/api/v1/lists")).json()
    auto_id = next(item["id"] for item in auto_lists if item["system_code"] == "missing-poster")
    add_form = await client.post(
        f"/lists/{auto_id}/items",
        data={"next": "/lists/missing-poster", "entity_ref": f"#{entities['full']}"},
        follow_redirects=False,
    )
    assert add_form.status_code == 303
    location = urlparse(add_form.headers["location"])
    assert "Автосписок" in parse_qs(location.query).get("error", [""])[0]
    rename = await client.post(
        f"/lists/{auto_id}/update",
        data={"name": "Новое имя", "description": ""},
        follow_redirects=False,
    )
    assert rename.status_code == 303
    assert "Автосписок" in parse_qs(urlparse(rename.headers["location"]).query).get("error", [""])[0]
    delete = await client.post(f"/lists/{auto_id}/delete", follow_redirects=False)
    assert delete.status_code == 303
    assert "Автосписок" in parse_qs(urlparse(delete.headers["location"]).query).get("error", [""])[0]
    remove = await client.post(
        f"/lists/{auto_id}/items/{entities['no_poster']}/remove",
        data={"next": "/lists/missing-poster"},
        follow_redirects=False,
    )
    assert remove.status_code == 303
    assert "Автосписок" in parse_qs(urlparse(remove.headers["location"]).query).get("error", [""])[0]

    # Форма добавления в карточке не предлагает автосписки.
    card = await client.get(f"/entity/{entities['no_lists']}")
    assert card.status_code == 200
    assert "missing-poster" not in card.text
