from __future__ import annotations

from typing import Any

from httpx import AsyncClient


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def test_relations_rules_and_cycles(client: AsyncClient) -> None:
    person = await _create(client, category="person", title="Кристофер Нолан")
    film = await _create(client, category="film", title="Начало", year=2010)
    series = await _create(client, category="series", title="Сериал")
    episode = await _create(client, category="episode", title="Пилот")
    franchise = await _create(client, category="franchise", title="Франшиза")
    sub_franchise = await _create(client, category="franchise", title="Подфраншиза")

    rel = await client.post(
        f"/api/v1/entities/{film['id']}/relations",
        json={"relation_type": "directed_by", "to_entity_id": person["id"]},
    )
    assert rel.status_code == 200, rel.text
    assert rel.json()["relations"][0]["label"] == "снят режиссёром"

    person_detail = (await client.get(f"/api/v1/entities/{person['id']}")).json()
    assert person_detail["relations"][0]["direction"] == "in"
    assert person_detail["relations"][0]["label"] == "режиссёр"

    # Дубликат ребра — 409.
    dup = await client.post(
        f"/api/v1/entities/{film['id']}/relations",
        json={"relation_type": "directed_by", "to_entity_id": person["id"]},
    )
    assert dup.status_code == 409

    # Недопустимая пара шаблонов.
    bad = await client.post(
        f"/api/v1/entities/{person['id']}/relations",
        json={"relation_type": "directed_by", "to_entity_id": film["id"]},
    )
    assert bad.status_code == 422

    # Сериал содержит эпизод с метаданными.
    ep_rel = await client.post(
        f"/api/v1/entities/{series['id']}/relations",
        json={
            "relation_type": "contains",
            "to_entity_id": episode["id"],
            "position": 1,
            "attributes": {"season_number": 1, "episode_number": 1},
        },
    )
    assert ep_rel.status_code == 200, ep_rel.text
    series_detail = ep_rel.json()
    assert series_detail["relations"][0]["attributes"] == {"season_number": 1, "episode_number": 1}

    # Франшиза содержит фильм и вложенную франшизу.
    for target in (film["id"], sub_franchise["id"]):
        response = await client.post(
            f"/api/v1/entities/{franchise['id']}/relations",
            json={"relation_type": "contains", "to_entity_id": target},
        )
        assert response.status_code == 200, response.text
    # Цикл в иерархии запрещён.
    cycle = await client.post(
        f"/api/v1/entities/{sub_franchise['id']}/relations",
        json={"relation_type": "contains", "to_entity_id": franchise["id"]},
    )
    assert cycle.status_code == 422

    # Самосвязь запрещена.
    self_edge = await client.post(
        f"/api/v1/entities/{franchise['id']}/relations",
        json={"relation_type": "contains", "to_entity_id": franchise["id"]},
    )
    assert self_edge.status_code == 422

    # Смена категории при несовместимых связях запрещена.
    patch = await client.patch(f"/api/v1/entities/{film['id']}", json={"category": "book"})
    assert patch.status_code == 409


