from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import uuid
import zipfile
import zlib
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import Settings
from dwmb.db.models import Entity, MediaAsset
from dwmb.media import MAX_IMAGE_BYTES, LocalMediaStorage, MediaError, get_storage
from dwmb.providers import make_http_client
from dwmb.services.errors import ValidationError
from dwmb.services.media import fetch_and_store_image

POSTERS_FORMAT = "dwmb-lite-posters"
POSTERS_VERSION = 1
POSTER_ROLE = "poster"

# Один архив рассчитан на очень большие базы, но остаётся в разумных пределах
# для браузера и диска. Для баз больше лимита архив выгружается частями по ID.
MAX_POSTER_ARCHIVE_BYTES = 8 * 1024 * 1024 * 1024
MAX_POSTER_ARCHIVE_MB = MAX_POSTER_ARCHIVE_BYTES // (1024 * 1024)
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 8 * 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024
MAX_POSTER_ASSETS = 200_000

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_SIZE = 1000


class _ZipSink(io.RawIOBase):
    """Небуферизованный приёмник zipfile, отдающий байты потоково."""

    def __init__(self) -> None:
        super().__init__()
        self.chunks: deque[bytes] = deque()

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        if data:
            self.chunks.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _asset_file_exists(storage: LocalMediaStorage, relative_path: str | None) -> bool:
    if not relative_path:
        return False
    try:
        return storage.resolve(relative_path).is_file()
    except (MediaError, OSError):
        return False


async def collect_poster_manifest(
    session: AsyncSession,
    *,
    from_id: int | None = None,
    to_id: int | None = None,
) -> dict[str, Any]:
    """Собирает манифест постеров и проверяет наличие файлов на диске."""
    if from_id is not None and from_id < 1:
        raise ValidationError("Начальный ID должен быть положительным")
    if to_id is not None and to_id < 1:
        raise ValidationError("Конечный ID должен быть положительным")
    if from_id is not None and to_id is not None and from_id > to_id:
        raise ValidationError("Начальный ID не может быть больше конечного")

    query = select(MediaAsset).where(MediaAsset.role == POSTER_ROLE)
    if from_id is not None:
        query = query.where(MediaAsset.entity_id >= from_id)
    if to_id is not None:
        query = query.where(MediaAsset.entity_id <= to_id)
    query = query.order_by(MediaAsset.entity_id, MediaAsset.id)
    assets = (await session.scalars(query)).all()

    storage = get_storage()
    entries: list[dict[str, Any]] = []
    total_bytes = 0
    skipped = 0
    for asset in assets:
        try:
            original = storage.resolve(asset.path)
            if not original.is_file():
                skipped += 1
                continue
            original_size = original.stat().st_size
        except (MediaError, OSError):
            skipped += 1
            continue
        if original_size <= 0 or original_size > MAX_IMAGE_BYTES:
            skipped += 1
            continue
        thumbnail_path: str | None = None
        if asset.thumbnail_path:
            try:
                thumbnail = storage.resolve(asset.thumbnail_path)
                if thumbnail.is_file():
                    thumbnail_size = thumbnail.stat().st_size
                    if 0 < thumbnail_size <= MAX_THUMBNAIL_BYTES:
                        thumbnail_path = asset.thumbnail_path
                        total_bytes += thumbnail_size
            except (MediaError, OSError):
                thumbnail_path = None
        total_bytes += original_size
        entries.append(
            {
                "entity_id": asset.entity_id,
                "role": asset.role,
                "path": asset.path,
                "thumbnail_path": thumbnail_path,
                "mime_type": asset.mime_type,
                "width": asset.width,
                "height": asset.height,
                "sha256": asset.sha256,
                "source_url": asset.source_url,
                "provider": asset.provider,
                "created_at": _iso(asset.created_at),
            }
        )

    if len(entries) > MAX_POSTER_ASSETS:
        raise ValidationError(
            "В выборке слишком много постеров для одного архива; выгрузите постеры частями по диапазону ID"
        )
    if total_bytes > MAX_POSTER_ARCHIVE_BYTES:
        raise ValidationError(
            f"Архив постеров превышает допустимый размер ({MAX_POSTER_ARCHIVE_MB} МБ); "
            "выгрузите постеры частями по диапазону ID"
        )
    return {
        "app": "DWMB lite",
        "format": POSTERS_FORMAT,
        "format_version": POSTERS_VERSION,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "entity_count": len({entry["entity_id"] for entry in entries}),
        "asset_count": len(entries),
        "total_bytes": total_bytes,
        "skipped_assets": skipped,
        "assets": entries,
    }


