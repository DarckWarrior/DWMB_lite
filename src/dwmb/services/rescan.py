from __future__ import annotations

from difflib import SequenceMatcher
from typing import Literal

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import Settings
from dwmb.db.models import Entity, ExternalId
from dwmb.normalize import normalize_title
from dwmb.providers import PROVIDER_INFO, ProviderError, build_provider
from dwmb.schemas import (
    ProviderCandidate,
    ProviderSearchRequest,
    RescanCandidate,
    RescanSearchResponse,
)
from dwmb.services import enrichment
from dwmb.services.entities import get_entity, resolve_category
from dwmb.services.errors import DomainError, ValidationError
from dwmb.services.import_reference import parse_provider_reference


def _candidate_title_variants(candidate: ProviderCandidate) -> list[str]:
    variants: list[str] = [candidate.title]
    if candidate.subtitle:
        variants.append(candidate.subtitle)
    raw = candidate.raw if isinstance(candidate.raw, dict) else {}
    for key in ("title_variants", "synonyms"):
        values = raw.get(key)
        if isinstance(values, list):
            variants.extend(str(value) for value in values if isinstance(value, str))
    for key in ("original_title", "original_name"):
        value = raw.get(key)
        if isinstance(value, str):
            variants.append(value)
    return [value.strip() for value in dict.fromkeys(variants) if value.strip()]


def _match_score(
    candidate: ProviderCandidate,
    *,
    target_titles: list[str],
    entity_year: int | None,
) -> float:
    best = 0.0
    candidate_variants = [normalize_title(value) for value in _candidate_title_variants(candidate)]
    candidate_variants = [value for value in candidate_variants if value]
    if not candidate_variants:
        return 0.0
    for raw_target in target_titles:
        target_norm = normalize_title(raw_target)
        if not target_norm:
            continue
        for candidate_norm in candidate_variants:
            if candidate_norm == target_norm:
                similarity = 1.0
            else:
                similarity = SequenceMatcher(None, target_norm, candidate_norm).ratio()
            if similarity > best:
                best = similarity
            if best >= 1.0:
                break
        if best >= 1.0:
            break
    if entity_year is not None and candidate.year is not None:
        diff = abs(entity_year - candidate.year)
        if diff == 0:
            best += 0.12
        elif diff <= 1:
            best += 0.02
        else:
            best -= 0.08
    return max(0.0, min(best, 1.12))


async def _owner_map(
    session: AsyncSession, keys: list[tuple[str, str]]
) -> dict[tuple[str, str], tuple[int, str]]:
    if not keys:
        return {}
    rows = await session.execute(
        select(
            ExternalId.provider,
            ExternalId.external_id,
            ExternalId.entity_id,
            Entity.title,
        )
        .join(Entity, Entity.id == ExternalId.entity_id)
        .where(tuple_(ExternalId.provider, ExternalId.external_id).in_(keys))
    )
    return {
        (str(provider).strip().lower(), str(external_id).strip()): (int(entity_id), str(title))
        for provider, external_id, entity_id, title in rows.all()
    }


async def rescan_search(
    session: AsyncSession,
    settings: Settings,
    entity_id: int,
    *,
    query: str | None = None,
    provider: str | None = None,
    category_id: int | None = None,
    category: str | None = None,
    template: str | None = None,
    limit: int = 10,
) -> RescanSearchResponse:
    """Ищет кандидатов для существующей сущности и помечает владельцев внешних ID."""
    entity = await get_entity(session, entity_id)
    text = (query or "").strip() or entity.title.strip()
    if not text:
        raise ValidationError("Введите запрос для поиска")
    selected_category = None
    if category_id is not None or category:
        selected_category = await resolve_category(session, category_id, category)
    search_template = (
        selected_category.template
        if selected_category is not None
        else (template or entity.category.template)
    )
    provider_name = (provider or "").strip() or None
    response = await enrichment.provider_search(
        session,
        settings,
        ProviderSearchRequest(
            query=text,
            template=search_template,
            provider=provider_name,
            limit=max(1, min(int(limit), 50)),
        ),
    )
    candidates = list(response.candidates)
    owner_map = await _owner_map(
        session,
        [(candidate.provider.strip().lower(), candidate.external_id.strip()) for candidate in candidates],
    )
    target_titles = list(
        dict.fromkeys(
            value.strip()
            for value in [text, entity.title, *(row.title for row in entity.titles)]
            if value and value.strip()
        )
    )
    enriched: list[RescanCandidate] = []
    for candidate in candidates:
        key = (candidate.provider.strip().lower(), candidate.external_id.strip())
        owner = owner_map.get(key)
        match_status: Literal["new", "current", "conflict"]
        if owner is None:
            match_status = "new"
            existing_id = None
            existing_title = None
        elif owner[0] == entity.id:
            match_status = "current"
            existing_id = owner[0]
            existing_title = owner[1]
        else:
            match_status = "conflict"
            existing_id = owner[0]
            existing_title = owner[1]
        score = _match_score(candidate, target_titles=target_titles, entity_year=entity.year)
        enriched.append(
            RescanCandidate(
                **candidate.model_dump(),
                existing_entity_id=existing_id,
                existing_entity_title=existing_title,
                match_status=match_status,
                match_score=round(score, 3),
                recommended=False,
            )
        )
    enriched.sort(key=lambda item: item.match_score or 0.0, reverse=True)
    for candidate in enriched:
        if candidate.match_status == "conflict":
            continue
        if (candidate.match_score or 0.0) >= 0.55:
            candidate.recommended = True
            break
    return RescanSearchResponse(
        entity_id=entity.id,
        query=text,
        candidates=enriched,
        errors=list(response.errors),
    )


