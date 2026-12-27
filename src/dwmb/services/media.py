from __future__ import annotations

import logging

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.models import Entity, MediaAsset
from dwmb.media import MediaError, get_storage

logger = logging.getLogger(__name__)

MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024


async def existing_asset(session: AsyncSession, entity_id: int, role: str = "poster") -> MediaAsset | None:
    return await session.scalar(
        select(MediaAsset)
        .where(MediaAsset.entity_id == entity_id, MediaAsset.role == role)
        .order_by(MediaAsset.id.desc())
        .limit(1)
    )


async def store_image_bytes(
    session: AsyncSession,
    entity: Entity,
    data: bytes,
    *,
    role: str = "poster",
    provider: str | None = None,
    source_url: str | None = None,
    replace: bool = False,
) -> MediaAsset | None:
    """Сохраняет изображение локально и создаёт запись media_assets (без commit)."""
    existing = await existing_asset(session, entity.id, role)
    if existing is not None and not replace:
        return existing
    storage = get_storage()
    try:
        stored = storage.save_image(data, entity_id=entity.id)
    except MediaError as exc:
        logger.warning("Не удалось сохранить изображение для entity=%s: %s", entity.id, exc)
        return None
    if existing is not None:
        old_paths = (existing.path, existing.thumbnail_path)
        new_paths = {stored.path, stored.thumbnail_path}
        await session.delete(existing)
        await session.flush()
        for path in old_paths:
            if path not in new_paths:
                storage.delete(path)
    asset = MediaAsset(
        entity_id=entity.id,
        role=role,
        path=stored.path,
        thumbnail_path=stored.thumbnail_path,
        mime_type=stored.mime_type,
        width=stored.width,
        height=stored.height,
        sha256=stored.sha256,
        provider=provider,
        source_url=source_url,
    )
    session.add(asset)
    await session.flush()
    session.expire(entity, ["media_assets"])
    return asset


async def fetch_and_store_image(
    session: AsyncSession,
    entity: Entity,
    client: httpx.AsyncClient,
    url: str | None,
    *,
    provider: str | None = None,
    role: str = "poster",
    replace: bool = False,
) -> tuple[MediaAsset | None, str | None]:
    """Скачивает обложку по URL. Возвращает (asset, предупреждение)."""
    if not url:
        return None, None
    existing = await existing_asset(session, entity.id, role)
    if existing is not None and not replace:
        return existing, None
    try:
        response = await client.get(url, follow_redirects=True)
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").lower()
        if content_type and not content_type.startswith("image/"):
            return None, f"URL обложки вернул не изображение ({content_type})"
        if len(response.content) > MAX_DOWNLOAD_BYTES:
            return None, "Обложка больше 15 МБ — пропущена"
        asset = await store_image_bytes(
            session,
            entity,
            response.content,
            role=role,
            provider=provider,
            source_url=url,
            replace=replace,
        )
    except (httpx.HTTPError, MediaError) as exc:
        logger.info("Не удалось скачать обложку %s: %s", url, exc)
        return None, f"Не удалось скачать обложку: {exc}"
    if asset is None:
        return None, "Файл обложки не распознан как изображение"
    return asset, None


async def delete_entity_role_media(session: AsyncSession, entity_id: int, role: str = "poster") -> int:
    """Удаляет локальные файлы и строки медиа указанной роли (например, устаревшую обложку)."""
    assets = (
        await session.scalars(
            select(MediaAsset).where(MediaAsset.entity_id == entity_id, MediaAsset.role == role)
        )
    ).all()
    if not assets:
        return 0
    storage = get_storage()
    for asset in assets:
        storage.delete(asset.path)
        storage.delete(asset.thumbnail_path)
    await session.execute(
        delete(MediaAsset).where(MediaAsset.entity_id == entity_id, MediaAsset.role == role)
    )
    await session.flush()
    return len(assets)


async def delete_entity_media(session: AsyncSession, entity_id: int) -> None:
    assets = (await session.scalars(select(MediaAsset).where(MediaAsset.entity_id == entity_id))).all()
    storage = get_storage()
    for asset in assets:
        storage.delete(asset.path)
        storage.delete(asset.thumbnail_path)
    await session.execute(delete(MediaAsset).where(MediaAsset.entity_id == entity_id))


async def copy_image_asset(
    session: AsyncSession,
    source: MediaAsset,
    target: Entity,
    *,
    role: str = "poster",
    replace: bool = False,
) -> MediaAsset | None:
    """Копирует локальный файл обложки одной сущности другой (без скачивания из сети)."""
    existing = await existing_asset(session, target.id, role)
    if existing is not None and not replace:
        return existing
    storage = get_storage()
    try:
        data = storage.resolve(source.path).read_bytes()
    except (MediaError, OSError) as exc:
        logger.info("Не удалось прочитать обложку %s: %s", source.path, exc)
        return None
    return await store_image_bytes(
        session,
        target,
        data,
        role=role,
        provider=source.provider,
        source_url=source.source_url,
        replace=replace,
    )
