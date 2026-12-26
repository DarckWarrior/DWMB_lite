from __future__ import annotations

import io
import json
import zipfile
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import delete, func, select

from dwmb.config import get_settings
from dwmb.db.models import MediaAsset
from dwmb.db.session import get_sessionmaker
from dwmb.services import posters as posters_service
from dwmb.services.jobs import claim_next_job, execute_job


def _png(color: tuple[int, int, int], size: tuple[int, int] = (60, 90)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


async def _create(client: AsyncClient, **payload: Any) -> dict[str, Any]:
    response = await client.post("/api/v1/entities", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _upload_poster(
    client: AsyncClient, entity_id: int, data: bytes, filename: str = "poster.png"
) -> dict[str, Any]:
    response = await client.post(
        f"/api/v1/entities/{entity_id}/poster",
        files={"file": (filename, data, "image/png")},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _location(response: Any) -> str:
    assert response.status_code == 303, f"{response.status_code}: {response.text[:500]}"
    return str(response.headers["location"])


def _query(location: str) -> dict[str, str]:
    from urllib.parse import parse_qs, urlparse

    parsed = urlparse(location)
    return {key: values[0] for key, values in parse_qs(parsed.query).items()}


async def test_posters_export_import_roundtrip_and_validation(client: AsyncClient) -> None:
    settings = get_settings()
    png_a = _png((10, 40, 200))
    png_new = _png((200, 40, 10))
    png_b = _png((30, 180, 70))

    film = await _create(client, category="film", title="Начало", year=2010)
    detail = await _upload_poster(client, film["id"], png_a)
    asset = detail["media"][0]
    path = asset["path"]
    thumb = asset["thumbnail_path"]
    assert asset["sha256"]
    assert (settings.media_dir / path).read_bytes() == png_a
    assert (settings.media_dir / thumb).is_file()

    exported = await client.get("/api/v1/admin/posters/export")
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-type"].startswith("application/zip")
    assert 'attachment; filename="dwmb-lite-posters-' in exported.headers["content-disposition"]
    assert exported.headers["cache-control"] == "no-store"
    assert exported.headers["x-poster-assets"] == "1"

    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        names = set(archive.namelist())
        assert names == {"manifest.json", path, thumb}
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format"] == "dwmb-lite-posters"
        assert manifest["format_version"] == 1
        assert manifest["asset_count"] == 1
        assert manifest["entity_count"] == 1
        assert archive.read(path) == png_a
        exported_asset = manifest["assets"][0]
        assert exported_asset["entity_id"] == film["id"]
        assert exported_asset["role"] == "poster"
        assert exported_asset["path"] == path
        assert exported_asset["thumbnail_path"] == thumb
        assert exported_asset["sha256"] == asset["sha256"]
        assert exported_asset["created_at"]

    # Симулируем перенос БД без тома media_data: записи media_assets есть, файлов нет.
    (settings.media_dir / path).unlink()
    (settings.media_dir / thumb).unlink()

    restored = await client.post(
        "/api/v1/admin/posters/import",
        files={"file": ("posters.zip", exported.content, "application/zip")},
    )
    assert restored.status_code == 200, restored.text
    report = restored.json()
    assert report["status"] == "ok"
    assert report["format"] == "dwmb-lite-posters"
    assert report["total"] == 1
    assert report["created"] == 0
    assert report["updated"] == 1
    assert report["skipped_existing"] == 0
    assert report["skipped_missing_entity"] == 0
    assert (settings.media_dir / path).read_bytes() == png_a
    assert (settings.media_dir / thumb).is_file()
    media_response = await client.get(f"/media/{thumb}")
    assert media_response.status_code == 200
    restored_detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    assert restored_detail["poster_path"] == path

    # Повторный импорт без замены не трогает существующий постер.
    skipped = await client.post(
        "/api/v1/admin/posters/import",
        files={"file": ("posters.zip", exported.content, "application/zip")},
    )
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["skipped_existing"] == 1
    assert skipped.json()["updated"] == 0

    # Меняем постер на новый, затем проверяем replace=false и replace=true.
    replaced_detail = await _upload_poster(client, film["id"], png_new)
    new_path = replaced_detail["media"][0]["path"]
    assert new_path != path
    kept = await client.post(
        "/api/v1/admin/posters/import",
        files={"file": ("posters.zip", exported.content, "application/zip")},
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["skipped_existing"] == 1
    assert (settings.media_dir / new_path).is_file()

    overwritten = await client.post(
        "/api/v1/admin/posters/import",
        data={"replace": "true"},
        files={"file": ("posters.zip", exported.content, "application/zip")},
    )
    assert overwritten.status_code == 200, overwritten.text
    report = overwritten.json()
    assert report["updated"] == 1
    assert report["skipped_existing"] == 0
    assert (settings.media_dir / path).read_bytes() == png_a
    assert not (settings.media_dir / new_path).exists()
    assert (await client.get(f"/api/v1/entities/{film['id']}")).json()["poster_path"] == path

    # Диапазон по ID: экспортируем только вторую сущность.
    second = await _create(client, category="film", title="Довод", year=2020)
    await _upload_poster(client, second["id"], png_b)
    ranged = await client.get(
        "/api/v1/admin/posters/export",
        params={"from_id": second["id"], "to_id": second["id"]},
    )
    assert ranged.status_code == 200, ranged.text
    with zipfile.ZipFile(io.BytesIO(ranged.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert [item["entity_id"] for item in manifest["assets"]] == [second["id"]]
    bad_range = await client.get("/api/v1/admin/posters/export", params={"from_id": 5, "to_id": 2})
    assert bad_range.status_code == 422
    assert "Начальный ID" in bad_range.json()["detail"]

    # Архив сущности, которой уже нет в БД, импортируется с пропуском.
    await client.delete(f"/api/v1/entities/{second['id']}")
    missing_entity = await client.post(
        "/api/v1/admin/posters/import",
        files={"file": ("range.zip", ranged.content, "application/zip")},
    )
    assert missing_entity.status_code == 200, missing_entity.text
    assert missing_entity.json()["skipped_missing_entity"] == 1
    assert missing_entity.json()["updated"] == 0

    # Ошибки формата и целостности возвращают 422 и не меняют существующие файлы.
    empty = await client.post(
        "/api/v1/admin/posters/import",
        files={"file": ("empty.zip", b"", "application/zip")},
    )
    assert empty.status_code == 422
    assert "пуст" in empty.json()["detail"]
    not_zip = await client.post(
        "/api/v1/admin/posters/import",
        files={"file": ("bad.zip", b"not a zip", "application/zip")},
    )
    assert not_zip.status_code == 422
    assert "ZIP" in not_zip.json()["detail"]
    wrong_format = _zip_bytes(
        {"manifest.json": json.dumps({"format": "other", "format_version": 1, "assets": []}).encode()}
    )
    bad_format = await client.post(
        "/api/v1/admin/posters/import",
        files={"file": ("wrong.zip", wrong_format, "application/zip")},
    )
    assert bad_format.status_code == 422
    assert "формат" in bad_format.json()["detail"]

    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    bad_manifest = json.loads(entries["manifest.json"])
    bad_manifest["assets"][0]["path"] = f"posters/{film['id']}/../../evil.png"
    traversal = await client.post(
        "/api/v1/admin/posters/import",
        files={
            "file": (
                "traversal.zip",
                _zip_bytes({**entries, "manifest.json": json.dumps(bad_manifest).encode()}),
                "application/zip",
            )
        },
    )
    assert traversal.status_code == 422
    assert "недопустимый путь" in traversal.json()["detail"]

    bad_manifest = json.loads(entries["manifest.json"])
    bad_manifest["assets"][0]["sha256"] = "0" * 64
    checksum = await client.post(
        "/api/v1/admin/posters/import",
        data={"replace": "true"},
        files={
            "file": (
                "checksum.zip",
                _zip_bytes({**entries, "manifest.json": json.dumps(bad_manifest).encode()}),
                "application/zip",
            )
        },
    )
    assert checksum.status_code == 422
    assert "SHA-256" in checksum.json()["detail"]
    assert (settings.media_dir / path).read_bytes() == png_a

    # Если запись media_assets потеряна, импорт восстанавливает её по манифесту.
    async with get_sessionmaker()() as session:
        await session.execute(delete(MediaAsset).where(MediaAsset.entity_id == film["id"]))
        await session.commit()
    recreated = await client.post(
        "/api/v1/admin/posters/import",
        files={"file": ("posters.zip", exported.content, "application/zip")},
    )
    assert recreated.status_code == 200, recreated.text
    assert recreated.json()["created"] == 1
    assert recreated.json()["updated"] == 0
    recreated_detail = (await client.get(f"/api/v1/entities/{film['id']}")).json()
    assert recreated_detail["poster_path"] == path
    assert recreated_detail["media"][0]["sha256"] == asset["sha256"]


async def test_web_posters_page_export_import_and_reload(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    png = _png((120, 60, 220))
    film = await _create(client, category="film", title="Постерный фильм")
    detail = await _upload_poster(client, film["id"], png)
    path = detail["media"][0]["path"]
    thumb = detail["media"][0]["thumbnail_path"]

    home = await client.get("/")
    assert home.status_code == 200
    assert 'href="/settings/posters/export" download>Экспорт постеров</a>' in home.text
    assert 'href="/settings/posters">Импорт постеров</a>' in home.text

    hub = await client.get("/settings")
    assert hub.status_code == 200
    assert 'href="/settings/posters"' in hub.text
    assert "Постеры" in hub.text
    assert "1 постеров" in hub.text

    page = await client.get("/settings/posters")
    assert page.status_code == 200
    assert "Скачать все постеры (.zip)" in page.text
    assert "Импортировать постеры" in page.text
    assert "Докачать отсутствующие (фон)" in page.text
    assert "1 постеров в БД" in page.text
    assert "dwmb-lite-posters" in page.text
    assert 'action="/settings/posters/import"' in page.text
    assert 'action="/settings/posters/reload"' in page.text

    exported = await client.get("/settings/posters/export")
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-type"].startswith("application/zip")
    assert 'attachment; filename="dwmb-lite-posters-' in exported.headers["content-disposition"]
    assert exported.headers["cache-control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert "manifest.json" in archive.namelist()

    invalid_export = await client.get(
        "/settings/posters/export",
        params={"from_id": "abc"},
        follow_redirects=False,
    )
    location = _location(invalid_export)
    assert location.startswith("/settings/posters?")
    assert "целым числом" in _query(location).get("error", "")

    # Восстановление файлов через веб-форму после «потери» тома media_data.
    (settings.media_dir / path).unlink()
    (settings.media_dir / thumb).unlink()
    missing_page = await client.get("/settings/posters")
    assert "отсутствуют файлы постеров" in missing_page.text

    imported = await _post_form(
        client,
        "/settings/posters/import",
        files={"file": ("posters.zip", exported.content, "application/zip")},
    )
    location = _location(imported)
    assert location.startswith("/settings/posters?")
    assert "Постеры импортированы" in _query(location).get("notice", "")
    assert "обновлено — 1" in _query(location).get("notice", "")
    assert (settings.media_dir / path).read_bytes() == png

    no_file = await client.post("/settings/posters/import", data={}, follow_redirects=False)
    assert "Выберите ZIP-архив постеров" in _query(_location(no_file)).get("error", "")
    bad_file = await client.post(
        "/settings/posters/import",
        files={"file": ("bad.zip", b"oops", "application/zip")},
        follow_redirects=False,
    )
    assert "ZIP" in _query(_location(bad_file)).get("error", "")
    bad_limit = await client.post("/settings/posters/reload", data={"limit": "abc"}, follow_redirects=False)
    assert "целым числом" in _query(_location(bad_limit)).get("error", "")

    # Фоновая докачка отсутствующего постера по сохранённому URL.
    remote_png = _png((11, 22, 33))
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, content=remote_png, headers={"content-type": "image/png"})

    monkeypatch.setattr(
        posters_service,
        "make_http_client",
        lambda _settings: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    remote = await _create(
        client,
        category="film",
        title="Фильм с постером по URL",
        poster_url="https://cdn.example/remote.png",
    )
    reload_response = await client.post(
        "/settings/posters/reload", data={"limit": "100"}, follow_redirects=False
    )
    location = _location(reload_response)
    assert "Задание #" in _query(location).get("notice", "")
    jobs = (await client.get("/api/v1/jobs?limit=10")).json()
    reload_job = next(job for job in jobs if job["type"] == "reload_posters")
    await _execute_job(client, reload_job["id"])
    after_job = (await client.get(f"/api/v1/jobs/{reload_job['id']}")).json()
    assert after_job["status"] == "succeeded", after_job
    assert after_job["result"]["succeeded"] == 1
    assert after_job["result"]["failed"] == 0
    assert requests == ["https://cdn.example/remote.png"]
    remote_detail = (await client.get(f"/api/v1/entities/{remote['id']}")).json()
    remote_asset = remote_detail["media"][0]
    assert (settings.media_dir / remote_asset["path"]).read_bytes() == remote_png

    # Если файл пропал, докачка перезагружает его по source_url через replace.
    (settings.media_dir / remote_asset["path"]).unlink()
    api_reload = await client.post("/api/v1/admin/posters/reload", json={"limit": 10})
    assert api_reload.status_code == 202, api_reload.text
    job_id = api_reload.json()["id"]
    await _execute_job(client, job_id)
    second_result = (await client.get(f"/api/v1/jobs/{job_id}")).json()
    assert second_result["status"] == "succeeded", second_result
    assert second_result["result"]["succeeded"] == 1
    assert (settings.media_dir / remote_asset["path"]).read_bytes() == remote_png
    async with get_sessionmaker()() as session:
        assert (
            await session.scalar(
                select(func.count(MediaAsset.id)).where(MediaAsset.entity_id == remote["id"])
            )
            == 1
        )


async def _post_form(client: AsyncClient, url: str, *, files: dict[str, Any]) -> httpx.Response:
    return await client.post(url, files=files, follow_redirects=False)


async def _execute_job(client: AsyncClient, job_id: int) -> None:
    settings = get_settings()
    async with get_sessionmaker()() as worker_session:
        job = await claim_next_job(worker_session)
        assert job is not None, "в очереди нет заданий"
        assert job.id == job_id
        await execute_job(worker_session, settings, job_id)