async def rescan_reference(
    session: AsyncSession,
    settings: Settings,
    entity_id: int,
    *,
    reference: str,
    provider: str | None = None,
    category_id: int | None = None,
    category: str | None = None,
    template: str | None = None,
) -> RescanSearchResponse:
    """Находит кандидата по прямой ссылке или внешнему ID провайдера."""
    entity = await get_entity(session, entity_id)
    text = (reference or "").strip()
    if not text:
        raise ValidationError("Укажите ссылку или внешний ID")
    selected_category = None
    if category_id is not None or category:
        selected_category = await resolve_category(session, category_id, category)
    template_hint = (
        selected_category.template
        if selected_category is not None
        else (template or entity.category.template)
    )
    provider_hint = (provider or "").strip() or None
    parsed = parse_provider_reference(
        text,
        provider_hint=provider_hint,
        template_hint=template_hint,
    )
    if parsed.provider not in PROVIDER_INFO:
        raise DomainError(f"Неизвестный провайдер: {parsed.provider}")
    async with enrichment.make_http_client(settings) as client:
        provider_obj = build_provider(parsed.provider, settings, client)
        if not provider_obj.is_configured():
            info = PROVIDER_INFO.get(parsed.provider)
            env_hint = info.env_var if info else ""
            raise DomainError(f"Провайдер {parsed.provider} не настроен ({env_hint})")
        try:
            payload = await provider_obj.fetch(
                parsed.external_id,
                template=parsed.template or template_hint,
            )
        except ProviderError as exc:
            raise DomainError(str(exc)) from exc
    source_url = next(
        (
            item.url
            for item in payload.external_ids
            if item.provider == parsed.provider and item.external_id == payload.external_id and item.url
        ),
        None,
    )
    subtitle = next(
        (item.title.strip() for item in payload.titles if item.title and item.title.strip()),
        None,
    )
    candidate = ProviderCandidate(
        provider=parsed.provider,
        external_id=payload.external_id,
        title=payload.title,
        subtitle=subtitle,
        year=payload.year,
        image_url=payload.image_url,
        source_url=source_url,
        template=payload.template,
        score=1.0,
        raw={
            "overview": payload.description,
            "title_variants": [
                payload.title,
                *(item.title for item in payload.titles if item.title),
            ],
        },
    )
    owner_map = await _owner_map(
        session,
        [(candidate.provider.strip().lower(), candidate.external_id.strip())],
    )
    owner = owner_map.get((candidate.provider.strip().lower(), candidate.external_id.strip()))
    if owner is None:
        match_status: Literal["new", "current", "conflict"] = "new"
        existing_id: int | None = None
        existing_title: str | None = None
    elif owner[0] == entity.id:
        match_status = "current"
        existing_id = owner[0]
        existing_title = owner[1]
    else:
        match_status = "conflict"
        existing_id = owner[0]
        existing_title = owner[1]
    rescan_candidate = RescanCandidate(
        **candidate.model_dump(),
        existing_entity_id=existing_id,
        existing_entity_title=existing_title,
        match_status=match_status,
        match_score=1.0,
        recommended=match_status != "conflict",
    )
    return RescanSearchResponse(
        entity_id=entity.id,
        query=text,
        candidates=[rescan_candidate],
        errors=[],
    )


__all__ = ["rescan_reference", "rescan_search"]
