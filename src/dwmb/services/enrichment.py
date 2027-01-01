from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from difflib import SequenceMatcher
from functools import partial
from typing import Any

import httpx
from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import Settings
from dwmb.db.models import (
    Category,
    Entity,
    EntityRelation,
    EntityTitle,
    ExternalId,
    SourceRecord,
)
from dwmb.domain import TEMPLATE_CODES, RelationTypeDef, validate_relation_templates
from dwmb.normalize import normalize_title
from dwmb.providers import (
    ARTIST_MEMBER_PROVIDERS,
    ARTIST_RELEASE_PROVIDERS,
    PROVIDER_INFO,
    Provider,
    ProviderCandidate,
    ProviderError,
    build_provider,
    make_http_client,
    provider_configured,
    providers_for_template,
)
from dwmb.providers.base import ProviderPayload, RelatedEntity
from dwmb.providers.deezer import DeezerCoverProvider
from dwmb.providers.itunes import ItunesProvider
from dwmb.providers.musicbrainz import MusicBrainzProvider
from dwmb.providers.omdb import OmdbProvider
from dwmb.providers.tmdb import TmdbProvider
from dwmb.schemas import (
    EntityCreate,
    ExternalIdInput,
    ImportBatchRequest,
    ProviderApplyRequest,
    ProviderSearchRequest,
    ProviderSearchResponse,
    ResolveImportRequest,
    TitleInput,
)
from dwmb.schemas import ProviderCandidate as ProviderCandidateSchema
from dwmb.services import relation_types as relation_types_service
from dwmb.services.entities import (
    _build_titles,
    _normalize_external_inputs,
    append_collection_watch_position,
    create_entity,
    find_existing_by_external_id,
    get_entity,
    resolve_category,
)
from dwmb.services.errors import ConflictError, DomainError, ValidationError
from dwmb.services.media import (
    copy_image_asset,
    delete_entity_role_media,
    existing_asset,
    fetch_and_store_image,
)
from dwmb.services.search import neighbor_ids, refresh_search_document

logger = logging.getLogger(__name__)

DEFAULT_CATEGORY_BY_TEMPLATE: dict[str, str] = {
    "movie": "film",
    "series": "series",
    "season": "season",
    "episode": "episode",
    "book": "book",
    "audiobook": "audiobook",
    "artist": "artist",
    "album": "album",
    "song": "song",
    "person": "person",
    "franchise": "franchise",
    "clip": "clip",
}


def _default_category_for_payload(
    payload: ProviderPayload, *, target_category_slug: str | None = None
) -> str:
    if payload.template == "season" and (
        payload.provider == "anilist" or target_category_slug in {"anime-series", "anime-season"}
    ):
        return "anime-season"
    slug = DEFAULT_CATEGORY_BY_TEMPLATE.get(payload.template)
    if slug is None:
        raise DomainError(f"Нет категории по умолчанию для шаблона {payload.template}")
    return slug


_LATER_YEAR_TOLERANCE = 1

_PROVIDER_MANAGED_RELATIONS = frozenset(
    {
        "directed_by",
        "written_by",
        "starring",
        "authored_by",
        "performed_by",
        "member_of",
        "narrated_by",
    }
)
_PROVIDER_CONTAINS_TEMPLATES = frozenset({"franchise"})


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _unique_append(existing: list[Any], extra: list[Any]) -> list[Any]:
    result = list(existing)
    seen = {str(x).strip().casefold() for x in result}
    for item in extra:
        key = str(item).strip().casefold()
        if key and key not in seen:
            seen.add(key)
            result.append(item)
    return result


async def _provider_search_impl(
    session: AsyncSession,
    settings: Settings,
    data: ProviderSearchRequest,
) -> ProviderSearchResponse:
    template: str | None = data.template
    if data.category_id is not None or data.category:
        category = await resolve_category(session, data.category_id, data.category)
        template = category.template
    names: list[str]
    if data.provider:
        if data.provider not in PROVIDER_INFO:
            raise DomainError(f"Неизвестный провайдер: {data.provider}")
        if not PROVIDER_INFO[data.provider].searchable:
            raise DomainError(f"Провайдер {data.provider} не поддерживает поиск сущностей")
        names = [data.provider]
    else:
        template_names = providers_for_template(template)
        names = [name for name in template_names if provider_configured(name, settings)]
        if not names:
            names = template_names
    if not names:
        return ProviderSearchResponse(
            query=data.query,
            candidates=[],
            errors=["Для этого типа сущностей нет внешних провайдеров поиска"],
        )
    candidates: list[ProviderCandidateSchema] = []
    errors: list[str] = []
    async with make_http_client(settings) as client:

        async def run(name: str) -> list[ProviderCandidate]:
            provider = build_provider(name, settings, client)
            if not provider.is_configured():
                raise ProviderError(
                    f"{name}: провайдер не настроен (проверьте {PROVIDER_INFO[name].env_var})"
                )
            return await provider.search(data.query, template=template, limit=data.limit)

        results = await asyncio.gather(*(run(name) for name in names), return_exceptions=True)
        for name, result in zip(names, results, strict=True):
            if isinstance(result, BaseException):
                errors.append(str(result) or f"{name}: ошибка поиска")
            else:
                candidates.extend(ProviderCandidateSchema(**asdict(c)) for c in result)
    # Провайдеры возвращают свои кандидаты; общий список ограничен в пределах лимита.
    candidates = candidates[: max(data.limit, min(len(candidates), data.limit * max(1, len(names))))]
    return ProviderSearchResponse(query=data.query, candidates=candidates, errors=errors)


async def provider_search(
    session: AsyncSession,
    settings: Settings,
    data: ProviderSearchRequest,
) -> ProviderSearchResponse:
    return await _provider_search_impl(session, settings, data)


def _ensure_artist_provider(
    provider_name: str,
    supported: tuple[str, ...],
    settings: Settings,
    *,
    action: str,
) -> str:
    name = (provider_name or "musicbrainz").strip().lower()
    if name not in PROVIDER_INFO:
        raise DomainError(f"Неизвестный провайдер: {name}")
    if name not in supported:
        raise DomainError(f"Провайдер {name} не поддерживает {action}")
    if provider_configured(name, settings):
        return name
    if name == "musicbrainz":
        raise DomainError("MusicBrainz не настроен: проверьте MUSICBRAINZ_USER_AGENT")
    info = PROVIDER_INFO.get(name)
    label = info.label if info else name
    env_var = info.env_var if info else ""
    hint = f"проверьте {env_var}" if env_var else "проверьте настройки"
    raise DomainError(f"{label} не настроен: {hint}")


def _normalize_artist_external_id(provider_name: str, raw_value: str) -> str | None:
    raw = str(raw_value or "").strip()
    if not raw:
        return None
    if provider_name == "musicbrainz":
        if raw.startswith("musicbrainz:"):
            raw = raw.split(":", 1)[1]
        raw = raw.rstrip("/").rsplit("/", 1)[-1]
    return raw or None


async def _resolve_artist_external_id(
    provider: Provider,
    entity: Entity,
    provider_name: str,
) -> tuple[str, str]:
    artist_external_id: str | None = None
    for ext in entity.external_ids:
        if ext.provider != provider_name:
            continue
        normalized = _normalize_artist_external_id(provider_name, ext.external_id)
        if normalized:
            artist_external_id = normalized
            break
    artist_name = entity.title
    if artist_external_id is None:
        found = await provider.search(entity.title, template="artist", limit=5)
        target_norm = normalize_title(entity.title)

        def similarity(candidate: ProviderCandidate) -> float:
            return SequenceMatcher(None, target_norm, normalize_title(candidate.title)).ratio()

        best = max(found, key=similarity) if found else None
        if best is None or similarity(best) < 0.8:
            info = PROVIDER_INFO.get(provider_name)
            label = info.label if info else provider_name
            raise DomainError(
                f"Не удалось уверенно определить исполнителя в {label}. "
                "Дополните карточку из провайдера или укажите внешний ID."
            )
        artist_external_id = best.external_id
        artist_name = best.title
    return artist_external_id, artist_name


async def search_artist_releases(
    session: AsyncSession,
    settings: Settings,
    *,
    entity_id: int,
    provider_name: str = "musicbrainz",
    limit: int = 50,
) -> dict[str, Any]:
    """Ищет релизы исполнителя у выбранного провайдера (по умолчанию MusicBrainz)."""
    entity = await get_entity(session, entity_id)
    if entity.category.template != "artist":
        raise DomainError("Поиск альбомов доступен только в карточке исполнителя")
    selected_provider = _ensure_artist_provider(
        provider_name,
        ARTIST_RELEASE_PROVIDERS,
        settings,
        action="поиск альбомов исполнителя",
    )
    normalized_limit = min(max(limit, 1), 100)
    async with make_http_client(settings) as client:
        provider = build_provider(selected_provider, settings, client)
        artist_external_id, artist_name = await _resolve_artist_external_id(
            provider, entity, selected_provider
        )
        releases = await provider.search_artist_releases(artist_external_id, limit=normalized_limit)
    releases.sort(key=lambda c: (c.year or 0, (c.title or "").lower()), reverse=True)
    return {
        "provider": selected_provider,
        "artist_external_id": artist_external_id,
        "artist_mbid": artist_external_id if selected_provider == "musicbrainz" else None,
        "artist_name": artist_name,
        "candidates": [asdict(candidate) for candidate in releases],
    }


def _normalize_member_external_id(provider_name: str, raw_value: str) -> str | None:
    return _normalize_artist_external_id(provider_name, raw_value)


def _member_external_id(related: RelatedEntity, provider_name: str = "musicbrainz") -> str | None:
    for ext in related.external_ids:
        if ext.provider == provider_name:
            normalized = _normalize_member_external_id(provider_name, ext.external_id)
            if normalized:
                return normalized
    return None


def _member_years(attributes: dict[str, Any]) -> str:
    begin = str(attributes.get("begin") or "").strip()
    end = str(attributes.get("end") or "").strip()
    if not begin and not end:
        return ""
    return f"{begin[:4] if begin else '?'}–{end[:4] if end else 'н. в.'}"