def export_filename(
    now: datetime | None = None,
    *,
    from_id: int | None = None,
    to_id: int | None = None,
) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d_%H%M%S")
    suffix = ""
    if from_id is not None or to_id is not None:
        suffix = f"-ids-{from_id if from_id is not None else 0}-{to_id if to_id is not None else 'max'}"
    return f"dwmb-lite-posters-{stamp}{suffix}.zip"


def iter_poster_archive(manifest: dict[str, Any]) -> Iterator[bytes]:
    """Потоково формирует ZIP (без сжатия: изображения уже сжаты)."""
    storage = get_storage()
    files: list[tuple[Path, str]] = []
    for asset in manifest["assets"]:
        files.append((storage.resolve(asset["path"]), asset["path"]))
        if asset.get("thumbnail_path"):
            files.append((storage.resolve(asset["thumbnail_path"]), asset["thumbnail_path"]))

    manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sink = _ZipSink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        archive.writestr("manifest.json", manifest_bytes)
        while sink.chunks:
            yield sink.chunks.popleft()
        for path, arcname in files:
            archive.write(path, arcname=arcname)
            while sink.chunks:
                yield sink.chunks.popleft()
    while sink.chunks:
        yield sink.chunks.popleft()


async def poster_stats(session: AsyncSession) -> dict[str, Any]:
    assets = list((await session.scalars(select(MediaAsset).where(MediaAsset.role == POSTER_ROLE))).all())
    storage = get_storage()
    entity_ids: set[int] = set()
    present_files = 0
    missing_files = 0
    missing_thumbnails = 0
    total_bytes = 0
    for asset in assets:
        entity_ids.add(asset.entity_id)
        try:
            original = storage.resolve(asset.path)
        except MediaError:
            original = None
        if original is not None and original.is_file():
            present_files += 1
            with contextlib.suppress(OSError):
                total_bytes += original.stat().st_size
        else:
            missing_files += 1
        if asset.thumbnail_path:
            try:
                thumbnail = storage.resolve(asset.thumbnail_path)
            except MediaError:
                thumbnail = None
            if thumbnail is not None and thumbnail.is_file():
                with contextlib.suppress(OSError):
                    total_bytes += thumbnail.stat().st_size
            else:
                missing_thumbnails += 1
    entity_count = int(await session.scalar(select(func.count(Entity.id))) or 0)
    return {
        "assets": len(assets),
        "present_files": present_files,
        "missing_files": missing_files,
        "missing_thumbnails": missing_thumbnails,
        "entities_with_posters": len(entity_ids),
        "entities_total": entity_count,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 1),
    }


def _file_size(fileobj: BinaryIO) -> int | None:
    try:
        fileobj.seek(0, os.SEEK_END)
        size = fileobj.tell()
        fileobj.seek(0)
    except (AttributeError, OSError):
        return None
    return size


def _read_zip_entry(archive: zipfile.ZipFile, name: str, max_bytes: int, *, context: str) -> bytes:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise ValidationError(f"{context}: в архиве нет файла {name}") from exc
    if info.is_dir():
        raise ValidationError(f"{context}: ожидается файл, а не папка ({name})")
    if info.file_size > max_bytes:
        raise ValidationError(f"{context}: файл {name} превышает допустимый размер")
    try:
        with archive.open(info, "r") as handle:
            data = handle.read(max_bytes + 1)
    except (zipfile.BadZipFile, RuntimeError, OSError, zlib.error) as exc:
        raise ValidationError(f"{context}: не удалось прочитать файл {name} из архива") from exc
    if len(data) > max_bytes:
        raise ValidationError(f"{context}: файл {name} превышает допустимый размер")
    return data


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Недопустимое значение {token} в JSON")


