from __future__ import annotations

import re
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import AsyncClient
from test_providers import PNG_DATA, mock_client

from dwmb.config import get_settings
from dwmb.db.models import Job
from dwmb.db.session import get_sessionmaker
from dwmb.providers.discogs import DiscogsProvider
from dwmb.providers.musicbrainz import MusicBrainzProvider
from dwmb.services import enrichment
from dwmb.services.jobs import claim_next_job, execute_job

# ---------- Вспомогательные функции ----------


async def _categories(client: AsyncClient) -> dict[str, dict[str, Any]]:
    response = await client.get("/api/v1/categories")
    assert response.status_code == 200, response.text
    return {item["slug"]: item for item in response.json()}


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _relate(client: AsyncClient, from_id: int, relation_type: str, to_id: int, **extra: Any) -> None:
    response = await client.post(
        f"/api/v1/entities/{from_id}/relations",
        json={"relation_type": relation_type, "to_entity_id": to_id, **extra},
    )
    assert response.status_code == 200, response.text


async def _detail(client: AsyncClient, entity_id: int) -> dict[str, Any]:
    response = await client.get(f"/api/v1/entities/{entity_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def _relations(client: AsyncClient, entity_id: int) -> str:
    """Ленивый HTMX-фрагмент блока связей карточки сущности."""
    response = await client.get(f"/entity/{entity_id}/relations")
    assert response.status_code == 200, response.text
    return response.text


async def _lists(client: AsyncClient) -> list[dict[str, Any]]:
    response = await client.get("/api/v1/lists")
    assert response.status_code == 200, response.text
    return response.json()


def _location(response: Any) -> str:
    assert response.status_code == 303, f"{response.status_code}: {response.text[:500]}"
    return str(response.headers["location"])


def _entity_id_from_location(location: str) -> int:
    match = re.search(r"/entity/(\d+)", location)
    assert match, location
    return int(match.group(1))


def _query(location: str) -> dict[str, str]:
    parsed = urlparse(location)
    return {key: values[0] for key, values in parse_qs(parsed.query).items()}


async def _post(client: AsyncClient, url: str, data: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    return await client.post(url, data=data or {}, follow_redirects=False, **kwargs)


def _card_titles(html: str) -> list[str]:
    return [match.strip() for match in re.findall(r'<div class="media-card-title">(.*?)</div>', html, re.S)]


def _list_item_titles(html: str) -> list[str]:
    return [
        match.strip()
        for match in re.findall(r'<a href="/entity/\d+" class="list-item-title">(.*?)</a>', html, re.S)
    ]


def _list_item_numbers(html: str) -> list[int]:
    return [int(value) for value in re.findall(r'<div class="list-col-num muted">(\d+)</div>', html)]


def _sort_links(html: str) -> dict[str, tuple[str, str]]:
    """Возвращает field -> (href, текст) для кнопок сортировки в шапке таблицы."""
    links: dict[str, tuple[str, str]] = {}
    for match in re.finditer(
        r'<a href="([^"]+)"[^>]*class="list-sort-btn[^"]*"[^>]*data-sort-field="([^"]+)"[^>]*>(.*?)</a>',
        html,
        re.S,
    ):
        href = unescape(match.group(1))
        text = " ".join(unescape(re.sub(r"<[^>]+>", "", match.group(3))).split())
        links[match.group(2)] = (href, text)
    return links


async def _run_next_job(client: AsyncClient, expected_type: str) -> dict[str, Any]:
    settings = get_settings()
    async with get_sessionmaker()() as worker_session:
        job = await claim_next_job(worker_session)
        assert job is not None, "в очереди нет заданий"
        assert job.type == expected_type
        job_id = job.id
        await execute_job(worker_session, settings, job_id)
    response = await client.get(f"/api/v1/jobs/{job_id}")
    assert response.status_code == 200, response.text
    return response.json()


# ---------- Тесты ----------


async def test_web_pages_and_not_found(client: AsyncClient) -> None:
    pages = [
        ("/", "Медиатека"),
        ("/search", "Фильтры"),
        ("/search?section=video", "Фильмы и клипы"),
        ("/entity/new", "Новая сущность"),
        ("/lists", "Системные списки"),
        ("/stats", "Статистика"),
        ("/categories", "Категории"),
        ("/jobs", "Задания"),
        ("/import", "Импорт и обогащение"),
        ("/settings", "Настройки"),
        ("/settings/relations", "Связи"),
        ("/settings/relation-types", "Типы связей"),
        ("/settings/providers", "Провайдеры"),
        ("/settings/tags", "Жанры и теги"),
        ("/settings/interface", "Интерфейс"),
        ("/settings/database", "База данных"),
    ]
    for path, needle in pages:
        response = await client.get(path)
        assert response.status_code == 200, f"{path}: {response.text[:400]}"
        assert needle in response.text, path
        assert '<html lang="ru">' in response.text

    static_response = await client.get("/static/app.css")
    assert static_response.status_code == 200
    assert static_response.headers.get("cache-control") == "no-cache"
    assert (await client.get("/static/vendor/bootstrap.min.css")).status_code == 200

    missing_entity = await client.get("/entity/99999")
    assert missing_entity.status_code == 404
    assert "Сущность не найдена" in missing_entity.text

    missing_edit = await client.get("/entity/99999/edit")
    assert missing_edit.status_code == 404

    missing_list = await client.get("/lists/no-such-list")
    assert missing_list.status_code == 404
    assert "Список не найден" in missing_list.text

    # Категории и системные списки засеяны.
    categories_page = await client.get("/categories")
    assert "Аниме-сериал" in categories_page.text
    assert "системная" in categories_page.text
    lists_page = await client.get("/lists")
    assert "Просмотрено / прочитано / прослушано" in lists_page.text


async def test_web_entity_create_duplicate_warning_and_edit(client: AsyncClient) -> None:
    cats = await _categories(client)
    film_id = cats["film"]["id"]

    create_data = {
        "category_id": str(film_id),
        "title": "Начало",
        "year": "2010",
        "description": "Кобб крадёт идеи из снов.",
        "titles_text": "Inception | en\nНачало (ориг.)",
        "external_ids_text": "tmdb:movie:27205 | https://www.themoviedb.org/movie/27205",
        "meta__genres": "Фантастика, Боевик",
        "meta__keywords": "мечта, ограбление",
        "meta__countries": "США; Великобритания",
        "meta__runtime_minutes": "148",
        "meta_extra": '{"tagline": "Твой разум — место преступления"}',
    }
    response = await _post(client, "/entity/new", create_data)
    location = _location(response)
    entity_id = _entity_id_from_location(location)
    assert _query(location).get("notice") == "Сущность создана"

    card = await client.get(location)
    assert card.status_code == 200
    html = card.text
    assert '<h1 class="entity-title">Начало</h1>' in html
    assert "Кобб крадёт идеи из снов." in html
    assert "2010" in html
    assert "Фантастика, Боевик" in html
    assert "Ключевые слова" in html
    assert "мечта, ограбление" in html
    assert "США, Великобритания" in html
    assert "148" in html
    assert "Inception" in html
    assert "(en)" in html
    assert "https://www.themoviedb.org/movie/27205" in html
    assert "tmdb" in html
    assert "Tagline" in html
    assert "Твой разум — место преступления" in html

    detail = await _detail(client, entity_id)
    assert detail["titles"] and any(
        t["title"] == "Inception" and t["language_code"] == "en" for t in detail["titles"]
    )
    assert detail["external_ids"] == [
        {
            "id": detail["external_ids"][0]["id"],
            "provider": "tmdb",
            "external_id": "movie:27205",
            "url": "https://www.themoviedb.org/movie/27205",
        }
    ]
    assert detail["meta"]["genres"] == ["Фантастика", "Боевик"]
    assert detail["meta"]["keywords"] == ["мечта", "ограбление"]
    assert detail["meta"]["runtime_minutes"] == 148
    assert detail["meta"]["tagline"] == "Твой разум — место преступления"

    # Повторное создание с тем же названием — предупреждение о дубле без записи.
    duplicate = await _post(client, "/entity/new", {**create_data, "year": "2010"})
    assert duplicate.status_code == 200
    assert "Возможные дубли" in duplicate.text
    assert f'href="/entity/{entity_id}"' in duplicate.text
    assert "сходство" in duplicate.text
    assert 'name="force"' in duplicate.text
    assert "Начало" in duplicate.text
    search = (await client.get("/api/v1/search", params={"q": "Начало"})).json()
    assert search["total"] == 1

    # С force=1 дубль всё же создаётся.
    forced = await _post(client, "/entity/new", {**create_data, "force": "1", "external_ids_text": ""})
    forced_id = _entity_id_from_location(_location(forced))
    assert forced_id != entity_id
    search = (await client.get("/api/v1/search", params={"q": "Начало"})).json()
    assert search["total"] == 2

    # Редактирование: форма предзаполнена.
    edit_form = await client.get(f"/entity/{entity_id}/edit")
    assert edit_form.status_code == 200
    assert 'value="Начало"' in edit_form.text
    assert "tmdb:movie:27205" in edit_form.text
    assert "Фантастика, Боевик" in edit_form.text
    assert "мечта, ограбление" in edit_form.text
    assert "tagline" in edit_form.text

    edit_data = {
        "category_id": str(film_id),
        "title": "Начало",
        "year": "2010",
        "end_year": "",
        "description": "Новое описание.",
        "poster_url": "",
        "titles_text": "Inception | en",
        "external_ids_text": "tmdb:movie:27205",
        "meta__genres": "Драма",
        "meta__keywords": "сон",
        "meta__countries": "",
        "meta__runtime_minutes": "149",
        "meta_extra": "",
    }
    edited = await _post(client, f"/entity/{entity_id}/edit", edit_data)
    edit_location = _location(edited)
    assert _query(edit_location).get("notice") == "Изменения сохранены"
    edited_card = await client.get(edit_location)
    assert "Новое описание." in edited_card.text
    assert "Драма" in edited_card.text
    assert "сон" in edited_card.text
    assert "Фантастика" not in edited_card.text
    assert "Tagline" not in edited_card.text
    assert "149" in edited_card.text
    assert "Inception" in edited_card.text
    assert "148" not in edited_card.text
    detail = await _detail(client, entity_id)
    assert detail["description"] == "Новое описание."
    assert detail["meta"] == {"genres": ["Драма"], "keywords": ["сон"], "runtime_minutes": 149}
    assert [t["title"] for t in detail["titles"] if not t["is_primary"]] == ["Inception"]

    # Ошибки валидации формы (остаются на странице формы, 200).
    error_cases: list[tuple[dict[str, Any], str]] = [
        ({**create_data, "title": ""}, "Укажите название"),
        ({**create_data, "category_id": ""}, "Выберите категорию"),
        ({**create_data, "year": "не год"}, "Год должен быть числом"),
        ({**create_data, "meta__runtime_minutes": "abc"}, "должно быть числом"),
        ({**create_data, "meta_extra": "{не json"}, "некорректный JSON"),
        ({**create_data, "meta_extra": "[1, 2]"}, "JSON-объектом"),
        ({**create_data, "external_ids_text": "без двоеточия"}, "Внешний ID должен быть"),
    ]
    for data, expected in error_cases:
        result = await _post(client, "/entity/new", data)
        assert result.status_code == 200, expected
        assert expected in result.text, (expected, result.text[:500])

    # Ошибка в форме редактирования.
    bad_edit = await _post(client, f"/entity/{entity_id}/edit", {**edit_data, "meta_extra": "oops"})
    assert bad_edit.status_code == 200
    assert "некорректный JSON" in bad_edit.text
    bad_edit_title = await _post(client, f"/entity/{entity_id}/edit", {**edit_data, "title": " "})
    assert bad_edit_title.status_code == 200
    assert "Укажите название" in bad_edit_title.text


async def test_web_entity_card_actions(client: AsyncClient) -> None:
    film = await _create(
        client,
        category="film",
        title="Начало",
        year=2010,
        description="Описание фильма.",
        meta={"genres": ["Фантастика"]},
    )
    film_id = film["id"]
    person = await _create(client, category="person", title="Кристофер Нолан")
    person_id = person["id"]
    other = await _create(client, category="film", title="Довод", year=2020)
    other_id = other["id"]

    card = await client.get(f"/entity/{film_id}")
    assert card.status_code == 200
    html = card.text
    assert "Описание фильма." in html
    assert "Без оценки" in html
    assert "Сущность пока не входит ни в один список." in html
    assert "Рецензий пока нет." in html
    # Связи скрыты под спойлерами по типам и подгружаются HTMX только при открытии.
    assert "Связей пока нет." in html
    assert f'hx-get="/entity/{film_id}/relation-form"' in html
    assert 'hx-trigger="toggle once"' in html
    assert f'action="/entity/{film_id}/relations"' not in html
    assert "Добавить связь" in await _relations(client, film_id)
    form_partial = await client.get(f"/entity/{film_id}/relation-form")
    assert f'action="/entity/{film_id}/relations"' in form_partial.text
    # Блок «Описание» доступен для редактирования и при пустом описании.
    assert "Редактировать описание" in html
    assert f'action="/entity/{film_id}/description"' in html
    # Блок загрузки обложки — сразу под постером, выше рейтинга.
    assert html.index('class="entity-poster"') < html.index("Загрузить обложку") < html.index("rating-box")
    assert "Довод (2020)" not in html  # подсказки datalist загружаются только с формой связи
    form_partial_before = await client.get(f"/entity/{film_id}/relation-form")
    assert f"Довод (2020) — #{other_id}" in form_partial_before.text

    # ---- Оценка ----
    rating = await _post(client, f"/entity/{film_id}/rating", {"score": "9"})
    rating_location = _location(rating)
    assert _query(rating_location).get("notice") == "Оценка 9/10 сохранена"
    rated_card = await client.get(rating_location)
    assert "9 / 10" in rated_card.text
    assert 'class="score-btn active"' in rated_card.text
    assert "★" in rated_card.text

    bad_rating = await _post(client, f"/entity/{film_id}/rating", {"score": "11"})
    bad_location = _location(bad_rating)
    assert "Оценка должна быть от 1 до 10" in _query(bad_location).get("error", "")
    missing_rating = await _post(client, f"/entity/{film_id}/rating", {"score": ""})
    assert "Оценка должна быть числом" in _query(_location(missing_rating)).get("error", "")

    cleared = await _post(client, f"/entity/{film_id}/rating/delete")
    assert _query(_location(cleared)).get("notice") == "Оценка сброшена"
    assert "Без оценки" in (await client.get(f"/entity/{film_id}")).text
    # Повторная оценка для дальнейших проверок фильтрации.
    await _post(client, f"/entity/{film_id}/rating", {"score": "8"})

    # ---- Рецензии ----
    review_data = {
        "next": f"/entity/{film_id}",
        "source": "kinopoisk",
        "author": "Иван Петров",
        "title": "Отличное кино",
        "body": "Подробный текст рецензии про сны.",
        "normalized_score": "8.5",
        "original_score": "8/10",
        "published_at": "2024-05-01",
        "url": "https://example.com/review/1",
        "is_spoiler": "1",
    }
    review_response = await _post(client, f"/entity/{film_id}/reviews", review_data)
    assert _query(_location(review_response)).get("notice") == "Рецензия сохранена"
    with_review = await client.get(f"/entity/{film_id}")
    assert "Иван Петров" in with_review.text
    assert "Отличное кино" in with_review.text
    assert "kinopoisk" in with_review.text
    assert "Показать рецензию (содержит спойлеры)" in with_review.text
    assert "Подробный текст рецензии про сны." in with_review.text
    assert "01.05.2024" in with_review.text
    assert "8/10" in with_review.text
    assert "https://example.com/review/1" in with_review.text

    # Обычная рецензия без спойлера.
    plain_review = await _post(
        client,
        f"/entity/{film_id}/reviews",
        {
            "next": f"/entity/{film_id}",
            "source": "local",
            "author": "Я",
            "body": "Коротко и без спойлеров.",
            "published_at": "2024-06-02T15:30:00+03:00",
        },
    )
    assert _query(_location(plain_review)).get("notice") == "Рецензия сохранена"
    reviews_card = await client.get(f"/entity/{film_id}")
    assert "Коротко и без спойлеров." in reviews_card.text
    assert "02.06.2024" in reviews_card.text
    assert reviews_card.text.count("review-card") >= 2

    empty_review = await _post(
        client, f"/entity/{film_id}/reviews", {"next": f"/entity/{film_id}", "body": "   "}
    )
    assert "Текст рецензии не может быть пустым" in _query(_location(empty_review)).get("error", "")
    bad_score_review = await _post(
        client,
        f"/entity/{film_id}/reviews",
        {"next": f"/entity/{film_id}", "body": "Текст", "normalized_score": "12"},
    )
    assert "от 1 до 10" in _query(_location(bad_score_review)).get("error", "")
    bad_score_text = await _post(
        client,
        f"/entity/{film_id}/reviews",
        {"next": f"/entity/{film_id}", "body": "Текст", "normalized_score": "abc"},
    )
    assert "должна быть числом" in _query(_location(bad_score_text)).get("error", "")
    bad_date = await _post(
        client,
        f"/entity/{film_id}/reviews",
        {"next": f"/entity/{film_id}", "body": "Текст", "published_at": "вчера"},
    )
    assert "Некорректная дата" in _query(_location(bad_date)).get("error", "")

    detail = await _detail(client, film_id)
    assert len(detail["reviews"]) == 2
    spoiler_review = next(review for review in detail["reviews"] if review["source"] == "kinopoisk")
    assert spoiler_review["is_spoiler"] is True
    assert spoiler_review["normalized_score"] == 8.5
    assert spoiler_review["published_at"].startswith("2024-05-01T00:00:00")

    delete_review = await _post(
        client,
        f"/reviews/{spoiler_review['id']}/delete",
        {"next": f"/entity/{film_id}"},
    )
    assert _query(_location(delete_review)).get("notice") == "Рецензия удалена"
    after_delete = await client.get(f"/entity/{film_id}")
    assert "Иван Петров" not in after_delete.text
    assert "Коротко и без спойлеров." in after_delete.text

    # ---- Списки ----
    system_lists = await _lists(client)
    completed_id = next(item["id"] for item in system_lists if item["system_code"] == "completed")
    add_list = await _post(
        client,
        f"/entity/{film_id}/lists",
        {"next": f"/entity/{film_id}", "list_id": str(completed_id), "dated_at": "2024-01-15"},
    )
    assert _query(_location(add_list)).get("notice") == "Добавлено в список"
    membership_card = await client.get(f"/entity/{film_id}")
    assert "Просмотрено" in membership_card.text
    assert 'class="memberships-line"' in membership_card.text
    assert 'class="membership-item"' in membership_card.text
    # В карточке даты не редактируются: только подсказка и одна строка списков.
    assert 'title="В списке с 15.01.2024"' in membership_card.text
    assert 'value="2024-01-15"' not in membership_card.text
    assert f"/lists/{completed_id}/items/{film_id}/date" not in membership_card.text
    assert f"/lists/{completed_id}/items/{film_id}/remove" in membership_card.text
    assert f'action="/entity/{film_id}/lists"' in membership_card.text
    assert 'name="dated_at"' not in membership_card.text

    date_update = await _post(
        client,
        f"/lists/{completed_id}/items/{film_id}/date",
        {"next": "/lists/planned", "dated_at": "2024-02-20"},
    )
    assert _query(_location(date_update)).get("notice") == "Дата обновлена"
    updated_card = await client.get(f"/entity/{film_id}")
    assert 'title="В списке с 20.02.2024"' in updated_card.text
    assert 'value="2024-02-20"' not in updated_card.text
    # Редактирование даты осталось только на странице списка.
    completed_slug = next(item["slug"] for item in await _lists(client) if item["id"] == completed_id)
    list_page = await client.get(f"/lists/{completed_slug}?sort=dated_desc")
    assert 'value="2024-02-20"' in list_page.text
    assert f'action="/lists/{completed_id}/items/{film_id}/date"' in list_page.text

    bad_list_add = await _post(
        client,
        f"/entity/{film_id}/lists",
        {"next": f"/entity/{film_id}", "list_id": str(completed_id), "dated_at": "не дата"},
    )
    assert "Некорректная дата" in _query(_location(bad_list_add)).get("error", "")
    missing_list = await _post(
        client, f"/entity/{film_id}/lists", {"next": f"/entity/{film_id}", "list_id": ""}
    )
    assert "Выберите список" in _query(_location(missing_list)).get("error", "")

    remove_from_list = await _post(
        client,
        f"/lists/{completed_id}/items/{film_id}/remove",
        {"next": f"/entity/{film_id}"},
    )
    assert _query(_location(remove_from_list)).get("notice") == "Удалено из списка"
    removed_card = await client.get(f"/entity/{film_id}")
    assert f"/lists/{completed_id}/items/{film_id}/date" not in removed_card.text

    # ---- Связи ----
    relation_response = await _post(
        client,
        f"/entity/{film_id}/relations",
        {
            "next": f"/entity/{film_id}",
            "relation_type": "starring",
            "to_entity_ref": f"Кристофер Нолан — #{person_id}",
            "position": "",
            "attributes": '{"character": "Дом Кобб"}',
        },
    )
    relation_location = _location(relation_response)
    assert _query(relation_location).get("notice") == "Связь добавлена"
    with_relation = await client.get(relation_location)
    assert f"/entity/{film_id}/relations?direction=out&amp;relation_type=starring" in with_relation.text
    assert 'hx-trigger="toggle once"' in with_relation.text
    group_html = (
        await client.get(
            f"/entity/{film_id}/relations",
            params={"direction": "out", "relation_type": "starring"},
        )
    ).text
    assert "В ролях" in group_html and "роль: Дом Кобб" in group_html
    film_relations_html = await _relations(client, film_id)
    assert "В ролях" in film_relations_html
    assert "роль: Дом Кобб" in film_relations_html
    assert f'href="/entity/{person_id}"' in film_relations_html
    film_detail = await _detail(client, film_id)
    assert len(film_detail["relations"]) == 1
    relation_id = film_detail["relations"][0]["id"]
    assert film_detail["relations"][0]["attributes"] == {"character": "Дом Кобб"}
    # Редактирование связи прямо в карточке: позиция и атрибуты.
    relation_edit = await _post(
        client,
        f"/relations/{relation_id}/edit",
        {
            "next": f"/entity/{film_id}",
            "position": "5",
            "attributes": '{"character": "Кобб"}',
        },
    )
    assert _query(_location(relation_edit)).get("notice") == "Связь обновлена"
    edited_relations_html = await _relations(client, film_id)
    assert "роль: Кобб" in edited_relations_html
    assert 'value="5"' in edited_relations_html

    # Обратная сторона связи видна на карточке персоны.
    person_card = await client.get(f"/entity/{person_id}")
    assert person_card.status_code == 200
    person_relations_html = await _relations(client, person_id)
    assert "Снимался в" in person_relations_html
    assert "Начало" in person_relations_html

    film_detail = await _detail(client, film_id)
    assert len(film_detail["relations"]) == 1
    assert film_detail["relations"][0]["attributes"] == {"character": "Кобб"}
    assert film_detail["relations"][0]["position"] == 5

    # Ошибки добавления связи.
    bad_relation_type = await _post(
        client,
        f"/entity/{film_id}/relations",
        {"next": f"/entity/{film_id}", "relation_type": "nope", "to_entity_ref": f"#{person_id}"},
    )
    assert "Выберите тип связи" in _query(_location(bad_relation_type)).get("error", "")
    bad_ref = await _post(
        client,
        f"/entity/{film_id}/relations",
        {"next": f"/entity/{film_id}", "relation_type": "related_to", "to_entity_ref": "что-то непонятное"},
    )
    assert "Выберите сущность" in _query(_location(bad_ref)).get("error", "")
    bad_json = await _post(
        client,
        f"/entity/{film_id}/relations",
        {
            "next": f"/entity/{film_id}",
            "relation_type": "related_to",
            "to_entity_ref": f"#{other_id}",
            "attributes": "{oops",
        },
    )
    assert "некорректный JSON" in _query(_location(bad_json)).get("error", "")
    bad_position = await _post(
        client,
        f"/entity/{film_id}/relations",
        {
            "next": f"/entity/{film_id}",
            "relation_type": "related_to",
            "to_entity_ref": f"#{other_id}",
            "position": "abc",
        },
    )
    assert "Позиция должна быть целым числом" in _query(_location(bad_position)).get("error", "")

    # Связь related_to с позицией — и удаление.
    related = await _post(
        client,
        f"/entity/{film_id}/relations",
        {
            "next": f"/entity/{film_id}",
            "relation_type": "related_to",
            "to_entity_ref": f"#{other_id}",
            "position": "3",
            "attributes": "{}",
        },
    )
    assert _query(_location(related)).get("notice") == "Связь добавлена"
    detail = await _detail(client, film_id)
    assert len(detail["relations"]) == 2
    related_edge = next(rel for rel in detail["relations"] if rel["relation_type"] == "related_to")
    assert related_edge["position"] == 3
    delete_relation = await _post(
        client, f"/relations/{related_edge['id']}/delete", {"next": f"/entity/{film_id}"}
    )
    assert _query(_location(delete_relation)).get("notice") == "Связь удалена"
    assert f'href="/entity/{other_id}"' not in (await client.get(f"/entity/{film_id}")).text
    assert f'href="/entity/{other_id}"' not in await _relations(client, film_id)

    delete_starring = await _post(client, f"/relations/{relation_id}/delete", {"next": f"/entity/{film_id}"})
    assert _query(_location(delete_starring)).get("notice") == "Связь удалена"
    film_after_relation_delete = await client.get(f"/entity/{film_id}")
    assert f'href="/entity/{person_id}"' not in film_after_relation_delete.text
    assert 'href="/entity/' + str(person_id) + '"' not in await _relations(client, film_id)
    assert ">В ролях <span" not in await _relations(client, film_id)

    # ---- Постер ----
    upload = await _post(
        client,
        f"/entity/{film_id}/poster",
        files={"file": ("poster.png", PNG_DATA, "image/png")},
    )
    upload_location = _location(upload)
    assert _query(upload_location).get("notice") == "Обложка обновлена"
    poster_card = await client.get(upload_location)
    match = re.search(r'<img src="(/media/[^"]+)" class="poster-img poster-lg"', poster_card.text)
    assert match, poster_card.text[:1000]
    media_url = match.group(1)
    media_response = await client.get(media_url)
    assert media_response.status_code == 200
    assert len(media_response.content) > 100
    detail = await _detail(client, film_id)
    assert detail["media"] and detail["media"][0]["path"]
    assert detail["poster_path"] == detail["media"][0]["path"]

    bad_upload = await _post(
        client,
        f"/entity/{film_id}/poster",
        files={"file": ("note.txt", b"this is not an image", "text/plain")},
    )
    bad_upload_location = _location(bad_upload)
    assert "Не удалось сохранить изображение" in _query(bad_upload_location).get("error", "")
    no_file = await _post(client, f"/entity/{film_id}/poster", {})
    assert "Выберите файл изображения" in _query(_location(no_file)).get("error", "")
    # Обложка осталась на месте.
    assert match.group(1) in (await client.get(f"/entity/{film_id}")).text

    # ---- Удаление сущности ----
    delete_response = await _post(client, f"/entity/{film_id}/delete")
    delete_location = _location(delete_response)
    assert _query(delete_location).get("notice") == "Сущность удалена"
    assert (await client.get(f"/entity/{film_id}")).status_code == 404
    # Персона осталась, но без связи.
    person_after = await client.get(f"/entity/{person_id}")
    assert person_after.status_code == 200
    assert "снимался в" not in (await _relations(client, person_id)).lower()


async def test_web_music_cards(client: AsyncClient) -> None:
    artist = await _create(client, category="artist", title="Daft Punk", meta={"countries": ["Франция"]})
    album1 = await _create(client, category="album", title="Random Access Memories", year=2013)
    album2 = await _create(client, category="album", title="Discovery", year=2001)
    song1 = await _create(
        client, category="song", title="Give Life Back to Music", meta={"duration_seconds": 265}
    )
    song2 = await _create(client, category="song", title="The Game of Love", meta={"duration_seconds": 322})
    song3 = await _create(client, category="song", title="One More Time", meta={"duration_seconds": 320})
    song4 = await _create(client, category="song", title="Motherboard")

    await _relate(client, album1["id"], "performed_by", artist["id"])
    await _relate(client, album2["id"], "performed_by", artist["id"])
    await _relate(
        client,
        album1["id"],
        "contains",
        song1["id"],
        position=1,
        attributes={"disc_number": 1, "track_number": 1},
    )
    await _relate(
        client,
        album1["id"],
        "contains",
        song2["id"],
        position=2,
        attributes={"disc_number": 1, "track_number": 2},
    )
    await _relate(
        client,
        album2["id"],
        "contains",
        song3["id"],
        position=1,
        attributes={"track_number": 1},
    )
    await _relate(
        client,
        album2["id"],
        "contains",
        song1["id"],
        position=2,
        attributes={"track_number": 2},
    )

    # Карточка альбома: треклист с длительностями и сортировкой.
    album_card = await client.get(f"/entity/{album1['id']}")
    assert album_card.status_code == 200
    html = album_card.text
    assert "Random Access Memories" in html
    assert "Треклист" in html
    assert "Give Life Back to Music" in html
    assert "4:25" in html
    assert "The Game of Love" in html
    assert "5:22" in html
    assert "Daft Punk" not in html  # связи подгружаются отдельным спойлером
    album_relations_html = await _relations(client, album1["id"])
    assert "Daft Punk" in album_relations_html
    assert "Франция" not in html  # страны артиста не относятся к альбому
    first_idx = html.index("Give Life Back to Music")
    second_idx = html.index("The Game of Love")
    assert first_idx < second_idx

    # Добавление трека в альбом через веб-форму с метаданными связи.
    add_track = await _post(
        client,
        f"/entity/{album1['id']}/relations",
        {
            "next": f"/entity/{album1['id']}",
            "relation_type": "contains",
            "to_entity_ref": f"Motherboard — #{song4['id']}",
            "position": "",
            "attributes": '{"disc_number": 2, "track_number": 1, "duration_seconds": 65}',
        },
    )
    assert _query(_location(add_track)).get("notice") == "Связь добавлена"
    album_with_track = await client.get(f"/entity/{album1['id']}")
    assert "Motherboard" in album_with_track.text
    assert "1:05" in album_with_track.text
    assert "2-1" in album_with_track.text
    assert album_with_track.text.index("The Game of Love") < album_with_track.text.index("Motherboard")

    # Карточка песни: входит в оба альбома (связи подгружаются лениво).
    song_card = await client.get(f"/entity/{song1['id']}")
    assert song_card.status_code == 200
    song_html = song_card.text
    assert f"/entity/{song1['id']}/relations?direction=in&amp;relation_type=contains" in song_html
    assert "Входит в" in song_html  # заголовок спойлера группы
    assert f'href="/entity/{album1["id"]}"' not in song_html
    assert "Random Access Memories" not in song_html
    song_relations = await _relations(client, song1["id"])
    assert "Входит в" in song_relations
    assert f'href="/entity/{album1["id"]}"' in song_relations
    assert f'href="/entity/{album2["id"]}"' in song_relations
    assert "265" in song_html

    # Карточка исполнителя: альбомы спойлерами с треками.
    artist_card = await client.get(f"/entity/{artist['id']}")
    assert artist_card.status_code == 200
    artist_html = artist_card.text
    assert "Альбомы" in artist_html
    assert "спойлеры с треками" in artist_html
    assert artist_html.count('<details class="spoiler-card">') == 2
    assert artist_html.index("Random Access Memories") < artist_html.index("Discovery")
    assert artist_html.split("<datalist")[0].count("Give Life Back to Music") == 2
    assert "One More Time" in artist_html
    assert "4:25" in artist_html
    assert "Франция" in artist_html
    assert "5:22" in artist_html
    # Связи performed_by не выводятся отдельной группой.
    assert "Исполняет" not in artist_html
    # Трек с диском 2 отображается в спойлере альбома.
    assert "Motherboard" in artist_html


async def test_web_series_franchise_audiobook_cards(client: AsyncClient) -> None:
    # ---- Сериал: эпизоды добавляются через форму и группируются по сезонам ----
    series = await _create(client, category="series", title="Ручной сериал", year=2020, end_year=2021)
    ep1 = await _create(client, category="episode", title="Первый эпизод")
    ep2 = await _create(client, category="episode", title="Второй эпизод")
    ep3 = await _create(client, category="episode", title="Эпизод второго сезона")
    add_ep2 = await _post(
        client,
        f"/entity/{series['id']}/relations",
        {
            "next": f"/entity/{series['id']}",
            "relation_type": "contains",
            "to_entity_ref": f"#{ep2['id']}",
            "attributes": '{"season_number": 1, "episode_number": 2}',
        },
    )
    assert _query(_location(add_ep2)).get("notice") == "Связь добавлена"
    add_ep1 = await _post(
        client,
        f"/entity/{series['id']}/relations",
        {
            "next": "/entity/" + str(series["id"]),
            "relation_type": "contains",
            "to_entity_ref": f"#{ep1['id']}",
            "attributes": '{"season_number": 1, "episode_number": 1}',
        },
    )
    assert _query(_location(add_ep1)).get("notice") == "Связь добавлена"
    add_ep3 = await _post(
        client,
        f"/entity/{series['id']}/relations",
        {
            "next": "/entity/" + str(series["id"]),
            "relation_type": "contains",
            "to_entity_ref": f"#{ep3['id']}",
            "attributes": '{"season_number": 2, "episode_number": 1}',
        },
    )
    assert _query(_location(add_ep3)).get("notice") == "Связь добавлена"

    series_card = await client.get(f"/entity/{series['id']}")
    assert series_card.status_code == 200
    series_html = series_card.text
    assert "2020–2021" in series_html
    assert "Сезон 1" in series_html
    assert "Сезон 2" in series_html
    assert "1x01" in series_html and "1x02" in series_html and "2x01" in series_html
    # Внутри сезона эпизоды упорядочены по номеру, сезоны — по номеру.
    assert series_html.index("Сезон 1") < series_html.index("1x01") < series_html.index("1x02")
    assert series_html.index("1x02") < series_html.index("Сезон 2") < series_html.index("2x01")
    assert "Загрузить эпизоды из TMDB" in series_html
    assert f'action="/entity/{series["id"]}/episodes"' in series_html

    # Эпизоды не попадают в обычные группы связей сериала.
    assert "Входит в" not in await _relations(client, series["id"])

    episode_card = await client.get(f"/entity/{ep1['id']}")
    assert episode_card.status_code == 200
    episode_relations = await _relations(client, ep1["id"])
    assert "Входит в" in episode_relations
    assert "Ручной сериал" in episode_relations

    # ---- Франшиза и экранизация ----
    franchise = await _create(client, category="franchise", title="Трилогия", meta={"genres": ["Фантастика"]})
    film = await _create(client, category="film", title="Матрица", year=1999)
    book = await _create(
        client,
        category="book",
        title="Матрица: Книга",
        year=1990,
        description="Оригинальное описание книги.",
    )
    for target, position in ((film["id"], "1"), (book["id"], "2")):
        added = await _post(
            client,
            f"/entity/{franchise['id']}/relations",
            {
                "next": f"/entity/{franchise['id']}",
                "relation_type": "contains",
                "to_entity_ref": f"#{target}",
                "position": position,
            },
        )
        assert _query(_location(added)).get("notice") == "Связь добавлена"

    franchise_card = await client.get(f"/entity/{franchise['id']}")
    assert franchise_card.status_code == 200
    franchise_html = franchise_card.text
    assert "Состав" in franchise_html
    assert "Матрица" in franchise_html
    assert "Матрица: Книга" in franchise_html
    # По умолчанию состав отсортирован по дате выхода: книга (1990) раньше фильма (1999).
    assert franchise_html.index('href="/entity/' + str(book["id"])) < franchise_html.index(
        'href="/entity/' + str(film["id"])
    )
    assert "По дате выхода" in franchise_html
    assert "Порядок просмотра" in franchise_html
    assert "Отредактировать порядок просмотра" in franchise_html
    # В «Составе» есть форма добавления существующей сущности.
    assert "Добавить в коллекцию" in franchise_html
    assert f'action="/entity/{franchise["id"]}/relations"' in franchise_html
    # Состав не дублируется в общих группах связей.
    assert ">Содержит <span" not in franchise_html
    assert ">Содержит <span" not in await _relations(client, franchise["id"])

    # Экранизация: фильм → книга.
    adaptation = await _post(
        client,
        f"/entity/{film['id']}/relations",
        {
            "next": f"/entity/{film['id']}",
            "relation_type": "adaptation_of",
            "to_entity_ref": f"Матрица: Книга — #{book['id']}",
        },
    )
    assert _query(_location(adaptation)).get("notice") == "Связь добавлена"
    film_card = await client.get(f"/entity/{film['id']}")
    assert film_card.status_code == 200
    film_relations = await _relations(client, film["id"])
    assert "Является экранизацией" in film_relations
    assert "Матрица: Книга" in film_relations
    book_card = await client.get(f"/entity/{book['id']}")
    assert book_card.status_code == 200
    book_relations = await _relations(client, book["id"])
    assert "Имеет экранизацию" in book_relations
    assert "Матрица" in book_relations
    # Книга входит в коллекцию (обратная сторона contains) и имеет экранизацию.
    assert "Входит в" in book_relations
    assert "Трилогия" in book_relations

    # Удаление элемента франшизы через кнопку в секции «Состав».
    franchise_detail = await _detail(client, franchise["id"])
    edge = next(
        rel
        for rel in franchise_detail["relations"]
        if rel["relation_type"] == "contains" and rel["entity"]["id"] == film["id"]
    )
    removed = await _post(client, f"/relations/{edge['id']}/delete", {"next": f"/entity/{franchise['id']}"})
    assert _query(_location(removed)).get("notice") == "Связь удалена"
    assert f'href="/entity/{film["id"]}"' not in (await client.get(f"/entity/{franchise['id']}")).text
    # Самосвязь запрещена.
    self_link = await _post(
        client,
        f"/entity/{franchise['id']}/relations",
        {
            "next": f"/entity/{franchise['id']}",
            "relation_type": "related_to",
            "to_entity_ref": f"#{franchise['id']}",
        },
    )
    self_error = _query(_location(self_link)).get("error", "")
    assert self_error
    self_page = await client.get(_location(self_link))
    assert self_error in self_page.text

    # ---- Аудиокнига: вариант книги, общее описание, диктор ----
    narrator = await _create(client, category="person", title="Игорь Князев")
    audiobook = await _create(client, category="audiobook", title="Матрица: Аудиокнига")
    variant = await _post(
        client,
        f"/entity/{audiobook['id']}/relations",
        {
            "next": f"/entity/{audiobook['id']}",
            "relation_type": "variant_of",
            "to_entity_ref": f"#{book['id']}",
        },
    )
    assert _query(_location(variant)).get("notice") == "Связь добавлена"
    narrator_add = await _post(
        client,
        f"/entity/{audiobook['id']}/relations",
        {
            "next": f"/entity/{audiobook['id']}",
            "relation_type": "narrated_by",
            "to_entity_ref": f"#{narrator['id']}",
        },
    )
    assert _query(_location(narrator_add)).get("notice") == "Связь добавлена"

    audio_card = await client.get(f"/entity/{audiobook['id']}")
    assert audio_card.status_code == 200
    audio_html = audio_card.text
    assert "Вариант книги" in audio_html
    assert "Матрица: Книга" in audio_html
    assert "Оригинальное описание книги." in audio_html
    assert "из книги-первоисточника" in audio_html
    audio_relations = await _relations(client, audiobook["id"])
    assert "Читает" in audio_relations
    assert "Игорь Князев" in audio_relations
    assert "Имеет вариант" in await _relations(client, book["id"])

    # Своё описание аудиокниги имеет приоритет над описанием книги.
    patch = await client.patch(
        f"/api/v1/entities/{audiobook['id']}", json={"description": "Своё описание аудиокниги."}
    )
    assert patch.status_code == 200, patch.text
    own_card = await client.get(f"/entity/{audiobook['id']}")
    assert "Своё описание аудиокниги." in own_card.text
    assert "Оригинальное описание книги." not in own_card.text
    assert "из книги-первоисточника" not in own_card.text
    assert "Матрица: Книга" in own_card.text  # блок «Вариант книги» остался


async def test_collection_composition_release_sort_and_watch_order(client: AsyncClient) -> None:
    franchise = await _create(client, category="franchise", title="Коллекция сортировки")
    late = await _create(
        client, category="film", title="Поздний фильм", year=2020, meta={"release_date": "2020-05-01"}
    )
    early = await _create(
        client, category="film", title="Ранний фильм", year=2020, meta={"release_date": "2020-02-10"}
    )
    old = await _create(
        client, category="film", title="Старый фильм", year=2019, meta={"release_date": "2019-12-31"}
    )
    year_only = await _create(
        client, category="film", title="Только год", year=2020, meta={"release_date": "2020"}
    )
    no_date = await _create(client, category="film", title="Без даты")
    same_day = await _create(
        client, category="film", title="Тот же день", year=2020, meta={"release_date": "2020-02-10"}
    )
    positions = {
        late["id"]: "1",
        early["id"]: "2",
        old["id"]: "5",
        year_only["id"]: "4",
        no_date["id"]: "3",
        same_day["id"]: "6",
    }
    for entity_id, position in positions.items():
        added = await _post(
            client,
            f"/entity/{franchise['id']}/relations",
            {
                "next": f"/entity/{franchise['id']}",
                "relation_type": "contains",
                "to_entity_ref": f"#{entity_id}",
                "position": position,
            },
        )
        assert _query(_location(added)).get("notice") == "Связь добавлена"
    detail = await _detail(client, franchise["id"])
    edges = {
        rel["entity"]["id"]: rel
        for rel in detail["relations"]
        if rel["relation_type"] == "contains" and rel["direction"] == "out"
    }
    assert all(rel["watch_position"] is None for rel in edges.values())

    def assert_order(html: str, entity_ids: list[int]) -> None:
        indexes = [html.index(f'href="/entity/{entity_id}"') for entity_id in entity_ids]
        assert indexes == sorted(indexes)

    # По умолчанию всегда сортировка по дате выхода; год считается началом года,
    # записи без даты — в конце, одинаковые даты разрешаются по position.
    default_html = (await client.get(f"/entity/{franchise['id']}")).text
    assert "По дате выхода" in default_html
    assert "Порядок просмотра" in default_html
    assert "Отредактировать порядок просмотра" in default_html
    assert "31.12.2019" in default_html
    assert "10.02.2020" in default_html
    assert "01.05.2020" in default_html
    release_order = [old["id"], year_only["id"], early["id"], same_day["id"], late["id"], no_date["id"]]
    assert_order(default_html, release_order)

    # Без сохранённого порядка просмотра используется исходная позиция (position).
    watch_html = (await client.get(f"/entity/{franchise['id']}?sort=watch")).text
    initial_watch_order = [late["id"], early["id"], no_date["id"], year_only["id"], old["id"], same_day["id"]]
    assert_order(watch_html, initial_watch_order)

    edit_html = (await client.get(f"/entity/{franchise['id']}?sort=watch&edit=1")).text
    assert f'action="/entity/{franchise["id"]}/composition/order"' in edit_html
    assert "data-composition-order-list" in edit_html
    assert 'name="order"' in edit_html
    assert f'value="{edges[late["id"]]["id"]}"' in edit_html
    assert "data-drag-handle" in edit_html and 'draggable="true"' in edit_html
    assert 'data-move="up"' in edit_html and 'data-move="down"' in edit_html
    assert "Сохранить порядок" in edit_html
    assert "Отмена" in edit_html

    new_watch_order = [no_date["id"], same_day["id"], late["id"], old["id"], year_only["id"], early["id"]]
    saved = await _post(
        client,
        f"/entity/{franchise['id']}/composition/order",
        {
            "next": f"/entity/{franchise['id']}?sort=watch",
            "order": [str(edges[entity_id]["id"]) for entity_id in new_watch_order],
        },
    )
    saved_query = _query(_location(saved))
    assert saved_query.get("notice") == "Порядок просмотра сохранён"
    assert saved_query.get("sort") == "watch"
    assert_order((await client.get(_location(saved))).text, new_watch_order)
    # Смена порядка просмотра не влияет на сортировку по дате выхода.
    assert_order((await client.get(f"/entity/{franchise['id']}")).text, release_order)

    detail_after = await _detail(client, franchise["id"])
    relations_by_id = {
        rel["id"]: rel
        for rel in detail_after["relations"]
        if rel["relation_type"] == "contains" and rel["direction"] == "out"
    }
    for expected_position, entity_id in enumerate(new_watch_order, start=1):
        relation = relations_by_id[edges[entity_id]["id"]]
        assert relation["watch_position"] == expected_position

    # Новая запись в коллекции с сохранённым порядком просмотра добавляется в конец.
    new_film = await _create(
        client, category="film", title="Новый фильм", year=2015, meta={"release_date": "2015-03-03"}
    )
    added_new = await _post(
        client,
        f"/entity/{franchise['id']}/relations",
        {
            "next": f"/entity/{franchise['id']}?sort=watch",
            "relation_type": "contains",
            "to_entity_ref": f"#{new_film['id']}",
            "position": "0",
        },
    )
    assert _query(_location(added_new)).get("notice") == "Связь добавлена"
    detail_with_new = await _detail(client, franchise["id"])
    new_edge = next(
        rel
        for rel in detail_with_new["relations"]
        if rel["relation_type"] == "contains" and rel["entity"]["id"] == new_film["id"]
    )
    assert new_edge["watch_position"] == 7
    assert_order(
        (await client.get(f"/entity/{franchise['id']}?sort=watch")).text,
        [*new_watch_order, new_film["id"]],
    )
    # По дате выхода новый фильм (2015) первый, записи без даты остаются в конце.
    assert_order(
        (await client.get(f"/entity/{franchise['id']}")).text,
        [new_film["id"], *release_order],
    )

    # REST API: массовая сортировка и валидация.
    all_edges = [
        rel
        for rel in detail_with_new["relations"]
        if rel["relation_type"] == "contains" and rel["direction"] == "out"
    ]
    by_entity = {rel["entity"]["id"]: rel["id"] for rel in all_edges}
    api_order = [
        early["id"],
        year_only["id"],
        late["id"],
        old["id"],
        same_day["id"],
        new_film["id"],
        no_date["id"],
    ]
    reordered = await client.put(
        f"/api/v1/entities/{franchise['id']}/composition/order",
        json={"relation_ids": [by_entity[entity_id] for entity_id in api_order]},
    )
    assert reordered.status_code == 200, reordered.text
    api_positions = {
        rel["entity"]["id"]: rel["watch_position"]
        for rel in reordered.json()["relations"]
        if rel["relation_type"] == "contains" and rel["direction"] == "out"
    }
    assert api_positions == {entity_id: index for index, entity_id in enumerate(api_order, start=1)}
    assert_order((await client.get(f"/entity/{franchise['id']}?sort=watch")).text, api_order)

    api_ids = [by_entity[entity_id] for entity_id in api_order]
    duplicate = await client.put(
        f"/api/v1/entities/{franchise['id']}/composition/order",
        json={"relation_ids": [api_ids[0], *api_ids]},
    )
    assert duplicate.status_code == 422
    incomplete = await client.put(
        f"/api/v1/entities/{franchise['id']}/composition/order",
        json={"relation_ids": api_ids[:-1]},
    )
    assert incomplete.status_code == 422
    not_collection = await client.put(
        f"/api/v1/entities/{new_film['id']}/composition/order",
        json={"relation_ids": api_ids},
    )
    assert not_collection.status_code == 422


async def test_web_import_and_jobs(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    cats = await _categories(client)
    film_id = cats["film"]["id"]

    # ---- Страница импорта ----
    import_page = await client.get("/import")
    assert import_page.status_code == 200
    assert "TMDB" in import_page.text
    assert "Open Library" in import_page.text
    assert "MusicBrainz" in import_page.text
    assert "настроен" in import_page.text

    # ---- HTMX: поиск по провайдеру ----
    found = await _post(
        client,
        "/import/search",
        {"provider": "tmdb", "query": "Начало", "category_id": str(film_id), "limit": "5"},
    )
    assert found.status_code == 200
    assert "<!doctype" not in found.text.lower()
    assert "Начало" in found.text
    assert "movie:27205" in found.text
    assert 'action="/import/apply"' in found.text
    assert "обложка" in found.text
    assert "Фильм" in found.text
    assert 'href="https://www.themoviedb.org/movie/27205"' in found.text
    assert "Карточка провайдера" in found.text

    empty_query = await _post(client, "/import/search", {"provider": "tmdb", "query": ""})
    assert empty_query.status_code == 200
    assert "Введите запрос для поиска" in empty_query.text

    unknown_provider = await _post(
        client, "/import/search", {"provider": "nope", "query": "Начало", "category_id": str(film_id)}
    )
    assert unknown_provider.status_code == 200
    assert "Неизвестный провайдер" in unknown_provider.text

    # Провайдер не настроен — предупреждение в партиале.
    monkeypatch.setattr(settings, "tmdb_api_key", "")
    not_configured = await _post(
        client, "/import/search", {"provider": "tmdb", "query": "Начало", "category_id": str(film_id)}
    )
    assert not_configured.status_code == 200
    assert "не настроен" in not_configured.text
    assert "TMDB_API_KEY" in not_configured.text
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")

    nothing = await _post(
        client, "/import/search", {"provider": "tmdb", "query": "Ничего", "category_id": str(film_id)}
    )
    assert nothing.status_code == 200
    assert "ничего не найдено" in nothing.text.lower()

    # ---- Применение кандидата ----
    applied = await _post(
        client,
        "/import/apply",
        {
            "provider": "tmdb",
            "external_id": "movie:27205",
            "category_id": str(film_id),
            "mode": "fill_empty",
            "download_media": "1",
        },
    )
    applied_location = _location(applied)
    film_entity_id = _entity_id_from_location(applied_location)
    applied_notice = _query(applied_location).get("notice", "")
    assert "создана" in applied_notice
    assert "связанных сущностей создано: 3" in applied_notice
    film_card = await client.get(applied_location)
    assert film_card.status_code == 200
    film_html = film_card.text
    assert "Начало" in film_html
    assert "Кобб — талантливый вор, крадущий идеи." in film_html
    assert "Боевик, Фантастика" in film_html
    film_relations = await _relations(client, film_entity_id)
    assert "Снят режиссёром" in film_relations
    assert "Кристофер Нолан" in film_relations
    assert ">В ролях <span" in film_relations
    assert "роль: Дом Кобб" in film_relations
    assert "Написан сценаристом" in film_relations
    assert re.search(r'<img src="/media/[^"]+" class="poster-img poster-lg"', film_html)
    assert "8.4" in film_html  # внешний рейтинг TMDB
    # IMDb ID показывается только в блоке внешних ID, без дублирующей строки характеристик.
    assert "<th>IMDb ID</th>" not in film_html
    assert "https://www.imdb.com/title/tt1375666/" in film_html
    film_detail = (await client.get(f"/api/v1/entities/{film_entity_id}")).json()
    assert film_detail["meta"]["imdb_id"] == "tt1375666"

    missing_apply = await _post(client, "/import/apply", {"provider": "tmdb", "external_id": ""})
    missing_location = _location(missing_apply)
    assert _query(missing_location).get("error") == "Не выбрана запись провайдера"
    assert "Не выбрана запись провайдера" in (await client.get(missing_location)).text

    failed_apply = await _post(
        client,
        "/import/apply",
        {"provider": "tmdb", "external_id": "movie:999", "category_id": str(film_id)},
    )
    failed_location = _location(failed_apply)
    assert _query(failed_location).get("error")
    assert "alert-danger" in (await client.get(failed_location)).text

    # ---- Пакетный импорт: dry-run ----
    dry = await _post(
        client,
        "/import/batch",
        {
            "batch_lines": "tmdb movie:27205 film\ntmdb tv:1396 series\n",
            "mode": "fill_empty",
            "download_media": "1",
            "dry_run": "1",
        },
    )
    assert dry.status_code == 200
    assert "<!doctype" not in dry.text.lower()
    assert "dry-run" in dry.text
    assert "movie:27205" in dry.text
    assert "tv:1396" in dry.text
    assert "создать" in dry.text
    # В dry-run ничего не создалось: сериала в базе нет.
    assert (await client.get("/api/v1/search", params={"q": "Во все тяжкие"})).json()["total"] == 0
    # А фильм уже был импортирован выше — для него план «обновить».
    assert "обновить" in dry.text
    assert f"/entity/{film_entity_id}" in dry.text

    # Ошибки и границы пакета.
    no_lines = await _post(client, "/import/batch", {"batch_lines": "  \n# комментарий\n"})
    assert "Добавьте хотя бы одну строку" in no_lines.text
    problems = await _post(client, "/import/batch", {"batch_lines": "tmdb\n"})
    assert "Проблемы в строках" in problems.text
    assert "нужен формат" in problems.text
    too_many = await _post(
        client, "/import/batch", {"batch_lines": "tmdb movie:27205 film\n" * 101 + "tmdb\n"}
    )
    assert "не более 100 записей" in too_many.text

    # ---- Пакетный импорт: запись и идемпотентность ----
    batch = await _post(
        client,
        "/import/batch",
        {
            "batch_lines": "tmdb tv:1396 series\ntmdb movie:999 film\n",
            "mode": "fill_empty",
            "download_media": "1",
        },
    )
    assert batch.status_code == 200
    assert "создано: 1" in batch.text
    assert "ошибок: 1" in batch.text
    assert "tv:1396" in batch.text
    assert "movie:999" in batch.text
    assert "обложка: stored" in batch.text
    assert "связанных сущностей создано" in batch.text

    repeat = await _post(
        client,
        "/import/batch",
        {"batch_lines": "tmdb tv:1396 series\n", "mode": "fill_empty", "download_media": "0"},
    )
    assert repeat.status_code == 200
    assert "обновлено: 1" in repeat.text
    assert "tv:1396" in repeat.text

    series_search = (await client.get("/api/v1/search", params={"q": "Во все тяжкие"})).json()
    assert series_search["total"] == 1
    series_entity_id = series_search["items"][0]["id"]

    # ---- Подбор по списку названий ----
    resolved = await _post(
        client,
        "/import/resolve",
        {
            "resolve_lines": "Начало | 2010\nНеизвестное | abc\n | 2000\n",
            "provider": "tmdb",
            "category_id": str(film_id),
        },
    )
    assert resolved.status_code == 200
    assert "Начало" in resolved.text
    assert "movie:27205" in resolved.text
    assert "рекомендуется" in resolved.text
    assert 'href="https://www.themoviedb.org/movie/27205"' in resolved.text
    assert "Проблемы в строках" in resolved.text
    assert "год указан не цифрами" in resolved.text
    assert "пустое название" in resolved.text
    assert f"категория #{film_id}" in resolved.text

    empty_resolve = await _post(client, "/import/resolve", {"resolve_lines": "", "provider": "tmdb"})
    assert "Добавьте хотя бы одну строку" in empty_resolve.text

    # ---- Обогащение из провайдера ----
    manual = await _create(client, category="film", title="Начало", force=True)
    enrich_response = await _post(client, f"/entity/{manual['id']}/enrich")
    enrich_location = _location(enrich_response)
    assert "поставлено в очередь" in _query(enrich_location).get("notice", "")
    assert enrich_location.startswith("/jobs")
    jobs_before = (await client.get("/api/v1/jobs")).json()
    enrich_job = next(job for job in jobs_before if job["type"] == "enrich_batch")
    assert enrich_job["status"] == "queued"
    assert enrich_job["payload"]["items"] == [{"entity_id": manual["id"]}]
    assert enrich_job["payload"]["mode"] == "fill_empty"
    jobs_page = await client.get("/jobs")
    assert "Обогащение из провайдеров" in jobs_page.text
    assert f"#{enrich_job['id']}" in jobs_page.text
    assert "queued" in jobs_page.text

    # У шаблона «Персона» нет провайдеров.
    person = await _create(client, category="person", title="Без провайдеров")
    no_provider = await _post(client, f"/entity/{person['id']}/enrich")
    no_provider_location = _location(no_provider)
    assert "нет провайдеров" in _query(no_provider_location).get("error", "")

    # Выполняем задание воркером.
    await _run_next_job(client, "enrich_batch")
    jobs_after = (await client.get("/api/v1/jobs")).json()
    enrich_job_after = next(job for job in jobs_after if job["id"] == enrich_job["id"])
    assert enrich_job_after["status"] == "succeeded", enrich_job_after
    assert enrich_job_after["result"]["succeeded"] == 1
    enriched_card = await client.get(f"/entity/{manual['id']}")
    assert "Кобб — талантливый вор, крадущий идеи." in enriched_card.text
    assert "Боевик, Фантастика" in enriched_card.text
    assert "В ролях" in await _relations(client, manual["id"])
    assert re.search(r'<img src="/media/[^"]+" class="poster-img poster-lg"', enriched_card.text)
    jobs_page_after = await client.get("/jobs")
    assert "succeeded" in jobs_page_after.text
    assert "успешно: 1" in jobs_page_after.text

    # ---- Загрузка эпизодов сериала по запросу ----
    series_card = await client.get(f"/entity/{series_entity_id}")
    assert "Эпизоды ещё не загружены" in series_card.text
    assert "Сезонов" in series_card.text and "5" in series_card.text
    series_episodes = await _post(
        client,
        f"/entity/{series_entity_id}/episodes",
        {"season_numbers": "1", "download_media": "1"},
    )
    episodes_location = _location(series_episodes)
    assert episodes_location.startswith("/jobs")
    assert "на загрузку эпизодов" in _query(episodes_location).get("notice", "")
    jobs_now = (await client.get("/api/v1/jobs")).json()
    episodes_job = next(job for job in jobs_now if job["type"] == "load_episodes")
    assert episodes_job["payload"] == {
        "entity_id": series_entity_id,
        "season_numbers": [1],
        "download_media": True,
    }
    await _run_next_job(client, "load_episodes")
    series_after = await client.get(f"/entity/{series_entity_id}")
    assert "Сезон 1" in series_after.text
    assert "Пилот" in series_after.text
    assert "Кот в мешке" in series_after.text
    assert "1x01" in series_after.text and "1x02" in series_after.text
    assert "Эпизоды ещё не загружены" not in series_after.text
    episode_match = re.search(r'<a href="/entity/(\d+)">Пилот</a>', series_after.text)
    assert episode_match, series_after.text[:2000]
    episode_page = await client.get(f"/entity/{episode_match.group(1)}")
    assert episode_page.status_code == 200
    assert "Первый эпизод" in episode_page.text
    assert "2008" in episode_page.text
    episode_detail = await _detail(client, int(episode_match.group(1)))
    assert episode_detail["meta"]["season_number"] == 1
    assert episode_detail["meta"]["episode_number"] == 1
    # Эпизоды загружаются только для сериалов.
    not_series = await _post(client, f"/entity/{film_entity_id}/episodes", {"season_numbers": "1"})
    assert "только у сериала" in _query(_location(not_series)).get("error", "")

    # Задание обогащения автосоздаёт сериал? Нет — проверяем, что задание эпизодов завершилось.
    jobs_list = (await client.get("/api/v1/jobs")).json()
    episodes_job_after = next(job for job in jobs_list if job["id"] == episodes_job["id"])
    assert episodes_job_after["status"] == "succeeded", episodes_job_after
    assert episodes_job_after["result"]["created"] == 2
    jobs_page_done = await client.get("/jobs")
    assert "Загрузка эпизодов" in jobs_page_done.text
    assert "создано: 2" in jobs_page_done.text

    # ---- Переиндексация ----
    reindex = await _post(client, "/admin/reindex")
    reindex_location = _location(reindex)
    assert "переиндексацию" in _query(reindex_location).get("notice", "")
    jobs_now = (await client.get("/api/v1/jobs")).json()
    reindex_job = next(job for job in jobs_now if job["type"] == "reindex")
    await _run_next_job(client, "reindex")
    reindex_after = (await client.get(f"/api/v1/jobs/{reindex_job['id']}")).json()
    assert reindex_after["status"] == "succeeded"
    assert reindex_after["result"]["rebuilt"] >= 2
    jobs_page_reindex = await client.get("/jobs")
    assert "Переиндексация поиска" in jobs_page_reindex.text
    assert f"пересобрано: {reindex_after['result']['rebuilt']}" in jobs_page_reindex.text

    # ---- Удаление заданий ----
    delete_job = await _post(client, f"/jobs/{reindex_job['id']}/delete")
    assert _query(_location(delete_job)).get("notice") == "Задание удалено"
    assert (await client.get(f"/api/v1/jobs/{reindex_job['id']}")).status_code == 404

    async with get_sessionmaker()() as session:
        job_row = await session.get(Job, episodes_job["id"])
        assert job_row is not None
        job_row.status = "running"
        await session.commit()
    running_delete = await _post(client, f"/jobs/{episodes_job['id']}/delete")
    running_location = _location(running_delete)
    assert "Нельзя удалить выполняющееся задание" in _query(running_location).get("error", "")
    assert f"#{episodes_job['id']}" in (await client.get("/jobs")).text
    # Возвращаем статус, чтобы удалить задание штатно.
    async with get_sessionmaker()() as session:
        job_row = await session.get(Job, episodes_job["id"])
        assert job_row is not None
        job_row.status = "failed"
        await session.commit()
    final_delete = await _post(client, f"/jobs/{episodes_job['id']}/delete")
    assert _query(_location(final_delete)).get("notice") == "Задание удалено"

    missing_job = await _post(client, "/jobs/99999/delete")
    missing_job_location = _location(missing_job)
    assert "не найдено" in _query(missing_job_location).get("error", "").lower()


async def test_web_lists_categories_and_stats(client: AsyncClient) -> None:
    film_a = await _create(client, category="film", title="Фильм А", year=2005, meta={"genres": ["Драма"]})
    film_v = await _create(
        client,
        category="film",
        title="Фильм В",
        year=2020,
        meta={"genres": ["Комедия"], "countries": ["Россия"]},
    )

    # ---- Списки ----
    created = await _post(client, "/lists", {"name": "Лучшие фильмы", "description": "Подборка"})
    created_location = _location(created)
    assert _query(created_location).get("notice") == "Список создан"
    assert "/lists/luchshie-filmy" in created_location
    list_page = await client.get(created_location)
    assert list_page.status_code == 200
    assert "Лучшие фильмы" in list_page.text
    assert "пользовательский" in list_page.text
    assert "Список пуст." in list_page.text
    custom_list = next(item for item in await _lists(client) if item["name"] == "Лучшие фильмы")
    list_id = custom_list["id"]

    add_item = await _post(
        client,
        f"/lists/{list_id}/items",
        {
            "next": f"/lists/{custom_list['slug']}",
            "entity_ref": f"Фильм А — #{film_a['id']}",
            "dated_at": "2024-03-01",
        },
    )
    add_location = _location(add_item)
    assert _query(add_location).get("notice") == "Добавлено в список"
    list_with_item = await client.get(add_location)
    assert _list_item_titles(list_with_item.text) == ["Фильм А"]
    assert 'value="2024-03-01"' in list_with_item.text
    assert "2005" in list_with_item.text
    assert 'class="list-col-category small">Фильм</div>' in list_with_item.text
    assert 'class="list-col-year small">2005</div>' in list_with_item.text

    add_second = await _post(
        client,
        f"/lists/{list_id}/items",
        {"next": f"/lists/{custom_list['slug']}", "entity_ref": f"#{film_v['id']}", "dated_at": "2024-01-01"},
    )
    assert _query(_location(add_second)).get("notice") == "Добавлено в список"
    by_title = await client.get(f"/lists/{custom_list['slug']}?sort=title")
    assert _list_item_titles(by_title.text) == ["Фильм А", "Фильм В"]
    by_dated_desc = await client.get(f"/lists/{custom_list['slug']}?sort=dated_desc")
    assert _list_item_titles(by_dated_desc.text) == ["Фильм А", "Фильм В"]
    by_dated_asc = await client.get(f"/lists/{custom_list['slug']}?sort=dated_asc")
    assert _list_item_titles(by_dated_asc.text) == ["Фильм В", "Фильм А"]
    by_year_desc = await client.get(f"/lists/{custom_list['slug']}?sort=year_desc")
    assert _list_item_titles(by_year_desc.text) == ["Фильм В", "Фильм А"]
    by_year_asc = await client.get(f"/lists/{custom_list['slug']}?sort=year_asc")
    assert _list_item_titles(by_year_asc.text) == ["Фильм А", "Фильм В"]

    # Сортировка по оценкам (сначала высокие / сначала низкие, без оценки — в конце).
    await client.put(f"/api/v1/entities/{film_a['id']}/rating", json={"score": 4})
    await client.put(f"/api/v1/entities/{film_v['id']}/rating", json={"score": 9})
    by_rating_desc = await client.get(f"/lists/{custom_list['slug']}?sort=rating_desc")
    assert _list_item_titles(by_rating_desc.text) == ["Фильм В", "Фильм А"]
    assert _sort_links(by_rating_desc.text)["rating"] == (
        f"/lists/{custom_list['slug']}?sort=rating_asc",
        "Оценка ↓",
    )
    by_rating_asc = await client.get(f"/lists/{custom_list['slug']}?sort=rating_asc")
    assert _list_item_titles(by_rating_asc.text) == ["Фильм А", "Фильм В"]
    assert _sort_links(by_rating_asc.text)["rating"] == (
        f"/lists/{custom_list['slug']}?sort=rating_desc",
        "Оценка ↑",
    )
    api_rating_desc = await client.get(f"/api/v1/lists/{custom_list['slug']}", params={"sort": "rating_desc"})
    assert [item["entity"]["title"] for item in api_rating_desc.json()["items"]] == ["Фильм В", "Фильм А"]
    await client.delete(f"/api/v1/entities/{film_a['id']}/rating")
    await client.delete(f"/api/v1/entities/{film_v['id']}/rating")

    # Неизвестная сортировка не ломает страницу.
    bad_sort = await client.get(f"/lists/{custom_list['slug']}?sort=nope")
    assert bad_sort.status_code == 200
    assert _list_item_titles(bad_sort.text) == ["Фильм А", "Фильм В"]

    date_change = await _post(
        client,
        f"/lists/{list_id}/items/{film_a['id']}/date",
        {"next": f"/lists/{custom_list['slug']}", "dated_at": "2024-04-02"},
    )
    assert _query(_location(date_change)).get("notice") == "Дата обновлена"
    assert 'value="2024-04-02"' in (await client.get(f"/lists/{custom_list['slug']}")).text
    bad_date = await _post(
        client,
        f"/lists/{list_id}/items/{film_a['id']}/date",
        {"next": f"/lists/{custom_list['slug']}", "dated_at": ""},
    )
    bad_date_location = _location(bad_date)
    assert "Укажите дату" in _query(bad_date_location).get("error", "")
    missing_item = await _post(
        client,
        f"/lists/{list_id}/items/99999/date",
        {"next": f"/lists/{custom_list['slug']}", "dated_at": "2024-04-02"},
    )
    assert "не найдена" in _query(_location(missing_item)).get("error", "")

    bad_add = await _post(
        client,
        f"/lists/{list_id}/items",
        {"next": f"/lists/{custom_list['slug']}", "entity_ref": "мусор"},
    )
    assert "Выберите сущность" in _query(_location(bad_add)).get("error", "")

    renamed = await _post(
        client,
        f"/lists/{list_id}/update",
        {"name": "Лучшие фильмы 2", "description": "Новое описание"},
    )
    renamed_location = _location(renamed)
    assert _query(renamed_location).get("notice") == "Список обновлён"
    renamed_page = await client.get(renamed_location)
    assert "Лучшие фильмы 2" in renamed_page.text
    assert "Новое описание" in renamed_page.text

    empty_list_create = await _post(client, "/lists", {"name": "  "})
    assert "Укажите название списка" in _query(_location(empty_list_create)).get("error", "")
    duplicate_list = await _post(client, "/lists", {"name": "Лучшие фильмы 2"})
    assert "уже существует" in _query(_location(duplicate_list)).get("error", "")

    remove_item = await _post(
        client,
        f"/lists/{list_id}/items/{film_v['id']}/remove",
        {"next": f"/lists/{custom_list['slug']}"},
    )
    assert _query(_location(remove_item)).get("notice") == "Удалено из списка"
    assert _list_item_titles((await client.get(f"/lists/{custom_list['slug']}")).text) == ["Фильм А"]
    missing_remove = await _post(
        client,
        f"/lists/{list_id}/items/{film_v['id']}/remove",
        {"next": f"/lists/{custom_list['slug']}"},
    )
    assert "не найдена" in _query(_location(missing_remove)).get("error", "")

    # Системный список удалить нельзя.
    system_lists = await _lists(client)
    als_completed = next(item for item in system_lists if item["system_code"] == "completed")
    system_delete = await _post(client, f"/lists/{als_completed['id']}/delete")
    system_location = _location(system_delete)
    assert "Системный список удалить нельзя" in _query(system_location).get("error", "")
    assert "Системный список удалить нельзя" in (await client.get(system_location)).text

    # Удаление пользовательского списка.
    delete_list = await _post(client, f"/lists/{list_id}/delete")
    delete_location = _location(delete_list)
    assert _query(delete_location).get("notice") == "Список удалён"
    assert (await client.get(f"/lists/{custom_list['slug']}")).status_code == 404
    # Сущность осталась в базе.
    assert (await client.get(f"/entity/{film_a['id']}")).status_code == 200

    # ---- Категории ----
    new_category = await _post(
        client,
        "/categories",
        {
            "name": "Компьютерные игры",
            "section": "other",
            "template": "franchise",
            "description": "Игры и серии игр",
        },
    )
    category_location = _location(new_category)
    assert _query(category_location).get("notice") == "Категория создана"
    categories_page = await client.get(category_location)
    assert "Компьютерные игры" in categories_page.text
    assert "пользовательская" in categories_page.text
    custom_category = next(
        item for item in (await _categories(client)).values() if item["name"] == "Компьютерные игры"
    )
    assert custom_category["slug"] == "kompyuternye-igry"
    assert custom_category["is_system"] is False

    # Создаём сущность в пользовательской категории через форму.
    game = await _post(
        client,
        "/entity/new",
        {
            "category_id": str(custom_category["id"]),
            "title": "Игра 1",
            "year": "2023",
            "meta__genres": "RPG, Фэнтези",
            "meta__countries": "Япония",
            "titles_text": "",
            "external_ids_text": "",
            "meta_extra": "",
        },
    )
    game_location = _location(game)
    game_id = _entity_id_from_location(game_location)
    game_card = await client.get(game_location)
    assert "Компьютерные игры" in game_card.text
    assert "Коллекция" in game_card.text
    assert "RPG, Фэнтези" in game_card.text
    search_custom = await client.get("/search?category=kompyuternye-igry")
    assert _card_titles(search_custom.text) == ["Игра 1"]

    # Категорию с сущностями удалить нельзя.
    blocked_delete = await _post(client, f"/categories/{custom_category['id']}/delete")
    blocked_location = _location(blocked_delete)
    assert "Нельзя удалить категорию, в которой есть сущности" in _query(blocked_location).get("error", "")
    assert custom_category["name"] in (await client.get(blocked_location)).text

    # Ошибки создания категории.
    blank_category = await _post(client, "/categories", {"name": "", "section": "other", "template": "book"})
    assert "Укажите название категории" in _query(_location(blank_category)).get("error", "")
    bad_section = await _post(
        client, "/categories", {"name": "Плохая", "section": "nope", "template": "book"}
    )
    assert "Неизвестный раздел" in _query(_location(bad_section)).get("error", "")
    bad_template = await _post(
        client, "/categories", {"name": "Плохая", "section": "other", "template": "nope"}
    )
    assert "Неизвестный шаблон" in _query(_location(bad_template)).get("error", "")
    duplicate_category = await _post(
        client, "/categories", {"name": "Компьютерные игры", "section": "other", "template": "franchise"}
    )
    assert "уже существует" in _query(_location(duplicate_category)).get("error", "")

    # Удаляем сущность и категорию.
    assert _query(_location(await _post(client, f"/entity/{game_id}/delete"))).get("notice")
    deleted_category = await _post(client, f"/categories/{custom_category['id']}/delete")
    assert _query(_location(deleted_category)).get("notice") == "Категория удалена"
    assert 'href="/search?category=kompyuternye-igry"' not in (await client.get("/categories")).text
    assert all(cat["name"] != "Компьютерные игры" for cat in (await _categories(client)).values())

    # ---- Статистика ----
    await client.put(f"/api/v1/entities/{film_a['id']}/rating", json={"score": 9})
    system_lists = await _lists(client)
    completed_list = next(item for item in system_lists if item["system_code"] == "completed")
    added = await client.post(
        f"/api/v1/lists/{completed_list['id']}/items",
        json={"entity_id": film_a["id"], "dated_at": "2024-01-10"},
    )
    assert added.status_code in {200, 201}, added.text
    await _post(
        client,
        f"/entity/{film_a['id']}/reviews",
        {"next": f"/entity/{film_a['id']}", "body": "Хороший фильм."},
    )

    stats = await client.get("/stats")
    assert stats.status_code == 200
    stats_html = stats.text
    assert "Статистика" in stats_html
    assert "По разделам" in stats_html
    assert "Фильмы и клипы" in stats_html
    assert "По категориям" in stats_html
    assert 'href="/search?category=film"' in stats_html
    assert "Популярные жанры" in stats_html
    assert 'href="/search?genre=' in stats_html
    assert "По годам" in stats_html
    assert 'href="/search?year_from=2005&year_to=2005"' in stats_html
    assert "Недавно добавленные" in stats_html
    assert "Фильм В" in stats_html  # недавние карточки
    assert "9" in stats_html  # оценка / количество
    assert "Фильм А" in stats_html and "Фильм В" in stats_html
    stats_api = (await client.get("/api/v1/stats")).json()
    assert stats_api["total_entities"] == 2
    assert stats_api["total_reviews"] == 1
    assert stats_api["rating"]["rated_count"] == 1
    assert stats_api["rating"]["average"] == 9.0
    # Ссылка на категорию из статистики действительно фильтрует.
    linked = await client.get("/search?category=film")
    assert set(_card_titles(linked.text)) == {"Фильм А", "Фильм В"}


async def test_web_list_sorting_filters_flags_numbering(client: AsyncClient) -> None:
    beta = await _create(client, category="film", title="Бета", year=2010)
    alpha = await _create(client, category="film", title="Альфа", year=2005)
    gamma = await _create(client, category="series", title="Гамма", year=2020)
    await client.put(f"/api/v1/entities/{beta['id']}/rating", json={"score": 9})
    await client.put(f"/api/v1/entities/{alpha['id']}/rating", json={"score": 4})

    created = await _post(client, "/lists", {"name": "Проверка списка"})
    assert _query(_location(created)).get("notice") == "Список создан"
    custom = next(item for item in await _lists(client) if item["name"] == "Проверка списка")
    list_id = custom["id"]
    slug = custom["slug"]
    for entity, dated in ((beta, "2024-03-10"), (alpha, "2024-01-05"), (gamma, "2024-02-20")):
        response = await _post(
            client,
            f"/lists/{list_id}/items",
            {"next": f"/lists/{slug}", "entity_ref": f"#{entity['id']}", "dated_at": dated},
        )
        assert _query(_location(response)).get("notice") == "Добавлено в список"

    page = await client.get(f"/lists/{slug}")
    assert page.status_code == 200
    assert _list_item_titles(page.text) == ["Бета", "Гамма", "Альфа"]
    assert _list_item_numbers(page.text) == [1, 2, 3]
    assert '<div class="list-col-num">№</div>' in page.text
    assert "Записей: 3" in page.text

    # Сортировки и выборки идут в том же порядке, что и поля в строках списка.
    links = _sort_links(page.text)
    assert list(links) == ["title", "rating", "category", "year", "dated", "to_download", "downloaded"]
    assert [text for _, text in links.values()] == [
        "Название",
        "Оценка",
        "Категория",
        "Год",
        "Дата ↓",
        "Скачать",
        "Скачано",
    ]
    filter_labels = [
        unescape(label) for label in re.findall(r'<span class="filter-label">(.*?)</span>', page.text, re.S)
    ]
    assert filter_labels == ["Название", "Оценка", "Категория", "Год", "Дата", "Скачать", "Скачано"]
    assert 'class="filter-field filter-field-title"' in page.text
    assert 'class="filter-field filter-field-date"' in page.text
    assert 'class="filter-field filter-field-flag filter-field-to-download"' in page.text
    assert 'class="filter-field filter-field-flag filter-field-downloaded"' in page.text
    assert 'name="rating" value="9"' in page.text
    assert 'name="category" value="film"' in page.text

    # Сортировка по названию: одна кнопка, повторное нажатие меняет направление.
    assert links["title"][0] == f"/lists/{slug}?sort=title_asc"
    by_title_asc = await client.get(f"/lists/{slug}?sort=title_asc")
    assert _list_item_titles(by_title_asc.text) == ["Альфа", "Бета", "Гамма"]
    asc_links = _sort_links(by_title_asc.text)
    assert asc_links["title"] == (f"/lists/{slug}?sort=title_desc", "Название ↑")
    assert all(
        "↑" not in text and "↓" not in text for field, (_, text) in asc_links.items() if field != "title"
    )
    by_title_desc = await client.get(asc_links["title"][0])
    assert _list_item_titles(by_title_desc.text) == ["Гамма", "Бета", "Альфа"]
    desc_links = _sort_links(by_title_desc.text)
    assert desc_links["title"] == (f"/lists/{slug}?sort=title_asc", "Название ↓")
    alias_title = await client.get(f"/lists/{slug}?sort=title")
    assert _list_item_titles(alias_title.text) == ["Альфа", "Бета", "Гамма"]

    # Сортировка по оценке: переключение одной кнопкой, без оценки — в конце.
    assert desc_links["rating"][0] == f"/lists/{slug}?sort=rating_desc"
    by_rating_desc = await client.get(desc_links["rating"][0])
    assert _list_item_titles(by_rating_desc.text) == ["Бета", "Альфа", "Гамма"]
    rating_desc_links = _sort_links(by_rating_desc.text)
    assert rating_desc_links["rating"] == (f"/lists/{slug}?sort=rating_asc", "Оценка ↓")
    by_rating_asc = await client.get(rating_desc_links["rating"][0])
    assert _list_item_titles(by_rating_asc.text) == ["Альфа", "Бета", "Гамма"]
    assert _sort_links(by_rating_asc.text)["rating"] == (
        f"/lists/{slug}?sort=rating_desc",
        "Оценка ↑",
    )

    # Остальные сортировки доступны из шапки таблицы.
    by_year_desc = await client.get(f"/lists/{slug}?sort=year_desc")
    assert _list_item_titles(by_year_desc.text) == ["Гамма", "Бета", "Альфа"]
    by_category = await client.get(f"/lists/{slug}?sort=category_asc")
    assert by_category.status_code == 200
    assert len(_list_item_titles(by_category.text)) == 3
    by_flags = await client.get(f"/lists/{slug}?sort=to_download_desc")
    assert by_flags.status_code == 200

    # Чекбоксы «Скачать» и «Скачано».
    assert "Скачать: Бета" in page.text
    assert "Скачано: Бета" in page.text
    flag_set = await _post(
        client,
        f"/lists/{list_id}/items/{beta['id']}/flags",
        {"next": f"/lists/{slug}?sort=title_asc", "field": "to_download", "value": "1"},
    )
    assert _location(flag_set) == f"/lists/{slug}?sort=title_asc"
    flag_downloaded = await _post(
        client,
        f"/lists/{list_id}/items/{alpha['id']}/flags",
        {"next": f"/lists/{slug}", "field": "downloaded", "value": "1"},
    )
    assert _location(flag_downloaded) == f"/lists/{slug}"
    await _post(
        client,
        f"/lists/{list_id}/items/{alpha['id']}/flags",
        {"next": f"/lists/{slug}", "field": "to_download", "value": "1"},
    )
    api_items = {
        item["entity_id"]: item for item in (await client.get(f"/api/v1/lists/{list_id}")).json()["items"]
    }
    assert api_items[beta["id"]]["to_download"] is True
    assert api_items[beta["id"]]["downloaded"] is False
    assert api_items[alpha["id"]]["to_download"] is True
    assert api_items[alpha["id"]]["downloaded"] is True
    assert api_items[gamma["id"]]["to_download"] is False
    assert api_items[gamma["id"]]["downloaded"] is False
    # Установленная и снятая галочка.
    await _post(
        client,
        f"/lists/{list_id}/items/{gamma['id']}/flags",
        {"next": f"/lists/{slug}", "field": "to_download", "value": "1"},
    )
    gamma_items = {
        item["entity_id"]: item for item in (await client.get(f"/api/v1/lists/{list_id}")).json()["items"]
    }
    assert gamma_items[gamma["id"]]["to_download"] is True
    uncheck = await _post(
        client,
        f"/lists/{list_id}/items/{gamma['id']}/flags",
        {"next": f"/lists/{slug}", "field": "to_download"},
    )
    assert _location(uncheck) == f"/lists/{slug}"
    api_items = {
        item["entity_id"]: item for item in (await client.get(f"/api/v1/lists/{list_id}")).json()["items"]
    }
    assert api_items[gamma["id"]]["to_download"] is False
    bad_flag = await _post(
        client,
        f"/lists/{list_id}/items/{gamma['id']}/flags",
        {"next": f"/lists/{slug}", "field": "unknown", "value": "1"},
    )
    assert "Неизвестное поле списка" in _query(_location(bad_flag)).get("error", "")

    # Выборки по всем полям и пересчёт количества записей.
    by_title = await client.get(f"/lists/{slug}", params={"title": "бет"})
    assert _list_item_titles(by_title.text) == ["Бета"]
    assert 'Найдено: <strong class="text-warning">1</strong> из 3' in by_title.text

    by_rating_one = await client.get(f"/lists/{slug}", params=[("rating", "9")])
    assert _list_item_titles(by_rating_one.text) == ["Бета"]
    assert 'Найдено: <strong class="text-warning">1</strong> из 3' in by_rating_one.text
    by_rating_two = await client.get(f"/lists/{slug}", params=[("rating", "9"), ("rating", "4")])
    assert _list_item_titles(by_rating_two.text) == ["Бета", "Альфа"]
    assert 'Найдено: <strong class="text-warning">2</strong> из 3' in by_rating_two.text
    by_rating_none = await client.get(f"/lists/{slug}", params={"rating": "none"})
    assert _list_item_titles(by_rating_none.text) == ["Гамма"]
    by_rating_combo = await client.get(f"/lists/{slug}", params=[("rating", "9"), ("rating", "none")])
    assert _list_item_titles(by_rating_combo.text) == ["Бета", "Гамма"]

    by_category_one = await client.get(f"/lists/{slug}", params={"category": "series"})
    assert _list_item_titles(by_category_one.text) == ["Гамма"]
    by_category_multi = await client.get(
        f"/lists/{slug}", params=[("category", "film"), ("category", "series")]
    )
    assert set(_list_item_titles(by_category_multi.text)) == {"Бета", "Альфа", "Гамма"}

    by_year = await client.get(f"/lists/{slug}", params={"year_from": 2006, "year_to": 2015})
    assert _list_item_titles(by_year.text) == ["Бета"]
    by_dated = await client.get(
        f"/lists/{slug}", params={"dated_from": "2024-02-01", "dated_to": "2024-02-28"}
    )
    assert _list_item_titles(by_dated.text) == ["Гамма"]
    by_to_download = await client.get(f"/lists/{slug}", params={"to_download": "yes"})
    assert _list_item_titles(by_to_download.text) == ["Бета", "Альфа"]
    by_downloaded = await client.get(f"/lists/{slug}", params={"downloaded": "yes"})
    assert _list_item_titles(by_downloaded.text) == ["Альфа"]
    by_not_to_download = await client.get(f"/lists/{slug}", params={"to_download": "no"})
    assert _list_item_titles(by_not_to_download.text) == ["Гамма"]
    combined = await client.get(
        f"/lists/{slug}",
        params={"category": "film", "to_download": "yes", "downloaded": "yes"},
    )
    assert _list_item_titles(combined.text) == ["Альфа"]
    assert 'Найдено: <strong class="text-warning">1</strong> из 3' in combined.text

    # Сортировка, выборки и уведомления сохраняются в редиректах и ссылках.
    filtered_next = f"/lists/{slug}?sort=title_desc&rating=9"
    filtered_page = await client.get(filtered_next)
    assert 'Найдено: <strong class="text-warning">1</strong> из 3' in filtered_page.text
    filtered_links = _sort_links(filtered_page.text)
    parsed_title = urlparse(filtered_links["title"][0])
    assert parsed_title.path == f"/lists/{slug}"
    assert parse_qs(parsed_title.query) == {"sort": ["title_asc"], "rating": ["9"]}
    assert '<input type="hidden" name="sort" value="title_desc">' in filtered_page.text
    date_update = await _post(
        client,
        f"/lists/{list_id}/items/{alpha['id']}/date",
        {"next": filtered_next, "dated_at": "2024-04-02"},
    )
    date_location = _location(date_update)
    assert date_location.count("?") == 1
    date_query = parse_qs(urlparse(date_location).query)
    assert date_query["sort"] == ["title_desc"]
    assert date_query["rating"] == ["9"]
    assert date_query["notice"] == ["Дата обновлена"]
    flag_after_filter = await _post(
        client,
        f"/lists/{list_id}/items/{alpha['id']}/flags",
        {"next": filtered_next, "field": "downloaded", "value": "1"},
    )
    assert _location(flag_after_filter) == filtered_next

    # HTMX-запрос выборки возвращает только партиал результатов.
    partial = await client.get(f"/lists/{slug}", params={"rating": "9"}, headers={"HX-Request": "true"})
    assert partial.status_code == 200
    assert "<html" not in partial.text
    assert 'id="list-results"' in partial.text
    assert 'Найдено: <strong class="text-warning">1</strong> из 3' in partial.text
    assert _list_item_titles(partial.text) == ["Бета"]


async def test_web_search_filters_fuzzy_and_pagination(client: AsyncClient) -> None:
    film_a = await _create(client, category="film", title="Фильм А", year=2005, meta={"genres": ["Драма"]})
    await _create(client, category="anime-film", title="Аниме Б", year=2010, meta={"genres": ["Драма"]})
    film_v = await _create(client, category="film", title="Фильм В", year=2020, meta={"genres": ["Комедия"]})
    await _create(client, category="book", title="Книга Г", year=1984, meta={"genres": ["Драма"]})
    await _create(
        client,
        category="film",
        title="Звёздные войны: Новая надежда",
        year=1977,
        meta={"genres": ["Фантастика"]},
    )
    await client.put(f"/api/v1/entities/{film_a['id']}/rating", json={"score": 9})
    await client.put(f"/api/v1/entities/{film_v['id']}/rating", json={"score": 5})
    system_lists = await _lists(client)
    completed = next(item for item in system_lists if item["system_code"] == "completed")
    added = await client.post(f"/api/v1/lists/{completed['id']}/items", json={"entity_id": film_a["id"]})
    assert added.status_code in {200, 201}, added.text

    async def titles(path: str, **params: Any) -> list[str]:
        response = await client.get(path, params=params)
        assert response.status_code == 200, f"{path} {params}: {response.text[:300]}"
        return _card_titles(response.text)

    # Текстовый поиск по названию.
    assert set(await titles("/search", q="Надежда")) == {"Звёздные войны: Новая надежда"}
    # Поиск по слову из категории («Фильм») находит и фильмы, и аниме-фильмы.
    assert set(await titles("/search", q="Фильм")) == {
        "Фильм А",
        "Фильм В",
        "Звёздные войны: Новая надежда",
        "Аниме Б",
    }
    # Поиск по жанру из метаданных.
    assert set(await titles("/search", q="Драма")) == {"Фильм А", "Аниме Б", "Книга Г"}
    # Точная категория «Фильм» не включает аниме и книги.
    assert set(await titles("/search", category="film")) == {
        "Фильм А",
        "Фильм В",
        "Звёздные войны: Новая надежда",
    }
    assert set(await titles("/search", category="anime-film")) == {"Аниме Б"}
    # Раздел video включает фильмы и аниме, но не книги.
    assert set(await titles("/search", section="video")) == {
        "Фильм А",
        "Фильм В",
        "Аниме Б",
        "Звёздные войны: Новая надежда",
    }
    assert set(await titles("/search", section="books")) == {"Книга Г"}
    empty_music = await client.get("/search?section=music")
    assert "Ничего не найдено." in empty_music.text
    assert "Найдено: 0" in empty_music.text
    # Год, жанр, страна.
    assert set(await titles("/search", category="film", year_from=2000, year_to=2010)) == {"Фильм А"}
    assert set(await titles("/search", genre="Комедия")) == {"Фильм В"}
    assert set(await titles("/search", country="США")) == set()
    country_entity = await _create(
        client, category="film", title="Страна США", year=2001, meta={"countries": ["США"]}
    )
    assert set(await titles("/search", country="США")) == {"Страна США"}
    await _post(client, f"/entity/{country_entity['id']}/delete")
    # Список.
    assert set(await titles("/search", list="completed")) == {"Фильм А"}
    # Оценки.
    assert set(await titles("/search", rated="yes")) == {"Фильм А", "Фильм В"}
    assert set(await titles("/search", rated="no")) == {
        "Аниме Б",
        "Книга Г",
        "Звёздные войны: Новая надежда",
    }
    assert set(await titles("/search", min_rating=8)) == {"Фильм А"}
    # Нечёткий поиск с опечаткой.
    assert "Звёздные войны: Новая надежда" in await titles("/search", q="звезадные")
    # Сортировки.
    assert await titles("/search", sort="year_desc") == [
        "Фильм В",
        "Аниме Б",
        "Фильм А",
        "Книга Г",
        "Звёздные войны: Новая надежда",
    ]
    assert await titles("/search", sort="year_asc") == [
        "Звёздные войны: Новая надежда",
        "Книга Г",
        "Фильм А",
        "Аниме Б",
        "Фильм В",
    ]
    rating_sorted = await titles("/search", sort="rating_desc")
    assert rating_sorted[:2] == ["Фильм А", "Фильм В"]
    # Неизвестная сортировка сбрасывается на релевантность, страница не падает.
    assert set(await titles("/search", sort="bogus")) == {
        "Фильм А",
        "Фильм В",
        "Аниме Б",
        "Книга Г",
        "Звёздные войны: Новая надежда",
    }

    # HTML фильтров: значения сохраняются, есть сброс.
    filtered = await client.get("/search?category=film&rated=yes&sort=rating_desc")
    assert 'value="Фильм"' not in filtered.text  # slug в option value
    assert 'value="film" selected' in filtered.text
    assert 'value="yes" selected' in filtered.text
    assert 'value="rating_desc" selected' in filtered.text
    assert "Сбросить фильтры" in filtered.text
    assert 'href="/search"' in filtered.text
    # Поиск из шапки подставляет q в поле.
    searched = await client.get("/search", params={"q": "Фильм А"})
    assert 'value="Фильм А"' in searched.text
    assert _card_titles(searched.text)

    # Пустой результат.
    nothing = await client.get("/search", params={"q": "Ничего такого"})
    assert "Ничего не найдено." in nothing.text
    assert "Найдено: 0" in nothing.text
    assert _card_titles(nothing.text) == []

    # ---- Пагинация ----
    for index in range(1, 26):
        await _create(
            client,
            category="film",
            title=f"Массовый фильм {index}",
            year=1990 + index,
            meta={"genres": ["Массовое"]},
            force=True,
        )
    page1 = await client.get("/search", params={"q": "Массовый", "sort": "title", "page": 1})
    assert page1.status_code == 200
    page1_titles = _card_titles(page1.text)
    assert len(page1_titles) == 24
    assert "Найдено: 25" in page1.text
    assert "page=2" in page1.text
    assert 'aria-current="page"' in page1.text
    page2 = await client.get("/search", params={"q": "Массовый", "sort": "title", "page": 2})
    assert page2.status_code == 200
    page2_titles = _card_titles(page2.text)
    assert len(page2_titles) == 1
    assert set(page1_titles) | set(page2_titles) == {f"Массовый фильм {index}" for index in range(1, 26)}
    assert not (set(page1_titles) & set(page2_titles))
    assert "Найдено: 25" in page2.text
    # Страница за пределами диапазона отдаёт пустой результат без ошибки.
    far_page = await client.get("/search", params={"q": "Массовый", "page": 99})
    assert far_page.status_code == 200
    assert _card_titles(far_page.text) == []
    # Некорректные числовые параметры игнорируются.
    garbage = await client.get("/search?year_from=abc&year_to=&min_rating=xyz&page=0")
    assert garbage.status_code == 200


async def test_web_merge_route(client: AsyncClient) -> None:
    source = await _create(client, category="film", title="Дубликат фильма", year=2001)
    target = await _create(
        client,
        category="film",
        title="Оригинальный фильм",
        year=2001,
        description="Описание цели.",
    )
    await _relate(client, source["id"], "related_to", target["id"])
    # Нельзя объединить с самим собой.
    self_merge = await _post(client, f"/entity/{source['id']}/merge", {"target_ref": f"#{source['id']}"})
    self_location = _location(self_merge)
    assert "самой собой" in _query(self_location).get("error", "")
    bad_ref = await _post(client, f"/entity/{source['id']}/merge", {"target_ref": "не id"})
    assert _query(_location(bad_ref)).get("error")

    edit_page = await client.get(f"/entity/{source['id']}/edit")
    assert "Объединить с другой сущностью" in edit_page.text
    merged = await _post(client, f"/entity/{source['id']}/merge", {"target_ref": f"#{target['id']}"})
    merged_location = _location(merged)
    assert _query(merged_location).get("notice") == "Сущности объединены"
    assert merged_location.startswith(f"/entity/{target['id']}")
    assert (await client.get(f"/entity/{source['id']}")).status_code == 404
    target_detail = await _detail(client, target["id"])
    assert target_detail["title"] == "Оригинальный фильм"
    # Связь-петля source→target после объединения не должна превратиться в самосвязь.
    assert all(rel["entity"]["id"] != target["id"] for rel in target_detail["relations"])


async def test_web_header_and_relation_order(client: AsyncClient) -> None:
    html = (await client.get("/search?section=video")).text
    assert 'href="/search?group=films">Фильмы</a>' in html
    assert 'href="/search?group=series">Сериалы</a>' in html
    assert 'href="/search?group=cartoons">Мультфильмы</a>' in html
    assert 'href="/search?group=cartoon-series">Мультсериалы</a>' in html
    assert 'href="/search?group=anime-films">Аниме-фильмы</a>' in html
    assert 'href="/search?group=anime-series">Аниме-сериалы</a>' in html
    assert 'href="/search?group=video-clips">Видео-Клип</a>' in html
    assert 'href="/search?group=amv">AMV</a>' in html
    assert 'href="/search?group=cartoon-clips">Мульт-Клип</a>' in html
    assert 'href="/search?category=artist">Исполнитель</a>' in html
    assert 'href="/search?category=album">Альбом</a>' in html
    assert 'href="/search?category=song">Песня</a>' in html
    assert 'href="/search?section=music">Музыка</a>' not in html
    assert 'href="/search?section=groups">Коллекции</a>' in html
    assert '<nav class="navbar navbar-expand-xl py-2">' in html
    assert '<div class="container">' in html
    assert "navbar-expand-xl container" not in html
    assert '<ul class="navbar-nav main-nav mb-2 mb-xl-0">' in html
    assert '<a class="navbar-brand brand' in html
    assert 'href="/" title="DWMB lite — на главную">DWMB <small>lite</small></a>' in html
    assert '<main class="container py-4 flex-grow-1">' in html
    assert re.search(r"/static/app\.css\?v=\d+", html)
    assert re.search(r"/static/vendor/bootstrap\.min\.css\?v=\d+", html)
    assert 'href="/settings"' in html and "⚙" in html
    assert 'href="/jobs">Задания</a>' in html
    assert 'href="/categories">Категории</a>' in html
    assert 'href="/settings/database/export" download>Экспорт базы данных</a>' in html
    assert 'href="/settings/database">Импорт базы данных</a>' in html
    assert "DWMB lite — локальная медиатека" in html
    assert "DWMB v0.2" not in html

    director = await _create(client, category="person", title="Режиссёр")
    actor = await _create(client, category="person", title="Актёр")
    film = await _create(client, category="film", title="Фильм порядка")
    other = await _create(client, category="film", title="Связанный фильм")
    # Добавляем в порядке, обратном желаемому выводу.
    await _relate(client, film["id"], "starring", actor["id"])
    await _relate(client, film["id"], "directed_by", director["id"])
    await _relate(client, film["id"], "related_to", other["id"])
    card = await _relations(client, film["id"])
    assert card.index(">Связано с <") < card.index(">Снят режиссёром <") < card.index(">В ролях <")


async def test_web_import_htmx_bulk_and_franchise(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "test-key")
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    cats = await _categories(client)
    franchise_category = cats["franchise"]["id"]
    film_category = cats["film"]["id"]
    hx = {"HX-Request": "true"}

    # Поиск коллекций TMDB для категории «Коллекция»: чекбоксы и bulk-форма.
    found = await _post(
        client,
        "/import/search",
        {
            "provider": "tmdb",
            "query": "Моана",
            "category_id": str(franchise_category),
            "limit": "5",
        },
    )
    assert found.status_code == 200
    assert "Моана. Коллекция" in found.text
    assert "collection:10" in found.text
    assert "Коллекция" in found.text
    assert f'value="tmdb|collection:10|franchise|{franchise_category}"' in found.text
    assert 'hx-post="/import/apply-bulk"' in found.text
    assert 'hx-target="#provider-bulk-status"' in found.text
    assert 'name="template" value="franchise"' in found.text

    # Одиночный HTMX-импорт не уводит со страницы, а показывает статус и ссылку.
    applied = await _post(
        client,
        "/import/apply",
        {
            "provider": "tmdb",
            "external_id": "collection:10",
            "template": "franchise",
            "category_id": str(franchise_category),
            "mode": "fill_empty",
            "download_media": "1",
        },
        headers=hx,
    )
    assert applied.status_code == 200
    assert "<!doctype" not in applied.text.lower()
    assert "создана" in applied.text
    assert 'target="_blank"' in applied.text
    match = re.search(r'href="/entity/(\d+)"', applied.text)
    assert match
    franchise_id = int(match.group(1))

    card = (await client.get(f"/entity/{franchise_id}")).text
    assert "Моана. Коллекция" in card
    assert "История Моаны и её друзей." in card
    assert "Состав" in card
    assert "Моана 2" in card
    assert re.search(r'<img src="/media/[^"]+" class="poster-img poster-lg"', card)

    # Массовый импорт выбранных чекбоксов ставит фоновое задание и не перезагружает страницу.
    bulk = await _post(
        client,
        "/import/apply-bulk",
        {
            "selected": [
                f"tmdb|movie:27205|movie|{film_category}",
                "tmdb|collection:10|franchise|",
            ],
            "mode": "fill_empty",
            "download_media": "1",
        },
        headers=hx,
    )
    assert bulk.status_code == 200
    assert "Пакетный импорт" in bulk.text
    assert "выбрано: 2" in bulk.text
    job_match = re.search(r'hx-get="/jobs/(\d+)/status"', bulk.text)
    assert job_match
    job_id = int(job_match.group(1))
    assert f"задание #{job_id}" in bulk.text

    finished = await _run_next_job(client, "import_batch")
    assert finished["status"] == "succeeded"
    result = finished["result"]
    assert result["failed"] == 0
    assert result["created"] == 1
    assert result["updated"] == 1
    # Опрос статуса после завершения: без hx-get, со ссылками на карточки.
    status_html = (await client.get(f"/jobs/{job_id}/status")).text
    assert "succeeded" in status_html
    assert "/entity/" in status_html
    assert "hx-get=" not in status_html

    # Персоны из TMDB получили локальные обложки (profile_path).
    movie_search = (await client.get("/api/v1/search", params={"q": "Начало"})).json()
    movie_item = next(item for item in movie_search["items"] if item["title"] == "Начало")
    movie_detail = await _detail(client, movie_item["id"])
    person_mini = next(
        rel["entity"] for rel in movie_detail["relations"] if rel["relation_type"] == "starring"
    )
    assert person_mini["poster_path"]
    person_detail = await _detail(client, person_mini["id"])
    assert person_detail["poster_path"]
    assert len(person_detail["media"]) == 1


async def test_web_artist_album_search_and_bulk_load(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(MusicBrainzProvider, "min_interval", 0)
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    hx = {"HX-Request": "true"}
    artist = await _create(
        client,
        category="artist",
        title="Daft Punk",
        external_ids=[{"provider": "musicbrainz", "external_id": "artist-1"}],
    )
    artist_id = artist["id"]
    card = await client.get(f"/entity/{artist_id}")
    assert card.status_code == 200
    assert "Найти и загрузить альбомы и песни" in card.text
    assert f'hx-post="/entity/{artist_id}/artist-releases"' in card.text
    assert 'id="artist-releases-provider"' in card.text
    assert re.search(r'<option value="musicbrainz"\s+selected', card.text)
    for provider_code in ("deezer", "itunes", "discogs"):
        assert f'value="{provider_code}"' in card.text

    releases = await _post(client, f"/entity/{artist_id}/artist-releases", headers=hx)
    assert releases.status_code == 200
    assert "<!doctype" not in releases.text.lower()
    assert "Random Access Memories" in releases.text
    assert "Discovery" in releases.text
    assert "musicbrainz|rel-1|album|" in releases.text
    assert "musicbrainz|rel-2|album|" in releases.text
    assert releases.text.index("Random Access Memories") < releases.text.index("Discovery")
    assert f'hx-post="/entity/{artist_id}/load-releases"' in releases.text

    # Тот же поиск альбомов через выбранного провайдера (Deezer по названию исполнителя).
    deezer_releases = await _post(
        client, f"/entity/{artist_id}/artist-releases", {"provider": "deezer"}, headers=hx
    )
    assert deezer_releases.status_code == 200
    assert "deezer|album:201|album|" in deezer_releases.text
    assert "Random Access Memories" in deezer_releases.text
    assert "Deezer" in deezer_releases.text

    # Загружаем только выбранный альбом: треки уходят в то же задание import_batch.
    queued = await _post(
        client,
        f"/entity/{artist_id}/load-releases",
        {"selected": ["musicbrainz|rel-1|album|"], "download_media": "1"},
        headers=hx,
    )
    assert queued.status_code == 200
    assert "Пакетный импорт" in queued.text
    assert "выбрано: 1" in queued.text
    job_match = re.search(r'hx-get="/jobs/(\d+)/status"', queued.text)
    assert job_match
    job_id = int(job_match.group(1))

    finished = await _run_next_job(client, "import_batch")
    assert finished["status"] == "succeeded", finished
    assert finished["result"]["failed"] == 0
    assert finished["result"]["created"] == 1  # альбом
    assert finished["result"]["items"][0]["relations_created"] >= 3  # альбом → артист и треки

    artist_card = (await client.get(f"/entity/{artist_id}")).text
    assert "Random Access Memories" in artist_card
    assert "Give Life Back to Music" in artist_card
    assert "The Game of Love" in artist_card
    assert "Discovery" not in artist_card  # второй альбом не выбирали

    album_search = (await client.get("/api/v1/search", params={"q": "Random Access Memories"})).json()
    album_item = next(item for item in album_search["items"] if item["title"] == "Random Access Memories")
    album_detail = await _detail(client, album_item["id"])
    assert album_detail["year"] == 2013
    assert album_detail["meta"]["track_count"] == 2
    assert len(album_detail["media"]) == 1
    assert album_detail["media"][0]["path"].startswith("posters/")
    tracks = sorted(
        [rel for rel in album_detail["relations"] if rel["relation_type"] == "contains"],
        key=lambda rel: rel["position"] or 0,
    )
    assert [rel["entity"]["title"] for rel in tracks] == ["Give Life Back to Music", "The Game of Love"]

    status_html = (await client.get(f"/jobs/{job_id}/status")).text
    assert "succeeded" in status_html
    assert f"/entity/{album_item['id']}" in status_html


async def test_web_settings_hub_relations_and_providers(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "tmdb_api_key", "")
    monkeypatch.setattr(settings, "google_books_api_key", "")

    film = await _create(client, category="film", title="Начало", year=2010)
    person = await _create(client, category="person", title="Кристофер Нолан")
    other = await _create(client, category="film", title="Довод", year=2020)
    await _relate(
        client,
        film["id"],
        "directed_by",
        person["id"],
        position=2,
        attributes={"role": "Режиссёр"},
    )

    hub = await client.get("/settings")
    assert hub.status_code == 200
    assert "Настройки" in hub.text
    assert 'href="/settings/relations"' in hub.text
    assert 'href="/settings/providers"' in hub.text
    assert 'href="/settings/tags"' in hub.text
    assert 'href="/settings/interface"' in hub.text
    assert 'href="/settings/database"' in hub.text
    assert "1 связей" in hub.text

    rel_page = await client.get("/settings/relations")
    assert rel_page.status_code == 200
    assert "Начало" in rel_page.text
    assert "Кристофер Нолан" in rel_page.text
    assert "directed_by" in rel_page.text
    assert "позиция 2" in rel_page.text
    assert "Создать связь" in rel_page.text

    filtered = await client.get("/settings/relations", params={"relation_type": "directed_by", "q": "Начало"})
    assert "Кристофер Нолан" in filtered.text
    empty_filter = await client.get("/settings/relations", params={"q": "Несуществующее"})
    assert "Связей по заданному фильтру нет" in empty_filter.text

    # Создание связи из настроек.
    created = await _post(
        client,
        "/settings/relations",
        {
            "from_entity_ref": f"Начало — #{film['id']}",
            "relation_type": "related_to",
            "to_entity_ref": f"#{other['id']}",
            "position": "3",
            "attributes": '{"note": "связь"}',
        },
    )
    assert _query(_location(created)).get("notice") == "Связь создана"
    film_detail = await _detail(client, film["id"])
    related_edge = next(rel for rel in film_detail["relations"] if rel["relation_type"] == "related_to")
    assert related_edge["position"] == 3
    assert related_edge["attributes"] == {"note": "связь"}

    duplicate = await _post(
        client,
        "/settings/relations",
        {
            "from_entity_ref": f"#{film['id']}",
            "relation_type": "related_to",
            "to_entity_ref": f"#{other['id']}",
        },
    )
    assert "уже существует" in _query(_location(duplicate)).get("error", "")
    bad_type = await _post(
        client,
        "/settings/relations",
        {"from_entity_ref": f"#{film['id']}", "relation_type": "nope", "to_entity_ref": f"#{other['id']}"},
    )
    assert "Выберите тип связи" in _query(_location(bad_type)).get("error", "")
    bad_ref = await _post(
        client,
        "/settings/relations",
        {"from_entity_ref": "нет такого", "relation_type": "related_to", "to_entity_ref": f"#{other['id']}"},
    )
    assert "Выберите сущность" in _query(_location(bad_ref)).get("error", "")
    bad_json = await _post(
        client,
        "/settings/relations",
        {
            "from_entity_ref": f"#{film['id']}",
            "relation_type": "related_to",
            "to_entity_ref": f"#{person['id']}",
            "attributes": "{oops",
        },
    )
    assert "некорректный JSON" in _query(_location(bad_json)).get("error", "")
    bad_position = await _post(
        client,
        "/settings/relations",
        {
            "from_entity_ref": f"#{film['id']}",
            "relation_type": "related_to",
            "to_entity_ref": f"#{person['id']}",
            "position": "abc",
        },
    )
    assert "Позиция должна быть целым числом" in _query(_location(bad_position)).get("error", "")

    # Редактирование и удаление связи из настроек.
    edited = await _post(
        client,
        f"/relations/{related_edge['id']}/edit",
        {
            "next": "/settings/relations",
            "position": "4",
            "attributes": '{"note": "обновлено"}',
        },
    )
    edited_location = _location(edited)
    assert _query(edited_location).get("notice") == "Связь обновлена"
    edited_detail = await _detail(client, film["id"])
    edited_edge = next(rel for rel in edited_detail["relations"] if rel["id"] == related_edge["id"])
    assert edited_edge["position"] == 4
    assert edited_edge["attributes"] == {"note": "обновлено"}
    bad_edit = await _post(
        client,
        f"/relations/{related_edge['id']}/edit",
        {"next": "/settings/relations", "attributes": "{oops"},
    )
    assert "некорректный JSON" in _query(_location(bad_edit)).get("error", "")
    empty_edit = await _post(
        client,
        f"/relations/{related_edge['id']}/edit",
        {"next": "/settings/relations"},
    )
    assert "Нет изменений" in _query(_location(empty_edit)).get("error", "")
    missing_edit = await _post(
        client,
        "/relations/999999/edit",
        {"next": "/settings/relations", "position": "1"},
    )
    assert "не найдена" in _query(_location(missing_edit)).get("error", "")
    deleted = await _post(
        client,
        f"/relations/{related_edge['id']}/delete",
        {"next": "/settings/relations"},
    )
    assert _query(_location(deleted)).get("notice") == "Связь удалена"
    after_delete = await _detail(client, film["id"])
    assert all(rel["id"] != related_edge["id"] for rel in after_delete["relations"])

    # Страница провайдеров: статус ключей без утечки значений.
    providers_page = await client.get("/settings/providers")
    assert providers_page.status_code == 200
    for label in ("TMDB", "Open Library", "Google Books", "MusicBrainz", "iTunes / Apple Music", "OMDb"):
        assert label in providers_page.text
    assert "GOOGLE_BOOKS_API_KEY" in providers_page.text
    assert "TMDB_API_KEY" in providers_page.text
    assert ">без ключа</span>" in providers_page.text
    assert "Работает без ключа" in providers_page.text
    assert "не настроен" in providers_page.text
    assert "PROVIDER_REQUEST_TIMEOUT" in providers_page.text

    monkeypatch.setattr(settings, "google_books_api_key", "super-secret-google-key")
    providers_with_key = await client.get("/settings/providers")
    assert "super-secret-google-key" not in providers_with_key.text
    assert ">без ключа</span>" not in providers_with_key.text
    assert "Работает без ключа" not in providers_with_key.text
    assert "задана" in providers_with_key.text

    interface_page = await client.get("/settings/interface")
    assert interface_page.status_code == 200
    assert "Раздел в разработке" in interface_page.text
    assert settings.tz in interface_page.text


async def test_web_database_export_import_page(client: AsyncClient) -> None:
    film = await _create(client, category="film", title="Начало", year=2010)
    hub = await client.get("/settings")
    assert hub.status_code == 200
    assert 'href="/settings/database"' in hub.text
    assert "База данных" in hub.text
    assert "1 сущностей" in hub.text

    page = await client.get("/settings/database")
    assert page.status_code == 200
    assert "Скачать экспорт БД" in page.text
    assert "Импортировать и заменить БД" in page.text
    assert 'action="/settings/database/import"' in page.text
    assert 'enctype="multipart/form-data"' in page.text
    assert "dwmb-lite-db" in page.text
    assert "В базе сейчас: 1 сущностей" in page.text

    exported = await client.get("/settings/database/export")
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-type"].startswith("application/json")
    assert 'attachment; filename="dwmb-lite-db-' in exported.headers["content-disposition"]
    assert exported.headers["cache-control"] == "no-store"
    payload = exported.json()
    assert payload["format"] == "dwmb-lite-db"
    assert len(payload["tables"]["entities"]) == 1
    assert payload["tables"]["entities"][0]["title"] == "Начало"

    extra = await _create(client, category="film", title="Лишний после экспорта")
    restored = await client.post(
        "/settings/database/import",
        files={"file": ("dwmb-lite-db.json", exported.content, "application/json")},
        follow_redirects=False,
    )
    assert restored.status_code == 303
    location = str(restored.headers["location"])
    assert location.startswith("/settings/database?")
    assert "База данных импортирована" in _query(location).get("notice", "")
    assert "1" in _query(location).get("notice", "")

    after = await client.get(location)
    assert after.status_code == 200
    assert "В базе сейчас: 1 сущностей" in after.text
    search_restored = await client.get("/search", params={"q": "Начало"})
    assert "Начало" in search_restored.text
    assert (await client.get(f"/entity/{film['id']}")).status_code == 200
    assert (await client.get(f"/entity/{extra['id']}")).status_code == 404
    search_extra = await client.get("/search", params={"q": "Лишний"})
    assert "Ничего не найдено" in search_extra.text

    # Ошибки загрузки показывают сообщение и не меняют базу.
    no_file = await _post(client, "/settings/database/import", {})
    assert "Выберите файл экспорта" in _query(_location(no_file)).get("error", "")
    bad_json = await client.post(
        "/settings/database/import",
        files={"file": ("broken.json", b"{oops", "application/json")},
        follow_redirects=False,
    )
    assert bad_json.status_code == 303
    assert "корректным JSON" in _query(_location(bad_json)).get("error", "")
    wrong_format = await client.post(
        "/settings/database/import",
        files={"file": ("wrong.json", b'{"format": "other"}', "application/json")},
        follow_redirects=False,
    )
    assert wrong_format.status_code == 303
    assert "формат" in _query(_location(wrong_format)).get("error", "")
    assert (await client.get(f"/entity/{film['id']}")).status_code == 200
    assert "В базе сейчас: 1 сущностей" in (await client.get("/settings/database")).text


async def test_web_artist_members_clip_card_and_lazy_relations(client: AsyncClient) -> None:
    artist = await _create(client, category="artist", title="Lumen")
    member = await _create(client, category="person", title="Рустем Булатов")
    await _relate(
        client,
        artist["id"],
        "member_of",
        member["id"],
        position=1,
        attributes={"roles": ["вокал", "гитара"], "begin": "2007"},
    )

    artist_card = await client.get(f"/entity/{artist['id']}")
    assert artist_card.status_code == 200
    artist_html = artist_card.text
    assert "Состав" in artist_html
    assert "Рустем Булатов" in artist_html
    assert "вокал" in artist_html and "гитара" in artist_html
    assert "2007" in artist_html
    assert "Изменить в настройках" in artist_html
    # Участники не дублируются в ленивом блоке общих связей.
    artist_relations = await _relations(client, artist["id"])
    assert f'href="/entity/{member["id"]}"' not in artist_relations
    assert "Входит в состав" not in artist_relations

    member_relations = await _relations(client, member["id"])
    assert "Входит в состав" in member_relations
    assert "Lumen" in member_relations

    clip = await _create(
        client,
        category="clip",
        title="Не сейчас!",
        year=2020,
        meta={
            "release_date": "2020-06-08",
            "duration_seconds": 218,
            "genres": ["рок"],
            "preview_url": "https://example.invalid/preview.mp4",
        },
    )
    clip_card = await client.get(f"/entity/{clip['id']}")
    assert clip_card.status_code == 200
    clip_html = clip_card.text
    assert 'class="badge category-badge"' in clip_html
    assert "Видео-Клип" in clip_html
    assert "2020-06-08" in clip_html
    assert "218" in clip_html
    assert "рок" in clip_html
    assert "https://example.invalid/preview.mp4" not in clip_html
    assert "Описание" in clip_html
    assert "Описание пока не заполнено" in clip_html
    assert f'action="/entity/{clip["id"]}/description"' in clip_html
    clip_detail = await _detail(client, clip["id"])
    assert clip_detail["meta"]["preview_url"] == "https://example.invalid/preview.mp4"

    # Описание клипа редактируется прямо в карточке (в том числе пустое).
    saved = await _post(
        client,
        f"/entity/{clip['id']}/description",
        {"next": f"/entity/{clip['id']}", "description": "История создания клипа."},
    )
    assert _query(_location(saved)).get("notice") == "Описание сохранено"
    clip_after = await client.get(f"/entity/{clip['id']}")
    assert "История создания клипа." in clip_after.text
    assert (await _detail(client, clip["id"]))["description"] == "История создания клипа."

    await _relate(client, clip["id"], "performed_by", artist["id"])
    clip_relations = await _relations(client, clip["id"])
    assert "Исполняет" in clip_relations
    assert "Lumen" in clip_relations

    # Ленивый HTMX-фрагмент для несуществующей сущности отдаёт 404.
    missing = await client.get("/entity/99999/relations")
    assert missing.status_code == 404
    assert "Сущность не найдена" in missing.text


async def test_web_relation_types_page(client: AsyncClient) -> None:
    page = await client.get("/settings/relation-types")
    assert page.status_code == 200
    assert "Типы связей" in page.text
    assert "содержит" in page.text and "в ролях" in page.text
    assert "Новый тип связи" in page.text

    created = await _post(
        client,
        "/settings/relation-types",
        {
            "code": "inspired_by",
            "forward_label": "вдохновлён",
            "reverse_label": "вдохновил",
            "description": "Творческое влияние",
            "sort_order": "25",
            "allowed_from": ["movie"],
            "allowed_to": ["book", "movie"],
            "pairs_present": "1",
        },
    )
    assert _query(_location(created)).get("notice") == "Тип связи создан"
    after_create = await client.get("/settings/relation-types")
    assert "вдохновлён" in after_create.text
    assert "inspired_by" in after_create.text

    types = (await client.get("/api/v1/relation-types")).json()
    custom = next(item for item in types if item["code"] == "inspired_by")
    assert custom["allowed_from"] == ["movie"]
    assert custom["allowed_to"] == ["book", "movie"]
    assert custom["sort_order"] == 25

    edited = await _post(
        client,
        f"/settings/relation-types/{custom['id']}/edit",
        {
            "forward_label": "черпает вдохновение из",
            "reverse_label": "вдохновил",
            "allowed_from": ["movie", "series"],
            "allowed_to": ["book"],
            "sort_order": "26",
        },
    )
    assert _query(_location(edited)).get("notice") == "Тип связи обновлён"
    changed = next(
        item for item in (await client.get("/api/v1/relation-types")).json() if item["id"] == custom["id"]
    )
    assert changed["forward_label"] == "черпает вдохновение из"
    assert changed["allowed_from"] == ["movie", "series"]
    assert changed["allowed_to"] == ["book"]

    deleted = await _post(client, f"/settings/relation-types/{custom['id']}/delete")
    assert _query(_location(deleted)).get("notice") == "Тип связи удалён"
    assert all(item["code"] != "inspired_by" for item in (await client.get("/api/v1/relation-types")).json())
    bad = await _post(client, "/settings/relation-types", {"forward_label": "", "reverse_label": ""})
    assert "Укажите прямую и обратную подписи" in _query(_location(bad)).get("error", "")


async def test_web_group_search_no_descriptions_and_alt_titles(client: AsyncClient) -> None:
    film = await _create(
        client,
        category="film",
        title="Фильм-А",
        description="УНИКАЛЬНОЕ_ОПИСАНИЕ_ФИЛЬМА",
        titles=[{"title": "Original Film", "language_code": "en"}],
    )
    series = await _create(client, category="series", title="Сериал-Б")
    cartoon = await _create(client, category="cartoon", title="Мульт-В")
    cartoon_series = await _create(client, category="cartoon-series", title="Мультсериал-Е")
    anime = await _create(client, category="anime-film", title="Аниме-Г")
    anime_series = await _create(client, category="anime-series", title="Аниме-сериал-Ж")
    clip = await _create(client, category="clip", title="Видеоклип-Д")
    amv = await _create(client, category="amv", title="AMV-З")
    cartoon_clip = await _create(client, category="cartoon-clip", title="Мультклип-И")

    expectations = [
        ("films", film["title"]),
        ("series", series["title"]),
        ("cartoons", cartoon["title"]),
        ("cartoon-series", cartoon_series["title"]),
        ("anime-films", anime["title"]),
        ("anime-series", anime_series["title"]),
        ("video-clips", clip["title"]),
        ("amv", amv["title"]),
        ("cartoon-clips", cartoon_clip["title"]),
    ]
    for group, included in expectations:
        response = await client.get("/search", params={"group": group})
        assert response.status_code == 200
        titles = _card_titles(response.text)
        assert titles == [included], (group, titles)
        assert "media-card-desc" not in response.text
        assert "УНИКАЛЬНОЕ_ОПИСАНИЕ_ФИЛЬМА" not in response.text

    # Объединённые группы сохранены для совместимости.
    combined_anime = await client.get("/search", params={"group": "anime"})
    assert set(_card_titles(combined_anime.text)) == {anime["title"], anime_series["title"]}
    combined_clips = await client.get("/search", params={"group": "clips"})
    assert set(_card_titles(combined_clips.text)) == {clip["title"], amv["title"], cartoon_clip["title"]}

    # API-фильтр по группе тоже поддерживается.
    api_result = await client.get("/api/v1/search", params={"group": "cartoons"})
    assert api_result.status_code == 200
    assert {item["id"] for item in api_result.json()["items"]} == {cartoon["id"]}
    api_anime_series = await client.get("/api/v1/search", params={"group": "anime-series"})
    assert {item["id"] for item in api_anime_series.json()["items"]} == {anime_series["id"]}

    card = await client.get(f"/entity/{film['id']}")
    assert card.status_code == 200
    assert '<details class="alt-titles-spoiler">' in card.text
    assert "Другие названия" in card.text
    assert "Original Film" in card.text


async def test_web_lazy_relation_groups_load_separately(client: AsyncClient) -> None:
    person = await _create(client, category="person", title="Главный режиссёр")
    directed_titles = ["Режиссёрский фильм 1", "Режиссёрский фильм 2"]
    acting_titles = ["Актёрский фильм 1", "Актёрский фильм 2", "Актёрский фильм 3"]
    for title in directed_titles:
        film = await _create(client, category="film", title=title, force=True)
        await _relate(client, film["id"], "directed_by", person["id"])
    for title in acting_titles:
        film = await _create(client, category="film", title=title, force=True)
        await _relate(client, film["id"], "starring", person["id"])

    card = await client.get(f"/entity/{person['id']}")
    assert card.status_code == 200
    html = card.text
    directed_url = f"/entity/{person['id']}/relations?direction=in&amp;relation_type=directed_by"
    acting_url = f"/entity/{person['id']}/relations?direction=in&amp;relation_type=starring"
    assert directed_url in html
    assert acting_url in html
    assert html.count('hx-trigger="toggle once"') >= 3  # две группы + форма добавления
    # Имена связанных сущностей в карточку не попадают до открытия спойлера
    # (даже подсказки datalist загружаются отдельно вместе с формой связи).
    for title in [*directed_titles, *acting_titles]:
        assert title not in html
    form_html = (await client.get(f"/entity/{person['id']}/relation-form")).text
    assert directed_titles[0] in form_html

    directed = await client.get(
        f"/entity/{person['id']}/relations",
        params={"direction": "in", "relation_type": "directed_by"},
    )
    assert directed.status_code == 200
    assert "Режиссёр" in directed.text
    assert directed_titles[0] in directed.text and directed_titles[1] in directed.text
    for title in acting_titles:
        assert title not in directed.text

    acting = await client.get(
        f"/entity/{person['id']}/relations",
        params={"direction": "in", "relation_type": "starring"},
    )
    assert acting.status_code == 200
    assert "Снимался в" in acting.text
    for title in acting_titles:
        assert title in acting.text
    for title in directed_titles:
        assert title not in acting.text

    bad = await client.get(
        f"/entity/{person['id']}/relations",
        params={"direction": "sideways", "relation_type": "starring"},
    )
    assert bad.status_code == 400


async def test_web_artist_members_search_and_bulk_load(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(MusicBrainzProvider, "min_interval", 0)
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    hx = {"HX-Request": "true"}
    artist = await _create(
        client,
        category="artist",
        title="Daft Punk",
        external_ids=[{"provider": "musicbrainz", "external_id": "artist-1"}],
    )
    existing_person = await _create(
        client,
        category="person",
        title="Thomas Bangalter",
        external_ids=[{"provider": "musicbrainz", "external_id": "person-1"}],
    )
    artist_id = artist["id"]

    card = await client.get(f"/entity/{artist_id}")
    assert "Найти и загрузить состав группы" in card.text
    assert f'hx-post="/entity/{artist_id}/artist-members"' in card.text
    assert 'id="artist-members-provider"' in card.text
    assert re.search(r'<option value="musicbrainz"\s+selected', card.text)
    assert 'value="discogs"' in card.text

    found = await _post(client, f"/entity/{artist_id}/artist-members", headers=hx)
    assert found.status_code == 200
    assert "<!doctype" not in found.text.lower()
    assert "Thomas Bangalter" in found.text
    assert "Guy-Manuel de Homem-Christo" in found.text
    assert "musicbrainz|person-1|person|" in found.text
    assert "musicbrainz|person-2|person|" in found.text
    assert "уже в базе" in found.text

    queued = await _post(
        client,
        f"/entity/{artist_id}/load-members",
        {"selected": ["musicbrainz|person-1|person|", "musicbrainz|person-2|person|"]},
        headers=hx,
    )
    assert queued.status_code == 200
    assert "Загрузка состава группы" in queued.text
    assert "выбрано: 2" in queued.text
    job_match = re.search(r'hx-get="/jobs/(\d+)/status"', queued.text)
    assert job_match
    job_id = int(job_match.group(1))

    finished = await _run_next_job(client, "load_members")
    assert finished["status"] == "succeeded", finished
    result = finished["result"]
    assert result["created"] == 1
    assert result["existing"] == 1
    assert result["relations_created"] == 2

    artist_detail = await _detail(client, artist_id)
    members = {
        rel["entity"]["title"]: rel
        for rel in artist_detail["relations"]
        if rel["relation_type"] == "member_of"
    }
    assert set(members) == {"Thomas Bangalter", "Guy-Manuel de Homem-Christo"}
    assert members["Thomas Bangalter"]["entity"]["id"] == existing_person["id"]
    assert members["Thomas Bangalter"]["attributes"]["roles"] == ["guitar"]
    assert members["Guy-Manuel de Homem-Christo"]["attributes"]["roles"] == ["synthesizer"]

    status_html = (await client.get(f"/jobs/{job_id}/status")).text
    assert "succeeded" in status_html
    assert "/entity/" in status_html
    card_after = (await client.get(f"/entity/{artist_id}")).text
    assert "Guy-Manuel de Homem-Christo" in card_after

    # Повторная загрузка не создаёт дублей и связей.
    again = await _post(
        client,
        f"/entity/{artist_id}/load-members",
        {"selected": ["person-2"]},
        headers=hx,
    )
    assert again.status_code == 200
    finished_again = await _run_next_job(client, "load_members")
    assert finished_again["result"]["created"] == 0
    assert finished_again["result"]["existing"] == 1
    assert finished_again["result"]["relations_existing"] == 1


async def test_web_rescan_music_providers(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "discogs_token", "test-token")
    monkeypatch.setattr(DiscogsProvider, "min_interval", 0)
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    hx = {"HX-Request": "true"}
    artist = await _create(client, category="artist", title="Daft Punk")
    artist_id = artist["id"]
    panel = await client.get(f"/entity/{artist_id}/rescan", headers=hx)
    assert panel.status_code == 200
    for provider_code in ("musicbrainz", "deezer", "itunes", "discogs"):
        assert f'value="{provider_code}"' in panel.text
    for provider_name, expected_external_id in (
        ("musicbrainz", "artist-1"),
        ("deezer", "artist:101"),
        ("itunes", "artist:666"),
        ("discogs", "artist:100"),
    ):
        found = await _post(
            client,
            f"/entity/{artist_id}/rescan",
            {"query": "Daft Punk", "provider": provider_name, "limit": "5"},
            headers=hx,
        )
        assert found.status_code == 200
        assert "<!doctype" not in found.text.lower()
        assert expected_external_id in found.text
        assert provider_name in found.text

    album = await _create(client, category="album", title="Random Access Memories")
    deezer_album = await _post(
        client,
        f"/entity/{album['id']}/rescan",
        {"query": "Daft Punk", "provider": "deezer", "limit": "5"},
        headers=hx,
    )
    assert deezer_album.status_code == 200
    assert "album:201" in deezer_album.text
    assert "Random Access Memories" in deezer_album.text
    discogs_album = await _post(
        client,
        f"/entity/{album['id']}/rescan",
        {"query": "Daft Punk", "provider": "discogs", "limit": "5"},
        headers=hx,
    )
    assert discogs_album.status_code == 200
    assert "release:500" in discogs_album.text


async def test_web_artist_members_discogs_provider(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "discogs_token", "test-token")
    monkeypatch.setattr(DiscogsProvider, "min_interval", 0)
    monkeypatch.setattr(enrichment, "make_http_client", lambda _settings: mock_client())
    hx = {"HX-Request": "true"}
    artist = await _create(
        client,
        category="artist",
        title="Daft Punk",
        external_ids=[{"provider": "discogs", "external_id": "artist:100"}],
    )
    artist_id = artist["id"]
    found = await _post(
        client,
        f"/entity/{artist_id}/artist-members",
        {"provider": "discogs"},
        headers=hx,
    )
    assert found.status_code == 200
    assert "<!doctype" not in found.text.lower()
    assert "Thomas Bangalter" in found.text
    assert "Guy-Manuel de Homem-Christo" in found.text
    assert "discogs|artist:1001|person|" in found.text
    assert "discogs|artist:1002|person|" in found.text
    assert "участник" in found.text
    assert "бывший участник" in found.text
    queued = await _post(
        client,
        f"/entity/{artist_id}/load-members",
        {"selected": ["discogs|artist:1001|person|"], "provider": "discogs"},
        headers=hx,
    )
    assert queued.status_code == 200
    assert "Загрузка состава группы" in queued.text
    assert "выбрано: 1" in queued.text
    finished = await _run_next_job(client, "load_members")
    assert finished["status"] == "succeeded", finished
    assert finished["result"]["created"] == 1
    assert finished["result"]["relations_created"] == 1
    detail = await _detail(client, artist_id)
    members = [rel for rel in detail["relations"] if rel["relation_type"] == "member_of"]
    assert len(members) == 1
    assert members[0]["entity"]["title"] == "Thomas Bangalter"
    assert members[0]["attributes"] == {"role": "участник"}