async def search_artist_members(
    session: AsyncSession,
    settings: Settings,
    *,
    entity_id: int,
    provider_name: str = "musicbrainz",
    limit: int = 100,
) -> dict[str, Any]:
    """Ищет участников группы у выбранного провайдера (по умолчанию MusicBrainz)."""
    entity = await get_entity(session, entity_id)
    if entity.category.template != "artist":
        raise DomainError("Поиск состава доступен только в карточке исполнителя")
    selected_provider = _ensure_artist_provider(
        provider_name,
        ARTIST_MEMBER_PROVIDERS,
        settings,
        action="поиск состава группы",
    )
    normalized_limit = min(max(limit, 1), 100)
    async with make_http_client(settings) as client:
        provider = build_provider(selected_provider, settings, client)
        artist_external_id, artist_name = await _resolve_artist_external_id(
            provider, entity, selected_provider
        )
        payload = await provider.fetch(artist_external_id, template="artist")
    members = [
        related
        for related in payload.related
        if related.relation_type == "member_of" and related.template == "person"
    ][:normalized_limit]
    member_keys = [
        member_key for related in members if (member_key := _member_external_id(related, selected_provider))
    ]
    existing_by_key: dict[str, int] = {}
    if member_keys:
        rows = (
            await session.execute(
                select(ExternalId.external_id, ExternalId.entity_id).where(
                    ExternalId.provider == selected_provider,
                    ExternalId.external_id.in_(member_keys),
                )
            )
        ).all()
        existing_by_key = {str(external_id_): int(entity_id_) for external_id_, entity_id_ in rows}
    candidates: list[dict[str, Any]] = []
    for related in members:
        member_key = _member_external_id(related, selected_provider)
        if not member_key:
            continue
        attributes = dict(related.attributes or {})
        raw_roles = attributes.get("roles")
        if isinstance(raw_roles, list | tuple):
            roles = [str(role).strip() for role in raw_roles if str(role).strip()]
        else:
            role_text = str(attributes.get("role") or "").strip()
            roles = [role_text] if role_text else []
        roles_text = ", ".join(roles)
        years = _member_years(attributes)
        subtitle = " · ".join(part for part in (roles_text, years) if part) or None
        candidates.append(
            {
                "provider": selected_provider,
                "external_id": member_key,
                "title": related.title,
                "subtitle": subtitle,
                "template": "person",
                "year": None,
                "image_url": None,
                "score": None,
                "roles": roles,
                "begin": attributes.get("begin"),
                "end": attributes.get("end"),
                "ended": bool(attributes.get("ended")),
                "existing_entity_id": existing_by_key.get(member_key),
                "raw": attributes,
            }
        )
    return {
        "provider": selected_provider,
        "artist_external_id": artist_external_id,
        "artist_mbid": artist_external_id if selected_provider == "musicbrainz" else None,
        "artist_name": artist_name,
        "candidates": candidates,
    }


def _fallback_member_url(provider_name: str, external_id: str) -> str | None:
    if provider_name == "musicbrainz":
        return f"https://musicbrainz.org/artist/{external_id}"
    if provider_name == "discogs":
        raw_id = external_id.removeprefix("artist:")
        return f"https://www.discogs.com/artist/{raw_id}"
    return None


async def load_artist_members(
    session: AsyncSession,
    settings: Settings,
    *,
    entity_id: int,
    selected_mbids: list[str] | None = None,
    selected_items: list[dict[str, Any]] | None = None,
    provider_name: str = "musicbrainz",
    download_media: bool = False,
) -> dict[str, Any]:
    """Создаёт/переиспользует персон и добавляет их в состав группы (member_of)."""
    artist = await get_entity(session, entity_id)
    if artist.category.template != "artist":
        raise DomainError("Загрузка состава доступна только для исполнителя")
    default_provider = (provider_name or "musicbrainz").strip().lower()
    selected: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    if selected_items:
        for raw_item in selected_items:
            current_provider = str(raw_item.get("provider") or default_provider).strip().lower()
            external_id = _normalize_member_external_id(
                current_provider, str(raw_item.get("external_id") or "")
            )
            if not external_id or current_provider not in PROVIDER_INFO:
                continue
            key = (current_provider, external_id)
            if key not in seen:
                seen.add(key)
                selected.append(key)
    else:
        for raw in selected_mbids or []:
            external_id = _normalize_member_external_id(default_provider, str(raw))
            if not external_id:
                continue
            key = (default_provider, external_id)
            if key not in seen:
                seen.add(key)
                selected.append(key)
    if not selected:
        raise DomainError("Отметьте хотя бы одного участника")
    if len(selected) > 100:
        raise DomainError("За один раз можно загрузить не более 100 участников")
    used_providers = list(dict.fromkeys(provider_code for provider_code, _ in selected))
    for current_provider in used_providers:
        _ensure_artist_provider(
            current_provider,
            ARTIST_MEMBER_PROVIDERS,
            settings,
            action="загрузка состава группы",
        )
    report: dict[str, Any] = {
        "entity_id": artist.id,
        "title": artist.title,
        "total": len(selected),
        "created": 0,
        "existing": 0,
        "relations_created": 0,
        "relations_existing": 0,
        "items": [],
        "warnings": [],
    }
    grouped: dict[str, list[str]] = {}
    for current_provider, external_id in selected:
        grouped.setdefault(current_provider, []).append(external_id)
    async with make_http_client(settings) as client:
        providers: dict[str, Provider] = {}
        members_by_key: dict[tuple[str, str], RelatedEntity] = {}
        for current_provider in grouped:
            provider = build_provider(current_provider, settings, client)
            providers[current_provider] = provider
            artist_external_id, _ = await _resolve_artist_external_id(provider, artist, current_provider)
            payload = await provider.fetch(artist_external_id, template="artist")
            for member_relation in payload.related:
                if member_relation.relation_type != "member_of" or member_relation.template != "person":
                    continue
                member_key = _member_external_id(member_relation, current_provider)
                if member_key and (current_provider, member_key) not in members_by_key:
                    members_by_key[(current_provider, member_key)] = member_relation
        relation_definitions = await relation_types_service.get_relation_type_map(session)
        for current_provider, external_id in selected:
            provider = providers[current_provider]
            related = members_by_key.get((current_provider, external_id))
            person = await find_existing_by_external_id(session, current_provider, external_id)
            action = "existing"
            if person is None:
                person_payload = None
                if current_provider == "musicbrainz" and isinstance(provider, MusicBrainzProvider):
                    try:
                        person_payload = await provider.fetch_person(external_id)
                    except ProviderError as exc:
                        report["warnings"].append(
                            f"Не удалось получить подробности участника {external_id}: {exc}"
                        )
                if person_payload is not None:
                    person = await create_entity(
                        session,
                        EntityCreate(
                            category="person",
                            title=person_payload.title,
                            description=person_payload.description,
                            year=person_payload.year,
                            end_year=person_payload.end_year,
                            meta=dict(person_payload.meta or {}),
                            titles=[
                                TitleInput(
                                    title=title_row.title,
                                    language_code=title_row.language_code,
                                    title_type=title_row.title_type,
                                )
                                for title_row in person_payload.titles
                            ],
                            external_ids=_payload_external_inputs(person_payload),
                        ),
                        commit=False,
                        check_duplicates=False,
                    )
                elif related is not None:
                    ext_inputs = [
                        ExternalIdInput(provider=ext.provider, external_id=ext.external_id, url=ext.url)
                        for ext in related.external_ids
                    ] or [
                        ExternalIdInput(
                            provider=current_provider,
                            external_id=external_id,
                            url=_fallback_member_url(current_provider, external_id),
                        )
                    ]
                    person = await create_entity(
                        session,
                        EntityCreate(
                            category="person",
                            title=related.title,
                            titles=[
                                TitleInput(
                                    title=title_row.title,
                                    language_code=title_row.language_code,
                                    title_type=title_row.title_type,
                                )
                                for title_row in related.titles
                            ],
                            external_ids=ext_inputs,
                        ),
                        commit=False,
                        check_duplicates=False,
                    )
                else:
                    report["warnings"].append(
                        f"Участник {external_id} не найден в связях исполнителя и пропущен"
                    )
                    continue
                person = await get_entity(session, person.id)
                action = "created"
                report["created"] += 1
            else:
                report["existing"] += 1
            if download_media and await existing_asset(session, person.id, "poster") is None:
                await _ensure_artist_cover(session, settings, client, person, report["warnings"])
            report["items"].append({"entity_id": person.id, "title": person.title, "action": action})
            if related is None:
                continue
            existing_edge = await session.scalar(
                select(EntityRelation.id).where(
                    EntityRelation.from_entity_id == artist.id,
                    EntityRelation.to_entity_id == person.id,
                    EntityRelation.relation_type == "member_of",
                )
            )
            if existing_edge is not None:
                report["relations_existing"] += 1
                continue
            if not validate_relation_templates(
                "member_of",
                artist.category.template,
                person.category.template,
                relation_definitions,
            ):
                report["warnings"].append(f"Связь member_of для «{person.title}» недопустима по шаблонам")
                continue
            position = len(report["items"])
            session.add(
                EntityRelation(
                    from_entity_id=artist.id,
                    to_entity_id=person.id,
                    relation_type="member_of",
                    position=position,
                    attributes=dict(related.attributes or {}),
                )
            )
            await session.flush()
            await refresh_search_document(session, artist.id)
            await refresh_search_document(session, person.id)
            report["relations_created"] += 1
    await session.commit()
    return report


async def _load_titles(session: AsyncSession, entity_id: int) -> set[str]:
    rows = await session.scalars(
        select(EntityTitle.normalized_title).where(EntityTitle.entity_id == entity_id)
    )
    return set(rows.all())


async def _add_missing_titles(
    session: AsyncSession,
    entity: Entity,
    titles: list[tuple[str, str | None, str]],
) -> int:
    existing = await _load_titles(session, entity.id)
    added = 0
    for raw_title, language_code, title_type in titles:
        title = (raw_title or "").strip()
        if not title:
            continue
        norm = normalize_title(title)
        if not norm or norm in existing:
            continue
        existing.add(norm)
        session.add(
            EntityTitle(
                entity_id=entity.id,
                title=title,
                normalized_title=norm,
                language_code=language_code,
                title_type=title_type or "alternative",
                is_primary=False,
            )
        )
        added += 1
    if added:
        session.expire(entity, ["titles"])
    return added