def _normalize_manifest_asset(
    raw: Any,
    index: int,
    storage: LocalMediaStorage,
    zip_names: set[str],
    referenced: set[str],
) -> dict[str, Any]:
    context = f"Ассет №{index} в manifest.json"
    if not isinstance(raw, dict):
        raise ValidationError(f"{context}: ожидается объект")

    entity_id = raw.get("entity_id")
    if isinstance(entity_id, bool) or not isinstance(entity_id, int) or entity_id <= 0:
        raise ValidationError(f"{context}: некорректный entity_id")
    role = raw.get("role", POSTER_ROLE)
    if not isinstance(role, str) or not role.strip() or len(role.strip()) > 50:
        raise ValidationError(f"{context}: некорректная роль постера")
    role = role.strip()

    path = raw.get("path")
    if not isinstance(path, str) or not path:
        raise ValidationError(f"{context}: не указан путь к файлу")
    if ".." in Path(path).parts or not path.startswith(f"posters/{entity_id}/"):
        raise ValidationError(f"{context}: недопустимый путь к файлу {path}")
    try:
        storage.resolve(path)
    except MediaError as exc:
        raise ValidationError(f"{context}: недопустимый путь к файлу {path}") from exc

    thumbnail_path = raw.get("thumbnail_path")
    if thumbnail_path is not None:
        if not isinstance(thumbnail_path, str) or not thumbnail_path:
            raise ValidationError(f"{context}: некорректный путь к превью")
        if ".." in Path(thumbnail_path).parts or not thumbnail_path.startswith(f"thumbs/{entity_id}/"):
            raise ValidationError(f"{context}: недопустимый путь к превью {thumbnail_path}")
        try:
            storage.resolve(thumbnail_path)
        except MediaError as exc:
            raise ValidationError(f"{context}: недопустимый путь к превью {thumbnail_path}") from exc

    sha256 = raw.get("sha256")
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256.lower()):
        raise ValidationError(f"{context}: некорректная контрольная сумма SHA-256")
    sha256 = sha256.lower()

    mime_type = raw.get("mime_type")
    if not isinstance(mime_type, str) or not mime_type.startswith("image/") or len(mime_type) > 100:
        raise ValidationError(f"{context}: некорректный mime_type")

    width = raw.get("width")
    height = raw.get("height")
    for field_name, value in (("width", width), ("height", height)):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > 100_000
        ):
            raise ValidationError(f"{context}: некорректное значение {field_name}")

    source_url = raw.get("source_url")
    provider = raw.get("provider")
    for field_name, value in (("source_url", source_url), ("provider", provider)):
        if value is not None and not isinstance(value, str):
            raise ValidationError(f"{context}: некорректное значение {field_name}")

    created_raw = raw.get("created_at")
    created_at: datetime | None = None
    if created_raw is not None:
        if not isinstance(created_raw, str):
            raise ValidationError(f"{context}: некорректная дата created_at")
        try:
            created_at = datetime.fromisoformat(created_raw)
        except ValueError as exc:
            raise ValidationError(f"{context}: некорректная дата created_at") from exc

    if path in referenced:
        raise ValidationError(f"{context}: файл {path} указан в архиве повторно")
    if path not in zip_names:
        raise ValidationError(f"{context}: в архиве нет файла {path}")
    referenced.add(path)
    if thumbnail_path is not None:
        if thumbnail_path in referenced:
            raise ValidationError(f"{context}: файл {thumbnail_path} указан в архиве повторно")
        if thumbnail_path not in zip_names:
            raise ValidationError(f"{context}: в архиве нет превью {thumbnail_path}")
        referenced.add(thumbnail_path)

    return {
        "entity_id": entity_id,
        "role": role,
        "path": path,
        "thumbnail_path": thumbnail_path,
        "mime_type": mime_type,
        "width": width,
        "height": height,
        "sha256": sha256,
        "source_url": source_url,
        "provider": provider,
        "created_at": created_at,
    }


def _validate_archive_entries(archive: zipfile.ZipFile) -> tuple[set[str], dict[str, zipfile.ZipInfo]]:
    infos = archive.infolist()
    if len(infos) > MAX_POSTER_ASSETS * 2 + 1:
        raise ValidationError("В архиве слишком много файлов")
    names: set[str] = set()
    by_name: dict[str, zipfile.ZipInfo] = {}
    total_uncompressed = 0
    for info in infos:
        if info.flag_bits & 0x1:
            raise ValidationError(f"Зашифрованный файл в архиве не поддерживается: {info.filename}")
        if info.filename in names:
            raise ValidationError(f"В архиве повторяется файл: {info.filename}")
        names.add(info.filename)
        by_name[info.filename] = info
        total_uncompressed += info.file_size
    if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise ValidationError("Распакованный размер архива превышает допустимый лимит")
    if "manifest.json" not in names:
        raise ValidationError("В архиве отсутствует manifest.json")
    return names, by_name


