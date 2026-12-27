from __future__ import annotations

import logging

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import Settings
from dwmb.db.models import Entity, MediaAsset
from dwmb.domain import TEMPLATE_CODES
from dwmb.providers import (
    PROVIDER_INFO,
    ProviderCover,
    ProviderError,
    build_provider,
    make_http_client,
)
from dwmb.providers.deezer import DeezerCoverProvider
from dwmb.providers.itunes import ItunesProvider
from dwmb.schemas import CoverCandidate, CoverSearchResponse
from dwmb.services.entities import get_entity
from dwmb.services.errors import DomainError, ValidationError
from dwmb.services.media import existing_asset, fetch_and_store_image

logger = logging.getLogger(__name__)

COVER_PROVIDERS: tuple[str, ...] = (
    "tmdb",
    "anilist",
    "openlibrary",
    "googlebooks",
    "musicbrainz",
    "itunes",
)
FALLBACK_PROVIDERS: tuple[str, ...] = ("deezer", "itunes")
AUDIO_TEMPLATES = frozenset({"artist", "album", "song"})
ALL_COVER_SOURCES = frozenset({*COVER_PROVIDERS, *FALLBACK_PROVIDERS})


async def _fallback_artist_names(session: AsyncSession, entity: Entity) -> list[str]:
    if entity.category.template == "artist":
        title = (entity.title or "").strip()
        return [title] if title else []
    from dwmb.services.enrichment import _music_artist_names

    return await _music_artist_names(session, entity)


async def _collect_fallback_covers(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    entity: Entity,
    template: str,
    provider_filter: str | None,
    errors: list[str],
) -> tuple[list[ProviderCover], bool]:
    allow_deezer = provider_filter in (None, "deezer")
    allow_itunes = provider_filter in (None, "itunes")
    if template not in AUDIO_TEMPLATES or not (allow_deezer or allow_itunes):
        return [], False
    synthetic_id = f"entity:{entity.id}"
    covers: list[ProviderCover] = []
    attempted = False

    if template == "artist":
        if allow_deezer and (entity.title or "").strip():
            attempted = True
            deezer = DeezerCoverProvider(settings, client)
            url: str | None = None
            try:
                url = await deezer.find_artist_image(entity.title.strip())
            except ProviderError as exc:
                errors.append(str(exc))
            except Exception as exc:
                logger.exception("Не удалось получить портрет исполнителя в Deezer")
                errors.append(f"deezer: ошибка получения портрета ({exc})")
            if url:
                covers.append(
                    ProviderCover(
                        provider="deezer",
                        external_id=synthetic_id,
                        image_url=url,
                        title=entity.title,
                        kind="poster",
                        source="Deezer · портрет",
                        template=template,
                    )
                )
        return covers, attempted

    title = (entity.title or "").strip()
    artists = await _fallback_artist_names(session, entity)
    if not title or not artists:
        return [], False

    if allow_deezer:
        attempted = True
        deezer = DeezerCoverProvider(settings, client)
        url = None
        error: str | None = None
        for artist in artists[:3]:
            try:
                if template == "album":
                    url = await deezer.find_album_cover(artist, title, entity.year)
                else:
                    url = await deezer.find_track_cover(artist, title, entity.year)
            except ProviderError as exc:
                error = str(exc)
                url = None
                break
            except Exception as exc:
                logger.exception("Не удалось получить обложку в Deezer")
                error = f"deezer: ошибка получения обложки ({exc})"
                url = None
                break
            if url:
                break
        if error:
            errors.append(error)
        if url:
            covers.append(
                ProviderCover(
                    provider="deezer",
                    external_id=synthetic_id,
                    image_url=url,
                    title=entity.title,
                    subtitle=artists[0],
                    kind="poster",
                    source="Deezer · обложка",
                    template=template,
                )
            )

    if allow_itunes:
        attempted = True
        itunes = ItunesProvider(settings, client)
        url = None
        error = None
        for artist in artists[:3]:
            try:
                url = await itunes.find_music_cover(artist, title, entity.year)
            except ProviderError as exc:
                error = str(exc)
                url = None
                break
            except Exception as exc:
                logger.exception("Не удалось получить обложку в iTunes")
                error = f"itunes: ошибка получения обложки ({exc})"
                url = None
                break
            if url:
                break
        if error:
            errors.append(error)
        if url:
            covers.append(
                ProviderCover(
                    provider="itunes",
                    external_id=synthetic_id,
                    image_url=url,
                    title=entity.title,
                    subtitle=artists[0],
                    kind="poster",
                    source="iTunes · обложка",
                    template=template,
                )
            )
    return covers, attempted