async def test_relation_edit_delete_and_category_custom(client: AsyncClient) -> None:
    film = await _create(client, category="film", title="Фильм")
    other = await _create(client, category="film", title="Другой фильм")
    detail = (
        await client.post(
            f"/api/v1/entities/{film['id']}/relations",
            json={"relation_type": "related_to", "to_entity_id": other["id"], "position": 5},
        )
    ).json()
    relation_id = detail["relations"][0]["id"]
    patched = await client.patch(
        f"/api/v1/relations/{relation_id}",
        json={"position": 9, "attributes": {"note": "важно", "character": "Герой"}},
    )
    assert patched.status_code == 200, patched.text
    patched_relation = next(rel for rel in patched.json()["relations"] if rel["id"] == relation_id)
    assert patched_relation["position"] == 9
    assert patched_relation["attributes"] == {"note": "важно", "character": "Герой"}
    # Частичное обновление: можно изменить только атрибуты.
    only_attributes = await client.patch(
        f"/api/v1/relations/{relation_id}", json={"attributes": {"note": "обновлено"}}
    )
    assert only_attributes.status_code == 200, only_attributes.text
    only_relation = next(rel for rel in only_attributes.json()["relations"] if rel["id"] == relation_id)
    assert only_relation["position"] == 9
    assert only_relation["attributes"] == {"note": "обновлено"}
    missing_relation = await client.patch("/api/v1/relations/999999", json={"position": 1})
    assert missing_relation.status_code == 404

    deleted = await client.delete(f"/api/v1/relations/{relation_id}")
    assert deleted.status_code == 204
    assert (await client.get(f"/api/v1/entities/{film['id']}")).json()["relations"] == []

    # Пользовательская категория.
    created = await client.post(
        "/api/v1/categories",
        json={"name": "Компьютерные игры", "section": "other", "template": "franchise"},
    )
    assert created.status_code == 201, created.text
    category = created.json()
    assert category["is_system"] is False
    assert category["slug"] == "kompyuternye-igry"

    game = await _create(client, category_id=category["id"], title="Игра")
    assert game["category"]["name"] == "Компьютерные игры"

    # Нельзя сменить шаблон категории, в которой есть сущности, и удалить её.
    patch = await client.patch(f"/api/v1/categories/{category['id']}", json={"template": "book"})
    assert patch.status_code == 409
    delete = await client.delete(f"/api/v1/categories/{category['id']}")
    assert delete.status_code == 409

    # Системную категорию удалить нельзя, шаблон менять нельзя.
    system_cat = next(c for c in (await client.get("/api/v1/categories")).json() if c["slug"] == "film")
    assert (await client.delete(f"/api/v1/categories/{system_cat['id']}")).status_code == 409
    assert (
        await client.patch(f"/api/v1/categories/{system_cat['id']}", json={"template": "series"})
    ).status_code == 422


async def test_clip_member_of_and_collection_renaming(client: AsyncClient) -> None:
    categories = {item["slug"]: item for item in (await client.get("/api/v1/categories")).json()}
    assert categories["clip"]["name"] == "Видео-Клип"
    assert categories["clip"]["template"] == "clip"
    assert categories["clip"]["section"] == "video"
    assert categories["clip"]["is_system"] is True
    assert categories["amv"]["name"] == "AMV"
    assert categories["amv"]["template"] == "clip"
    assert categories["amv"]["section"] == "video"
    assert categories["amv"]["is_system"] is True
    assert categories["cartoon-clip"]["name"] == "Мульт-Клип"
    assert categories["cartoon-clip"]["template"] == "clip"
    assert categories["cartoon-clip"]["section"] == "video"
    assert categories["cartoon-clip"]["is_system"] is True
    assert categories["franchise"]["name"] == "Коллекция"

    artist = await _create(client, category="artist", title="Lumen")
    member = await _create(client, category="person", title="Рустем Булатов")
    clip = await _create(
        client,
        category="clip",
        title="Не сейчас!",
        year=2020,
        meta={"release_date": "2020-06-08", "duration_seconds": 218, "genres": ["рок"]},
    )
    collection = await _create(client, category="franchise", title="Клипы Lumen")

    member_rel = await client.post(
        f"/api/v1/entities/{artist['id']}/relations",
        json={
            "relation_type": "member_of",
            "to_entity_id": member["id"],
            "position": 1,
            "attributes": {"roles": ["вокал", "гитара"], "begin": "2007"},
        },
    )
    assert member_rel.status_code == 200, member_rel.text
    artist_relation = next(
        rel for rel in member_rel.json()["relations"] if rel["relation_type"] == "member_of"
    )
    assert artist_relation["label"] == "состав"
    assert artist_relation["attributes"]["roles"] == ["вокал", "гитара"]
    member_detail = (await client.get(f"/api/v1/entities/{member['id']}")).json()
    assert member_detail["relations"][0]["label"] == "входит в состав"

    # Недопустимые направления member_of.
    bad_member = await client.post(
        f"/api/v1/entities/{member['id']}/relations",
        json={"relation_type": "member_of", "to_entity_id": artist["id"]},
    )
    assert bad_member.status_code == 422

    # Клип исполняется артистом и может входить в коллекцию.
    performed = await client.post(
        f"/api/v1/entities/{clip['id']}/relations",
        json={"relation_type": "performed_by", "to_entity_id": artist["id"]},
    )
    assert performed.status_code == 200, performed.text
    included = await client.post(
        f"/api/v1/entities/{collection['id']}/relations",
        json={"relation_type": "contains", "to_entity_id": clip["id"], "position": 1},
    )
    assert included.status_code == 200, included.text
    assert clip["template"] == "clip"
    assert clip["section"] == "video"