async def _add_missing_external_ids(
    session: AsyncSession,
    entity: Entity,
    external_ids: list[ExternalIdInput],
    warnings: list[str],
) -> int:
    added = 0
    for ext in _normalize_external_inputs(external_ids):
        owner = await session.scalar(
            select(ExternalId.entity_id).where(
                ExternalId.provider == ext.provider, ExternalId.external_id == ext.external_id
            )
        )
        if owner is not None:
            if owner != entity.id:
                warnings.append(
                    f"Внешний ID {ext.provider}:{ext.external_id} уже привязан к сущности id={owner}"
                )
            continue
        session.add(
            ExternalId(entity_id=entity.id, provider=ext.provider, external_id=ext.external_id, url=ext.url)
        )
        added += 1
    if added:
        await session.flush()
        session.expire(entity, ["external_ids"])
    return added


def _payload_external_inputs(payload: ProviderPayload) -> list[ExternalIdInput]:
    return [
        ExternalIdInput(provider=item.provider, external_id=item.external_id, url=item.url)
        for item in payload.all_external_ids()
    ]


async def _ensure_external_ids_available_for_replace(
    session: AsyncSession, inputs: list[ExternalIdInput], *, entity_id: int
) -> None:
    """Проверяет конфликты новых внешних ID до любых изменений (для режима replace)."""
    for ext in inputs:
        row = (
            await session.execute(
                select(ExternalId.entity_id, Entity.title)
                .join(Entity, Entity.id == ExternalId.entity_id)
                .where(
                    ExternalId.provider == ext.provider,
                    ExternalId.external_id == ext.external_id,
                    ExternalId.entity_id != entity_id,
                )
            )
        ).first()
        if row is None:
            continue
        owner_id, owner_title = int(row[0]), str(row[1])
        raise ConflictError(
            f"Внешний ID {ext.provider}:{ext.external_id} уже привязан к сущности "
            f"«{owner_title}» (id={owner_id})",
            extra={"existing_entity_id": owner_id, "existing_entity_title": owner_title},
        )


async def _replace_titles(session: AsyncSession, entity: Entity, payload: ProviderPayload) -> tuple[int, int]:
    old_rows = (
        await session.scalars(select(EntityTitle.title).where(EntityTitle.entity_id == entity.id))
    ).all()
    old_keys = {str(title).strip().casefold() for title in old_rows if str(title).strip()}
    new_rows = _build_titles(
        payload.title,
        [
            TitleInput(
                title=item.title,
                language_code=item.language_code,
                title_type=item.title_type,
            )
            for item in payload.titles
            if item.title and item.title.strip()
        ],
    )
    new_keys = {row.title.strip().casefold() for row in new_rows}
    await session.execute(delete(EntityTitle).where(EntityTitle.entity_id == entity.id))
    await session.flush()
    for row in new_rows:
        row.entity_id = entity.id
        session.add(row)
    await session.flush()
    session.expire(entity, ["titles"])
    return len(new_keys - old_keys), len(old_keys - new_keys)


async def _replace_external_ids(
    session: AsyncSession, entity: Entity, inputs: list[ExternalIdInput]
) -> tuple[int, int]:
    normalized = _normalize_external_inputs(inputs)
    old_rows = (
        await session.execute(
            select(ExternalId.provider, ExternalId.external_id).where(ExternalId.entity_id == entity.id)
        )
    ).all()
    old_keys = {(str(provider).strip().lower(), str(ext_id).strip()) for provider, ext_id in old_rows}
    new_keys = {(item.provider, item.external_id) for item in normalized}
    await session.execute(delete(ExternalId).where(ExternalId.entity_id == entity.id))
    await session.flush()
    for item in normalized:
        session.add(
            ExternalId(
                entity_id=entity.id,
                provider=item.provider,
                external_id=item.external_id,
                url=item.url,
            )
        )
    await session.flush()
    session.expire(entity, ["external_ids"])
    return len(new_keys - old_keys), len(old_keys - new_keys)


async def _clear_replaced_relations(
    session: AsyncSession,
    entity: Entity,
    payload: ProviderPayload,
    *,
    old_template: str,
    new_template: str,
    relation_definitions: dict[str, RelationTypeDef],
) -> tuple[int, set[int]]:
    """Удаляет managed-связи провайдера и связи, несовместимые с новой категорией."""
    relations = (
        await session.scalars(
            select(EntityRelation).where(
                or_(
                    EntityRelation.from_entity_id == entity.id,
                    EntityRelation.to_entity_id == entity.id,
                )
            )
        )
    ).all()
    neighbor_ids_set = {
        relation.from_entity_id if relation.to_entity_id == entity.id else relation.to_entity_id
        for relation in relations
    }
    neighbor_ids_set.discard(entity.id)
    template_map: dict[int, str] = {}
    if neighbor_ids_set:
        template_rows = (
            await session.execute(
                select(Entity.id, Category.template)
                .join(Category, Category.id == Entity.category_id)
                .where(Entity.id.in_(neighbor_ids_set))
            )
        ).all()
        template_map = {int(neighbor_id): str(template) for neighbor_id, template in template_rows}

    payload_relation_types = {relation.relation_type for relation in payload.related}
    # Структурные цепочки series→episodes и album→треки — ручные/пользовательские
    # иерархии, их валидные связи при замене сохраняем. Провайдерские contains
    # (например, коллекция→части франшизы) считаются managed и заменяются.
    structural_templates = frozenset({"series", "season", "album"})
    managed_contains = (
        "contains" in payload_relation_types
        and old_template not in structural_templates
        and new_template not in structural_templates
    ) or (old_template in _PROVIDER_CONTAINS_TEMPLATES or new_template in _PROVIDER_CONTAINS_TEMPLATES)
    delete_ids: list[int] = []
    for relation in relations:
        from_template = (
            new_template
            if relation.from_entity_id == entity.id
            else template_map.get(relation.from_entity_id, "")
        )
        to_template = (
            new_template
            if relation.to_entity_id == entity.id
            else template_map.get(relation.to_entity_id, "")
        )
        compatible = validate_relation_templates(
            relation.relation_type, from_template, to_template, relation_definitions
        )
        outgoing = relation.from_entity_id == entity.id
        managed = outgoing and (
            relation.relation_type in _PROVIDER_MANAGED_RELATIONS
            or (relation.relation_type == "contains" and managed_contains)
        )
        if not compatible or managed:
            delete_ids.append(relation.id)
    if delete_ids:
        await session.execute(delete(EntityRelation).where(EntityRelation.id.in_(delete_ids)))
        await session.flush()
    return len(delete_ids), neighbor_ids_set


async def _delete_stale_source_records(
    session: AsyncSession, entity_id: int, *, provider: str, external_id: str
) -> None:
    await session.execute(
        delete(SourceRecord).where(
            SourceRecord.entity_id == entity_id,
            or_(
                SourceRecord.provider != provider,
                SourceRecord.external_id != external_id,
            ),
        )
    )


def _merge_meta(existing: dict[str, Any], incoming: dict[str, Any], *, overwrite: bool) -> list[str]:
    changed: list[str] = []
    for key, value in incoming.items():
        if _is_empty(value):
            continue
        if key == "external_ratings":
            existing_ratings = existing.get(key)
            current: list[Any] = list(existing_ratings) if isinstance(existing_ratings, list) else []
            merged = _unique_append(current, list(value) if isinstance(value, list) else [value])
            if merged != existing.get(key):
                existing[key] = merged
                changed.append(key)
            continue
        if (overwrite or _is_empty(existing.get(key))) and existing.get(key) != value:
            existing[key] = value
            changed.append(key)
    return changed


async def _find_by_title_and_template(session: AsyncSession, title: str, template: str) -> Entity | None:
    text_title = (title or "").strip()
    if not text_title:
        return None
    stmt = (
        select(Entity.id)
        .join(Category, Category.id == Entity.category_id)
        .where(Category.template == template, func.lower(Entity.title) == text_title.lower())
        .order_by(Entity.id)
        .limit(1)
    )
    entity_id = await session.scalar(stmt)
    if entity_id is None:
        norm = normalize_title(text_title)
        if norm:
            stmt = (
                select(EntityTitle.entity_id)
                .join(Entity, Entity.id == EntityTitle.entity_id)
                .join(Category, Category.id == Entity.category_id)
                .where(Category.template == template, EntityTitle.normalized_title == norm)
                .order_by(EntityTitle.entity_id)
                .limit(1)
            )
            entity_id = await session.scalar(stmt)
    if entity_id is None:
        return None
    return await get_entity(session, int(entity_id))


async def _find_by_external_ids(session: AsyncSession, external_ids: list[ExternalIdInput]) -> Entity | None:
    for ext in _normalize_external_inputs(external_ids):
        entity_id = await session.scalar(
            select(ExternalId.entity_id).where(
                ExternalId.provider == ext.provider, ExternalId.external_id == ext.external_id
            )
        )
        if entity_id is not None:
            return await get_entity(session, int(entity_id))
    return None


async def find_or_create_related(
    session: AsyncSession,
    related: RelatedEntity,
) -> tuple[Entity, bool]:
    """Находит сущность по внешнему ID/названию или создаёт её (без подтверждения дублей)."""
    warnings: list[str] = []
    ext_inputs = [
        ExternalIdInput(provider=item.provider, external_id=item.external_id, url=item.url)
        for item in related.external_ids
    ]
    existing = await _find_by_external_ids(session, ext_inputs)
    if existing is None:
        existing = await _find_by_title_and_template(session, related.title, related.template)
    if existing is not None:
        await _add_missing_titles(
            session,
            existing,
            [(t.title, t.language_code, t.title_type) for t in related.titles],
        )
        await _add_missing_external_ids(session, existing, ext_inputs, warnings)
        changed = False
        if related.description and not existing.description:
            existing.description = related.description
            changed = True
        if related.year is not None and existing.year is None:
            existing.year = related.year
            changed = True
        if related.image_url and not existing.poster_url:
            existing.poster_url = related.image_url
            changed = True
        if related.meta:
            merged = dict(existing.meta or {})
            changed_keys = _merge_meta(merged, related.meta, overwrite=False)
            if changed_keys:
                existing.meta = merged
                changed = True
        if changed:
            await session.flush()
            await refresh_search_document(session, existing.id)
        return existing, False

    category_slug = DEFAULT_CATEGORY_BY_TEMPLATE.get(related.template)
    if category_slug is None:
        raise DomainError(f"Нет категории по умолчанию для шаблона {related.template}")
    create_data = EntityCreate(
        category=category_slug,
        title=related.title,
        description=related.description,
        year=related.year,
        poster_url=related.image_url,
        meta=dict(related.meta or {}),
        titles=[
            TitleInput(title=t.title, language_code=t.language_code, title_type=t.title_type)
            for t in related.titles
        ],
        external_ids=ext_inputs,
    )
    entity = await create_entity(session, create_data, commit=False, check_duplicates=False)
    return await get_entity(session, entity.id), True


