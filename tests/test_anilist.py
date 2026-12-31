from __future__ import annotations

import io
import json
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image

from dwmb.config import get_settings
from dwmb.db.session import get_sessionmaker
from dwmb.providers.anilist import AniListProvider
from dwmb.services import refresh as refresh_service
from dwmb.services.jobs import claim_next_job, execute_job

PNG_BYTES = io.BytesIO()
Image.new("RGB", (60, 90), (30, 80, 180)).save(PNG_BYTES, "PNG")
PNG_DATA = PNG_BYTES.getvalue()

SEARCH_MEDIA: dict[str, Any] = {
    "id": 21224,
    "title": {"romaji": "Kowabon", "english": "KOWABON", "native": "こわぼん"},
    "synonyms": ["KowabonSyn"],
    "format": "TV_SHORT",
    "seasonYear": 2015,
    "startDate": {"year": 2015, "month": 10, "day": 4},
    "episodes": 13,
    "coverImage": {
        "extraLarge": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21224.jpg",
        "large": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/medium/bx21224.jpg",
    },
    "description": "Short horror stories.<br><br>Second line.",
    "genres": ["Horror"],
    "averageScore": 70,
    "popularity": 15000,
    "siteUrl": "https://anilist.co/anime/21224",
}

FETCH_MEDIA: dict[str, Any] = {
    **SEARCH_MEDIA,
    "bannerImage": "https://s4.anilist.co/file/anilistcdn/banner-21224.jpg",
    "studios": {
        "edges": [
            {"isMain": True, "node": {"id": 1, "name": "GONZO"}},
            {"isMain": False, "node": {"id": 2, "name": "Funimation"}},
        ]
    },
    "duration": 4,
    "endDate": {"year": 2015, "month": 12, "day": 27},
    "tags": [
        {"name": "Short", "rank": 50, "isGeneralSpoiler": False, "isMediaSpoiler": False},
        {"name": "Spoiler", "rank": 95, "isGeneralSpoiler": False, "isMediaSpoiler": True},
        {"name": "Horror", "rank": 90, "isGeneralSpoiler": False, "isMediaSpoiler": False},
        {"name": "Supernatural", "rank": 70, "isGeneralSpoiler": False, "isMediaSpoiler": False},
    ],
    "staff": {
        "edges": [
            {
                "role": "Director",
                "node": {
                    "id": 101,
                    "name": {"full": "Режиссёр AniList", "native": None},
                    "image": {"large": "https://s4.anilist.co/file/anilistcdn/staff/large/n101.jpg"},
                },
            },
            {
                "role": "Script",
                "node": {
                    "id": 102,
                    "name": {"full": "Сценарист AniList", "native": None},
                    "image": {"large": None},
                },
            },
            {
                "role": "Animation Director",
                "node": {
                    "id": 103,
                    "name": {"full": "Не тот режиссёр", "native": None},
                    "image": {"large": None},
                },
            },
        ]
    },
    "characters": {
        "edges": [
            {
                "role": "MAIN",
                "node": {"name": {"full": "Главный герой", "native": None}},
                "voiceActors": [
                    {
                        "id": 201,
                        "name": {"full": "Сэйю AniList", "native": None},
                        "image": {"large": None},
                    }
                ],
            }
        ]
    },
}


def _anilist_handler(request: httpx.Request) -> httpx.Response:
    parsed = urlparse(str(request.url))
    if parsed.hostname == "s4.anilist.co":
        return httpx.Response(200, content=PNG_DATA, headers={"content-type": "image/png"})
    if parsed.hostname == "graphql.anilist.co":
        payload = json.loads(request.content)
        query = payload.get("query", "")
        variables = payload.get("variables") or {}
        if "Page(" in query:
            if str(variables.get("search", "")).casefold() == "kowabon":
                return httpx.Response(200, json={"data": {"Page": {"media": [SEARCH_MEDIA]}}})
            return httpx.Response(200, json={"data": {"Page": {"media": []}}})
        if "Media(" in query:
            if variables.get("id") == 21224:
                return httpx.Response(200, json={"data": {"Media": FETCH_MEDIA}})
            return httpx.Response(200, json={"data": {"Media": None}})
    return httpx.Response(404, json={"errors": [{"message": "not found"}]})


async def test_anilist_provider_search_and_fetch() -> None:
    settings = get_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_anilist_handler)) as http_client:
        provider = AniListProvider(settings, http_client)
        candidates = await provider.search("Kowabon", template="series", limit=5)
        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.external_id == "anilist:21224"
        assert candidate.title == "KOWABON"
        assert candidate.year == 2015
        assert candidate.template == "series"
        assert any(str(value).casefold() == "kowabon" for value in candidate.raw["title_variants"])
        assert candidate.image_url and "bx21224" in candidate.image_url
        assert candidate.source_url == "https://anilist.co/anime/21224"

        payload = await provider.fetch("anilist:21224", template="series")
        assert payload.provider == "anilist"
        assert payload.title == "KOWABON"
        assert payload.year == 2015
        assert payload.template == "series"
        assert payload.description == "Short horror stories.\n\nSecond line."
        assert payload.image_url == SEARCH_MEDIA["coverImage"]["extraLarge"]
        assert any(
            item.provider == "anilist" and item.external_id == "anilist:21224"
            for item in payload.external_ids
        )
        assert payload.meta["anilist_format"] == "TV_SHORT"
        assert payload.meta["genres"] == ["Horror"]
        assert payload.meta["keywords"] == ["Supernatural", "Short"]
        assert payload.meta["studio"] == "GONZO, Funimation"
        assert payload.meta["episodes_count"] == 13
        assert payload.meta["external_ratings"] == ["AniList: 70/100"]
        relations = {(rel.relation_type, rel.title) for rel in payload.related}
        assert ("directed_by", "Режиссёр AniList") in relations
        assert ("written_by", "Сценарист AniList") in relations
        assert ("starring", "Сэйю AniList") in relations
        assert ("directed_by", "Не тот режиссёр") not in relations
        assert all(item.title for item in payload.titles)

        covers = await provider.cover_images("anilist:21224", template="series")
        assert [cover.image_url for cover in covers] == [
            SEARCH_MEDIA["coverImage"]["extraLarge"],
            SEARCH_MEDIA["coverImage"]["large"],
            FETCH_MEDIA["bannerImage"],
        ]
        assert [cover.kind for cover in covers] == ["poster", "poster", "banner"]
        assert all(cover.provider == "anilist" for cover in covers)
        assert all(cover.external_id == "anilist:21224" for cover in covers)