async def test_lists_ratings_reviews(client: AsyncClient) -> None:
    film = await _create(client, category="film", title="Фильм", year=2000)
    lists = (await client.get("/api/v1/lists")).json()
    planned = next(item for item in lists if item["system_code"] == "planned")
    completed = next(item for item in lists if item["system_code"] == "completed")

    # Пользовательский список.
    custom = await client.post("/api/v1/lists", json={"name": "Лучшее", "description": "Избранное"})
    assert custom.status_code == 201, custom.text
    custom_id = custom.json()["id"]

    # Одна сущность в нескольких списках, свои даты.
    for list_id, dated in ((planned["id"], "2024-01-10"), (completed["id"], "2024-02-15")):
        response = await client.post(
            f"/api/v1/lists/{list_id}/items",
            json={"entity_id": film["id"], "dated_at": dated},
        )
        assert response.status_code == 201, response.text
    bulk = await client.post(
        f"/api/v1/lists/{custom_id}/items/bulk",
        json={"entity_ids": [film["id"], 999999]},
    )
    assert bulk.status_code == 200
    assert bulk.json()["added"] == 1
    assert bulk.json()["missing"] == [999999]

    detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    memberships = {m["list_id"]: m for m in detail["memberships"]}
    assert memberships[planned["id"]]["dated_at"] == "2024-01-10"
    assert memberships[completed["id"]]["label"] == "Просмотрено"

    updated = await client.patch(
        f"/api/v1/lists/{planned['id']}/items/{film['id']}", json={"dated_at": "2021-05-05"}
    )
    assert updated.status_code == 200
    assert updated.json()["dated_at"] == "2021-05-05"

    custom_detail = (await client.get(f"/api/v1/lists/{custom_id}")).json()
    assert [item["entity"]["id"] for item in custom_detail["items"]] == [film["id"]]

    # Оценка 1–10.
    assert (await client.put(f"/api/v1/entities/{film['id']}/rating", json={"score": 11})).status_code == 422
    rating = await client.put(f"/api/v1/entities/{film['id']}/rating", json={"score": 9})
    assert rating.status_code == 200
    assert rating.json()["score"] == 9
    rating2 = await client.put(f"/api/v1/entities/{film['id']}/rating", json={"score": 10})
    assert rating2.json()["score"] == 10

    # Рецензии: несколько, с источниками и спойлером.
    local = await client.post(
        f"/api/v1/entities/{film['id']}/reviews",
        json={
            "body": "Отличный фильм",
            "title": "Моя рецензия",
            "is_spoiler": True,
            "normalized_score": 9.5,
        },
    )
    assert local.status_code == 201, local.text
    external_1 = await client.post(
        f"/api/v1/entities/{film['id']}/reviews",
        json={
            "source": "kinopoisk",
            "external_id": "12345",
            "author": "Критик",
            "body": "Хорошо",
            "original_score": "8/10",
            "normalized_score": 8,
            "url": "https://example.com/review",
        },
    )
    assert external_1.status_code == 201
    external_2 = await client.post(
        f"/api/v1/entities/{film['id']}/reviews",
        json={
            "source": "imdb",
            "external_id": "777",
            "author": "Someone",
            "body": "Great",
            "original_score": "9/10",
            "normalized_score": 9,
        },
    )
    assert external_2.status_code == 201
    # Повторная загрузка того же внешнего источника обновляет, а не дублирует.
    upsert = await client.post(
        f"/api/v1/entities/{film['id']}/reviews",
        json={
            "source": "kinopoisk",
            "external_id": "12345",
            "author": "Критик",
            "body": "Обновлённый текст",
            "normalized_score": 8.5,
        },
    )
    assert upsert.status_code == 201
    detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    assert detail["rating"] == 10
    assert len(detail["reviews"]) == 3
    kp = next(r for r in detail["reviews"] if r["source"] == "kinopoisk")
    assert kp["body"] == "Обновлённый текст"
    assert kp["normalized_score"] == 8.5

    # Удаление из списка и оценки.
    assert (await client.delete(f"/api/v1/lists/{planned['id']}/items/{film['id']}")).status_code == 204
    assert (await client.delete(f"/api/v1/entities/{film['id']}/rating")).status_code == 204
    stats = (await client.get("/api/v1/stats")).json()
    assert stats["total_entities"] == 1
    assert stats["rating"]["rated_count"] == 0
    assert stats["total_reviews"] == 3