async def collect_entity_covers(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    entity: Entity,
    *,
    template: str,
    provider: str | None = None,
    external_id: str | None = None,
) -> tuple[list[ProviderCover], list[str]]:
    """Собирает обложки из внешних ID сущности и музыкальных фолбэков.

    Ошибки отдельных провайдеров возвращаются в errors и не прерывают сбор.
    """
    provider_filter = (provider or "").strip().lower() or None
    external_filter = (external_id or "").strip() or None
    covers: list[ProviderCover] = []
    errors: list[str] = []
    attempted = False

    for ext in entity.external_ids:
        name = (ext.provider or "").strip().lower()
        if name not in COVER_PROVIDERS:
            continue
        if provider_filter is not None and name != provider_filter:
            continue
        attempted = True
        try:
            cover_provider = build_provider(name, settings, client)
        except ProviderError as exc:
            errors.append(str(exc))
            continue
        if not cover_provider.is_configured():
            info = PROVIDER_INFO.get(name)
            env_var = info.env_var if info and info.env_var else "настройки"
            errors.append(f"{name}: провайдер не настроен (проверьте {env_var})")
            continue
        try:
            found = await cover_provider.cover_images(ext.external_id.strip(), template=template)
        except ProviderError as exc:
            errors.append(str(exc))
            continue
        except Exception as exc:
            logger.exception("Не удалось получить обложки %s/%s", name, ext.external_id)
            errors.append(f"{name}: ошибка получения обложек ({exc})")
            continue
        covers.extend(found)

    fallback_covers, fallback_attempted = await _collect_fallback_covers(
        session, settings, client, entity, template, provider_filter, errors
    )
    attempted = attempted or fallback_attempted
    covers.extend(fallback_covers)

    if external_filter is not None:
        covers = [cover for cover in covers if cover.external_id.strip() == external_filter]

    if not attempted:
        if provider_filter:
            errors.append(f"Нет данных для поиска обложек у провайдера {provider_filter}")
        elif external_filter is None:
            errors.append("У сущности нет внешних ID провайдеров с обложками")
    return covers, errors


def _candidate_from_cover(
    cover: ProviderCover,
    *,
    entity: Entity,
    template: str,
    current_urls: set[str],
) -> CoverCandidate | None:
    image_url = (cover.image_url or "").strip()
    if not image_url:
        return None
    return CoverCandidate(
        provider=(cover.provider or "").strip().lower(),
        external_id=(cover.external_id or "").strip(),
        image_url=image_url,
        title=(cover.title or "").strip() or entity.title,
        subtitle=cover.subtitle,
        width=cover.width,
        height=cover.height,
        language=cover.language,
        kind=cover.kind or "poster",
        source=cover.source,
        template=cover.template or template,
        score=cover.score,
        current=image_url in current_urls,
        recommended=False,
    )


