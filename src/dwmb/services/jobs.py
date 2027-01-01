from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import Settings
from dwmb.db.models import Job
from dwmb.schemas import ImportBatchRequest
from dwmb.services.collections import check_collections
from dwmb.services.enrichment import (
    enrich_batch,
    import_batch,
    load_artist_members,
    load_series_episodes,
    load_series_seasons,
    rebuild_search_index,
)
from dwmb.services.errors import DomainError, NotFoundError
from dwmb.services.posters import reload_missing_posters
from dwmb.services.refresh import refresh_missing

logger = logging.getLogger(__name__)

JOB_TYPES = (
    "enrich_batch",
    "import_batch",
    "load_seasons",
    "load_episodes",
    "load_members",
    "reindex",
    "reload_posters",
    "refresh_missing",
    "check_collections",
)


async def create_job(
    session: AsyncSession,
    job_type: str,
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> Job:
    if job_type not in JOB_TYPES:
        raise DomainError(f"Неизвестный тип задания: {job_type}")
    if idempotency_key:
        existing = await session.scalar(select(Job).where(Job.idempotency_key == idempotency_key))
        if existing is not None:
            return existing
    job = Job(type=job_type, status="queued", payload=payload, idempotency_key=idempotency_key)
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


async def get_job(session: AsyncSession, job_id: int) -> Job:
    job = await session.get(Job, job_id)
    if job is None:
        raise NotFoundError(f"Задание id={job_id} не найдено")
    return job


async def list_jobs(session: AsyncSession, limit: int = 50) -> list[Job]:
    rows = await session.scalars(select(Job).order_by(Job.id.desc()).limit(min(max(limit, 1), 200)))
    return list(rows.all())


async def claim_next_job(session: AsyncSession) -> Job | None:
    job = await session.scalar(
        select(Job).where(Job.status == "queued").order_by(Job.id).limit(1).with_for_update(skip_locked=True)
    )
    if job is None:
        return None
    job.status = "running"
    from sqlalchemy import func

    job.started_at = func.now()
    await session.commit()
    await session.refresh(job)
    return job


def _progress_snapshot(result: dict[str, Any]) -> dict[str, Any]:
    snapshot = {key: value for key, value in result.items() if key != "items"}
    snapshot["in_progress"] = True
    return snapshot


async def execute_job(session: AsyncSession, settings: Settings, job_id: int) -> Job:
    """Выполняет задание и фиксирует результат в БД."""
    job = await get_job(session, job_id)
    from sqlalchemy import func

    job.status = "running"
    job.started_at = job.started_at or func.now()
    job.result = None
    job.error = None
    await session.commit()
    payload = dict(job.payload or {})
    result: dict[str, Any]

    async def report_progress(snapshot: dict[str, Any]) -> None:
        try:
            current = await get_job(session, job_id)
            current.result = _progress_snapshot(snapshot)
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception("Не удалось сохранить прогресс задания id=%s", job_id)

    try:
        if job.type == "enrich_batch":
            items = list(payload.get("items") or [])
            if not items:
                raise DomainError("В задании enrich_batch нет items")
            result = await enrich_batch(
                session,
                settings,
                items,
                mode=str(payload.get("mode") or "fill_empty"),
                download_media=bool(payload.get("download_media", True)),
            )
        elif job.type == "import_batch":
            request = ImportBatchRequest(**payload)
            result = await import_batch(session, settings, request)
        elif job.type == "load_seasons":
            entity_id = payload.get("entity_id")
            if entity_id is None:
                raise DomainError("В задании load_seasons нет entity_id")
            seasons = payload.get("season_numbers")
            result = await load_series_seasons(
                session,
                settings,
                entity_id=int(entity_id),
                season_numbers=[int(s) for s in seasons] if seasons else None,
                download_media=bool(payload.get("download_media", False)),
            )
        elif job.type == "load_episodes":
            entity_id = payload.get("entity_id")
            if entity_id is None:
                raise DomainError("В задании load_episodes нет entity_id")
            seasons = payload.get("season_numbers")
            result = await load_series_episodes(
                session,
                settings,
                entity_id=int(entity_id),
                season_numbers=[int(s) for s in seasons] if seasons else None,
                download_media=bool(payload.get("download_media", False)),
            )
        elif job.type == "load_members":
            entity_id = payload.get("entity_id")
            if entity_id is None:
                raise DomainError("В задании load_members нет entity_id")
            selected_mbids = payload.get("selected_mbids") or []
            selected_items = [dict(item) for item in payload.get("selected") or [] if isinstance(item, dict)]
            result = await load_artist_members(
                session,
                settings,
                entity_id=int(entity_id),
                selected_mbids=[str(item) for item in selected_mbids],
                selected_items=selected_items or None,
                provider_name=str(payload.get("provider") or "musicbrainz"),
                download_media=bool(payload.get("download_media", False)),
            )
        elif job.type == "reindex":
            result = await rebuild_search_index(session)
        elif job.type == "reload_posters":
            result = await reload_missing_posters(
                session,
                settings,
                limit=int(payload.get("limit") or 100),
            )
        elif job.type == "refresh_missing":
            result = await refresh_missing(
                session,
                settings,
                scope=str(payload.get("scope") or "posters"),
                limit=int(payload.get("limit") or 25),
                retry_failed=bool(payload.get("retry_failed", False)),
                progress_callback=report_progress,
            )
        elif job.type == "check_collections":
            result = await check_collections(
                session,
                settings,
                limit=int(payload.get("limit") or 25),
                retry_failed=bool(payload.get("retry_failed", False)),
                progress_callback=report_progress,
            )
        else:
            raise DomainError(f"Неизвестный тип задания: {job.type}")
    except Exception as exc:
        await session.rollback()
        logger.exception("Задание id=%s завершилось с ошибкой", job_id)
        job = await get_job(session, job_id)
        job.status = "failed"
        job.result = None
        job.error = (exc.detail if isinstance(exc, DomainError) else str(exc))[:2000]
        job.finished_at = func.now()
        await session.commit()
        await session.refresh(job)
        return job
    job = await get_job(session, job_id)
    job.status = "succeeded"
    job.result = result
    job.error = None
    job.finished_at = func.now()
    await session.commit()
    await session.refresh(job)
    return job
