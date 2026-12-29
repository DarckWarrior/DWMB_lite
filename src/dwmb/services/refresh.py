from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from difflib import SequenceMatcher
from time import monotonic as _monotonic
from typing import Any

import httpx
from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import Settings
from dwmb.db.models import Category, EnrichmentAttempt, Entity, EntityRelation, ExternalId, MediaAsset
from dwmb.normalize import normalize_title
from dwmb.providers import (
    ProviderCandidate,
    ProviderError,
    build_provider,
    make_http_client,
    provider_configured,
)
from dwmb.services.enrichment import apply_provider_item
from dwmb.services.errors import DomainError

REFRESH_SCOPES = ("posters", "relations", "tags")
REFRESH_TAGS_TEMPLATES = frozenset({"movie", "series", "season", "clip", "book", "artist", "album", "song"})
REFRESH_TAGS_KEYWORD_TEMPLATES = frozenset({"movie", "series", "season", "book", "artist", "album", "song"})
REFRESH_TEMPLATE_PROVIDERS: dict[str, tuple[str, ...]] = {
    "movie": ("tmdb", "anilist"),
    "series": ("tmdb", "anilist"),
    "season": ("tmdb", "anilist"),
    "episode": ("tmdb",),
    "franchise": ("tmdb",),
    "clip": ("itunes", "anilist", "tmdb"),
    "book": ("openlibrary", "googlebooks"),
    "audiobook": ("openlibrary", "googlebooks"),
    "artist": ("musicbrainz",),
    "album": ("musicbrainz",),
    "song": ("musicbrainz",),
}
WORLD_ART_FORMATS: dict[str, set[str]] = {
    "movie": {"MOVIE"},
    "TV": {"TV", "TV_SHORT"},
    "OVA": {"OVA"},
    "Web": {"ONA"},
    "TV special": {"SPECIAL"},
    "музыкальное видео": {"MUSIC"},
    "рекламный ролик": {"MUSIC"},
}
REFRESH_REQUEST_DELAY = 1.5
PROVIDER_FAILURE_COOLDOWN = 300.0
MAX_REFRESH_LIMIT = 200
_PROVIDER_FAILURE_TOKENS = ("сетевая ошибка", "таймаут", "http 5", "http 429", "превышен лимит")

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _is_provider_failure(message: str) -> bool:
    lowered = message.lower()
    return any(token in lowered for token in _PROVIDER_FAILURE_TOKENS)


async def _notify_progress(
    callback: ProgressCallback | None,
    result: dict[str, Any],
) -> None:
    if callback is not None:
        await callback(dict(result))


@dataclass(frozen=True)
class _CandidateMatch:
    provider: str
    candidate: ProviderCandidate
    score: float
    query: str
    strategy: str = "strict"


def _has_cyrillic(value: str) -> bool:
    return bool(re.search(r"[а-яё]", value, re.I))


def _providers_for_template(template: str, settings: Settings) -> list[str]:
    names = list(REFRESH_TEMPLATE_PROVIDERS.get(template, ()))
    return [name for name in dict.fromkeys(names) if provider_configured(name, settings)]


def _provider_order(
    template: str,
    category_slug: str,
    title: str,
    settings: Settings,
) -> list[str]:
    providers = _providers_for_template(template, settings)
    if category_slug not in {"anime-film", "anime-series", "anime-season", "clip"}:
        return [name for name in providers if name != "anilist"]
    if "anilist" in providers and not _has_cyrillic(title):
        return ["anilist", *[name for name in providers if name != "anilist"]]
    return providers


def _eligible_templates(settings: Settings, scope: str | None = None) -> list[str]:
    templates = sorted(
        template for template in REFRESH_TEMPLATE_PROVIDERS if _providers_for_template(template, settings)
    )
    if scope == "tags":
        return [template for template in templates if template in REFRESH_TAGS_TEMPLATES]
    return templates


