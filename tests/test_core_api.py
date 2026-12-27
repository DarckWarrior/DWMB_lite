from __future__ import annotations

import json

from httpx import AsyncClient


async def test_health(client: AsyncClient) -> None:
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["version"] == "1.0"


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
    assert len([item for item in lists if item["is_system"] and not item["is_auto"]]) == 9
    assert {
        "missing-poster",
        "missing-relations",
        "missing-external-ids",
        "missing-genres",
        "missing-description",
        "missing-reviews",
        "missing-lists",
    } <= {item["system_code"] for item in lists if item["is_auto"]}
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


async def test_database_export_import_and_validation(client: AsyncClient) -> None:
    film = (
        await client.post(
            "/api/v1/entities",
            json={
                "category": "film",
                "title": "Начало",
                "year": 2010,
                "description": "Фильм о снах.",
                "meta": {"genres": ["Фантастика"], "runtime_minutes": 148},
                "titles": [{"title": "Inception", "language_code": "en", "title_type": "original"}],
            },
        )
    ).json()
    person = (
        await client.post("/api/v1/entities", json={"category": "person", "title": "Кристофер Нолан"})
    ).json()
    await client.post(
        f"/api/v1/entities/{film['id']}/relations",
        json={"relation_type": "directed_by", "to_entity_id": person["id"]},
    )
    await client.put(f"/api/v1/entities/{film['id']}/rating", json={"score": 9})
    await client.post(
        f"/api/v1/entities/{film['id']}/reviews",
        json={"body": "Отличный фильм", "normalized_score": 9.5, "title": "Рецензия"},
    )
    custom_list = (await client.post("/api/v1/lists", json={"name": "Избранное"})).json()
    await client.post(
        f"/api/v1/lists/{custom_list['id']}/items",
        json={"entity_id": film["id"], "dated_at": "2024-05-01"},
    )
    await client.patch(
        f"/api/v1/lists/{custom_list['id']}/items/{film['id']}",
        json={"to_download": True, "downloaded": True},
    )

    exported = await client.get("/api/v1/admin/database/export")
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-type"].startswith("application/json")
    assert 'attachment; filename="dwmb-lite-db-' in exported.headers["content-disposition"]
    assert exported.headers["cache-control"] == "no-store"
    export_payload = exported.json()
    assert export_payload["format"] == "dwmb-lite-db"
    assert export_payload["format_version"] == 1
    assert export_payload["app"] == "DWMB lite"
    assert export_payload["exported_at"].endswith("+00:00")
    tables = export_payload["tables"]
    assert "entity_search_documents" not in tables
    assert {
        "categories",
        "relation_types",
        "entities",
        "entity_titles",
        "external_ids",
        "entity_relations",
        "media_assets",
        "user_ratings",
        "reviews",
        "lists",
        "list_items",
        "source_records",
        "jobs",
    } == set(tables)
    assert len(tables["entities"]) == 2
    assert tables["entities"][0]["created_at"].endswith("+00:00")
    assert tables["reviews"][0]["normalized_score"] == 9.5
    assert tables["list_items"][0]["dated_at"] == "2024-05-01"
    assert tables["list_items"][0]["to_download"] is True
    assert tables["list_items"][0]["downloaded"] is True

    # Меняем базу после экспорта, затем импортируем снимок обратно.
    extra = (await client.post("/api/v1/entities", json={"category": "film", "title": "Лишний фильм"})).json()
    imported = await client.post(
        "/api/v1/admin/database/import",
        files={"file": ("export.json", exported.content, "application/json")},
    )
    assert imported.status_code == 200, imported.text
    result = imported.json()
    assert result["status"] == "ok"
    assert result["counts"]["entities"] == 2
    assert result["counts"]["entity_relations"] == 1
    assert result["counts"]["list_items"] == 1

    restored_film = await client.get(f"/api/v1/entities/{film['id']}")
    assert restored_film.status_code == 200
    restored_data = restored_film.json()
    assert restored_data["title"] == "Начало"
    assert restored_data["rating"] == 9
    assert restored_data["meta"]["genres"] == ["Фантастика"]
    assert len(restored_data["reviews"]) == 1
    assert restored_data["reviews"][0]["normalized_score"] == 9.5
    assert restored_data["relations"][0]["entity"]["id"] == person["id"]
    assert restored_data["memberships"][0]["dated_at"] == "2024-05-01"
    restored_list = (
        await client.get(f"/api/v1/lists/{custom_list['slug']}", params={"sort": "dated_desc"})
    ).json()
    assert len(restored_list["items"]) == 1
    assert restored_list["items"][0]["to_download"] is True
    assert restored_list["items"][0]["downloaded"] is True
    assert (await client.get(f"/api/v1/entities/{extra['id']}")).status_code == 404
    search_restored = (await client.get("/api/v1/search", params={"q": "Начало"})).json()
    assert film["id"] in [item["id"] for item in search_restored["items"]]
    assert (await client.get("/api/v1/search", params={"q": "Лишний"})).json()["total"] == 0

    # Последовательности сброшены на max(id)+1.
    next_entity = (
        await client.post("/api/v1/entities", json={"category": "film", "title": "Новый после импорта"})
    ).json()
    max_imported_id = max(row["id"] for row in tables["entities"])
    assert next_entity["id"] > max_imported_id

    # Ошибки формата возвращают 422 и не меняют данные.
    empty = await client.post(
        "/api/v1/admin/database/import", files={"file": ("empty.json", b"", "application/json")}
    )
    assert empty.status_code == 422
    assert empty.json()["code"] == "validation_error"
    assert "пуст" in empty.json()["detail"]
    bad_json = await client.post(
        "/api/v1/admin/database/import", files={"file": ("bad.json", b"{oops", "application/json")}
    )
    assert bad_json.status_code == 422
    assert "JSON" in bad_json.json()["detail"]
    bad_format = await client.post(
        "/api/v1/admin/database/import",
        files={"file": ("wrong.json", json.dumps({"format": "other"}).encode(), "application/json")},
    )
    assert bad_format.status_code == 422
    assert "формат" in bad_format.json()["detail"]
    missing_table = {
        "format": "dwmb-lite-db",
        "format_version": 1,
        "tables": {name: rows for name, rows in tables.items() if name != "jobs"},
    }
    missing = await client.post(
        "/api/v1/admin/database/import",
        files={"file": ("missing.json", json.dumps(missing_table).encode(), "application/json")},
    )
    assert missing.status_code == 422
    assert "jobs" in missing.json()["detail"]
    bad_type_payload = {
        "format": "dwmb-lite-db",
        "format_version": 1,
        "tables": {
            **tables,
            "entities": [{**tables["entities"][0], "year": "не год"}, *tables["entities"][1:]],
        },
    }
    bad_type = await client.post(
        "/api/v1/admin/database/import",
        files={"file": ("bad-type.json", json.dumps(bad_type_payload).encode(), "application/json")},
    )
    assert bad_type.status_code == 422
    assert "целым числом" in bad_type.json()["detail"]

    # Нарушение CHECK в БД откатывает транзакцию целиком, данные и id не ломаются.
    marker = (await client.post("/api/v1/entities", json={"category": "film", "title": "Маркер"})).json()
    bad_constraint_payload = {
        "format": "dwmb-lite-db",
        "format_version": 1,
        "tables": {
            **tables,
            "entities": [{**tables["entities"][0], "year": 4000}, *tables["entities"][1:]],
        },
    }
    bad_constraint = await client.post(
        "/api/v1/admin/database/import",
        files={
            "file": (
                "bad-constraint.json",
                json.dumps(bad_constraint_payload).encode(),
                "application/json",
            )
        },
    )
    assert bad_constraint.status_code == 422
    assert "целостности" in bad_constraint.json()["detail"]
    assert (await client.get(f"/api/v1/entities/{marker['id']}")).status_code == 200
    after_failure = (
        await client.post("/api/v1/entities", json={"category": "film", "title": "После сбоя"})
    ).json()
    assert after_failure["id"] > marker["id"]