async def test_list_item_flags_filters_and_sorting(client: AsyncClient) -> None:
    beta = await _create(client, category="film", title="Бета", year=2010)
    alpha = await _create(client, category="film", title="Альфа", year=2005)
    gamma = await _create(client, category="series", title="Гамма", year=2020)
    await client.put(f"/api/v1/entities/{beta['id']}/rating", json={"score": 9})
    await client.put(f"/api/v1/entities/{alpha['id']}/rating", json={"score": 4})

    created = await client.post("/api/v1/lists", json={"name": "Фильтры API"})
    assert created.status_code == 201, created.text
    list_id = created.json()["id"]
    slug = created.json()["slug"]
    for entity, dated in ((beta, "2024-03-10"), (alpha, "2024-01-05"), (gamma, "2024-02-20")):
        response = await client.post(
            f"/api/v1/lists/{list_id}/items",
            json={"entity_id": entity["id"], "dated_at": dated},
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["to_download"] is False
        assert body["downloaded"] is False

    beta_flag = await client.patch(f"/api/v1/lists/{list_id}/items/{beta['id']}", json={"to_download": True})
    assert beta_flag.status_code == 200, beta_flag.text
    assert beta_flag.json()["to_download"] is True
    assert beta_flag.json()["downloaded"] is False
    alpha_flags = await client.patch(
        f"/api/v1/lists/{list_id}/items/{alpha['id']}",
        json={"to_download": True, "downloaded": True},
    )
    assert alpha_flags.status_code == 200, alpha_flags.text
    assert alpha_flags.json()["to_download"] is True
    assert alpha_flags.json()["downloaded"] is True
    assert alpha_flags.json()["dated_at"] == "2024-01-05"

    default = (await client.get(f"/api/v1/lists/{slug}")).json()
    assert default["entity_count"] == 3
    assert default["filtered_count"] == 3
    assert [item["entity"]["title"] for item in default["items"]] == ["Бета", "Гамма", "Альфа"]
    assert {item["entity_id"]: item["to_download"] for item in default["items"]} == {
        beta["id"]: True,
        alpha["id"]: True,
        gamma["id"]: False,
    }

    def titles(payload: dict[str, Any]) -> list[str]:
        return [item["entity"]["title"] for item in payload["items"]]

    # Фильтры по одному полю, множественные значения и комбинации.
    by_title = (await client.get(f"/api/v1/lists/{slug}", params={"title": "бет"})).json()
    assert titles(by_title) == ["Бета"]
    assert by_title["filtered_count"] == 1
    assert by_title["entity_count"] == 3
    one_rating = (await client.get(f"/api/v1/lists/{slug}", params={"rating": "9"})).json()
    assert titles(one_rating) == ["Бета"]
    assert one_rating["filtered_count"] == 1
    two_ratings = (
        await client.get(f"/api/v1/lists/{slug}", params=[("rating", "9"), ("rating", "4")])
    ).json()
    assert titles(two_ratings) == ["Бета", "Альфа"]
    assert two_ratings["filtered_count"] == 2
    comma_ratings = (await client.get(f"/api/v1/lists/{slug}", params={"rating": "9,4"})).json()
    assert titles(comma_ratings) == ["Бета", "Альфа"]
    unrated = (await client.get(f"/api/v1/lists/{slug}", params={"rating": "none"})).json()
    assert titles(unrated) == ["Гамма"]
    categories = (
        await client.get(f"/api/v1/lists/{slug}", params=[("category", "film"), ("category", "series")])
    ).json()
    assert {title for title in titles(categories)} == {"Бета", "Альфа", "Гамма"}
    year_range = (
        await client.get(f"/api/v1/lists/{slug}", params={"year_from": 2006, "year_to": 2015})
    ).json()
    assert titles(year_range) == ["Бета"]
    date_range = (
        await client.get(
            f"/api/v1/lists/{slug}",
            params={"dated_from": "2024-02-01", "dated_to": "2024-02-28"},
        )
    ).json()
    assert titles(date_range) == ["Гамма"]
    to_download = (await client.get(f"/api/v1/lists/{slug}", params={"to_download": True})).json()
    assert titles(to_download) == ["Бета", "Альфа"]
    downloaded = (await client.get(f"/api/v1/lists/{slug}", params={"downloaded": True})).json()
    assert titles(downloaded) == ["Альфа"]
    not_downloaded = (await client.get(f"/api/v1/lists/{slug}", params={"to_download": False})).json()
    assert titles(not_downloaded) == ["Гамма"]
    combined = (
        await client.get(
            f"/api/v1/lists/{slug}",
            params={"category": "film", "to_download": "true", "downloaded": "true"},
        )
    ).json()
    assert titles(combined) == ["Альфа"]
    assert combined["filtered_count"] == 1

    # Сортировки по названию в обе стороны и по остальным полям.
    title_asc = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "title_asc"})).json()
    assert titles(title_asc) == ["Альфа", "Бета", "Гамма"]
    title_desc = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "title_desc"})).json()
    assert titles(title_desc) == ["Гамма", "Бета", "Альфа"]
    rating_asc = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "rating_asc"})).json()
    assert titles(rating_asc) == ["Альфа", "Бета", "Гамма"]
    rating_desc = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "rating_desc"})).json()
    assert titles(rating_desc) == ["Бета", "Альфа", "Гамма"]
    year_desc = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "year_desc"})).json()
    assert titles(year_desc) == ["Гамма", "Бета", "Альфа"]
    year_asc = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "year_asc"})).json()
    assert titles(year_asc) == ["Альфа", "Бета", "Гамма"]
    dated_asc = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "dated_asc"})).json()
    assert titles(dated_asc) == ["Альфа", "Гамма", "Бета"]
    category_sorted = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "category_asc"})).json()
    assert category_sorted["filtered_count"] == 3
    by_to_download = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "to_download_desc"})).json()
    assert titles(by_to_download) == ["Альфа", "Бета", "Гамма"]
    by_downloaded = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "downloaded_desc"})).json()
    assert titles(by_downloaded) == ["Альфа", "Бета", "Гамма"]
    combined_sort = (
        await client.get(f"/api/v1/lists/{slug}", params={"sort": "title_desc", "rating": "9"})
    ).json()
    assert titles(combined_sort) == ["Бета"]
    assert combined_sort["filtered_count"] == 1
    invalid_sort = (await client.get(f"/api/v1/lists/{slug}", params={"sort": "nope"})).json()
    assert titles(invalid_sort) == ["Бета", "Гамма", "Альфа"]

    # Частичное обновление флагов и даты; null-дата отклоняется.
    cleared = await client.patch(
        f"/api/v1/lists/{list_id}/items/{beta['id']}",
        json={"to_download": False, "downloaded": False},
    )
    assert cleared.status_code == 200
    assert cleared.json()["to_download"] is False
    assert cleared.json()["downloaded"] is False
    dated = await client.patch(f"/api/v1/lists/{list_id}/items/{beta['id']}", json={"dated_at": "2024-03-12"})
    assert dated.json()["dated_at"] == "2024-03-12"
    assert dated.json()["to_download"] is False
    assert dated.json()["downloaded"] is False
    bad_date = await client.patch(f"/api/v1/lists/{list_id}/items/{beta['id']}", json={"dated_at": None})
    assert bad_date.status_code == 422
    missing = await client.patch(f"/api/v1/lists/{list_id}/items/999999", json={"downloaded": True})
    assert missing.status_code == 404