async def _ensure_relation(
    session: AsyncSession,
    from_entity: Entity,
    to_entity: Entity,
    related: RelatedEntity,
    *,
    overwrite: bool,
    relation_definitions: dict[str, RelationTypeDef] | None = None,
) -> str:
    if from_entity.id == to_entity.id:
        return "skipped"
    if not validate_relation_templates(
        related.relation_type,
        from_entity.category.template,
        to_entity.category.template,
        relation_definitions,
    ):
        return "invalid"
    existing = await session.scalar(
        select(EntityRelation).where(
            EntityRelation.from_entity_id == from_entity.id,
            EntityRelation.to_entity_id == to_entity.id,
            EntityRelation.relation_type == related.relation_type,
        )
    )
    if existing is not None:
        if overwrite:
            existing.position = related.position
            existing.attributes = dict(related.attributes or {})
        return "existing"
    new_relation = EntityRelation(
        from_entity_id=from_entity.id,
        to_entity_id=to_entity.id,
        relation_type=related.relation_type,
        position=related.position,
        attributes=dict(related.attributes or {}),
    )
    session.add(new_relation)
    await session.flush()
    await append_collection_watch_position(session, new_relation, from_template=from_entity.category.template)
    return "created"


async def _apply_omdb_ratings(
    session: AsyncSession, settings: Settings, client: httpx.AsyncClient, entity: Entity
) -> list[str]:
    warnings: list[str] = []
    if not settings.omdb_api_key.strip():
        return warnings
    imdb_id = (entity.meta or {}).get("imdb_id")
    if not imdb_id:
        return warnings
    try:
        provider = OmdbProvider(settings, client)
        ratings = await provider.fetch_ratings(str(imdb_id))
    except ProviderError as exc:
        warnings.append(f"OMDb: {exc}")
        return warnings
    meta = dict(entity.meta or {})
    changed = _merge_meta(meta, ratings, overwrite=False)
    if changed:
        entity.meta = meta
        await session.flush()
        await refresh_search_document(session, entity.id)
    return warnings


async def _ensure_artist_cover(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    artist: Entity,
    warnings: list[str],
) -> Any:
    """Если у исполнителя нет локальной обложки — ищет портрет в Deezer."""
    existing = await existing_asset(session, artist.id, "poster")
    if existing is not None:
        return existing
    try:
        provider = DeezerCoverProvider(settings, client)
        image_url = await provider.find_artist_image(artist.title)
    except ProviderError as exc:
        warnings.append(f"Обложка исполнителя «{artist.title}»: {exc}")
        return None
    if not image_url:
        return None
    asset, warning = await fetch_and_store_image(
        session,
        artist,
        client,
        image_url,
        provider="deezer",
        role="poster",
        replace=False,
    )
    if warning:
        warnings.append(f"Обложка исполнителя «{artist.title}»: {warning}")
    if asset is not None:
        if not artist.poster_url:
            artist.poster_url = image_url
            await session.flush()
        return asset
    return None


async def _find_album_cover_for_song(
    session: AsyncSession,
    client: httpx.AsyncClient,
    song: Entity,
    warnings: list[str],
) -> Any:
    """Ищет обложку песни у альбомов, в которые она входит (сначала локальные файлы)."""
    existing = await existing_asset(session, song.id, "poster")
    if existing is not None:
        return existing
    albums = (
        await session.scalars(
            select(Entity)
            .join(EntityRelation, EntityRelation.from_entity_id == Entity.id)
            .join(Category, Category.id == Entity.category_id)
            .where(
                EntityRelation.to_entity_id == song.id,
                EntityRelation.relation_type == "contains",
                Category.template == "album",
            )
            .order_by(Entity.id)
        )
    ).all()
    last_warning: str | None = None
    for album in albums:
        asset = await existing_asset(session, album.id, "poster")
        if asset is not None:
            copied = await copy_image_asset(session, asset, song)
            if copied is not None:
                if not song.poster_url:
                    song.poster_url = album.poster_url or asset.source_url
                    await session.flush()
                return copied
        if album.poster_url:
            fetched, warning = await fetch_and_store_image(
                session,
                song,
                client,
                album.poster_url,
                provider="album",
                role="poster",
                replace=False,
            )
            if fetched is not None:
                if not song.poster_url:
                    song.poster_url = album.poster_url
                    await session.flush()
                return fetched
            if warning:
                last_warning = warning
    if last_warning:
        warnings.append(f"Обложка песни «{song.title}»: не найдена у альбомов ({last_warning})")
    return None


async def _music_artist_names(session: AsyncSession, entity: Entity) -> list[str]:
    names: list[str] = []
    meta_artists = (entity.meta or {}).get("artists")
    if isinstance(meta_artists, list):
        names.extend(str(item).strip() for item in meta_artists if str(item).strip())
    elif isinstance(meta_artists, str) and meta_artists.strip():
        names.append(meta_artists.strip())

    async def performers(entity_id: int) -> list[str]:
        rows = await session.scalars(
            select(Entity.title)
            .join(EntityRelation, EntityRelation.to_entity_id == Entity.id)
            .where(
                EntityRelation.from_entity_id == entity_id,
                EntityRelation.relation_type == "performed_by",
            )
            .order_by(EntityRelation.position, Entity.id)
        )
        return [str(title) for title in rows.all() if str(title).strip()]

    names.extend(await performers(entity.id))
    if entity.category.template == "song":
        albums = (
            await session.scalars(
                select(Entity)
                .join(EntityRelation, EntityRelation.from_entity_id == Entity.id)
                .join(Category, Category.id == Entity.category_id)
                .where(
                    EntityRelation.to_entity_id == entity.id,
                    EntityRelation.relation_type == "contains",
                    Category.template == "album",
                )
                .order_by(Entity.id)
            )
        ).all()
        for album in albums:
            album_meta_artists = (album.meta or {}).get("artists")
            if isinstance(album_meta_artists, list):
                names.extend(str(item).strip() for item in album_meta_artists if str(item).strip())
            names.extend(await performers(album.id))
    deduped: list[str] = []
    seen: set[str] = set()
    for name in names:
        key = name.casefold()
        if key and key not in seen:
            seen.add(key)
            deduped.append(name)
    return deduped


async def _lookup_streaming_cover(
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    artists: list[str],
    title: str,
    year: int | None,
) -> tuple[str | None, str | None]:
    """Ищет обложку в Deezer, затем в iTunes. Возвращает (url, провайдер)."""
    if not artists or not title:
        return None, None
    deezer = DeezerCoverProvider(settings, client)
    for artist in artists[:3]:
        try:
            url = await deezer.find_music_cover(artist, title, year)
        except ProviderError:
            url = None
        if url:
            return url, "deezer"
    itunes = ItunesProvider(settings, client)
    for artist in artists[:3]:
        try:
            url = await itunes.find_music_cover(artist, title, year)
        except ProviderError:
            url = None
        if url:
            return url, "itunes"
    return None, None


async def _ensure_music_cover(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    entity: Entity,
    warnings: list[str],
) -> Any:
    """Гарантирует локальную обложку для исполнителя, альбома или песни."""
    existing = await existing_asset(session, entity.id, "poster")
    if existing is not None:
        return existing
    template = entity.category.template
    if template == "artist":
        return await _ensure_artist_cover(session, settings, client, entity, warnings)
    if template not in {"album", "song"}:
        return None
    if template == "song":
        album_asset = await _find_album_cover_for_song(session, client, entity, warnings)
        if album_asset is not None:
            return album_asset
    artists = await _music_artist_names(session, entity)
    image_url, provider_name = await _lookup_streaming_cover(
        settings,
        client,
        artists=artists,
        title=entity.title,
        year=entity.year,
    )
    if not image_url or provider_name is None:
        return None
    asset, warning = await fetch_and_store_image(
        session,
        entity,
        client,
        image_url,
        provider=provider_name,
        role="poster",
        replace=False,
    )
    if warning:
        warnings.append(f"Обложка «{entity.title}»: {warning}")
    if asset is not None:
        if entity.poster_url != image_url:
            entity.poster_url = image_url
            await session.flush()
        return asset
    return None


async def _propagate_album_cover(
    session: AsyncSession,
    album: Entity,
) -> int:
    """Копирует локальную обложку альбома песням, у которых обложки ещё нет."""
    asset = await existing_asset(session, album.id, "poster")
    if asset is None:
        return 0
    songs = (
        await session.scalars(
            select(Entity)
            .join(EntityRelation, EntityRelation.to_entity_id == Entity.id)
            .where(
                EntityRelation.from_entity_id == album.id,
                EntityRelation.relation_type == "contains",
            )
            .order_by(EntityRelation.position, Entity.id)
        )
    ).all()
    copied_count = 0
    for song in songs:
        if await existing_asset(session, song.id, "poster") is not None:
            continue
        copied = await copy_image_asset(session, asset, song)
        if copied is not None:
            copied_count += 1
            if not song.poster_url:
                song.poster_url = album.poster_url or asset.source_url
                await session.flush()
    return copied_count