def _validate_zip_asset_sizes(by_name: dict[str, zipfile.ZipInfo], assets: list[dict[str, Any]]) -> None:
    for index, asset in enumerate(assets, start=1):
        context = f"Ассет №{index}"
        info = by_name[asset["path"]]
        if info.is_dir() or info.file_size <= 0 or info.file_size > MAX_IMAGE_BYTES:
            raise ValidationError(f"{context}: файл постера имеет недопустимый размер")
        if asset["thumbnail_path"] is not None:
            thumb_info = by_name[asset["thumbnail_path"]]
            if thumb_info.is_dir() or thumb_info.file_size <= 0 or thumb_info.file_size > MAX_THUMBNAIL_BYTES:
                raise ValidationError(f"{context}: файл превью имеет недопустимый размер")


def _write_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, target)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


def _chunks(values: list[int], size: int) -> Iterator[list[int]]:
    for index in range(0, len(values), size):
        yield values[index : index + size]


async def import_posters_archive(
    session: AsyncSession,
    fileobj: BinaryIO,
    *,
    replace: bool = False,
) -> dict[str, Any]:
    """Импортирует ZIP с постерами, восстанавливая файлы и записи media_assets."""
    size = _file_size(fileobj)
    if size is not None:
        if size == 0:
            raise ValidationError("Файл архива пуст")
        if size > MAX_POSTER_ARCHIVE_BYTES:
            raise ValidationError(
                f"Архив постеров слишком большой (максимум {MAX_POSTER_ARCHIVE_MB} МБ); "
                "выгрузите постеры частями по диапазону ID"
            )

    storage = get_storage()
    try:
        archive = zipfile.ZipFile(fileobj)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError) as exc:
        raise ValidationError("Файл не является корректным ZIP-архивом") from exc

    with archive:
        try:
            names, by_name = _validate_archive_entries(archive)
            manifest_data = _read_zip_entry(
                archive, "manifest.json", MAX_MANIFEST_BYTES, context="manifest.json"
            )
            try:
                manifest = json.loads(manifest_data, parse_constant=_reject_json_constant)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValidationError("manifest.json не является корректным JSON") from exc
            except ValueError as exc:
                raise ValidationError("manifest.json содержит недопустимые числовые значения") from exc
            if not isinstance(manifest, dict):
                raise ValidationError("Некорректный manifest.json: ожидается объект")
            if manifest.get("format") != POSTERS_FORMAT:
                raise ValidationError("Неизвестный формат архива: ожидается экспорт постеров DWMB lite")
            version = manifest.get("format_version")
            if isinstance(version, bool) or version != POSTERS_VERSION:
                raise ValidationError(
                    f"Неподдерживаемая версия формата {version!r}; поддерживается версия {POSTERS_VERSION}"
                )
            raw_assets = manifest.get("assets")
            if not isinstance(raw_assets, list):
                raise ValidationError("В manifest.json отсутствует список assets")
            if len(raw_assets) > MAX_POSTER_ASSETS:
                raise ValidationError("В архиве слишком много постеров")
            declared_count = manifest.get("asset_count")
            if declared_count is not None and declared_count != len(raw_assets):
                raise ValidationError("Количество постеров в manifest.json не совпадает с asset_count")
            referenced: set[str] = set()
            assets = [
                _normalize_manifest_asset(raw, index, storage, names, referenced)
                for index, raw in enumerate(raw_assets, start=1)
            ]
            extra = names - referenced - {"manifest.json"}
            if extra:
                sample = ", ".join(sorted(extra)[:3])
                raise ValidationError(f"В архиве есть неописанные файлы: {sample}")
            _validate_zip_asset_sizes(by_name, assets)
        except (zipfile.BadZipFile, RuntimeError) as exc:
            raise ValidationError("Файл не является корректным ZIP-архивом") from exc

        entity_ids = sorted({asset["entity_id"] for asset in assets})
        existing_entity_ids: set[int] = set()
        existing_assets: dict[tuple[int, str], list[MediaAsset]] = {}
        for chunk in _chunks(entity_ids, _CHUNK_SIZE):
            existing_entity_ids.update(
                int(value)
                for value in (await session.scalars(select(Entity.id).where(Entity.id.in_(chunk)))).all()
            )
            rows = (
                await session.scalars(
                    select(MediaAsset).where(MediaAsset.entity_id.in_(chunk)).order_by(MediaAsset.id)
                )
            ).all()
            for row in rows:
                existing_assets.setdefault((row.entity_id, row.role), []).append(row)

        plans: list[dict[str, Any]] = []
        skipped_missing_entity = 0
        skipped_existing = 0
        for asset in assets:
            if asset["entity_id"] not in existing_entity_ids:
                skipped_missing_entity += 1
                continue
            rows = existing_assets.get((asset["entity_id"], asset["role"]), [])
            current = rows[-1] if rows else None
            if current is not None and _asset_file_exists(storage, current.path) and not replace:
                skipped_existing += 1
                continue
            plans.append(asset)

        # Сначала проверяем целостность всех файлов, которые будем устанавливать.
        for index, asset in enumerate(plans, start=1):
            context = f"Ассет №{index} ({asset['path']})"
            original_data = _read_zip_entry(archive, asset["path"], MAX_IMAGE_BYTES, context=context)
            digest = hashlib.sha256(original_data).hexdigest()
            if digest != asset["sha256"]:
                raise ValidationError(f"{context}: контрольная сумма SHA-256 не совпадает")
            if asset["thumbnail_path"] is not None:
                _read_zip_entry(archive, asset["thumbnail_path"], MAX_THUMBNAIL_BYTES, context=context)
            if index % 100 == 0:
                await asyncio.sleep(0)

        created = 0
        updated = 0
        created_files: set[Path] = set()
        old_paths_to_delete: set[str] = set()
        new_paths: set[str] = set()
        try:
            for index, asset in enumerate(plans, start=1):
                original_data = _read_zip_entry(
                    archive, asset["path"], MAX_IMAGE_BYTES, context=f"Ассет №{index}"
                )
                thumbnail_data = (
                    _read_zip_entry(
                        archive, asset["thumbnail_path"], MAX_THUMBNAIL_BYTES, context=f"Ассет №{index}"
                    )
                    if asset["thumbnail_path"] is not None
                    else None
                )
                original_target = storage.resolve(asset["path"])
                original_existed = original_target.is_file()
                try:
                    _write_atomic(original_target, original_data)
                except OSError as exc:
                    raise ValidationError(f"Не удалось записать файл постера {asset['path']}: {exc}") from exc
                if not original_existed:
                    created_files.add(original_target)
                new_paths.add(asset["path"])

                if asset["thumbnail_path"] is not None and thumbnail_data is not None:
                    thumbnail_target = storage.resolve(asset["thumbnail_path"])
                    thumbnail_existed = thumbnail_target.is_file()
                    try:
                        _write_atomic(thumbnail_target, thumbnail_data)
                    except OSError as exc:
                        raise ValidationError(
                            f"Не удалось записать превью {asset['thumbnail_path']}: {exc}"
                        ) from exc
                    if not thumbnail_existed:
                        created_files.add(thumbnail_target)
                    new_paths.add(asset["thumbnail_path"])

                key = (asset["entity_id"], asset["role"])
                rows = existing_assets.get(key, [])
                target_row = next(
                    (row for row in rows if row.sha256 == asset["sha256"] and row.path == asset["path"]),
                    None,
                )
                if target_row is None and rows:
                    target_row = rows[-1]
                if target_row is None:
                    target_row = MediaAsset(
                        entity_id=asset["entity_id"],
                        role=asset["role"],
                        path=asset["path"],
                        thumbnail_path=asset["thumbnail_path"],
                        mime_type=asset["mime_type"],
                        width=asset["width"],
                        height=asset["height"],
                        sha256=asset["sha256"],
                        source_url=asset["source_url"],
                        provider=asset["provider"],
                    )
                    if asset["created_at"] is not None:
                        target_row.created_at = asset["created_at"]
                    session.add(target_row)
                    created += 1
                else:
                    if target_row.path != asset["path"]:
                        old_paths_to_delete.add(target_row.path)
                    if target_row.thumbnail_path and target_row.thumbnail_path != asset["thumbnail_path"]:
                        old_paths_to_delete.add(target_row.thumbnail_path)
                    target_row.path = asset["path"]
                    target_row.thumbnail_path = asset["thumbnail_path"]
                    target_row.mime_type = asset["mime_type"]
                    target_row.width = asset["width"]
                    target_row.height = asset["height"]
                    target_row.sha256 = asset["sha256"]
                    target_row.source_url = asset["source_url"]
                    target_row.provider = asset["provider"]
                    updated += 1
                for row in rows:
                    if row is target_row:
                        continue
                    old_paths_to_delete.add(row.path)
                    if row.thumbnail_path:
                        old_paths_to_delete.add(row.thumbnail_path)
                    await session.delete(row)
                existing_assets[key] = [target_row]
                if index % 50 == 0:
                    await asyncio.sleep(0)
            try:
                await session.commit()
            except SQLAlchemyError as exc:
                await session.rollback()
                detail = str(getattr(exc, "orig", exc))[:400]
                raise ValidationError(f"Ошибка импорта постеров в базу данных: {detail}") from exc
        except Exception:
            await session.rollback()
            for path in created_files:
                path.unlink(missing_ok=True)
            raise

        for old_path in old_paths_to_delete:
            if old_path not in new_paths:
                with contextlib.suppress(OSError):
                    storage.delete(old_path)

    return {
        "status": "ok",
        "format": POSTERS_FORMAT,
        "format_version": POSTERS_VERSION,
        "total": len(assets),
        "created": created,
        "updated": updated,
        "skipped_existing": skipped_existing,
        "skipped_missing_entity": skipped_missing_entity,
    }