async def cover_search(
    session: AsyncSession,
    settings: Settings,
    entity_id: int,
    *,
    provider: str | None = None,
    external_id: str | None = None,
    template: str | None = None,
    limit: int = 50,
) -> CoverSearchResponse:
    """Ищет доступные обложки сущности у провайдеров и её внешних ID."""
    entity = await get_entity(session, entity_id)
    provider_filter = (provider or "").strip().lower() or None
    if provider_filter is not None and provider_filter not in ALL_COVER_SOURCES:
        raise DomainError(f"Неизвестный провайдер обложек: {provider_filter}")
    search_template = (template or "").strip() or entity.category.template
    if search_template not in TEMPLATE_CODES:
        raise ValidationError(f"Неизвестный шаблон: {search_template}")
    normalized_limit = min(max(int(limit), 1), 100)
    async with make_http_client(settings) as client:
        raw_covers, errors = await collect_entity_covers(
            session,
            settings,
            client,
            entity,
            template=search_template,
            provider=provider_filter,
            external_id=external_id,
        )

    asset = await existing_asset(session, entity.id, "poster")
    current_urls = {
        url.strip()
        for url in (entity.poster_url, asset.source_url if asset else None)
        if isinstance(url, str) and url.strip()
    }
    candidates: list[CoverCandidate] = []
    seen_urls: set[str] = set()
    for cover in raw_covers:
        candidate = _candidate_from_cover(
            cover, entity=entity, template=search_template, current_urls=current_urls
        )
        if candidate is None or candidate.image_url in seen_urls:
            continue
        seen_urls.add(candidate.image_url)
        candidates.append(candidate)

    candidates = candidates[:normalized_limit]
    if candidates and not any(candidate.current for candidate in candidates):
        preferred = next((c for c in candidates if c.kind == "poster"), candidates[0])
        preferred.recommended = True
    return CoverSearchResponse(
        entity_id=entity.id,
        template=search_template,
        candidates=candidates,
        errors=errors,
    )


async def cover_apply(
    session: AsyncSession,
    settings: Settings,
    entity_id: int,
    *,
    provider: str,
    external_id: str,
    image_url: str,
    template: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> tuple[Entity, MediaAsset]:
    """Заменяет обложку локальным файлом, перепроверив URL у провайдера."""
    provider_name = (provider or "").strip().lower()
    external = (external_id or "").strip()
    url = (image_url or "").strip()
    if not provider_name or not external or not url:
        raise ValidationError("Укажите провайдера, внешний ID и URL обложки")
    if provider_name not in ALL_COVER_SOURCES:
        raise DomainError(f"Неизвестный провайдер обложек: {provider_name}")
    if not url.startswith(("http://", "https://")):
        raise ValidationError("URL обложки должен начинаться с http:// или https://")
    entity = await get_entity(session, entity_id)
    search_template = (template or "").strip() or entity.category.template
    if search_template not in TEMPLATE_CODES:
        raise ValidationError(f"Неизвестный шаблон: {search_template}")

    own_client = client is None
    http_client = client if client is not None else make_http_client(settings)
    try:
        raw_covers, errors = await collect_entity_covers(
            session,
            settings,
            http_client,
            entity,
            template=search_template,
            provider=provider_name,
            external_id=external,
        )
        matched = next(
            (
                cover
                for cover in raw_covers
                if (cover.provider or "").strip().lower() == provider_name
                and (cover.external_id or "").strip() == external
                and (cover.image_url or "").strip() == url
            ),
            None,
        )
        if matched is None:
            if errors:
                raise DomainError("; ".join(errors))
            raise ValidationError("Изображение не найдено среди обложек выбранного провайдера")
        asset, warning = await fetch_and_store_image(
            session,
            entity,
            http_client,
            url,
            provider=provider_name,
            role="poster",
            replace=True,
        )
        if asset is None:
            await session.rollback()
            raise DomainError(warning or "Не удалось сохранить обложку")
        entity.poster_url = url
        await session.flush()
        await session.commit()
        return entity, asset
    except (DomainError, ValidationError):
        raise
    except Exception:
        await session.rollback()
        raise
    finally:
        if own_client:
            await http_client.aclose()


__all__ = [
    "ALL_COVER_SOURCES",
    "AUDIO_TEMPLATES",
    "COVER_PROVIDERS",
    "FALLBACK_PROVIDERS",
    "collect_entity_covers",
    "cover_apply",
    "cover_search",
]