async def apply_provider_item(
    session: AsyncSession,
    settings: Settings,
    *,
    provider_name: str,
    external_id: str,
    entity_id: int | None = None,
    category_id: int | None = None,
    category: str | None = None,
    mode: str = "fill_empty",
    download_media: bool = True,
    client: httpx.AsyncClient | None = None,
    commit: bool = True,
    template: str | None = None,
) -> tuple[Entity, dict[str, Any]]:
    """Применяет данные провайдера к сущности (или создаёт её). Возвращает (entity, report)."""
    if mode not in {"fill_empty", "overwrite", "replace"}:
        raise DomainError(f"Неизвестный режим применения: {mode}")
    replace = mode == "replace"
    overwrite = mode in {"overwrite", "replace"}
    warnings: list[str] = []
    report: dict[str, Any] = {
        "provider": provider_name,
        "external_id": external_id,
        "mode": mode,
        "action": "updated",
        "created_fields": [],
        "updated_fields": [],
        "removed_fields": [],
        "titles_added": 0,
        "titles_removed": 0,
        "external_ids_added": 0,
        "external_ids_removed": 0,
        "relations_created": 0,
        "relations_existing": 0,
        "relations_invalid": 0,
        "relations_removed": 0,
        "related_entities_created": 0,
        "media_removed": 0,
        "category_changed": False,
        "warnings": warnings,
    }

    own_client = client is None
    if own_client:
        client = make_http_client(settings)
    assert client is not None

    async def run() -> Entity:
        provider = build_provider(provider_name, settings, client)
        if not provider.is_configured():
            info = PROVIDER_INFO.get(provider_name)
            env_hint = info.env_var if info else ""
            raise DomainError(f"Провайдер {provider_name} не настроен ({env_hint})")

        if template is not None and template not in TEMPLATE_CODES:
            raise DomainError(f"Неизвестный шаблон: {template}")
        target: Entity | None = None
        explicit_category: Category | None = None
        if entity_id is not None:
            target = await get_entity(session, entity_id)
        if category_id is not None or category:
            explicit_category = await resolve_category(session, category_id, category)

        template_hint: str | None = None
        if explicit_category is not None:
            template_hint = explicit_category.template
        elif template is not None:
            template_hint = template
        elif target is not None:
            template_hint = target.category.template

        payload = await provider.fetch(external_id, template=template_hint)

        if target is None:
            target = await find_existing_by_external_id(session, provider_name, payload.external_id)
        existing_target = target
        replace_applied = replace and existing_target is not None
        replace_category: Category | None = None
        new_external_inputs: list[ExternalIdInput] = []
        if replace_applied:
            assert existing_target is not None
            # Проверки до любых изменений: пустое название, годы и конфликты внешних ID.
            if not (payload.title or "").strip():
                raise ValidationError("Провайдер вернул пустое название")
            if payload.year is not None and payload.end_year is not None and payload.end_year < payload.year:
                raise ValidationError("Год окончания не может быть меньше года начала")
            new_external_inputs = _normalize_external_inputs(_payload_external_inputs(payload))
            await _ensure_external_ids_available_for_replace(
                session, new_external_inputs, entity_id=existing_target.id
            )
            if explicit_category is not None:
                replace_category = explicit_category
            elif payload.template == existing_target.category.template:
                replace_category = existing_target.category
            else:
                slug = _default_category_for_payload(
                    payload, target_category_slug=existing_target.category.slug
                )
                replace_category = await resolve_category(session, None, slug)

        relation_definitions = await relation_types_service.get_relation_type_map(session)
        old_neighbor_ids: set[int] = set()

        if target is None:
            new_category = explicit_category
            if new_category is None:
                slug = _default_category_for_payload(payload)
                new_category = await resolve_category(session, None, slug)
            create_data = EntityCreate(
                category_id=new_category.id,
                title=payload.title,
                description=payload.description,
                year=payload.year,
                end_year=payload.end_year,
                poster_url=payload.poster_url,
                meta=dict(payload.meta or {}),
                titles=[
                    TitleInput(title=t.title, language_code=t.language_code, title_type=t.title_type)
                    for t in payload.titles
                    if t.title and t.title.strip().casefold() != payload.title.strip().casefold()
                ],
                external_ids=_payload_external_inputs(payload),
            )
            created_entity = await create_entity(session, create_data, commit=False, check_duplicates=False)
            target = await get_entity(session, created_entity.id)
            report["action"] = "created"
            report["entity_id"] = target.id
            report["created_fields"] = ["title", "titles", "external_ids"]
        else:
            report["entity_id"] = target.id
            if replace_applied:
                assert replace_category is not None
                old_template = target.category.template
                changed: list[str] = []
                removed: list[str] = []
                new_title = (payload.title or "").strip()
                if target.title != new_title:
                    target.title = new_title
                    changed.append("title")
                new_description = (payload.description or "").strip() or None
                if target.description != new_description:
                    target.description = new_description
                    if new_description:
                        changed.append("description")
                    else:
                        removed.append("description")
                if target.year != payload.year:
                    target.year = payload.year
                    if payload.year is not None:
                        changed.append("year")
                    else:
                        removed.append("year")
                if target.end_year != payload.end_year:
                    target.end_year = payload.end_year
                    if payload.end_year is not None:
                        changed.append("end_year")
                    else:
                        removed.append("end_year")
                if target.poster_url != payload.poster_url:
                    target.poster_url = payload.poster_url
                    if payload.poster_url:
                        changed.append("poster_url")
                    else:
                        removed.append("poster_url")
                old_meta = dict(target.meta or {})
                new_meta = dict(payload.meta or {})
                if old_meta != new_meta:
                    target.meta = new_meta
                    for key in sorted(set(old_meta) | set(new_meta)):
                        if old_meta.get(key) == new_meta.get(key):
                            continue
                        if key in new_meta:
                            changed.append(f"meta.{key}")
                        else:
                            removed.append(f"meta.{key}")
                if replace_category.id != target.category_id:
                    target.category_id = replace_category.id
                    target.category = replace_category
                    changed.append("category")
                    report["category_changed"] = True
                report["updated_fields"] = changed
                report["removed_fields"] = removed
                await session.flush()

                titles_added, titles_removed = await _replace_titles(session, target, payload)
                report["titles_added"] = titles_added
                report["titles_removed"] = titles_removed
                external_added, external_removed = await _replace_external_ids(
                    session, target, new_external_inputs
                )
                report["external_ids_added"] = external_added
                report["external_ids_removed"] = external_removed

                relations_removed, old_neighbor_ids = await _clear_replaced_relations(
                    session,
                    target,
                    payload,
                    old_template=old_template,
                    new_template=replace_category.template,
                    relation_definitions=relation_definitions,
                )
                report["relations_removed"] = relations_removed
                await _delete_stale_source_records(
                    session,
                    target.id,
                    provider=provider_name,
                    external_id=payload.external_id,
                )
                await session.flush()
            else:
                changed = []
                if (
                    payload.description
                    and (overwrite or not target.description)
                    and target.description != payload.description
                ):
                    target.description = payload.description
                    changed.append("description")
                if (
                    payload.year is not None
                    and (overwrite or target.year is None)
                    and target.year != payload.year
                ):
                    target.year = payload.year
                    changed.append("year")
                if (
                    payload.end_year is not None
                    and (overwrite or target.end_year is None)
                    and target.end_year != payload.end_year
                ):
                    target.end_year = payload.end_year
                    changed.append("end_year")
                if (
                    payload.poster_url
                    and (overwrite or not target.poster_url)
                    and target.poster_url != payload.poster_url
                ):
                    target.poster_url = payload.poster_url
                    changed.append("poster_url")
                if payload.meta:
                    meta = dict(target.meta or {})
                    meta_changed = _merge_meta(meta, payload.meta, overwrite=overwrite)
                    if meta_changed:
                        target.meta = meta
                        changed.extend(f"meta.{key}" for key in meta_changed)
                if changed:
                    await session.flush()
                    report["updated_fields"] = changed

        report["title"] = target.title

        # Названия и внешние ID (в режиме replace уже заменены целиком).
        if not replace_applied:
            titles_added = await _add_missing_titles(
                session,
                target,
                [(t.title, t.language_code, t.title_type) for t in payload.titles],
            )
            report["titles_added"] = titles_added
            external_added = await _add_missing_external_ids(
                session, target, _payload_external_inputs(payload), warnings
            )
            report["external_ids_added"] = external_added

        # Кэш сырого ответа провайдера.
        source_stmt = (
            pg_insert(SourceRecord)
            .values(
                entity_id=target.id,
                provider=provider_name,
                external_id=payload.external_id,
                payload=payload.raw,
                fetched_at=func.now(),
            )
            .on_conflict_do_update(
                constraint="uq_source_records_entity_provider_external",
                set_={"payload": payload.raw, "fetched_at": func.now()},
            )
        )
        await session.execute(source_stmt)

        # Связи и связанные сущности.
        for related in payload.related:
            try:
                related_entity, was_created = await find_or_create_related(session, related)
            except DomainError as exc:
                warnings.append(f"Связанная сущность «{related.title}» пропущена: {exc.detail}")
                continue
            if was_created:
                report["related_entities_created"] += 1
            outcome = await _ensure_relation(
                session,
                target,
                related_entity,
                related,
                overwrite=overwrite,
                relation_definitions=relation_definitions,
            )
            if outcome == "created":
                report["relations_created"] += 1
            elif outcome == "existing":
                report["relations_existing"] += 1
            elif outcome == "invalid":
                report["relations_invalid"] += 1
                warnings.append(
                    f"Связь «{related.relation_type}» ({target.category.template} → "
                    f"{related_entity.category.template}) недопустима и пропущена"
                )
            # Обложки связанных сущностей (фото персон, постеры частей коллекции и т. п.)
            # сохраняются локально; уже загруженные файлы повторно не скачиваются.
            if download_media and related.image_url:
                _, related_media_warning = await fetch_and_store_image(
                    session,
                    related_entity,
                    client,
                    related.image_url,
                    provider=provider_name,
                    role="poster",
                    replace=False,
                )
                if related_media_warning:
                    warnings.append(f"Обложка «{related_entity.title}»: {related_media_warning}")
            if download_media and related_entity.category.template == "artist":
                await _ensure_artist_cover(session, settings, client, related_entity, warnings)

        # Обложка.
        if download_media and payload.image_url:
            asset, media_warning = await fetch_and_store_image(
                session,
                target,
                client,
                payload.image_url,
                provider=provider_name,
                role="poster",
                replace=overwrite,
            )
            if asset is not None:
                report["media_path"] = asset.path
                report["media_action"] = "stored"
            else:
                report["media_action"] = "skipped" if media_warning is None else "failed"
            if media_warning:
                warnings.append(media_warning)
        elif replace_applied and download_media:
            removed_media = await delete_entity_role_media(session, target.id, "poster")
            if removed_media:
                session.expire(target, ["media_assets"])
                report["media_removed"] = removed_media
                report["media_action"] = "removed"
            else:
                report["media_action"] = "no_image" if not payload.image_url else "skipped"
        elif download_media and not payload.image_url:
            report["media_action"] = "no_image"

        target_template = target.category.template
        if download_media and target_template in {"artist", "album", "song"}:
            if await existing_asset(session, target.id, "poster") is None:
                fallback_asset = await _ensure_music_cover(session, settings, client, target, warnings)
                if fallback_asset is not None:
                    report["media_path"] = fallback_asset.path
                    report["media_action"] = "stored"
                    report["media_provider"] = fallback_asset.provider
            if target_template == "album" and await existing_asset(session, target.id, "poster") is not None:
                await _propagate_album_cover(session, target)

        await session.flush()
        await refresh_search_document(session, target.id)
        if payload.template == "season" and target.category.template == "season":
            report.update(
                await _ensure_parent_series_for_season(
                    session,
                    settings,
                    client,
                    provider_name=provider_name,
                    payload=payload,
                    season_entity=target,
                    download_media=download_media,
                    warnings=warnings,
                )
            )
        if replace_applied:
            current_neighbors = await neighbor_ids(session, target.id)
            for neighbor_id in sorted(old_neighbor_ids | current_neighbors):
                if neighbor_id != target.id:
                    await refresh_search_document(session, neighbor_id)

        # Внешние рейтинги OMDb (если настроен ключ и есть IMDb ID).
        if provider_name == "tmdb":
            warnings.extend(await _apply_omdb_ratings(session, settings, client, target))

        if commit:
            await session.commit()
            return await get_entity(session, target.id)
        return await get_entity(session, target.id)

    try:
        entity = await run()
        return entity, report
    except DomainError:
        if commit:
            await session.rollback()
        raise
    except ProviderError as exc:
        if commit:
            await session.rollback()
        raise DomainError(str(exc)) from exc
    except Exception:
        if commit:
            await session.rollback()
        raise
    finally:
        if own_client:
            await client.aclose()


