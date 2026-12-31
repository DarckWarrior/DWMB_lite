from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import Settings, get_settings
from dwmb.db.session import get_db
from dwmb.providers import PROVIDER_INFO, provider_configured
from dwmb.schemas import (
    CollectionApplyRequest,
    CollectionApplyResponse,
    CollectionCheckRequest,
    CollectionSearchRequest,
    CollectionSearchResponse,
    CoverApplyRequest,
    CoverApplyResponse,
    CoverSearchRequest,
    CoverSearchResponse,
    EnrichmentApplyResponse,
    EnrichmentBatchRequest,
    EntityDetail,
    ImportBatchRequest,
    JobRead,
    LoadEpisodesRequest,
    MediaAssetRead,
    PosterReloadRequest,
    ProviderApplyRequest,
    ProviderSearchRequest,
    ProviderSearchResponse,
    RefreshMissingRequest,
    RescanSearchRequest,
    RescanSearchResponse,
    ResolveImportRequest,
)
from dwmb.services import collections as collections_service
from dwmb.services import covers as covers_service
from dwmb.services import database as database_service
from dwmb.services import enrichment as enrichment_service
from dwmb.services import jobs as jobs_service
from dwmb.services import posters as posters_service
from dwmb.services import rescan as rescan_service
from dwmb.services.entities import get_entity_detail
from dwmb.services.errors import ValidationError

router = APIRouter()


@router.get("/providers", tags=["providers"])
async def providers_list(settings: Settings = Depends(get_settings)) -> list[dict[str, Any]]:
    return [
        {
            "code": info.code,
            "label": info.label,
            "description": info.description,
            "env_var": info.env_var,
            "optional_key": info.optional_key,
            "searchable": info.searchable,
            "templates": list(info.templates),
            "configured": provider_configured(info.code, settings),
        }
        for info in PROVIDER_INFO.values()
    ]