async def test_search_filters_fuzzy_and_sort(client: AsyncClient) -> None:
    film1 = await _create(
        client,
        category="film",
        title="Звёздные войны: Новая надежда",
        year=1977,
        meta={"genres": ["Фантастика", "Приключения"], "countries": ["США"]},
        titles=[{"title": "Star Wars: A New Hope", "language_code": "en"}],
        external_ids=[{"provider": "tmdb", "external_id": "movie:11"}],
    )
    anime = await _create(
        client,
        category="anime-series",
        title="Звёздное небо",
        year=2010,
        meta={"genres": ["Фантастика"]},
    )
    book = await _create(
        client,
        category="book",
        title="Звёздный десант",
        year=1959,
        meta={"genres": ["Фантастика"], "countries": ["США"]},
    )
    await client.put(f"/api/v1/entities/{film1['id']}/rating", json={"score": 10})
    await client.put(f"/api/v1/entities/{anime['id']}/rating", json={"score": 7})
    lists = (await client.get("/api/v1/lists")).json()
    completed = next(item for item in lists if item["system_code"] == "completed")
    await client.post(f"/api/v1/lists/{completed['id']}/items", json={"entity_id": book["id"]})

    # Поиск по оригинальному названию.
    by_original = (await client.get("/api/v1/search", params={"q": "Star Wars"})).json()
    assert {item["id"] for item in by_original["items"]} == {film1["id"]}

    # Фильтр по категории исключает аниме и книги.
    films = (await client.get("/api/v1/search", params={"q": "Звёздн", "category": "film"})).json()
    assert {item["id"] for item in films["items"]} == {film1["id"]}

    # Раздел video включает фильм и аниме, но не книгу.
    video = (await client.get("/api/v1/search", params={"q": "Звёздн", "section": "video"})).json()
    assert {item["id"] for item in video["items"]} == {film1["id"], anime["id"]}

    # Фильтры: жанр, год, страна, список, оценка.
    by_genre = (await client.get("/api/v1/search", params={"genre": "Фантастика"})).json()
    assert by_genre["total"] == 3
    by_year = (
        await client.get("/api/v1/search", params={"genre": "Фантастика", "year_from": 1970, "year_to": 2000})
    ).json()
    assert {item["id"] for item in by_year["items"]} == {film1["id"]}
    by_country = (await client.get("/api/v1/search", params={"country": "США", "template": "book"})).json()
    assert {item["id"] for item in by_country["items"]} == {book["id"]}
    by_list = (await client.get("/api/v1/search", params={"list": "completed"})).json()
    assert {item["id"] for item in by_list["items"]} == {book["id"]}
    by_rating = (await client.get("/api/v1/search", params={"min_rating": 8})).json()
    assert {item["id"] for item in by_rating["items"]} == {film1["id"]}
    unrated = (await client.get("/api/v1/search", params={"rated": False})).json()
    assert {item["id"] for item in unrated["items"]} == {book["id"]}

    # Нечёткий поиск с опечаткой (триграммы).
    fuzzy = (await client.get("/api/v1/search", params={"q": "звезадные"})).json()
    assert film1["id"] in {item["id"] for item in fuzzy["items"]}

    # Сортировки.
    by_rating_desc = (await client.get("/api/v1/search", params={"sort": "rating_desc"})).json()
    assert by_rating_desc["items"][0]["id"] == film1["id"]
    assert by_rating_desc["total"] == 3
    by_year_desc = (await client.get("/api/v1/search", params={"sort": "year_desc"})).json()
    assert [item["id"] for item in by_year_desc["items"]] == [anime["id"], film1["id"], book["id"]]
    # Сортировка по рейтингу вместе с текстовым запросом.
    q_rating = (await client.get("/api/v1/search", params={"q": "Звёздн", "sort": "rating_desc"})).json()
    assert [item["id"] for item in q_rating["items"]] == [film1["id"], anime["id"], book["id"]]
    assert q_rating["total"] == 3

    # Карточка персоны и фильтр по человеку.
    person = await _create(client, category="person", title="Джордж Лукас")
    await client.post(
        f"/api/v1/entities/{film1['id']}/relations",
        json={"relation_type": "directed_by", "to_entity_id": person["id"]},
    )
    # После добавления связи поиск по имени режиссёра находит фильм.
    by_person = (await client.get("/api/v1/search", params={"q": "Лукас"})).json()
    assert {item["id"] for item in by_person["items"]} == {film1["id"], person["id"]}
    person_filter = (await client.get("/api/v1/search", params={"person_id": person["id"]})).json()
    assert {item["id"] for item in person_filter["items"]} == {film1["id"]}
    # В карточке персоны связь видна как входящая.
    assert (await client.get(f"/api/v1/entities/{person['id']}")).json()["relations"][0]["direction"] == "in"