async def apply_provider_request(
    session: AsyncSession, settings: Settings, data: ProviderApplyRequest
) -> tuple[int, dict[str, Any]]:
    entity, report = await apply_provider_item(
        session,
        settings,
        provider_name=data.provider,
        external_id=data.external_id,
        entity_id=data.entity_id,
        category_id=data.category_id,
        category=data.category,
        template=data.template,
        mode=data.mode,
        download_media=data.download_media,
    )
    return entity.id, report


async def _resolve_best_candidate(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    entity: Entity,
    provider_name: str,
    query: str | None = None,
) -> ProviderCandidate:
    provider = build_provider(provider_name, settings, client)
    if not provider.is_configured():
        raise DomainError(f"Провайдер {provider_name} не настроен")
    template = entity.category.template
    text = (query or entity.title).strip()
    candidates = await provider.search(text, template=template, limit=10)
    if not candidates:
        raise DomainError(f"{provider_name}: по запросу «{text}» ничего не найдено")
    norm_query = normalize_title(text)
    entity_norm = normalize_title(entity.title)

    def score(candidate: ProviderCandidate) -> float:
        cand_norm = normalize_title(candidate.title)
        sim = max(
            SequenceMatcher(None, entity_norm, cand_norm).ratio(),
            SequenceMatcher(None, norm_query, cand_norm).ratio(),
        )
        bonus = 0.0
        if entity.year is not None and candidate.year is not None:
            diff = abs(entity.year - candidate.year)
            if diff == 0:
                bonus += 0.15
            elif diff <= _LATER_YEAR_TOLERANCE:
                bonus += 0.05
            else:
                bonus -= 0.1
        return sim + bonus

    best = max(candidates, key=score)
    best_score = score(best)
    if best_score < 0.55:
        raise DomainError(
            f"{provider_name}: не найдено надёжного совпадения для «{entity.title}» "
            f"(лучший кандидат «{best.title}», {best.year})"
        )
    return best


async def enrich_item(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    item: dict[str, Any],
    *,
    mode: str,
    download_media: bool,
) -> dict[str, Any]:
    entity_id = item.get("entity_id")
    if entity_id is None:
        raise DomainError("В элементе обогащения не указан entity_id")
    entity = await get_entity(session, int(entity_id))
    provider_name = item.get("provider")
    external_id = item.get("external_id")
    template = entity.category.template
    if not provider_name:
        names = providers_for_template(template)
        configured = [n for n in names if provider_configured(n, settings)]
        if not configured:
            raise DomainError(f"Для шаблона {template} нет настроенных провайдеров")
        provider_name = configured[0]
    if not external_id:
        best = await _resolve_best_candidate(
            session, settings, client, entity, provider_name, item.get("query")
        )
        external_id = best.external_id
    _, report = await apply_provider_item(
        session,
        settings,
        provider_name=provider_name,
        external_id=str(external_id),
        entity_id=entity.id,
        mode=mode,
        download_media=download_media,
        client=client,
        commit=False,
    )
    await session.commit()
    return report


async def enrich_batch(
    session: AsyncSession,
    settings: Settings,
    items: list[dict[str, Any]],
    *,
    mode: str = "fill_empty",
    download_media: bool = True,
) -> dict[str, Any]:
    reports: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    async with make_http_client(settings) as client:
        for item in items:
            try:
                report = await enrich_item(
                    session, settings, client, item, mode=mode, download_media=download_media
                )
                reports.append(report)
            except Exception as exc:
                await session.rollback()
                detail = exc.detail if isinstance(exc, DomainError) else str(exc)
                errors.append({"item": item, "error": detail})
    return {
        "total": len(items),
        "succeeded": len(reports),
        "failed": len(errors),
        "reports": reports,
        "errors": errors,
    }


async def plan_provider_item(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    item: dict[str, Any],
    *,
    scope: str = "import",
) -> dict[str, Any]:
    provider_name = str(item.get("provider") or "")
    external_id = str(item.get("external_id") or "")
    if not provider_name or not external_id:
        raise DomainError("Нужны provider и external_id")
    category: Category | None = None
    if item.get("category_id") is not None or item.get("category"):
        category = await resolve_category(session, item.get("category_id"), item.get("category"))
    template = category.template if category else (str(item["template"]) if item.get("template") else None)
    provider = build_provider(provider_name, settings, client)
    if not provider.is_configured():
        raise DomainError(f"Провайдер {provider_name} не настроен")
    payload = await provider.fetch(external_id, template=template)
    existing = await find_existing_by_external_id(session, provider_name, payload.external_id)
    action = "update" if existing is not None else "create"
    related_by_template: dict[str, int] = {}
    for related in payload.related:
        related_by_template[related.template] = related_by_template.get(related.template, 0) + 1
    return {
        "provider": provider_name,
        "external_id": payload.external_id,
        "action": action,
        "scope": scope,
        "existing_entity_id": existing.id if existing else None,
        "title": payload.title,
        "template": payload.template,
        "year": payload.year,
        "titles_count": len([t for t in payload.titles if t.title]),
        "external_ids": [f"{e.provider}:{e.external_id}" for e in payload.all_external_ids()],
        "description_present": bool(payload.description),
        "image_url": payload.image_url,
        "relations": len(payload.related),
        "related_by_template": related_by_template,
        "meta_fields": sorted(payload.meta.keys()),
    }


async def import_batch(
    session: AsyncSession,
    settings: Settings,
    data: ImportBatchRequest,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "total": len(data.items),
        "created": 0,
        "updated": 0,
        "failed": 0,
        "dry_run": data.dry_run,
        "mode": data.mode,
        "items": [],
        "errors": [],
    }
    async with make_http_client(settings) as client:
        if data.dry_run:
            for item in data.items:
                try:
                    plan = await plan_provider_item(session, settings, client, item)
                    report["items"].append(plan)
                except Exception as exc:
                    await session.rollback()
                    detail = exc.detail if isinstance(exc, DomainError) else str(exc)
                    report["errors"].append({"item": item, "error": detail})
                    report["failed"] += 1
            report["total"] = len(data.items)
            return report

        for item in data.items:
            try:
                _, item_report = await apply_provider_item(
                    session,
                    settings,
                    provider_name=str(item.get("provider") or ""),
                    external_id=str(item.get("external_id") or ""),
                    entity_id=int(item["entity_id"]) if item.get("entity_id") is not None else None,
                    category_id=int(item["category_id"]) if item.get("category_id") is not None else None,
                    category=item.get("category"),
                    template=str(item["template"]) if item.get("template") else None,
                    mode=str(item.get("mode") or data.mode),
                    download_media=bool(item.get("download_media", data.download_media)),
                    client=client,
                    commit=True,
                )
                if item_report["action"] == "created":
                    report["created"] += 1
                else:
                    report["updated"] += 1
                report["items"].append(item_report)
            except Exception as exc:
                await session.rollback()
                detail = exc.detail if isinstance(exc, DomainError) else str(exc)
                report["failed"] += 1
                report["errors"].append({"item": item, "error": detail})
    report["total"] = len(data.items)
    return report


def _candidate_match_score(candidate: ProviderCandidate, *, norm_q: str, year: Any) -> float:
    sim = SequenceMatcher(None, norm_q, normalize_title(candidate.title)).ratio()
    if isinstance(year, int) and candidate.year is not None:
        if candidate.year == year:
            sim += 0.15
        elif abs(candidate.year - year) <= 1:
            sim += 0.05
        else:
            sim -= 0.05
    return sim