async def reload_missing_posters(
    session: AsyncSession,
    settings: Settings,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    """Докачивает только отсутствующие локальные файлы постеров по сохранённым URL."""
    batch_limit = max(1, min(int(limit), 1000))
    storage = get_storage()
    candidates: list[dict[str, Any]] = []
    seen_entities: set[int] = set()
    total_missing = 0

    asset_rows = (
        await session.execute(
            select(
                MediaAsset.entity_id,
                MediaAsset.path,
                MediaAsset.source_url,
                MediaAsset.provider,
                Entity.title,
                Entity.poster_url,
            )
            .join(Entity, Entity.id == MediaAsset.entity_id)
            .where(MediaAsset.role == POSTER_ROLE)
            .order_by(MediaAsset.entity_id, MediaAsset.id)
        )
    ).all()
    for row in asset_rows:
        if row.entity_id in seen_entities:
            continue
        if _asset_file_exists(storage, row.path):
            continue
        seen_entities.add(row.entity_id)
        total_missing += 1
        if len(candidates) < batch_limit:
            candidates.append(
                {
                    "entity_id": row.entity_id,
                    "title": row.title,
                    "url": row.source_url or row.poster_url,
                    "provider": row.provider,
                }
            )

    no_asset_rows = (
        await session.execute(
            select(Entity.id, Entity.title, Entity.poster_url)
            .where(
                ~Entity.media_assets.any(MediaAsset.role == POSTER_ROLE),
                Entity.poster_url.is_not(None),
                Entity.poster_url != "",
            )
            .order_by(Entity.id)
        )
    ).all()
    for entity_row in no_asset_rows:
        if entity_row.id in seen_entities:
            continue
        url = (entity_row.poster_url or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        seen_entities.add(entity_row.id)
        total_missing += 1
        if len(candidates) < batch_limit:
            candidates.append(
                {
                    "entity_id": entity_row.id,
                    "title": entity_row.title,
                    "url": url,
                    "provider": None,
                }
            )

    succeeded = 0
    failed = 0
    warnings: list[str] = []
    repaired: list[dict[str, Any]] = []
    if candidates:
        async with make_http_client(settings) as client:
            for candidate in candidates:
                entity = await session.get(Entity, candidate["entity_id"])
                url = candidate["url"]
                if entity is None or not isinstance(url, str) or not url.startswith(("http://", "https://")):
                    failed += 1
                    warnings.append(
                        f"#{candidate['entity_id']} «{candidate['title']}»: нет URL постера для докачки"
                    )
                    continue
                asset, warning = await fetch_and_store_image(
                    session,
                    entity,
                    client,
                    url,
                    provider=candidate["provider"],
                    role=POSTER_ROLE,
                    replace=True,
                )
                if asset is not None and warning is None:
                    await session.commit()
                    succeeded += 1
                    repaired.append({"entity_id": entity.id, "title": entity.title})
                else:
                    await session.rollback()
                    failed += 1
                    warnings.append(
                        f"#{candidate['entity_id']} «{candidate['title']}»: "
                        + (warning or "не удалось сохранить постер")
                    )

    return {
        "total": total_missing,
        "processed": len(candidates),
        "succeeded": succeeded,
        "failed": failed,
        "remaining": max(total_missing - succeeded, 0),
        "repaired": repaired,
        "warnings": warnings[:100],
    }