@router.post("/providers/search", response_model=ProviderSearchResponse, tags=["providers"])
async def providers_search(
    data: ProviderSearchRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ProviderSearchResponse:
    return await enrichment_service.provider_search(session, settings, data)


@router.post("/providers/apply", response_model=EnrichmentApplyResponse, tags=["providers"])
async def providers_apply(
    data: ProviderApplyRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> EnrichmentApplyResponse:
    entity_id, report = await enrichment_service.apply_provider_request(session, settings, data)
    entity: EntityDetail = await get_entity_detail(session, entity_id)
    return EnrichmentApplyResponse(entity=entity, report=report)


@router.post(
    "/entities/{entity_id}/rescan/search",
    response_model=RescanSearchResponse,
    tags=["providers"],
)
async def entity_rescan_search(
    entity_id: int,
    data: RescanSearchRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> RescanSearchResponse:
    if data.reference and data.reference.strip():
        return await rescan_service.rescan_reference(
            session,
            settings,
            entity_id,
            reference=data.reference,
            provider=data.provider,
            category_id=data.category_id,
            category=data.category,
            template=data.template,
        )
    return await rescan_service.rescan_search(
        session,
        settings,
        entity_id,
        query=data.query,
        provider=data.provider,
        category_id=data.category_id,
        category=data.category,
        template=data.template,
        limit=data.limit,
    )


@router.post(
    "/entities/{entity_id}/collections/search",
    response_model=CollectionSearchResponse,
    tags=["providers"],
)
async def entity_collections_search(
    entity_id: int,
    data: CollectionSearchRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CollectionSearchResponse:
    return await collections_service.collection_search(
        session,
        settings,
        entity_id,
        query=data.query,
        limit=data.limit,
    )


@router.post(
    "/entities/{entity_id}/collections/apply",
    response_model=CollectionApplyResponse,
    tags=["providers"],
)
async def entity_collections_apply(
    entity_id: int,
    data: CollectionApplyRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CollectionApplyResponse:
    _, collection, report = await collections_service.collection_apply(
        session,
        settings,
        entity_id,
        provider=data.provider,
        external_id=data.external_id,
        download_media=data.download_media,
    )
    return CollectionApplyResponse(
        entity=await get_entity_detail(session, entity_id),
        collection=await get_entity_detail(session, collection.id),
        report=report,
    )


@router.post(
    "/admin/collections/check",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["jobs"],
)
async def admin_collections_check(
    data: CollectionCheckRequest,
    session: AsyncSession = Depends(get_db),
) -> Any:
    return await jobs_service.create_job(session, "check_collections", data.model_dump())


@router.post(
    "/entities/{entity_id}/covers/search",
    response_model=CoverSearchResponse,
    tags=["providers"],
)
async def entity_covers_search(
    entity_id: int,
    data: CoverSearchRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CoverSearchResponse:
    return await covers_service.cover_search(
        session,
        settings,
        entity_id,
        provider=data.provider,
        external_id=data.external_id,
        template=data.template,
        limit=data.limit,
    )


@router.post(
    "/entities/{entity_id}/covers/apply",
    response_model=CoverApplyResponse,
    tags=["providers"],
)
async def entity_covers_apply(
    entity_id: int,
    data: CoverApplyRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CoverApplyResponse:
    _, asset = await covers_service.cover_apply(
        session,
        settings,
        entity_id,
        provider=data.provider,
        external_id=data.external_id,
        image_url=data.image_url,
        template=data.template,
    )
    return CoverApplyResponse(
        entity=await get_entity_detail(session, entity_id),
        media=MediaAssetRead.model_validate(asset),
        provider=(asset.provider or data.provider).strip().lower(),
    )


@router.post(
    "/providers/enrich",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["jobs"],
)
async def providers_enrich(
    data: EnrichmentBatchRequest,
    session: AsyncSession = Depends(get_db),
) -> Any:
    job = await jobs_service.create_job(
        session,
        "enrich_batch",
        {
            "items": data.items,
            "mode": data.mode,
            "download_media": data.download_media,
        },
    )
    return job


@router.post("/providers/load-seasons", tags=["providers"])
async def providers_load_seasons(
    data: LoadEpisodesRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await enrichment_service.load_series_seasons(
        session,
        settings,
        entity_id=data.entity_id,
        season_numbers=data.season_numbers,
        download_media=data.download_media,
    )


@router.post(
    "/providers/load-seasons/async",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["jobs"],
)
async def providers_load_seasons_async(
    data: LoadEpisodesRequest,
    session: AsyncSession = Depends(get_db),
) -> Any:
    job = await jobs_service.create_job(
        session,
        "load_seasons",
        {
            "entity_id": data.entity_id,
            "season_numbers": data.season_numbers or [],
            "download_media": data.download_media,
        },
    )
    return job


@router.post("/providers/load-episodes", tags=["providers"])
async def providers_load_episodes(
    data: LoadEpisodesRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await enrichment_service.load_series_episodes(
        session,
        settings,
        entity_id=data.entity_id,
        season_numbers=data.season_numbers,
        download_media=data.download_media,
    )


@router.post(
    "/providers/load-episodes/async",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["jobs"],
)
async def providers_load_episodes_async(
    data: LoadEpisodesRequest,
    session: AsyncSession = Depends(get_db),
) -> Any:
    job = await jobs_service.create_job(
        session,
        "load_episodes",
        {
            "entity_id": data.entity_id,
            "season_numbers": data.season_numbers or [],
            "download_media": data.download_media,
        },
    )
    return job


@router.post("/import/resolve", tags=["import"])
async def import_resolve(
    data: ResolveImportRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await enrichment_service.resolve_import(session, settings, data)


@router.post("/import/batch", tags=["import"])
async def import_batch_endpoint(
    data: ImportBatchRequest,
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await enrichment_service.import_batch(session, settings, data)


@router.post(
    "/import/batch/async",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["jobs"],
)
async def import_batch_async(
    data: ImportBatchRequest,
    session: AsyncSession = Depends(get_db),
) -> Any:
    job = await jobs_service.create_job(session, "import_batch", data.model_dump(mode="json"))
    return job


@router.post(
    "/admin/reindex",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["admin"],
)
async def admin_reindex(session: AsyncSession = Depends(get_db)) -> Any:
    return await jobs_service.create_job(session, "reindex", {})


@router.get("/admin/database/export", tags=["admin"])
async def admin_database_export(session: AsyncSession = Depends(get_db)) -> Response:
    payload = await database_service.export_database(session)
    return Response(
        content=database_service.encode_database_export(payload),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": (f'attachment; filename="{database_service.export_filename()}"'),
            "Cache-Control": "no-store",
        },
    )


@router.post("/admin/database/import", tags=["admin"])
async def admin_database_import(
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    data = await file.read(database_service.MAX_IMPORT_BYTES + 1)
    payload = database_service.parse_database_import(data)
    counts = await database_service.import_database(session, payload)
    return {
        "status": "ok",
        "format": database_service.EXPORT_FORMAT,
        "format_version": database_service.EXPORT_VERSION,
        "counts": counts,
    }


@router.get("/admin/posters/export", tags=["admin"])
async def admin_posters_export(
    from_id: int | None = Query(default=None, ge=1),
    to_id: int | None = Query(default=None, ge=1),
    session: AsyncSession = Depends(get_db),
) -> Response:
    if from_id is not None and to_id is not None and from_id > to_id:
        raise ValidationError("Начальный ID не может быть больше конечного")
    manifest = await posters_service.collect_poster_manifest(session, from_id=from_id, to_id=to_id)
    filename = posters_service.export_filename(from_id=from_id, to_id=to_id)
    return StreamingResponse(
        posters_service.iter_poster_archive(manifest),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Poster-Assets": str(len(manifest["assets"])),
        },
    )


@router.post("/admin/posters/import", tags=["admin"])
async def admin_posters_import(
    file: UploadFile = File(...),
    replace: bool = Form(default=False),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        report = await posters_service.import_posters_archive(session, file.file, replace=replace)
    finally:
        await file.close()
    return report


@router.post(
    "/admin/posters/reload",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["admin"],
)
async def admin_posters_reload(
    data: PosterReloadRequest | None = None,
    session: AsyncSession = Depends(get_db),
) -> Any:
    request = data or PosterReloadRequest()
    return await jobs_service.create_job(session, "reload_posters", {"limit": request.limit})


@router.post(
    "/admin/refresh-missing",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["admin"],
)
async def admin_refresh_missing(
    data: RefreshMissingRequest,
    session: AsyncSession = Depends(get_db),
) -> Any:
    return await jobs_service.create_job(session, "refresh_missing", data.model_dump())


@router.get("/jobs", response_model=list[JobRead], tags=["jobs"])
async def jobs_list(
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
) -> list[JobRead]:
    return [JobRead.model_validate(job) for job in await jobs_service.list_jobs(session, limit)]


@router.get("/jobs/{job_id}", response_model=JobRead, tags=["jobs"])
async def jobs_get(job_id: int, session: AsyncSession = Depends(get_db)) -> JobRead:
    return JobRead.model_validate(await jobs_service.get_job(session, job_id))


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["jobs"])
async def jobs_delete(job_id: int, session: AsyncSession = Depends(get_db)) -> Response:
    job = await jobs_service.get_job(session, job_id)
    if job.status == "running":
        from dwmb.services.errors import ConflictError

        raise ConflictError("Нельзя удалить выполняющееся задание")
    await session.delete(job)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