async def resolve_import(
    session: AsyncSession, settings: Settings, data: ResolveImportRequest
) -> dict[str, Any]:
    items_result: list[dict[str, Any]] = []
    async with make_http_client(settings) as client:
        for raw in data.items:
            query = str(raw.get("title") or raw.get("query") or raw.get("name") or "").strip()
            if not query:
                items_result.append(
                    {"item": raw, "candidates": [], "suggested": None, "error": "Пустой запрос"}
                )
                continue
            category = None
            if raw.get("category_id") is not None or raw.get("category"):
                category = await resolve_category(session, raw.get("category_id"), raw.get("category"))
            template = raw.get("template") or (category.template if category else None)
            provider_name = raw.get("provider") or data.provider
            if provider_name:
                names = [provider_name]
            else:
                template_names = providers_for_template(template)
                names = [name for name in template_names if provider_configured(name, settings)]
                if not names:
                    names = template_names
            year = raw.get("year")
            if isinstance(year, str) and year[:4].isdigit():
                year = int(year[:4])
            errors: list[str] = []
            candidates: list[ProviderCandidate] = []
            for name in names:
                if name not in PROVIDER_INFO or not PROVIDER_INFO[name].searchable:
                    errors.append(f"Неизвестный провайдер: {name}")
                    continue
                try:
                    provider = build_provider(name, settings, client)
                    if not provider.is_configured():
                        errors.append(f"{name}: не настроен")
                        continue
                    found = await provider.search(query, template=template, limit=5)
                    candidates.extend(found)
                except Exception as exc:
                    errors.append(str(exc))
            norm_q = normalize_title(query)

            ordered = sorted(
                candidates,
                key=partial(_candidate_match_score, norm_q=norm_q, year=year),
                reverse=True,
            )
            best = ordered[0] if ordered else None
            best_score = _candidate_match_score(best, norm_q=norm_q, year=year) if best else 0.0
            suggested: dict[str, Any] | None = None
            if best is not None and best_score >= 0.5:
                suggested = asdict(best)
                suggested["match_confidence"] = round(best_score, 3)
            items_result.append(
                {
                    "item": raw,
                    "query": query,
                    "year": year,
                    "candidates": [asdict(c) for c in ordered[:5]],
                    "suggested": suggested,
                    "errors": errors,
                }
            )
    return {"items": items_result}


async def _find_parent_series(session: AsyncSession, season_id: int) -> Entity | None:
    series_id = await session.scalar(
        select(EntityRelation.from_entity_id)
        .join(Entity, Entity.id == EntityRelation.from_entity_id)
        .join(Category, Category.id == Entity.category_id)
        .where(
            EntityRelation.to_entity_id == season_id,
            EntityRelation.relation_type == "contains",
            Category.template == "series",
        )
        .order_by(EntityRelation.id)
        .limit(1)
    )
    if series_id is None:
        return None
    return await get_entity(session, int(series_id))