def _clean_search_query(title: str) -> str:
    text = title.replace("\xa0", " ")
    text = re.sub(r"\s*\[[^\]]+\]\s*$", "", text)
    text = re.sub(
        r"\s*\([^)]*(?:фильм|спэшл|ova|ona|tv|web|клип|компиляц|сезон|часть)[^)]*\)\s*$", "", text, flags=re.I
    )
    text = re.sub(r"\s*\(\d{4}\)\s*$", "", text)
    text = re.sub(r"\s+(?:OVA|ONA|TV|Web)\s*$", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return text or title.strip()


def _expected_formats(meta: Any) -> set[str]:
    if not isinstance(meta, dict):
        return set()
    world_art_type = str(meta.get("world_art_type") or "").strip()
    return set(WORLD_ART_FORMATS.get(world_art_type, set()))


def _candidate_title_variants(candidate: ProviderCandidate) -> list[str]:
    variants: list[str] = [candidate.title]
    if candidate.subtitle:
        variants.append(candidate.subtitle)
    raw = candidate.raw if isinstance(candidate.raw, dict) else {}
    raw_variants = raw.get("title_variants")
    if isinstance(raw_variants, list):
        variants.extend(str(value) for value in raw_variants if isinstance(value, str))
    return [value for value in dict.fromkeys(variants) if value]


def _candidate_title_similarity(query: str, candidate: ProviderCandidate) -> float:
    norm_query = normalize_title(query)
    if not norm_query:
        return 0.0
    best = 0.0
    for value in _candidate_title_variants(candidate):
        norm_candidate = normalize_title(value)
        if not norm_candidate:
            continue
        if norm_candidate == norm_query:
            return 1.0
        best = max(best, SequenceMatcher(None, norm_query, norm_candidate).ratio())
    return best


def _template_compatible(target_template: str, candidate: ProviderCandidate) -> bool:
    candidate_template = candidate.template
    if candidate.provider == "anilist" and target_template in {"movie", "series"}:
        return candidate_template in {"movie", "series"}
    if target_template in {"movie", "series"}:
        return candidate_template == target_template
    if target_template == "season":
        return candidate_template in {None, "season"}
    if target_template == "clip":
        return candidate_template in {"clip", "movie", "series"}
    if target_template == "book":
        return candidate_template == "book"
    if target_template == "audiobook":
        return candidate_template in {"book", "audiobook"}
    if target_template in {"artist", "album", "song", "franchise", "episode"}:
        return candidate_template in {None, target_template}
    return True


def _score_candidate(
    query: str,
    entity_year: int | None,
    target_template: str,
    candidate: ProviderCandidate,
    expected_formats: set[str],
) -> float | None:
    if not _template_compatible(target_template, candidate):
        return None
    similarity = _candidate_title_similarity(query, candidate)
    if similarity < 0.72:
        return None
    year_bonus = 0.0
    if entity_year is not None and candidate.year is not None:
        diff = abs(entity_year - candidate.year)
        if diff > 1:
            return None
        if diff == 1:
            if similarity < 0.90:
                return None
            year_bonus = 0.02
        else:
            year_bonus = 0.12
    elif (entity_year is not None or candidate.year is not None) and similarity < 0.90:
        return None
    score = similarity + year_bonus
    if expected_formats and candidate.provider == "anilist":
        raw = candidate.raw if isinstance(candidate.raw, dict) else {}
        fmt = str(raw.get("anilist_format") or "").upper()
        if fmt:
            score += 0.05 if fmt in expected_formats else -0.02
    return score if score >= 0.80 else None


def _dominant_popularity(top: ProviderCandidate, second: ProviderCandidate) -> bool:
    top_pop = float(top.score or 0.0)
    second_pop = float(second.score or 0.0)
    return top_pop > 0 and second_pop > 0 and top_pop >= max(second_pop * 2.0, second_pop + 10.0)


def _meta_list_present(key: str) -> Any:
    value = Entity.meta[key]
    return case(
        (func.jsonb_typeof(value) == "array", func.jsonb_array_length(value) > 0),
        else_=False,
    )


def _base_conditions(scope: str, eligible_templates: list[str]) -> list[Any]:
    conditions: list[Any] = [Category.template.in_(eligible_templates)]
    if scope == "posters":
        conditions.append(
            ~exists(
                select(MediaAsset.id).where(
                    MediaAsset.entity_id == Entity.id,
                    MediaAsset.role == "poster",
                )
            )
        )
    elif scope == "relations":
        conditions.append(
            ~exists(
                select(EntityRelation.id).where(
                    or_(
                        EntityRelation.from_entity_id == Entity.id,
                        EntityRelation.to_entity_id == Entity.id,
                    )
                )
            )
        )
    else:
        conditions.append(
            or_(
                ~_meta_list_present("genres"),
                and_(
                    Category.template.in_(REFRESH_TAGS_KEYWORD_TEMPLATES),
                    ~_meta_list_present("keywords"),
                ),
            )
        )
    return conditions


def _attempt_condition(scope: str) -> Any:
    return ~exists(
        select(EnrichmentAttempt.entity_id).where(
            EnrichmentAttempt.entity_id == Entity.id,
            EnrichmentAttempt.scope == scope,
            EnrichmentAttempt.status.in_(("matched", "unmatched", "ambiguous")),
        )
    )


async def _count_missing(
    session: AsyncSession,
    scope: str,
    eligible_templates: list[str],
    *,
    exclude_attempted: bool,
) -> int:
    if not eligible_templates:
        return 0
    conditions = _base_conditions(scope, eligible_templates)
    if exclude_attempted:
        conditions.append(_attempt_condition(scope))
    value = await session.scalar(
        select(func.count(Entity.id)).join(Category, Category.id == Entity.category_id).where(*conditions)
    )
    return int(value or 0)


async def refresh_missing_stats(session: AsyncSession, settings: Settings) -> dict[str, int]:
    result: dict[str, int] = {}
    for scope in REFRESH_SCOPES:
        eligible = _eligible_templates(settings, scope)
        result[f"{scope}_missing"] = await _count_missing(session, scope, eligible, exclude_attempted=False)
        result[f"{scope}_pending"] = await _count_missing(session, scope, eligible, exclude_attempted=True)
    return result


async def _record_attempt(
    session: AsyncSession,
    entity_id: int,
    scope: str,
    status: str,
    *,
    provider: str | None = None,
    external_id: str | None = None,
    message: str | None = None,
) -> None:
    stmt = pg_insert(EnrichmentAttempt).values(
        entity_id=entity_id,
        scope=scope,
        status=status,
        provider=provider,
        external_id=external_id,
        message=message,
        attempted_at=func.now(),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["entity_id", "scope"],
        set_={
            "status": status,
            "provider": provider,
            "external_id": external_id,
            "message": message,
            "attempted_at": func.now(),
        },
    )
    await session.execute(stmt)
    await session.commit()


async def _owned_by_other(
    session: AsyncSession,
    provider_name: str,
    external_id: str,
    entity_id: int,
) -> int | None:
    owner = await session.scalar(
        select(ExternalId.entity_id).where(
            ExternalId.provider == provider_name,
            ExternalId.external_id == external_id,
        )
    )
    if owner is not None and int(owner) != entity_id:
        return int(owner)
    return None


def _provider_error_message(provider_name: str, exc: ProviderError) -> str:
    message = str(exc).strip() or type(exc).__name__
    if message.casefold().startswith(f"{provider_name}:".casefold()):
        return message
    return f"{provider_name}: {message}"


async def _find_provider_match(
    session: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    entity_id: int,
    title: str,
    year: int | None,
    target_template: str,
    expected_formats: set[str],
    providers: list[str],
    provider_skip: dict[str, tuple[str, float]],
) -> tuple[_CandidateMatch | None, str, str]:
    query = _clean_search_query(title)
    errors: list[str] = []
    ambiguous: list[tuple[float, ProviderCandidate, str]] = []
    best_rejected: list[tuple[float, ProviderCandidate, str]] = []
    for provider_name in providers:
        skipped = provider_skip.get(provider_name)
        if skipped is not None:
            cached_message, retry_at = skipped
            if _monotonic() < retry_at:
                errors.append(cached_message)
                continue
            provider_skip.pop(provider_name, None)
        provider = build_provider(provider_name, settings, client)
        try:
            candidates = await provider.search(query, template=target_template, limit=10)
        except ProviderError as exc:
            message = _provider_error_message(provider_name, exc)
            errors.append(message)
            if _is_provider_failure(message):
                provider_skip[provider_name] = (message, _monotonic() + PROVIDER_FAILURE_COOLDOWN)
            continue
        compatible: list[ProviderCandidate] = []
        scored: list[tuple[float, ProviderCandidate]] = []
        exact_year: list[ProviderCandidate] = []
        for candidate in candidates:
            if not _template_compatible(target_template, candidate):
                continue
            compatible.append(candidate)
            score = _score_candidate(query, year, target_template, candidate, expected_formats)
            if score is not None:
                scored.append((score, candidate))
            if year is not None and candidate.year == year:
                exact_year.append(candidate)
        for candidate in compatible:
            similarity = _candidate_title_similarity(query, candidate)
            best_rejected.append((similarity, candidate, provider_name))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        if scored:
            top_score, top = scored[0]
            if (
                len(scored) > 1
                and top_score - scored[1][0] < 0.06
                and not _dominant_popularity(top, scored[1][1])
            ):
                ambiguous.append((top_score, top, provider_name))
                continue
            owner = await _owned_by_other(session, provider_name, top.external_id, entity_id)
            if owner is not None:
                errors.append(
                    f"{provider_name}:{top.external_id} уже привязан к сущности #{owner} "
                    f"(«{top.title}», {top.year})"
                )
                continue
            return _CandidateMatch(provider_name, top, top_score, query, "strict"), "matched", ""
        if len(exact_year) == 1:
            top = exact_year[0]
            owner = await _owned_by_other(session, provider_name, top.external_id, entity_id)
            if owner is not None:
                errors.append(
                    f"{provider_name}:{top.external_id} уже привязан к сущности #{owner} "
                    f"(«{top.title}», {top.year})"
                )
                continue
            return _CandidateMatch(provider_name, top, 0.80, query, "exact_year"), "matched", ""
        if len(exact_year) > 1:
            exact_year.sort(key=lambda candidate: candidate.score or 0.0, reverse=True)
            ambiguous.append((0.80, exact_year[0], provider_name))
            continue
    if ambiguous:
        score, top, provider_name = max(ambiguous, key=lambda item: item[0])
        message = (
            f"Неоднозначное совпадение у {provider_name}: «{top.title}» ({top.year}, "
            f"{top.external_id}); уточните вручную"
        )
        return None, "ambiguous", message
    if errors:
        message = "; ".join(dict.fromkeys(errors))
        if best_rejected:
            best_rejected.sort(key=lambda item: item[0], reverse=True)
            sim, top, provider_name = best_rejected[0]
            message += f"; ближайший кандидат {provider_name}: «{top.title}» ({top.year}, сходство {sim:.2f})"
        return None, "error", message
    if best_rejected:
        best_rejected.sort(key=lambda item: item[0], reverse=True)
        sim, top, provider_name = best_rejected[0]
        message = (
            f"Надёжное совпадение не найдено; ближайший кандидат {provider_name}: "
            f"«{top.title}» ({top.year}, сходство {sim:.2f})"
        )
    else:
        message = f"Провайдеры не вернули кандидатов по запросу «{query}»"
    return None, "unmatched", message


async def refresh_missing(
    session: AsyncSession,
    settings: Settings,
    *,
    scope: str = "posters",
    limit: int = 25,
    retry_failed: bool = False,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    if scope not in REFRESH_SCOPES:
        raise DomainError(f"Неизвестная область обновления: {scope}")
    batch_limit = max(1, min(int(limit), MAX_REFRESH_LIMIT))
    eligible = _eligible_templates(settings, scope)
    if not eligible:
        raise DomainError("Нет настроенных провайдеров для обновления недостающих данных")

    conditions = _base_conditions(scope, eligible)
    if not retry_failed:
        conditions.append(_attempt_condition(scope))
    total_before = await _count_missing(session, scope, eligible, exclude_attempted=not retry_failed)
    order_terms: list[Any] = [Entity.id]
    if not retry_failed:
        has_attempt = exists(
            select(EnrichmentAttempt.entity_id).where(
                EnrichmentAttempt.entity_id == Entity.id,
                EnrichmentAttempt.scope == scope,
            )
        )
        order_terms = [case((has_attempt, 1), else_=0), Entity.id]
    rows = (
        await session.execute(
            select(
                Entity.id,
                Entity.title,
                Entity.year,
                Entity.meta,
                Category.template,
                Category.slug,
            )
            .join(Category, Category.id == Entity.category_id)
            .where(*conditions)
            .order_by(*order_terms)
            .limit(batch_limit)
        )
    ).all()
    entity_ids = [int(row.id) for row in rows]
    external_ids_by_entity: dict[int, dict[str, str]] = {}
    poster_entity_ids: set[int] = set()
    if entity_ids:
        ext_rows = (
            await session.scalars(select(ExternalId).where(ExternalId.entity_id.in_(entity_ids)))
        ).all()
        for ext in ext_rows:
            external_ids_by_entity.setdefault(ext.entity_id, {})[ext.provider] = ext.external_id
        poster_entity_ids = set(
            (
                await session.scalars(
                    select(MediaAsset.entity_id).where(
                        MediaAsset.entity_id.in_(entity_ids),
                        MediaAsset.role == "poster",
                    )
                )
            ).all()
        )

    result: dict[str, Any] = {
        "scope": scope,
        "total": total_before,
        "processed": 0,
        "succeeded": 0,
        "failed": 0,
        "posters_stored": 0,
        "tags_updated": 0,
        "relations_created": 0,
        "relations_existing": 0,
        "related_entities_created": 0,
        "unmatched": 0,
        "ambiguous": 0,
        "errors": 0,
        "items": [],
    }
    if not rows:
        result["remaining"] = await _count_missing(
            session, scope, eligible, exclude_attempted=not retry_failed
        )
        return result
    await _notify_progress(progress_callback, result)

    provider_skip: dict[str, tuple[str, float]] = {}
    async with make_http_client(settings) as client:
        for index, row in enumerate(rows):
            entity_id = int(row.id)
            title = str(row.title)
            year = int(row.year) if row.year is not None else None
            target_template = str(row.template)
            category_slug = str(row.slug)
            expected_formats = _expected_formats(row.meta)
            providers = _provider_order(target_template, category_slug, title, settings)
            item_result: dict[str, Any] = {
                "entity_id": entity_id,
                "title": title,
                "year": year,
                "category_slug": category_slug,
                "category_template": target_template,
                "status": "failed",
                "provider": None,
                "external_id": None,
                "match_strategy": None,
                "candidate_title": None,
                "candidate_year": None,
                "score": None,
                "poster_stored": False,
                "tags_updated": False,
                "relations_created": 0,
                "related_entities_created": 0,
                "message": None,
            }
            match: _CandidateMatch | None = None
            status = "error"
            message = ""
            existing_ext = external_ids_by_entity.get(entity_id, {})
            for provider_name in providers:
                external_id = existing_ext.get(provider_name)
                if not external_id:
                    continue
                skipped = provider_skip.get(provider_name)
                if skipped is not None and _monotonic() < skipped[1]:
                    continue
                provider_skip.pop(provider_name, None)
                match = _CandidateMatch(
                    provider=provider_name,
                    candidate=ProviderCandidate(
                        provider=provider_name,
                        external_id=external_id,
                        title=title,
                        year=year,
                        template=target_template,
                    ),
                    score=1.0,
                    query=title,
                    strategy="external_id",
                )
                status = "matched"
                break
            if match is None:
                match, status, message = await _find_provider_match(
                    session,
                    settings,
                    client,
                    entity_id=entity_id,
                    title=title,
                    year=year,
                    target_template=target_template,
                    expected_formats=expected_formats,
                    providers=providers,
                    provider_skip=provider_skip,
                )
            result["processed"] += 1
            if match is None:
                await _record_attempt(
                    session,
                    entity_id,
                    scope,
                    status,
                    message=message,
                )
                item_result["status"] = status
                item_result["message"] = message
                if status == "unmatched":
                    result["unmatched"] += 1
                elif status == "ambiguous":
                    result["ambiguous"] += 1
                else:
                    result["errors"] += 1
                result["failed"] += 1
                result["items"].append(item_result)
                await _notify_progress(progress_callback, result)
                if index + 1 < len(rows):
                    await asyncio.sleep(REFRESH_REQUEST_DELAY)
                continue

            item_result["provider"] = match.provider
            item_result["external_id"] = match.candidate.external_id
            item_result["match_strategy"] = match.strategy
            item_result["candidate_title"] = match.candidate.title
            item_result["candidate_year"] = match.candidate.year
            item_result["score"] = round(match.score, 3)
            try:
                _, report = await apply_provider_item(
                    session,
                    settings,
                    provider_name=match.provider,
                    external_id=match.candidate.external_id,
                    entity_id=entity_id,
                    mode="fill_empty",
                    download_media=True,
                    client=client,
                    commit=True,
                )
                poster_stored = bool(
                    entity_id not in poster_entity_ids
                    and (report.get("media_action") == "stored" or report.get("media_path"))
                )
                updated_fields = report.get("updated_fields") or []
                tags_updated = any(str(field) in {"meta.genres", "meta.keywords"} for field in updated_fields)
                relations_created = int(report.get("relations_created") or 0)
                relations_existing = int(report.get("relations_existing") or 0)
                related_created = int(report.get("related_entities_created") or 0)
                await _record_attempt(
                    session,
                    entity_id,
                    scope,
                    "matched",
                    provider=match.provider,
                    external_id=match.candidate.external_id,
                    message=None,
                )
                item_result["status"] = "matched"
                item_result["poster_stored"] = poster_stored
                item_result["tags_updated"] = tags_updated
                item_result["relations_created"] = relations_created
                item_result["related_entities_created"] = related_created
                if report.get("warnings"):
                    item_result["message"] = "; ".join(str(w) for w in report["warnings"][:5])
                result["succeeded"] += 1
                result["posters_stored"] += 1 if poster_stored else 0
                result["tags_updated"] += 1 if tags_updated else 0
                result["relations_created"] += relations_created
                result["relations_existing"] += relations_existing
                result["related_entities_created"] += related_created
            except Exception as exc:
                await session.rollback()
                detail = exc.detail if isinstance(exc, DomainError) else str(exc)
                if _is_provider_failure(detail):
                    provider_skip[match.provider] = (
                        detail,
                        _monotonic() + PROVIDER_FAILURE_COOLDOWN,
                    )
                await _record_attempt(
                    session,
                    entity_id,
                    scope,
                    "error",
                    provider=match.provider,
                    external_id=match.candidate.external_id,
                    message=detail[:1000],
                )
                item_result["status"] = "error"
                item_result["message"] = detail
                result["errors"] += 1
                result["failed"] += 1
            result["items"].append(item_result)
            await _notify_progress(progress_callback, result)
            if index + 1 < len(rows):
                await asyncio.sleep(REFRESH_REQUEST_DELAY)

    result["remaining"] = await _count_missing(session, scope, eligible, exclude_attempted=not retry_failed)
    return result


def provider_templates_ready(settings: Settings, scope: str | None = None) -> list[str]:
    return _eligible_templates(settings, scope)