async def test_merge_entities(client: AsyncClient) -> None:
    target = await _create(
        client,
        category="film",
        title="Начало",
        year=2010,
        description="Целевое описание",
        titles=[{"title": "Inception", "language_code": "en"}],
        external_ids=[{"provider": "tmdb", "external_id": "movie:27205"}],
    )
    source = await _create(
        client,
        category="film",
        title="Inception",
        year=2010,
        force=True,
        titles=[{"title": "Начало (дубль)"}],
        external_ids=[
            {"provider": "tmdb", "external_id": "movie:27206"},
            {"provider": "imdb", "external_id": "tt1375666"},
        ],
    )
    assert source["id"] != target["id"]
    person = await _create(client, category="person", title="Нолан")
    await client.post(
        f"/api/v1/entities/{source['id']}/relations",
        json={"relation_type": "directed_by", "to_entity_id": person["id"]},
    )
    lists = (await client.get("/api/v1/lists")).json()
    planned = next(item for item in lists if item["system_code"] == "planned")
    await client.post(f"/api/v1/lists/{planned['id']}/items", json={"entity_id": source["id"]})
    await client.put(f"/api/v1/entities/{source['id']}/rating", json={"score": 8})
    await client.post(
        f"/api/v1/entities/{source['id']}/reviews",
        json={
            "source": "imdb",
            "external_id": "r1",
            "body": "Inception review",
            "normalized_score": 9,
        },
    )

    merged = await client.post(
        "/api/v1/entities/merge",
        json={"source_id": source["id"], "target_id": target["id"]},
    )
    assert merged.status_code == 200, merged.text
    moved = merged.json()["moved"]
    assert moved["external_ids"] == 2
    assert moved["relations"] == 1
    assert moved["list_items"] == 1
    assert moved["reviews"] == 1

    assert (await client.get(f"/api/v1/entities/{source['id']}")).status_code == 404
    detail = (await client.get(f"/api/v1/entities/{target['id']}")).json()
    assert detail["rating"] == 8
    assert {e["external_id"] for e in detail["external_ids"]} == {"movie:27205", "movie:27206", "tt1375666"}
    assert any(rel["entity"]["id"] == person["id"] for rel in detail["relations"])
    assert len(detail["reviews"]) == 1
    assert planned["id"] in {m["list_id"] for m in detail["memberships"]}
    # Поисковый документ персоны обновлён и ведёт на целевую сущность.
    found = (await client.get("/api/v1/search", params={"q": "Нолан"})).json()
    assert {item["id"] for item in found["items"]} == {target["id"], person["id"]}

    # Объединение с самим собой запрещено.
    assert (
        await client.post(
            "/api/v1/entities/merge", json={"source_id": target["id"], "target_id": target["id"]}
        )
    ).status_code == 422