async def _find_series_season_entity(
    session: AsyncSession, series_id: int, season_number: int
) -> Entity | None:
    rows = (
        (
            await session.execute(
                select(Entity)
                .join(EntityRelation, EntityRelation.to_entity_id == Entity.id)
                .join(Category, Category.id == Entity.category_id)
                .where(
                    EntityRelation.from_entity_id == series_id,
                    EntityRelation.relation_type == "contains",
                    Category.template == "season",
                )
                .order_by(EntityRelation.id)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        value = (row.meta or {}).get("season_number")
        if value is not None and str(value) == str(season_number):
            return await get_entity(session, int(row.id))
    return None


async def _ensure_contains_edge(
    session: AsyncSession,
    from_entity_id: int,
    to_entity_id: int,
    *,
    position: int | None,
    attributes: dict[str, Any] | None = None,
) -> bool:
    existing = await session.scalar(
        select(EntityRelation.id).where(
            EntityRelation.from_entity_id == from_entity_id,
            EntityRelation.to_entity_id == to_entity_id,
            EntityRelation.relation_type == "contains",
        )
    )
    if existing is not None:
        return False
    session.add(
        EntityRelation(
            from_entity_id=from_entity_id,
            to_entity_id=to_entity_id,
            relation_type="contains",
            position=position,
            attributes=dict(attributes or {}),
        )
    )
    await session.flush()
    return True


def _tmdb_tv_ref(value: str) -> str | None:
    raw = value.strip()
    if raw.isdigit():
        return f"tv:{raw}"
    if raw.startswith("tv:") and raw[3:].isdigit():
        return raw
    if raw.startswith("season:"):
        parts = raw.split(":")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            return f"tv:{parts[1]}"
    return None


def _tmdb_season_number(value: str) -> int | None:
    raw = value.strip()
    if raw.startswith("season:"):
        parts = raw.split(":")
        if len(parts) == 3 and parts[2].isdigit():
            return int(parts[2])
    return None


async def _upsert_season_entity(
    session: AsyncSession,
    payload: ProviderPayload,
    *,
    category_slug: str,
    existing: Entity | None,
    relation_definitions: dict[str, RelationTypeDef],
    warnings: list[str],
) -> tuple[Entity, bool]:
    if existing is None:
        category = await resolve_category(session, None, category_slug)
        created_entity = await create_entity(
            session,
            EntityCreate(
                category_id=category.id,
                title=payload.title,
                description=payload.description,
                year=payload.year,
                poster_url=payload.poster_url,
                meta=dict(payload.meta or {}),
                titles=[
                    TitleInput(title=t.title, language_code=t.language_code, title_type=t.title_type)
                    for t in payload.titles
                    if t.title and t.title.strip().casefold() != payload.title.strip().casefold()
                ],
                external_ids=_payload_external_inputs(payload),
            ),
            commit=False,
            check_duplicates=False,
        )
        target = await get_entity(session, created_entity.id)
        created = True
    else:
        target = existing
        changed = False
        if payload.description and not target.description:
            target.description = payload.description
            changed = True
        if payload.year is not None and target.year is None:
            target.year = payload.year
            changed = True
        if payload.poster_url and not target.poster_url:
            target.poster_url = payload.poster_url
            changed = True
        if payload.meta:
            meta = dict(target.meta or {})
            if _merge_meta(meta, payload.meta, overwrite=False):
                target.meta = meta
                changed = True
        if changed:
            await session.flush()
        await _add_missing_titles(
            session,
            target,
            [(t.title, t.language_code, t.title_type) for t in payload.titles],
        )
        await _add_missing_external_ids(session, target, _payload_external_inputs(payload), warnings)
        created = False
    for related in payload.related:
        try:
            related_entity, _ = await find_or_create_related(session, related)
        except DomainError as exc:
            warnings.append(f"Связанная сущность «{related.title}» пропущена: {exc.detail}")
            continue
        await _ensure_relation(
            session,
            target,
            related_entity,
            related,
            overwrite=True,
            relation_definitions=relation_definitions,
        )
    await session.flush()
    await refresh_search_document(session, target.id)
    return target, created


async def _ensure_parent_series_for_season(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    provider_name: str,
    payload: ProviderPayload,
    season_entity: Entity,
    download_media: bool,
    warnings: list[str],
) -> dict[str, Any]:
    """Для TMDB-сезона находит/создаёт родительский сериал и связывает его с сезоном."""
    if provider_name != "tmdb" or payload.template != "season":
        return {}
    parts = payload.external_id.split(":")
    if len(parts) != 3 or parts[0] != "season" or not parts[1].isdigit() or not parts[2].isdigit():
        return {}
    tv_id, season_number = parts[1], int(parts[2])
    parent_series = await _find_parent_series(session, season_entity.id)
    parent_created = False
    if parent_series is None:
        parent_external_id = f"tv:{tv_id}"
        parent_series = await find_existing_by_external_id(session, "tmdb", parent_external_id)
        if parent_series is None:
            parent_category = "anime-series" if season_entity.category.slug == "anime-season" else "series"
            try:
                parent_series, parent_report = await apply_provider_item(
                    session,
                    settings,
                    provider_name="tmdb",
                    external_id=parent_external_id,
                    category=parent_category,
                    template="series",
                    mode="fill_empty",
                    download_media=False,
                    client=client,
                    commit=False,
                )
            except DomainError as exc:
                warnings.append(f"Не удалось создать материнский сериал: {exc.detail}")
                return {}
            parent_created = parent_report.get("action") == "created"
            if (
                download_media
                and parent_series.poster_url
                and await existing_asset(session, parent_series.id, "poster") is None
            ):
                _, media_warning = await fetch_and_store_image(
                    session,
                    parent_series,
                    client,
                    parent_series.poster_url,
                    provider="tmdb",
                    role="poster",
                    replace=False,
                )
                if media_warning:
                    warnings.append(f"Обложка сериала «{parent_series.title}»: {media_warning}")
    link_created = await _ensure_contains_edge(
        session,
        parent_series.id,
        season_entity.id,
        position=season_number,
        attributes={"season_number": season_number},
    )
    await refresh_search_document(session, parent_series.id)
    return {
        "parent_series_id": parent_series.id,
        "parent_series_title": parent_series.title,
        "parent_series_created": parent_created,
        "parent_series_link_created": link_created,
    }


async def load_series_episodes(
    session: AsyncSession,
    settings: Settings,
    *,
    entity_id: int,
    season_numbers: list[int] | None = None,
    download_media: bool = False,
) -> dict[str, Any]:
    entity = await get_entity(session, entity_id)
    template = entity.category.template
    if template not in {"series", "season"}:
        raise DomainError("Эпизоды можно загружать только для сериала или сезона")
    parent_series: Entity | None = None
    season_entity_target: Entity | None = None
    entity_tmdb_ext = await session.scalar(
        select(ExternalId).where(ExternalId.entity_id == entity_id, ExternalId.provider == "tmdb")
    )
    if template == "series":
        parent_series = entity
        if entity_tmdb_ext is None or _tmdb_tv_ref(entity_tmdb_ext.external_id) is None:
            raise DomainError("У сериала нет внешнего ID TMDB")
        tmdb_tv_id = _tmdb_tv_ref(entity_tmdb_ext.external_id)
        assert tmdb_tv_id is not None
        seasons = list(season_numbers or [])
        if not seasons:
            season_count = entity.meta.get("seasons_count") if entity.meta else None
            if not isinstance(season_count, int) or season_count <= 0:
                raise DomainError("Укажите номера сезонов явно (season_numbers)")
            seasons = list(range(1, min(season_count, 30) + 1))
        own_season_number: int | None = None
    else:
        season_entity_target = entity
        parent_series = await _find_parent_series(session, entity.id)
        parent_ext = None
        if parent_series is not None:
            parent_ext = await session.scalar(
                select(ExternalId).where(
                    ExternalId.entity_id == parent_series.id,
                    ExternalId.provider == "tmdb",
                )
            )
        tmdb_tv_id = None
        if parent_ext is not None:
            tmdb_tv_id = _tmdb_tv_ref(parent_ext.external_id)
        if tmdb_tv_id is None and entity_tmdb_ext is not None:
            tmdb_tv_id = _tmdb_tv_ref(entity_tmdb_ext.external_id)
        if tmdb_tv_id is None:
            raise DomainError("У сезона или его сериала нет внешнего ID TMDB")
        own_season_number = None
        if entity.meta and entity.meta.get("season_number") is not None:
            try:
                own_season_number = int(entity.meta["season_number"])
            except (TypeError, ValueError):
                own_season_number = None
        if own_season_number is None and entity_tmdb_ext is not None:
            own_season_number = _tmdb_season_number(entity_tmdb_ext.external_id)
        if own_season_number is None and season_numbers and len(season_numbers) == 1:
            own_season_number = int(season_numbers[0])
        if own_season_number is None:
            raise DomainError("У сезона не указан номер сезона")
        seasons = [own_season_number]
    if not settings.tmdb_api_key.strip():
        raise DomainError("TMDB_API_KEY не задан")
    report: dict[str, Any] = {
        "entity_id": entity_id,
        "series_id": parent_series.id if parent_series is not None else None,
        "seasons": seasons,
        "seasons_created": 0,
        "seasons_existing": 0,
        "created": 0,
        "existing": 0,
        "episodes": [],
        "warnings": [],
    }
    async with make_http_client(settings) as client:
        provider = TmdbProvider(settings, client)
        if not provider.is_configured():
            raise DomainError("TMDB_API_KEY не задан")
        episode_category = await resolve_category(session, None, "episode")
        relation_definitions = await relation_types_service.get_relation_type_map(session)
        for season_number in seasons:
            try:
                season_payload, payloads = await provider.fetch_tv_season_bundle(tmdb_tv_id, season_number)
            except ProviderError as exc:
                report["warnings"].append(str(exc))
                continue
            season_entity: Entity | None = season_entity_target
            if season_entity is None:
                season_entity = await find_existing_by_external_id(
                    session, "tmdb", season_payload.external_id
                )
            if season_entity is None and parent_series is not None:
                season_entity = await _find_series_season_entity(session, parent_series.id, season_number)
            if season_entity is None:
                season_category_slug = (
                    "anime-season"
                    if parent_series is not None and parent_series.category.slug == "anime-series"
                    else "season"
                )
            else:
                season_category_slug = season_entity.category.slug
            season_entity, season_created = await _upsert_season_entity(
                session,
                season_payload,
                category_slug=season_category_slug,
                existing=season_entity,
                relation_definitions=relation_definitions,
                warnings=report["warnings"],
            )
            if season_created:
                report["seasons_created"] += 1
            else:
                report["seasons_existing"] += 1
            if (
                download_media
                and season_payload.image_url
                and await existing_asset(session, season_entity.id, "poster") is None
            ):
                _, warn = await fetch_and_store_image(
                    session,
                    season_entity,
                    client,
                    season_payload.image_url,
                    provider="tmdb",
                )
                if warn:
                    report["warnings"].append(warn)
            if parent_series is None and template == "season":
                parent_info = await _ensure_parent_series_for_season(
                    session,
                    settings,
                    client,
                    provider_name="tmdb",
                    payload=season_payload,
                    season_entity=season_entity,
                    download_media=download_media,
                    warnings=report["warnings"],
                )
                if parent_info.get("parent_series_id"):
                    report.update(parent_info)
                    parent_series = await get_entity(session, int(parent_info["parent_series_id"]))
                    report["series_id"] = parent_series.id
            if parent_series is not None:
                await _ensure_contains_edge(
                    session,
                    parent_series.id,
                    season_entity.id,
                    position=season_number,
                    attributes={"season_number": season_number},
                )
            for payload in payloads:
                existing = await find_existing_by_external_id(session, "tmdb", payload.external_id)
                if existing is not None:
                    report["existing"] += 1
                    ep_entity = existing
                else:
                    ext_ids = _payload_external_inputs(payload)
                    episode = await create_entity(
                        session,
                        EntityCreate(
                            category_id=episode_category.id,
                            title=payload.title,
                            description=payload.description,
                            year=payload.year,
                            poster_url=payload.poster_url,
                            meta=dict(payload.meta or {}),
                            external_ids=ext_ids,
                        ),
                        commit=False,
                        check_duplicates=False,
                    )
                    ep_entity = await get_entity(session, episode.id)
                    report["created"] += 1
                    report["episodes"].append(
                        {
                            "id": ep_entity.id,
                            "title": ep_entity.title,
                            "season": season_number,
                            "episode": payload.meta.get("episode_number"),
                        }
                    )
                    if download_media and payload.image_url:
                        _, warn = await fetch_and_store_image(
                            session, ep_entity, client, payload.image_url, provider="tmdb"
                        )
                        if warn:
                            report["warnings"].append(warn)
                season_no = payload.meta.get("season_number", season_number)
                episode_no = int(payload.meta.get("episode_number", 0) or 0)
                await _ensure_contains_edge(
                    session,
                    season_entity.id,
                    ep_entity.id,
                    position=episode_no or None,
                    attributes={
                        "season_number": int(season_no),
                        "episode_number": episode_no,
                    },
                )
                if parent_series is not None:
                    await session.execute(
                        delete(EntityRelation).where(
                            EntityRelation.from_entity_id == parent_series.id,
                            EntityRelation.to_entity_id == ep_entity.id,
                            EntityRelation.relation_type == "contains",
                        )
                    )
            await refresh_search_document(session, season_entity.id)
            await session.commit()
        if parent_series is not None:
            await refresh_search_document(session, parent_series.id)
        await session.commit()
    return report


async def load_series_seasons(
    session: AsyncSession,
    settings: Settings,
    *,
    entity_id: int,
    season_numbers: list[int] | None = None,
    download_media: bool = False,
) -> dict[str, Any]:
    """Загружает сезоны сериала из TMDB отдельными сущностями и связывает их с сериалом."""
    series = await get_entity(session, entity_id)
    if series.category.template != "series":
        raise DomainError("Сезоны можно загружать только для сущности с шаблоном «Сериал»")
    tmdb_ext = await session.scalar(
        select(ExternalId).where(ExternalId.entity_id == entity_id, ExternalId.provider == "tmdb")
    )
    if tmdb_ext is None or _tmdb_tv_ref(tmdb_ext.external_id) is None:
        raise DomainError("У сериала нет внешнего ID TMDB")
    tmdb_tv_id = _tmdb_tv_ref(tmdb_ext.external_id)
    assert tmdb_tv_id is not None
    if not settings.tmdb_api_key.strip():
        raise DomainError("TMDB_API_KEY не задан")
    report: dict[str, Any] = {
        "entity_id": entity_id,
        "series_id": series.id,
        "seasons": [],
        "seasons_created": 0,
        "seasons_existing": 0,
        "items": [],
        "warnings": [],
    }
    async with make_http_client(settings) as client:
        provider = TmdbProvider(settings, client)
        if not provider.is_configured():
            raise DomainError("TMDB_API_KEY не задан")
        if season_numbers:
            seasons = list(dict.fromkeys(int(number) for number in season_numbers))
        else:
            try:
                seasons = await provider.list_tv_seasons(tmdb_tv_id)
            except ProviderError as exc:
                raise DomainError(str(exc)) from exc
            if not seasons:
                season_count = series.meta.get("seasons_count") if series.meta else None
                if isinstance(season_count, int) and season_count > 0:
                    seasons = list(range(1, min(season_count, 30) + 1))
        if not seasons:
            raise DomainError("У сериала не найдено сезонов в TMDB")
        report["seasons"] = seasons
        relation_definitions = await relation_types_service.get_relation_type_map(session)
        season_category_slug = "anime-season" if series.category.slug == "anime-series" else "season"
        for index, season_number in enumerate(seasons):
            try:
                season_payload, _ = await provider.fetch_tv_season_bundle(tmdb_tv_id, season_number)
            except ProviderError as exc:
                report["warnings"].append(str(exc))
                continue
            season_entity = await find_existing_by_external_id(session, "tmdb", season_payload.external_id)
            if season_entity is None:
                season_entity = await _find_series_season_entity(session, series.id, season_number)
            category_slug = season_category_slug if season_entity is None else season_entity.category.slug
            season_entity, created = await _upsert_season_entity(
                session,
                season_payload,
                category_slug=category_slug,
                existing=season_entity,
                relation_definitions=relation_definitions,
                warnings=report["warnings"],
            )
            if created:
                report["seasons_created"] += 1
            else:
                report["seasons_existing"] += 1
            if (
                download_media
                and season_payload.image_url
                and await existing_asset(session, season_entity.id, "poster") is None
            ):
                _, warn = await fetch_and_store_image(
                    session,
                    season_entity,
                    client,
                    season_payload.image_url,
                    provider="tmdb",
                )
                if warn:
                    report["warnings"].append(warn)
            link_created = await _ensure_contains_edge(
                session,
                series.id,
                season_entity.id,
                position=season_number,
                attributes={"season_number": season_number},
            )
            report["items"].append(
                {
                    "id": season_entity.id,
                    "title": season_entity.title,
                    "season_number": season_number,
                    "created": created,
                    "link_created": link_created,
                }
            )
            await refresh_search_document(session, season_entity.id)
            await session.commit()
            if index + 1 < len(seasons):
                await asyncio.sleep(0.05)
        await refresh_search_document(session, series.id)
        await session.commit()
    return report


async def ensure_music_cover(
    session: AsyncSession,
    settings: Settings,
    *,
    entity_id: int,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Дозаполняет локальную обложку музыкальной сущности (исполнитель/альбом/песня)."""
    entity = await get_entity(session, entity_id)
    warnings: list[str] = []
    own_client = client is None
    if own_client:
        client = make_http_client(settings)
    assert client is not None
    try:
        asset = await _ensure_music_cover(session, settings, client, entity, warnings)
        copied = 0
        if asset is not None and entity.category.template == "album":
            copied = await _propagate_album_cover(session, entity)
        await session.commit()
        return {
            "entity_id": entity.id,
            "title": entity.title,
            "media_action": "stored" if asset is not None else "no_image",
            "media_path": asset.path if asset is not None else None,
            "media_provider": asset.provider if asset is not None else None,
            "songs_copied": copied,
            "warnings": warnings,
        }
    finally:
        if own_client:
            await client.aclose()


async def rebuild_search_index(session: AsyncSession) -> dict[str, int]:
    ids = list((await session.scalars(select(Entity.id).order_by(Entity.id))).all())
    for entity_id in ids:
        await refresh_search_document(session, int(entity_id))
    await session.commit()
    return {"rebuilt": len(ids)}


async def refresh_all_search_documents(session: AsyncSession) -> int:
    result = await rebuild_search_index(session)
    return result["rebuilt"]