async def test_anilist_provider_season_template() -> None:
    settings = get_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_anilist_handler)) as http_client:
        provider = AniListProvider(settings, http_client)
        candidates = await provider.search("Kowabon", template="season", limit=5)
        assert len(candidates) == 1
        assert candidates[0].external_id == "anilist:21224"
        assert candidates[0].template == "season"
        payload = await provider.fetch("anilist:21224", template="season")
        assert payload.template == "season"
        assert payload.meta["episodes_count"] == 13
        relations = {(rel.relation_type, rel.title) for rel in payload.related}
        assert ("directed_by", "Режиссёр AniList") in relations
        assert ("written_by", "Сценарист AniList") in relations
        assert ("starring", "Сэйю AniList") in relations


async def test_refresh_falls_back_to_anilist_with_exact_year(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "tmdb_api_key", "test-key")
    monkeypatch.setattr(refresh_service, "REFRESH_REQUEST_DELAY", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        if parsed.hostname == "api.themoviedb.org":
            return httpx.Response(404, json={"status_message": "not found"})
        if parsed.hostname == "s4.anilist.co":
            return httpx.Response(200, content=PNG_DATA, headers={"content-type": "image/png"})
        if parsed.hostname == "graphql.anilist.co":
            payload = json.loads(request.content)
            query = payload.get("query", "")
            variables = payload.get("variables") or {}
            if "Page(" in query:
                if str(variables.get("search", "")).casefold() == "кикумана":
                    media = {
                        **SEARCH_MEDIA,
                        "id": 9001,
                        "title": {"romaji": "Kikuman", "english": "Kikuman", "native": "キクマナ"},
                        "format": "MOVIE",
                        "seasonYear": 2001,
                        "startDate": {"year": 2001, "month": 2, "day": 3},
                        "episodes": 1,
                        "siteUrl": "https://anilist.co/anime/9001",
                    }
                    return httpx.Response(200, json={"data": {"Page": {"media": [media]}}})
                return httpx.Response(200, json={"data": {"Page": {"media": []}}})
            if "Media(" in query and variables.get("id") == 9001:
                media = {
                    **FETCH_MEDIA,
                    "id": 9001,
                    "title": {"romaji": "Kikuman", "english": "Kikuman", "native": "キクマナ"},
                    "format": "MOVIE",
                    "seasonYear": 2001,
                    "startDate": {"year": 2001, "month": 2, "day": 3},
                    "endDate": {"year": 2001, "month": 2, "day": 3},
                    "episodes": 1,
                    "duration": 80,
                    "coverImage": {
                        "extraLarge": "https://s4.anilist.co/file/poster-9001.jpg",
                        "large": "https://s4.anilist.co/file/poster-9001.jpg",
                    },
                }
                return httpx.Response(200, json={"data": {"Media": media}})
        return httpx.Response(404, json={"errors": [{"message": "not found"}]})

    monkeypatch.setattr(
        refresh_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    settings = get_settings()
    created = await client.post(
        "/api/v1/entities", json={"category": "anime-film", "title": "Кикумана", "year": 2001}
    )
    assert created.status_code == 201, created.text
    film = created.json()

    queued = await client.post("/api/v1/admin/refresh-missing", json={"scope": "posters", "limit": 5})
    assert queued.status_code == 202
    job_id = queued.json()["id"]
    async with get_sessionmaker()() as worker_session:
        job = await claim_next_job(worker_session)
        assert job is not None and job.id == job_id
        await execute_job(worker_session, settings, job_id)
    result = (await client.get(f"/api/v1/jobs/{job_id}")).json()
    assert result["status"] == "succeeded", result
    body = result["result"]
    assert body["succeeded"] == 1
    item = body["items"][0]
    assert item["provider"] == "anilist"
    assert item["external_id"] == "anilist:9001"
    assert item["match_strategy"] == "exact_year"
    assert item["poster_stored"] is True
    assert item["relations_created"] >= 2

    detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    assert detail["poster_path"]
    assert (settings.media_dir / detail["poster_path"]).read_bytes() == PNG_DATA
    assert any(
        ext["provider"] == "anilist" and ext["external_id"] == "anilist:9001"
        for ext in detail["external_ids"]
    )
    assert detail["meta"]["keywords"] == ["Supernatural", "Short"]
    assert any(rel["relation_type"] == "directed_by" for rel in detail["relations"])