async def test_editable_relation_types_crud_and_validation(client: AsyncClient) -> None:
    types_response = await client.get("/api/v1/relation-types")
    assert types_response.status_code == 200
    types = types_response.json()
    assert len(types) >= 13
    by_code = {item["code"]: item for item in types}
    assert by_code["contains"]["hierarchical"] is True
    assert by_code["contains"]["allowed_pairs"]
    assert ["series", "episode"] in by_code["contains"]["allowed_pairs"]
    assert by_code["contains"]["is_system"] is True

    film_a = await _create(client, category="film", title="Оригинал")
    film_b = await _create(client, category="film", title="Ремейк")
    person = await _create(client, category="person", title="Актёр")

    created = await client.post(
        "/api/v1/relation-types",
        json={
            "code": "remade_by",
            "forward_label": "является ремейком",
            "reverse_label": "имеет ремейк",
            "allowed_from": ["movie"],
            "allowed_to": ["movie"],
            "description": "Ремейк фильма",
        },
    )
    assert created.status_code == 201, created.text
    custom = created.json()
    assert custom["is_system"] is False
    assert custom["allowed_from"] == ["movie"]
    assert custom["allowed_to"] == ["movie"]

    duplicate = await client.post(
        "/api/v1/relation-types",
        json={"code": "remade_by", "forward_label": "X", "reverse_label": "Y"},
    )
    assert duplicate.status_code == 409

    rel = await client.post(
        f"/api/v1/entities/{film_a['id']}/relations",
        json={"relation_type": "remade_by", "to_entity_id": film_b["id"]},
    )
    assert rel.status_code == 200, rel.text
    assert any(r["label"] == "является ремейком" for r in rel.json()["relations"])
    reverse = (await client.get(f"/api/v1/entities/{film_b['id']}")).json()
    assert any(r["label"] == "имеет ремейк" for r in reverse["relations"])

    bad_pair = await client.post(
        f"/api/v1/entities/{film_a['id']}/relations",
        json={"relation_type": "remade_by", "to_entity_id": person["id"]},
    )
    assert bad_pair.status_code == 422

    updated = await client.patch(
        f"/api/v1/relation-types/{custom['id']}",
        json={
            "forward_label": "переснят как",
            "reverse_label": "является ремейком",
            "allowed_from": ["movie", "series"],
            "allowed_to": ["movie"],
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["forward_label"] == "переснят как"
    changed_detail = (await client.get(f"/api/v1/entities/{film_a['id']}")).json()
    assert any(r["label"] == "переснят как" for r in changed_detail["relations"])

    incompatible = await client.patch(
        f"/api/v1/relation-types/{custom['id']}",
        json={"allowed_to": ["book"]},
    )
    assert incompatible.status_code == 409

    in_use_delete = await client.delete(f"/api/v1/relation-types/{custom['id']}")
    assert in_use_delete.status_code == 409

    # Особые пары шаблонов.
    pairs_type = await client.post(
        "/api/v1/relation-types",
        json={
            "code": "pair_linked",
            "forward_label": "связан с",
            "reverse_label": "связан с",
            "allowed_pairs": [["movie", "movie"]],
        },
    )
    assert pairs_type.status_code == 201, pairs_type.text
    pairs_payload = pairs_type.json()
    assert pairs_payload["allowed_pairs"] == [["movie", "movie"]]
    assert pairs_payload["allowed_from"] == ["movie"]
    assert pairs_payload["allowed_to"] == ["movie"]
    assert (await client.delete(f"/api/v1/relation-types/{pairs_payload['id']}")).status_code == 204

    # Явная замена allowed_from/allowed_to снимает прежние особые пары.
    replaced = await client.patch(
        f"/api/v1/relation-types/{by_code['contains']['id']}",
        json={"allowed_from": ["franchise"], "allowed_to": ["movie"]},
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["allowed_pairs"] is None
    assert replaced.json()["allowed_from"] == ["franchise"]
    assert replaced.json()["allowed_to"] == ["movie"]

    system_delete = await client.delete(f"/api/v1/relation-types/{by_code['starring']['id']}")
    assert system_delete.status_code == 409
