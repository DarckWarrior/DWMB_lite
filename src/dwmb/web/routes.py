from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import UTC, date, datetime, time
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload
from starlette.datastructures import UploadFile

from dwmb.config import PACKAGE_DIR, Settings, get_settings
from dwmb.db.models import Category, Entity, EntityRelation, Job, MediaAsset, RelationType
from dwmb.db.session import get_db
from dwmb.domain import (
    FIELD_LABELS,
    SEARCH_GROUPS,
    SECTION_LABELS,
    SECTIONS,
    TEMPLATE_CODES,
    TEMPLATE_FIELDS,
    TEMPLATE_LABELS,
    TEMPLATES,
    validate_relation_templates,
)
from dwmb.providers import (
    ARTIST_MEMBER_PROVIDERS,
    ARTIST_RELEASE_PROVIDERS,
    PROVIDER_INFO,
    ProviderError,
    provider_configured,
    providers_for_template,
)
from dwmb.schemas import (
    ApplyMode,
    CategoryCreate,
    EntityCreate,
    EntityUpdate,
    ExternalIdInput,
    ImportBatchRequest,
    ListCreate,
    ListItemUpdate,
    ListUpdate,
    ProviderApplyRequest,
    ProviderSearchRequest,
    RelationCreate,
    RelationTypeCreate,
    RelationTypeUpdate,
    RelationUpdate,
    ResolveImportRequest,
    ReviewCreate,
    TitleInput,
)
from dwmb.services import collections as collections_service
from dwmb.services import covers as covers_service
from dwmb.services import database as database_service
from dwmb.services import enrichment
from dwmb.services import enrichment_review as review_service
from dwmb.services import entities as entity_service
from dwmb.services import jobs as jobs_service
from dwmb.services import lists as lists_service
from dwmb.services import media as media_service
from dwmb.services import posters as posters_service
from dwmb.services import refresh as refresh_service
from dwmb.services import relation_types as relation_types_service
from dwmb.services import rescan as rescan_service
from dwmb.services import search as search_service
from dwmb.services.errors import DomainError, DuplicateEntityError, NotFoundError, ValidationError
from dwmb.services.import_reference import ProviderReference, parse_provider_reference
from dwmb.services.stats import get_stats

router = APIRouter(include_in_schema=False)

templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))


# ---------- Вспомогательные функции представления ----------


def _format_value(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, list | tuple):
        return ", ".join(str(v) for v in value if v not in (None, ""))
    if isinstance(value, dict):
        return "; ".join(f"{FIELD_LABELS.get(str(k), str(k))}: {_format_value(v)}" for k, v in value.items())
    if isinstance(value, bool):
        return "да" if value else "нет"
    return str(value)


def _format_duration(seconds: Any) -> str:
    if seconds in (None, ""):
        return ""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _format_datetime(value: datetime | None) -> str:
    if value is None:
        return ""
    try:
        return value.astimezone(ZoneInfo(get_settings().tz)).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return value.strftime("%d.%m.%Y %H:%M")


def _format_date(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    return str(value)


def _capitalize_label(value: Any) -> str:
    text = str(value or "")
    return text[:1].upper() + text[1:] if text else text


templates.env.filters["fmt_dt"] = _format_datetime
templates.env.filters["fmt_date"] = _format_date
templates.env.filters["fmt_duration"] = _format_duration
templates.env.filters["fmt_value"] = _format_value
templates.env.filters["cap"] = _capitalize_label


def _asset_url(path: str) -> str:
    file_path = PACKAGE_DIR / "static" / path
    try:
        version = file_path.stat().st_mtime_ns
    except OSError:
        version = 0
    return f"/static/{path}?v={version}"


templates.env.globals.update(
    SECTIONS=SECTIONS,
    SECTION_LABELS=SECTION_LABELS,
    TEMPLATES=TEMPLATES,
    TEMPLATE_LABELS=TEMPLATE_LABELS,
    TEMPLATE_FIELDS=TEMPLATE_FIELDS,
    FIELD_LABELS=FIELD_LABELS,
    today_iso=lambda: date.today().isoformat(),
    asset_url=_asset_url,
)


def _render(request: Request, template: str, context: dict[str, Any], status_code: int = 200) -> HTMLResponse:
    full_context = {
        "request": request,
        "notice": request.query_params.get("notice"),
        "error": request.query_params.get("error"),
        **context,
    }
    return templates.TemplateResponse(
        request=request, name=template, context=full_context, status_code=status_code
    )


def _page_url(
    path: str,
    *,
    notice: str | None = None,
    error: str | None = None,
) -> str:
    params: dict[str, str] = {}
    if notice:
        params["notice"] = notice
    if error:
        params["error"] = error
    if not params:
        return path
    separator = "&" if "?" in path else "?"
    return f"{path}{separator}{urlencode(params)}"


def _redirect(
    path: str,
    *,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 303,
) -> RedirectResponse:
    return RedirectResponse(_page_url(path, notice=notice, error=error), status_code=status_code)


def _safe_next(value: Any, default: str) -> str:
    if isinstance(value, str) and value.startswith("/") and not value.startswith("//"):
        return value
    return default


def _clean_next(value: str) -> str:
    """Убирает notice/error из next-ссылки, сохраняя сортировку и выборки."""
    parsed = urlsplit(value)
    if not parsed.query:
        return value
    pairs = [
        (key, item)
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in {"notice", "error"}
    ]
    query = urlencode(pairs, doseq=True)
    return urlunsplit(("", "", parsed.path or "/", query, parsed.fragment))


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


JOB_TYPE_LABELS: dict[str, str] = {
    "enrich_batch": "Обогащение из провайдеров",
    "import_batch": "Пакетный импорт",
    "load_seasons": "Загрузка сезонов",
    "load_episodes": "Загрузка эпизодов",
    "load_members": "Загрузка состава группы",
    "reindex": "Переиндексация поиска",
    "reload_posters": "Докачка постеров",
    "refresh_missing": "Поиск недостающих данных у провайдеров",
    "check_collections": "Проверка связей с коллекциями",
}


def _job_status_context(job: Job) -> dict[str, Any]:
    links: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    result = job.result or {}
    for key in ("items", "reports"):
        for item in result.get(key) or []:
            if not isinstance(item, dict):
                continue
            entity_id = item.get("entity_id")
            if not isinstance(entity_id, int) or entity_id in seen_ids:
                continue
            seen_ids.add(entity_id)
            links.append(
                {
                    "id": entity_id,
                    "title": item.get("title") or f"#{entity_id}",
                    "action": item.get("action"),
                }
            )
    return {
        "job": job,
        "job_type_label": JOB_TYPE_LABELS.get(job.type, job.type),
        "job_links": links[:30],
        "job_links_total": len(links),
        "poll_job": job.status in {"queued", "running"},
    }


def _parse_import_selection(values: list[str]) -> list[dict[str, Any]]:
    """Разбирает значения чекбоксов ``провайдер|external_id|шаблон|category_id``."""
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw in values:
        parts = str(raw).split("|")
        if len(parts) < 2:
            continue
        provider = parts[0].strip()
        external_id = parts[1].strip()
        if not provider or not external_id or (provider, external_id) in seen:
            continue
        seen.add((provider, external_id))
        item: dict[str, Any] = {"provider": provider, "external_id": external_id}
        template = parts[2].strip() if len(parts) > 2 else ""
        if template:
            item["template"] = template
        category_id = _to_int(parts[3]) if len(parts) > 3 else None
        if category_id is not None:
            item["category_id"] = category_id
        items.append(item)
    return items


def _form_text(form: Any, key: str, default: str = "") -> str:
    value = form.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_apply_mode(value: str) -> ApplyMode:
    if value == "replace":
        return "replace"
    if value == "overwrite":
        return "overwrite"
    return "fill_empty"


def _parse_entity_ref(raw: str) -> int:
    raw = raw.strip()
    match = re.search(r"#(\d+)\s*$", raw)
    if match:
        return int(match.group(1))
    if raw.isdigit():
        return int(raw)
    raise ValidationError("Выберите сущность из подсказок списка или укажите её #ID")


def _looks_like_provider_reference(value: str) -> bool:
    text = (value or "").strip()
    if not text:
        return False
    lowered = text.casefold()
    if "://" in lowered:
        return True
    if any(
        host in lowered
        for host in (
            "themoviedb.org/",
            "anilist.co/",
            "openlibrary.org/",
            "musicbrainz.org/",
            "books.google.",
            "music.apple.com/",
            "itunes.apple.com/",
        )
    ):
        return True
    if re.match(
        r"^(?:tmdb|anilist|openlibrary|googlebooks|musicbrainz|itunes)\s*[:\s]",
        lowered,
    ):
        return True
    return bool(re.match(r"^(?:movie|tv|collection|season|anilist|clip):", lowered))


async def _resolve_entity_by_ref(session: AsyncSession, raw: str) -> Any:
    text = raw.strip()
    if not text:
        raise ValidationError("Укажите сущность: #ID или название")
    match = re.search(r"#(\d+)\s*$", text)
    if match:
        return await entity_service.get_entity(session, int(match.group(1)))
    if text.isdigit():
        return await entity_service.get_entity(session, int(text))
    exact_rows = (
        await session.execute(
            select(Entity.id, Entity.title)
            .where(func.lower(Entity.title) == text.casefold())
            .order_by(Entity.id)
            .limit(5)
        )
    ).all()
    if len(exact_rows) == 1:
        return await entity_service.get_entity(session, int(exact_rows[0].id))
    if len(exact_rows) > 1:
        raise ValidationError("Найдено несколько сущностей с таким названием — укажите #ID")
    like_rows = (
        await session.execute(
            select(Entity.id, Entity.title)
            .where(Entity.title.ilike(f"%{text}%"))
            .order_by(Entity.id)
            .limit(10)
        )
    ).all()
    if len(like_rows) == 1:
        return await entity_service.get_entity(session, int(like_rows[0].id))
    if len(like_rows) > 1:
        raise ValidationError("Найдено несколько сущностей — уточните название или укажите #ID")
    raise ValidationError("Сущность не найдена — укажите #ID или название")


def _parse_date_field(form: Any, key: str) -> date | None:
    raw = _form_text(form, key)
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(f"Некорректная дата: {raw}") from exc


def _parse_datetime_field(raw: str) -> datetime | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        if len(raw) == 10:
            return datetime.combine(date.fromisoformat(raw), time.min, tzinfo=UTC)
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(f"Некорректная дата/время: {raw}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _parse_titles(raw: str) -> list[TitleInput]:
    result: list[TitleInput] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        language: str | None = None
        if "|" in line:
            line, lang_part = line.split("|", 1)
            language = lang_part.strip() or None
            line = line.strip()
        if line:
            result.append(TitleInput(title=line, language_code=language, title_type="alternative"))
    return result


def _parse_external_ids(raw: str) -> list[ExternalIdInput]:
    result: list[ExternalIdInput] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        url: str | None = None
        if "|" in line:
            line, url_part = line.split("|", 1)
            url = url_part.strip() or None
            line = line.strip()
        if ":" not in line:
            raise ValidationError(f"Внешний ID должен быть в формате «провайдер:идентификатор»: {line}")
        provider, external_id = line.split(":", 1)
        if not provider.strip() or not external_id.strip():
            raise ValidationError(f"Внешний ID должен быть в формате «провайдер:идентификатор»: {line}")
        result.append(ExternalIdInput(provider=provider.strip(), external_id=external_id.strip(), url=url))
    return result


def _parse_meta(form: Any, template: str, base_extra: dict[str, Any] | None = None) -> dict[str, Any]:
    meta: dict[str, Any] = dict(base_extra or {})
    for field in TEMPLATE_FIELDS.get(template, ()):
        raw = _form_text(form, f"meta__{field.key}")
        if not raw:
            continue
        if field.kind == "list":
            values = [part.strip() for part in re.split(r"[,;\n]", raw) if part.strip()]
            if values:
                meta[field.key] = list(dict.fromkeys(values))
        elif field.kind == "number":
            try:
                meta[field.key] = int(raw)
            except ValueError as exc:
                raise ValidationError(f"Поле «{field.label}» должно быть числом") from exc
        else:
            meta[field.key] = raw
    raw_extra = _form_text(form, "meta_extra")
    if raw_extra:
        try:
            parsed = json.loads(raw_extra)
        except json.JSONDecodeError as exc:
            raise ValidationError("Дополнительные поля: некорректный JSON") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("Дополнительные поля должны быть JSON-объектом (в фигурных скобках)")
        meta.update(parsed)
    return meta


def _meta_values_from_form(form: Any, template: str) -> dict[str, str]:
    return {field.key: _form_text(form, f"meta__{field.key}") for field in TEMPLATE_FIELDS.get(template, ())}


def _meta_values_from_entity(meta: dict[str, Any], template: str) -> tuple[dict[str, str], str]:
    values: dict[str, str] = {}
    field_keys: set[str] = set()
    for field in TEMPLATE_FIELDS.get(template, ()):
        field_keys.add(field.key)
        value = meta.get(field.key)
        if value in (None, "", []):
            values[field.key] = ""
        elif field.kind == "list":
            values[field.key] = (
                ", ".join(str(item) for item in value) if isinstance(value, list) else str(value)
            )
        else:
            values[field.key] = str(value)
    extra = {key: value for key, value in meta.items() if key not in field_keys}
    extra_text = json.dumps(extra, ensure_ascii=False, indent=2) if extra else ""
    return values, extra_text


def _parse_entity_ref_value(form: Any, key: str) -> int:
    return _parse_entity_ref(_form_text(form, key))


def _parse_relation_attributes(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError("Метаданные связи: некорректный JSON") from exc
    if not isinstance(parsed, dict):
        raise ValidationError("Метаданные связи должны быть JSON-объектом")
    return parsed


def _parse_relation_position(raw: str) -> int | None:
    if not raw:
        return None
    position = _to_int(raw)
    if position is None:
        raise ValidationError("Позиция должна быть целым числом")
    return position


def _page_links(path: str, base_query: str, page: int, pages: int) -> list[dict[str, Any]]:
    if pages <= 1:
        return []
    numbers: list[int | None] = []
    window = sorted({1, pages, page, page - 1, page + 1, page - 2, page + 2})
    visible = [n for n in window if 1 <= n <= pages]
    previous: int | None = None
    for number in visible:
        if previous is not None and number - previous > 1:
            numbers.append(None)
        numbers.append(number)
        previous = number

    def url_for(number: int) -> str:
        query = f"{base_query}&page={number}" if base_query else f"page={number}"
        return f"{path}?{query}"

    return [
        {
            "number": number,
            "url": url_for(number) if number is not None else None,
            "current": number == page,
        }
        for number in numbers
    ]


async def _entity_options(session: AsyncSession, limit: int = 400) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(Entity.id, Entity.title, Entity.year)
            .order_by(func.lower(Entity.title), Entity.id)
            .limit(limit)
        )
    ).all()
    options: list[dict[str, Any]] = []
    for entity_id, title, year in rows:
        suffix = f" ({year})" if year else ""
        options.append({"id": int(entity_id), "label": f"{title}{suffix} — #{entity_id}"})
    return options


async def _valid_relation_choices(session: AsyncSession, from_template: str) -> list[dict[str, str]]:
    definitions = await relation_types_service.get_relation_type_map(session)
    result: list[dict[str, str]] = []
    ordered = sorted(definitions.values(), key=lambda item: (item.sort_order, item.forward_label))
    for definition in ordered:
        if any(
            validate_relation_templates(definition.code, from_template, to, definitions)
            for to in TEMPLATE_CODES
        ):
            result.append({"code": definition.code, "label": definition.forward_label})
    return result


def _relation_extra(attrs: dict[str, Any]) -> str:
    parts: list[str] = []
    if attrs.get("character"):
        parts.append(f"роль: {attrs['character']}")
    else:
        roles = attrs.get("roles")
        if isinstance(roles, list | tuple):
            roles_text = ", ".join(str(role) for role in roles if str(role).strip())
        else:
            roles_text = str(attrs.get("role") or "").strip()
        if roles_text:
            parts.append(f"роль: {roles_text}")
    begin = str(attrs.get("begin") or "").strip()
    end = str(attrs.get("end") or "").strip()
    if begin or end:
        parts.append(f"{begin or '?'}–{end or 'н. в.'}")
    return "; ".join(parts)


def _rel_dict(rel: Any) -> dict[str, Any]:
    attrs = dict(rel.attributes or {})
    return {
        "id": rel.id,
        "relation_type": rel.relation_type,
        "label": rel.label,
        "direction": rel.direction,
        "position": rel.position,
        "watch_position": getattr(rel, "watch_position", None),
        "attributes": attrs,
        "attributes_json": json.dumps(attrs, ensure_ascii=False) if attrs else "",
        "entity": rel.entity,
        "extra": _relation_extra(attrs),
    }


def _is_consumed_edge(template: str, direction: str, relation_type: str, neighbor_template: str) -> bool:
    """Связи, которые показываются в специализированных блоках карточки, а не в общем списке."""
    if template in {"series", "franchise", "album"}:
        return relation_type == "contains" and direction == "out"
    if template == "season":
        if relation_type == "contains" and direction == "out":
            return True
        if relation_type == "contains" and direction == "in" and neighbor_template == "series":
            return True
    if template == "artist":
        if relation_type == "performed_by" and direction == "in" and neighbor_template == "album":
            return True
        if relation_type == "member_of" and direction == "out" and neighbor_template == "person":
            return True
    if template == "audiobook":
        return relation_type == "variant_of" and direction == "out"
    return False


def _is_consumed_relation(template: str, rel: Any) -> bool:
    return _is_consumed_edge(template, rel.direction, rel.relation_type, rel.entity.template)


def _relation_groups_from_relations(
    template: str, relations: list[Any], definitions: dict[str, Any]
) -> list[dict[str, Any]]:
    groups_map: dict[tuple[str, str], dict[str, Any]] = {}
    for rel in relations:
        if _is_consumed_relation(template, rel):
            continue
        group_key = (rel.direction, rel.relation_type)
        if group_key not in groups_map:
            definition = definitions.get(rel.relation_type)
            if definition is None:
                label = rel.label
                sort_order = 100
            else:
                label = definition.forward_label if rel.direction == "out" else definition.reverse_label
                sort_order = definition.sort_order
            groups_map[group_key] = {
                "key": f"{rel.direction}:{rel.relation_type}",
                "label": label,
                "direction": rel.direction,
                "relation_type": rel.relation_type,
                "sort_order": sort_order,
                "entries": [],
            }
        groups_map[group_key]["entries"].append(rel)
    groups = list(groups_map.values())
    groups.sort(
        key=lambda group: (
            group["sort_order"],
            0 if group["direction"] == "out" else 1,
            group["label"],
        )
    )
    return groups


async def _relation_group_summaries(
    session: AsyncSession, entity_id: int, template: str
) -> list[dict[str, Any]]:
    """Лёгкие счётчики групп связей для карточки (без загрузки соседних сущностей)."""
    definitions = await relation_types_service.get_relation_type_map(session)
    summaries: dict[tuple[str, str], dict[str, Any]] = {}
    for direction in ("out", "in"):
        if direction == "out":
            stmt = (
                select(EntityRelation.relation_type, Category.template, func.count(EntityRelation.id))
                .join(Entity, Entity.id == EntityRelation.to_entity_id)
                .join(Category, Category.id == Entity.category_id)
                .where(EntityRelation.from_entity_id == entity_id)
                .group_by(EntityRelation.relation_type, Category.template)
            )
        else:
            stmt = (
                select(EntityRelation.relation_type, Category.template, func.count(EntityRelation.id))
                .join(Entity, Entity.id == EntityRelation.from_entity_id)
                .join(Category, Category.id == Entity.category_id)
                .where(EntityRelation.to_entity_id == entity_id)
                .group_by(EntityRelation.relation_type, Category.template)
            )
        for relation_type, neighbor_template, count in (await session.execute(stmt)).all():
            if _is_consumed_edge(template, direction, relation_type, neighbor_template):
                continue
            key = (direction, relation_type)
            if key not in summaries:
                definition = definitions.get(relation_type)
                if definition is None:
                    label = relation_type
                    sort_order = 100
                else:
                    label = definition.forward_label if direction == "out" else definition.reverse_label
                    sort_order = definition.sort_order
                summaries[key] = {
                    "key": f"{direction}:{relation_type}",
                    "label": label,
                    "direction": direction,
                    "relation_type": relation_type,
                    "sort_order": sort_order,
                    "count": 0,
                }
            summaries[key]["count"] += int(count)
    result = list(summaries.values())
    result.sort(
        key=lambda group: (
            group["sort_order"],
            0 if group["direction"] == "out" else 1,
            group["label"],
        )
    )
    return result


async def _duration_map(session: AsyncSession, song_ids: list[int]) -> dict[int, int]:
    if not song_ids:
        return {}
    rows = (await session.execute(select(Entity.id, Entity.meta).where(Entity.id.in_(song_ids)))).all()
    result: dict[int, int] = {}
    for entity_id, meta in rows:
        value = (meta or {}).get("duration_seconds")
        if isinstance(value, int | float) and value > 0:
            result[int(entity_id)] = int(value)
    return result


SPECIAL_RELATION_TEMPLATES = frozenset({"series", "season", "franchise", "album", "artist", "audiobook"})
HIDDEN_META_KEYS = frozenset({"preview_url", "preview_video_url", "imdb_id"})
_RELEASE_DATE_RE = re.compile(r"^\s*(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?")


def _release_raw_value(meta: Any) -> Any:
    if not isinstance(meta, dict):
        return None
    for key in ("release_date", "air_date", "first_publish_date"):
        value = meta.get(key)
        if value not in (None, ""):
            return value
    return None


def _release_date_parts(meta: Any, year: int | None) -> tuple[int, int, int] | None:
    raw = _release_raw_value(meta)
    if isinstance(raw, str):
        match = _RELEASE_DATE_RE.match(raw)
        if match:
            parsed_year = int(match.group(1))
            if 1 <= parsed_year <= 3000:
                month = int(match.group(2)) if match.group(2) else 1
                day = int(match.group(3)) if match.group(3) else 1
                if not 1 <= month <= 12:
                    month = 1
                if not 1 <= day <= 31:
                    day = 1
                return parsed_year, month, day
    if year is not None:
        return int(year), 1, 1
    return None


def _release_date_label(meta: Any, year: int | None) -> str:
    raw = _release_raw_value(meta)
    if isinstance(raw, str):
        match = _RELEASE_DATE_RE.match(raw)
        if match:
            parsed_year = int(match.group(1))
            if 1 <= parsed_year <= 3000:
                month = int(match.group(2)) if match.group(2) else 1
                day = int(match.group(3)) if match.group(3) else 1
                if not 1 <= month <= 12:
                    month = 1
                if not 1 <= day <= 31:
                    day = 1
                if match.group(3):
                    return f"{day:02d}.{month:02d}.{parsed_year}"
                if match.group(2):
                    return f"{month:02d}.{parsed_year}"
                return str(parsed_year)
    if year is not None:
        return str(year)
    return ""


_CATEGORY_GROUP_BY_SLUG: dict[str, str] = {}
for _group_code, _group_def in SEARCH_GROUPS.items():
    _group_categories = tuple(_group_def.get("categories") or ())
    if len(_group_categories) == 1:
        _CATEGORY_GROUP_BY_SLUG.setdefault(str(_group_categories[0]), _group_code)


def _category_crumb(slug: str, name: str) -> dict[str, Any]:
    group_code = _CATEGORY_GROUP_BY_SLUG.get(slug)
    if group_code is not None:
        return {
            "label": str(SEARCH_GROUPS[group_code]["label"]),
            "url": f"/search?{urlencode({'group': group_code})}",
        }
    return {
        "label": name,
        "url": f"/search?{urlencode({'category': slug})}",
    }


async def _find_contains_parent(
    session: AsyncSession, entity_id: int, parent_templates: tuple[str, ...]
) -> dict[str, Any] | None:
    row = (
        await session.execute(
            select(
                Entity.id,
                Entity.title,
                Entity.meta,
                Category.slug,
                Category.name,
                Category.section,
                Category.template,
            )
            .join(EntityRelation, EntityRelation.from_entity_id == Entity.id)
            .join(Category, Category.id == Entity.category_id)
            .where(
                EntityRelation.to_entity_id == entity_id,
                EntityRelation.relation_type == "contains",
                Category.template.in_(parent_templates),
            )
            .order_by(EntityRelation.id)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return {
        "id": int(row.id),
        "title": str(row.title),
        "meta": dict(row.meta or {}),
        "category_slug": str(row.slug),
        "category_name": str(row.name),
        "category_section": str(row.section),
        "category_template": str(row.template),
    }


async def _find_variant_parent_book(session: AsyncSession, entity_id: int) -> dict[str, Any] | None:
    row = (
        await session.execute(
            select(Entity.id, Entity.title)
            .join(EntityRelation, EntityRelation.to_entity_id == Entity.id)
            .join(Category, Category.id == Entity.category_id)
            .where(
                EntityRelation.from_entity_id == entity_id,
                EntityRelation.relation_type == "variant_of",
                Category.template == "book",
            )
            .order_by(EntityRelation.id)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return {"id": int(row.id), "title": str(row.title)}


def _season_breadcrumb_label(title: str, meta: dict[str, Any], parent_title: str | None = None) -> str:
    number = _to_int(meta.get("season_number"))
    clean_title = (title or "").strip()
    if number is None:
        return clean_title or "Сезон"
    base = f"Сезон {number}"
    generic = {str(number), f"сезон {number}", f"season {number}", ""}
    if (
        not clean_title
        or clean_title.casefold() in generic
        or (parent_title and clean_title.casefold() == parent_title.casefold())
    ):
        return base
    return f"{base} · {clean_title}"


def _episode_breadcrumb_label(title: str, meta: dict[str, Any]) -> str:
    season = _to_int(meta.get("season_number"))
    episode = _to_int(meta.get("episode_number"))
    clean_title = (title or "").strip()
    if season is not None and episode is not None:
        return f"{season}x{episode:02d} · {clean_title}"
    if episode is not None:
        return f"Эпизод {episode} · {clean_title}"
    return clean_title or "Эпизод"


async def _entity_breadcrumbs(session: AsyncSession, detail: Any) -> dict[str, Any]:
    template = detail.template
    meta = dict(detail.meta or {})
    ancestors: list[dict[str, Any]] = []
    root_category = {
        "slug": detail.category.slug,
        "name": detail.category.name,
        "section": detail.section,
        "template": template,
    }
    current_label = detail.title
    if template == "season":
        parent_series = await _find_contains_parent(session, detail.id, ("series",))
        if parent_series is not None:
            root_category = {
                "slug": parent_series["category_slug"],
                "name": parent_series["category_name"],
                "section": parent_series["category_section"],
                "template": parent_series["category_template"],
            }
            ancestors.append({"id": parent_series["id"], "title": parent_series["title"]})
            current_label = _season_breadcrumb_label(detail.title, meta, parent_series["title"])
        else:
            current_label = _season_breadcrumb_label(detail.title, meta)
    elif template == "episode":
        parent_series = await _find_contains_parent(session, detail.id, ("series",))
        parent_season = await _find_contains_parent(session, detail.id, ("season",))
        if parent_season is not None:
            season_series = await _find_contains_parent(session, parent_season["id"], ("series",))
            if season_series is not None:
                parent_series = season_series
                root_category = {
                    "slug": season_series["category_slug"],
                    "name": season_series["category_name"],
                    "section": season_series["category_section"],
                    "template": season_series["category_template"],
                }
            else:
                root_category = {
                    "slug": parent_season["category_slug"],
                    "name": parent_season["category_name"],
                    "section": parent_season["category_section"],
                    "template": parent_season["category_template"],
                }
            if parent_series is not None:
                ancestors.append({"id": parent_series["id"], "title": parent_series["title"]})
            ancestors.append(
                {
                    "id": parent_season["id"],
                    "title": _season_breadcrumb_label(
                        parent_season["title"],
                        parent_season["meta"],
                        parent_series["title"] if parent_series is not None else None,
                    ),
                }
            )
        elif parent_series is not None:
            root_category = {
                "slug": parent_series["category_slug"],
                "name": parent_series["category_name"],
                "section": parent_series["category_section"],
                "template": parent_series["category_template"],
            }
            ancestors.append({"id": parent_series["id"], "title": parent_series["title"]})
        current_label = _episode_breadcrumb_label(detail.title, meta)
    elif template == "audiobook":
        parent_book = await _find_variant_parent_book(session, detail.id)
        if parent_book is not None:
            ancestors.append({"id": parent_book["id"], "title": parent_book["title"]})
    section = str(root_category["section"] or detail.section)
    category_template = str(root_category["template"] or template)
    category_item = _category_crumb(str(root_category["slug"]), str(root_category["name"]))
    items: list[dict[str, Any]] = [
        {
            "label": SECTION_LABELS.get(section, section),
            "url": f"/search?{urlencode({'section': section})}",
            "kind": "section",
        },
        {
            "label": category_item["label"],
            "url": category_item["url"],
            "kind": "category",
            "title": f"Шаблон: {TEMPLATE_LABELS.get(category_template, category_template)}",
        },
    ]
    for ancestor in ancestors:
        items.append({"label": ancestor["title"], "url": f"/entity/{ancestor['id']}"})
    items.append({"label": current_label, "url": None})
    back_url = f"/entity/{ancestors[-1]['id']}" if ancestors else str(items[1]["url"])
    return {"items": items, "back_url": back_url}


def _artist_provider_options(providers: tuple[str, ...], settings: Settings) -> list[dict[str, Any]]:
    return [
        {
            "code": code,
            "label": PROVIDER_INFO[code].label,
            "configured": provider_configured(code, settings),
        }
        for code in providers
        if code in PROVIDER_INFO
    ]


async def _entity_card_context(
    session: AsyncSession,
    entity_id: int,
    *,
    composition_sort: str = "release",
    edit_watch_order: bool = False,
) -> dict[str, Any]:
    settings = get_settings()
    template = await session.scalar(
        select(Category.template)
        .join(Entity, Entity.category_id == Category.id)
        .where(Entity.id == entity_id)
    )
    if template is None:
        raise NotFoundError(f"Сущность id={entity_id} не найдена")
    if composition_sort not in {"release", "watch"}:
        composition_sort = "release"
    edit_watch_order = bool(edit_watch_order and template == "franchise")
    if edit_watch_order:
        composition_sort = "watch"
    detail = await entity_service.get_entity_detail(
        session, entity_id, include_relations=template in SPECIAL_RELATION_TEMPLATES
    )
    meta = detail.meta or {}

    fields: list[dict[str, str]] = []
    template_keys: set[str] = set()
    for field in TEMPLATE_FIELDS.get(template, ()):
        template_keys.add(field.key)
        value = meta.get(field.key)
        if value not in (None, "", []):
            fields.append({"key": field.key, "label": field.label, "value": _format_value(value)})
    external_ratings: list[str] = []
    extra_fields: list[dict[str, str]] = []
    for key, value in meta.items():
        if key in template_keys or key in HIDDEN_META_KEYS or value in (None, "", []):
            continue
        if key == "ratings" and isinstance(value, list):
            external_ratings = [str(item) for item in value]
            continue
        extra_fields.append(
            {
                "key": key,
                "label": FIELD_LABELS.get(key, key.replace("_", " ").capitalize()),
                "value": _format_value(value),
            }
        )

    relations = list(detail.relations)
    rel_dicts = [_rel_dict(rel) for rel in relations]
    consumed: set[int] = set()
    contained: list[dict[str, Any]] = []
    tracks: list[dict[str, Any]] = []
    episode_groups: list[dict[str, Any]] = []
    seasons: list[dict[str, Any]] = []
    parent_series: dict[str, Any] | None = None
    season_number: Any = None
    artist_albums: list[dict[str, Any]] = []
    artist_members: list[dict[str, Any]] = []
    variant_parent: dict[str, Any] | None = None
    shared_description: str | None = None

    if template == "series":
        season_groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
        season_rows_raw: list[dict[str, Any]] = []
        for rel in relations:
            if rel.relation_type == "contains" and rel.direction == "out":
                consumed.add(rel.id)
                attrs = rel.attributes or {}
                if rel.entity.template == "season":
                    season_rows_raw.append(
                        {
                            "relation_id": rel.id,
                            "entity": rel.entity,
                            "season_number": int(attrs.get("season_number") or 0) or None,
                            "position": rel.position,
                            "episodes": [],
                            "episodes_count": None,
                        }
                    )
                    continue
                season = int(attrs.get("season_number") or 0)
                episode_number = int(attrs.get("episode_number") or 0)
                season_groups[season].append(
                    {
                        "relation_id": rel.id,
                        "entity": rel.entity,
                        "episode_number": episode_number or None,
                        "position": rel.position,
                    }
                )
        if season_rows_raw:
            season_ids = [int(row["entity"].id) for row in season_rows_raw]
            season_meta_rows = (
                await session.execute(
                    select(Entity.id, Entity.meta, Entity.description).where(Entity.id.in_(season_ids))
                )
            ).all()
            season_meta = {int(row.id): (dict(row.meta or {}), row.description) for row in season_meta_rows}
            for row in season_rows_raw:
                meta_row, _description = season_meta.get(int(row["entity"].id), ({}, None))
                if row["season_number"] is None:
                    raw_number = meta_row.get("season_number")
                    try:
                        row["season_number"] = int(raw_number) if raw_number is not None else None
                    except (TypeError, ValueError):
                        row["season_number"] = None
                raw_count = meta_row.get("episodes_count")
                if isinstance(raw_count, int):
                    row["episodes_count"] = raw_count
            episode_rows = (
                await session.execute(
                    select(EntityRelation, Entity)
                    .join(Entity, Entity.id == EntityRelation.to_entity_id)
                    .where(
                        EntityRelation.from_entity_id.in_(season_ids),
                        EntityRelation.relation_type == "contains",
                    )
                    .options(selectinload(Entity.media_assets), selectinload(Entity.rating))
                    .order_by(EntityRelation.from_entity_id, EntityRelation.position, EntityRelation.id)
                )
            ).all()
            episodes_by_season: dict[int, list[dict[str, Any]]] = defaultdict(list)
            for ep_relation, ep_entity in episode_rows:
                attrs = ep_relation.attributes or {}
                raw_episode_number = attrs.get("episode_number")
                ep_number: int | None
                if isinstance(raw_episode_number, int):
                    ep_number = raw_episode_number
                else:
                    raw_ep = (ep_entity.meta or {}).get("episode_number")
                    try:
                        ep_number = int(raw_ep) if raw_ep is not None else None
                    except (TypeError, ValueError):
                        ep_number = None
                episodes_by_season[int(ep_relation.from_entity_id)].append(
                    {
                        "relation_id": ep_relation.id,
                        "entity": entity_service.to_mini(ep_entity),
                        "episode_number": ep_number,
                        "position": ep_relation.position,
                    }
                )
            for row in season_rows_raw:
                row["episodes"] = sorted(
                    episodes_by_season.get(int(row["entity"].id), []),
                    key=lambda item: (
                        item["episode_number"] or 10**6,
                        item["position"] or 0,
                        item["entity"].id,
                    ),
                )
                if row["episodes_count"] is None and row["episodes"]:
                    row["episodes_count"] = len(row["episodes"])
            seasons = sorted(
                season_rows_raw,
                key=lambda row: (
                    row["season_number"] if row["season_number"] is not None else 10**6,
                    row["position"] if row["position"] is not None else 10**6,
                    row["entity"].id,
                ),
            )
        for season in sorted(season_groups):
            rows = sorted(
                season_groups[season],
                key=lambda row: (row["episode_number"] or 10**6, row["position"] or 0, row["entity"].id),
            )
            episode_groups.append({"season": season or None, "rows": rows})
    elif template == "season":
        raw_number = meta.get("season_number")
        try:
            season_number = int(raw_number) if raw_number is not None else None
        except (TypeError, ValueError):
            season_number = None
        grouped_rows: list[dict[str, Any]] = []
        for rel in relations:
            if rel.relation_type != "contains":
                continue
            if rel.direction == "out":
                consumed.add(rel.id)
                attrs = rel.attributes or {}
                raw_season_episode = attrs.get("episode_number")
                season_ep_number: int | None
                if isinstance(raw_season_episode, int):
                    season_ep_number = raw_season_episode
                else:
                    raw_ep = (getattr(rel.entity, "meta", None) or {}).get("episode_number")
                    try:
                        season_ep_number = int(raw_ep) if raw_ep is not None else None
                    except (TypeError, ValueError):
                        season_ep_number = None
                grouped_rows.append(
                    {
                        "relation_id": rel.id,
                        "entity": rel.entity,
                        "episode_number": season_ep_number,
                        "position": rel.position,
                    }
                )
            elif rel.direction == "in" and rel.entity.template == "series" and parent_series is None:
                consumed.add(rel.id)
                parent_series = _rel_dict(rel)
        if grouped_rows:
            grouped_rows.sort(
                key=lambda row: (
                    row["episode_number"] or 10**6,
                    row["position"] or 0,
                    row["entity"].id,
                )
            )
            episode_groups.append({"season": season_number, "rows": grouped_rows})
    elif template == "franchise":
        for rel in relations:
            if rel.relation_type == "contains" and rel.direction == "out":
                consumed.add(rel.id)
                contained.append(
                    {
                        "relation_id": rel.id,
                        "entity": rel.entity,
                        "position": rel.position,
                        "watch_position": rel.watch_position,
                        "extra": "",
                    }
                )
        release_meta: dict[int, tuple[tuple[int, int, int] | None, str]] = {}
        if contained:
            contained_ids = [int(row["entity"].id) for row in contained]
            release_rows = (
                await session.execute(
                    select(Entity.id, Entity.year, Entity.meta).where(Entity.id.in_(contained_ids))
                )
            ).all()
            for row_id, row_year, row_meta in release_rows:
                release_meta[int(row_id)] = (
                    _release_date_parts(row_meta, row_year),
                    _release_date_label(row_meta, row_year),
                )
        for row in contained:
            parts, label = release_meta.get(int(row["entity"].id), (None, ""))
            row["release_parts"] = parts
            row["release_label"] = label
        if composition_sort == "watch":
            contained.sort(
                key=lambda row: (
                    row["watch_position"]
                    if row["watch_position"] is not None
                    else (row["position"] if row["position"] is not None else 10**6),
                    row["entity"].id,
                )
            )
        else:
            contained.sort(
                key=lambda row: (
                    (1, 0, 0, 0) if row["release_parts"] is None else (0, *row["release_parts"]),
                    row["position"] if row["position"] is not None else 10**6,
                    row["entity"].id,
                )
            )
        for order_number, row in enumerate(contained, start=1):
            row["order_number"] = order_number
    elif template == "album":
        raw_tracks: list[dict[str, Any]] = []
        for rel in relations:
            if rel.relation_type == "contains" and rel.direction == "out":
                consumed.add(rel.id)
                raw_tracks.append(_rel_dict(rel))
        durations = await _duration_map(session, [row["entity"].id for row in raw_tracks])
        for row in raw_tracks:
            attrs = row["attributes"]
            duration_seconds = attrs.get("duration_seconds") or durations.get(row["entity"].id)
            tracks.append(
                {
                    "relation_id": row["id"],
                    "entity": row["entity"],
                    "disc_number": attrs.get("disc_number"),
                    "track_number": attrs.get("track_number") or row["position"],
                    "duration": _format_duration(duration_seconds),
                }
            )
        tracks.sort(
            key=lambda row: (
                row["disc_number"] if isinstance(row["disc_number"], int) else 1,
                row["track_number"] if isinstance(row["track_number"], int) else 10**6,
                row["entity"].id,
            )
        )
    elif template == "artist":
        album_rels: list[tuple[Any, Any]] = []
        member_rows: list[dict[str, Any]] = []
        for rel, row in zip(relations, rel_dicts, strict=True):
            if (
                rel.relation_type == "member_of"
                and rel.direction == "out"
                and rel.entity.template == "person"
            ):
                consumed.add(rel.id)
                attrs = rel.attributes or {}
                raw_roles = attrs.get("roles")
                if isinstance(raw_roles, list | tuple):
                    roles = [str(role).strip() for role in raw_roles if str(role).strip()]
                else:
                    roles = [str(attrs.get("role") or "").strip()] if attrs.get("role") else []
                begin = str(attrs.get("begin") or "").strip()
                end = str(attrs.get("end") or "").strip()
                years = f"{begin or '?'}–{end or 'н. в.'}" if begin or end else ""
                member_rows.append(
                    {
                        "relation_id": rel.id,
                        "entity": rel.entity,
                        "roles": roles,
                        "years": years,
                        "position": rel.position if rel.position is not None else 10**6,
                    }
                )
            elif (
                rel.relation_type == "performed_by"
                and rel.direction == "in"
                and rel.entity.template == "album"
            ):
                consumed.add(rel.id)
                album_rels.append((rel, row))
        member_rows.sort(key=lambda item: (item["position"], item["entity"].title.lower()))
        artist_members = member_rows
        album_ids = [int(rel.entity.id) for rel, _ in album_rels]
        tracks_by_album: dict[int, list[dict[str, Any]]] = defaultdict(list)
        if album_ids:
            track_rows = (
                await session.execute(
                    select(EntityRelation, Entity)
                    .join(Entity, Entity.id == EntityRelation.to_entity_id)
                    .where(
                        EntityRelation.from_entity_id.in_(album_ids),
                        EntityRelation.relation_type == "contains",
                    )
                    .order_by(EntityRelation.from_entity_id, EntityRelation.position, EntityRelation.id)
                )
            ).all()
            for track_rel, song in track_rows:
                attrs = track_rel.attributes or {}
                duration = attrs.get("duration_seconds") or (song.meta or {}).get("duration_seconds")
                tracks_by_album[int(track_rel.from_entity_id)].append(
                    {
                        "relation_id": track_rel.id,
                        "song_id": song.id,
                        "title": song.title,
                        "duration": _format_duration(duration),
                        "disc_number": attrs.get("disc_number"),
                        "track_number": attrs.get("track_number") or track_rel.position,
                    }
                )
        albums: list[dict[str, Any]] = []
        for rel, _ in album_rels:
            album_tracks = tracks_by_album.get(int(rel.entity.id), [])
            album_tracks.sort(
                key=lambda row: (
                    row["disc_number"] if isinstance(row["disc_number"], int) else 1,
                    row["track_number"] if isinstance(row["track_number"], int) else 10**6,
                    row["song_id"],
                )
            )
            albums.append({"album": rel.entity, "tracks": album_tracks, "relation_id": rel.id})
        albums.sort(key=lambda item: (item["album"].year or 0, item["album"].title.lower()), reverse=True)
        artist_albums = albums
    elif template == "audiobook":
        for rel, row in zip(relations, rel_dicts, strict=True):
            if rel.relation_type == "variant_of" and rel.direction == "out":
                consumed.add(rel.id)
                if variant_parent is None:
                    variant_parent = row
        if variant_parent is not None:
            parent = await entity_service.get_entity(session, int(variant_parent["entity"].id))
            shared_description = parent.description

    if template in SPECIAL_RELATION_TEMPLATES:
        relation_definitions = await relation_types_service.get_relation_type_map(session)
        full_groups = _relation_groups_from_relations(template, relations, relation_definitions)
        relation_groups = [
            {
                "key": group["key"],
                "label": group["label"],
                "direction": group["direction"],
                "relation_type": group["relation_type"],
                "count": len(group["entries"]),
            }
            for group in full_groups
        ]
    else:
        relation_groups = await _relation_group_summaries(session, entity_id, template)
    relations_count = sum(int(group["count"]) for group in relation_groups)

    all_lists = await lists_service.list_lists(session)
    member_ids = {membership.list_id for membership in detail.memberships}
    available_lists = [
        user_list for user_list in all_lists if user_list.id not in member_ids and not user_list.is_auto
    ]

    provider_names = providers_for_template(template)
    can_enrich = any(provider_configured(name, settings) for name in provider_names)
    breadcrumbs = await _entity_breadcrumbs(session, detail)

    return {
        "entity": detail,
        "breadcrumbs": breadcrumbs,
        "fields": fields,
        "extra_fields": extra_fields,
        "external_ratings": external_ratings,
        "episode_groups": episode_groups,
        "seasons": seasons,
        "parent_series": parent_series,
        "season_number": season_number,
        "contained": contained,
        "composition_sort": composition_sort,
        "edit_watch_order": edit_watch_order,
        "tracks": tracks,
        "artist_albums": artist_albums,
        "artist_members": artist_members,
        "artist_release_providers": _artist_provider_options(ARTIST_RELEASE_PROVIDERS, settings),
        "artist_member_providers": _artist_provider_options(ARTIST_MEMBER_PROVIDERS, settings),
        "variant_parent": variant_parent,
        "shared_description": shared_description,
        "relation_groups": relation_groups,
        "relations_count": relations_count,
        "available_lists": available_lists,
        "can_enrich": can_enrich,
        "active": "search",
    }


async def _entity_relations_context(session: AsyncSession, entity_id: int) -> dict[str, Any]:
    """Контекст полного блока связей (для совместимости и HTMX без фильтра)."""
    detail = await entity_service.get_entity_detail(session, entity_id)
    definitions = await relation_types_service.get_relation_type_map(session)
    groups = _relation_groups_from_relations(detail.template, detail.relations, definitions)
    relation_groups = [
        {
            "label": group["label"],
            "direction": group["direction"],
            "relation_type": group["relation_type"],
            "entries": [_rel_dict(rel) for rel in group["entries"]],
        }
        for group in groups
    ]
    return {
        "entity_id": entity_id,
        "entity": detail,
        "relation_groups": relation_groups,
        "relations_count": sum(len(group["entries"]) for group in relation_groups),
        "relation_choices": await _valid_relation_choices(session, detail.template),
        "entity_options": await _entity_options(session),
        "active": "search",
    }


async def _entity_relation_group_context(
    session: AsyncSession,
    entity_id: int,
    *,
    direction: Literal["out", "in"],
    relation_type: str,
) -> dict[str, Any]:
    try:
        await entity_service.get_entity(session, entity_id)
    except NotFoundError:
        raise
    rows = await entity_service.list_relation_group(
        session, entity_id, direction=direction, relation_type=relation_type
    )
    definition = await relation_types_service.get_relation_type_def(session, relation_type)
    if definition is None:
        label = relation_type
    else:
        label = definition.forward_label if direction == "out" else definition.reverse_label
    return {
        "entity_id": entity_id,
        "group": {
            "label": label,
            "direction": direction,
            "relation_type": relation_type,
            "entries": [_rel_dict(rel) for rel in rows],
        },
    }


async def _entity_relation_form_context(session: AsyncSession, entity_id: int) -> dict[str, Any]:
    detail = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    return {
        "entity_id": entity_id,
        "relation_choices": await _valid_relation_choices(session, detail.template),
        "entity_options": await _entity_options(session),
    }


# ---------- Поиск и главная ----------


SORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("relevance", "По релевантности"),
    ("title", "По названию"),
    ("year_desc", "Год: сначала новые"),
    ("year_asc", "Год: сначала старые"),
    ("rating_desc", "По оценке"),
    ("created_desc", "Недавно добавленные"),
    ("updated_desc", "Недавно изменённые"),
)


@router.get("/", response_class=HTMLResponse)
@router.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    params = request.query_params
    q = (params.get("q") or "").strip()
    category = (params.get("category") or "").strip() or None
    group = (params.get("group") or "").strip() or None
    if group not in SEARCH_GROUPS:
        group = None
    group_def = SEARCH_GROUPS.get(group) if group else None
    section = (params.get("section") or "").strip() or None
    template = (params.get("template") or "").strip() or None
    genre = (params.get("genre") or "").strip() or None
    country = (params.get("country") or "").strip() or None
    language = (params.get("language") or "").strip() or None
    list_slug = (params.get("list") or "").strip() or None
    year_from = _to_int(params.get("year_from"))
    year_to = _to_int(params.get("year_to"))
    min_rating = _to_int(params.get("min_rating"))
    rated_raw = (params.get("rated") or "").strip()
    rated: bool | None = True if rated_raw == "yes" else False if rated_raw == "no" else None
    sort = (params.get("sort") or "relevance").strip()
    if sort not in {code for code, _ in SORT_OPTIONS}:
        sort = "relevance"
    page = _to_int(params.get("page")) or 1
    page = max(page, 1)

    result = await search_service.search_entities(
        session,
        q=q or None,
        category=category,
        category_slugs=list(group_def["categories"]) if group_def else None,
        section=section or (group_def["section"] if group_def else None),
        template=template,
        year_from=year_from,
        year_to=year_to,
        genre=genre,
        country=country,
        language=language,
        list_slug=list_slug,
        rated=rated,
        min_rating=min_rating,
        sort=sort,
        page=page,
        per_page=24,
    )
    categories = await entity_service.list_categories(session)
    all_lists = await lists_service.list_lists(session)

    query_items: list[tuple[str, str]] = []
    for key, value in (
        ("q", q),
        ("category", category or ""),
        ("group", group or ""),
        ("section", section or ""),
        ("template", template or ""),
        ("genre", genre or ""),
        ("country", country or ""),
        ("language", language or ""),
        ("list", list_slug or ""),
        ("year_from", str(year_from) if year_from is not None else ""),
        ("year_to", str(year_to) if year_to is not None else ""),
        ("min_rating", str(min_rating) if min_rating is not None else ""),
        ("rated", rated_raw),
        ("sort", sort if sort != "relevance" else ""),
    ):
        if value:
            query_items.append((key, value))
    base_query = urlencode(query_items)

    filters = {
        "q": q,
        "category": category or "",
        "group": group or "",
        "section": section or "",
        "genre": genre or "",
        "country": country or "",
        "language": language or "",
        "list": list_slug or "",
        "year_from": str(year_from) if year_from is not None else "",
        "year_to": str(year_to) if year_to is not None else "",
        "min_rating": str(min_rating) if min_rating is not None else "",
        "rated": rated_raw,
        "sort": sort,
    }
    return _render(
        request,
        "search.html",
        {
            "q": q,
            "result": result,
            "filters": filters,
            "search_group_label": group_def["label"] if group_def else None,
            "categories": categories,
            "all_lists": all_lists,
            "sort_options": SORT_OPTIONS,
            "page_links": _page_links("/search", base_query, result.page, result.pages),
            "has_active_filters": bool(query_items),
            "active": "search",
        },
    )


# ---------- Форма сущности ----------


def _entity_form_context(
    request: Request,
    *,
    categories: list[Any],
    form: dict[str, str],
    meta_values: dict[str, str],
    meta_extra: str,
    selected_category_id: int | None,
    selected_template: str | None,
    entity: Any | None = None,
    candidates: list[dict[str, Any]] | None = None,
    error: str | None = None,
) -> HTMLResponse:
    context = {
        "categories": categories,
        "form": form,
        "meta_values": meta_values,
        "meta_extra": meta_extra,
        "selected_category_id": selected_category_id,
        "selected_template": selected_template,
        "entity": entity,
        "candidates": candidates or [],
        "error": error or request.query_params.get("error"),
        "active": "add",
    }
    return _render(request, "entity_form.html", context)


def _form_from_request(form: Any) -> dict[str, str]:
    return {
        "category_id": _form_text(form, "category_id"),
        "title": _form_text(form, "title"),
        "year": _form_text(form, "year"),
        "end_year": _form_text(form, "end_year"),
        "description": _form_text(form, "description"),
        "poster_url": _form_text(form, "poster_url"),
        "titles_text": _form_text(form, "titles_text"),
        "external_ids_text": _form_text(form, "external_ids_text"),
    }


@router.get("/entity/new", response_class=HTMLResponse)
async def entity_new_form(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    categories = await entity_service.list_categories(session)
    selected_id: int | None = None
    selected_template: str | None = None
    category_slug = request.query_params.get("category")
    if category_slug:
        found = next((c for c in categories if c.slug == category_slug), None)
        if found is not None:
            selected_id = found.id
            selected_template = found.template
    form = {
        "category_id": str(selected_id) if selected_id is not None else "",
        "title": request.query_params.get("title") or "",
        "year": "",
        "end_year": "",
        "description": "",
        "poster_url": "",
        "titles_text": "",
        "external_ids_text": "",
    }
    return _entity_form_context(
        request,
        categories=categories,
        form=form,
        meta_values={},
        meta_extra="",
        selected_category_id=selected_id,
        selected_template=selected_template,
    )


@router.post("/entity/new", response_class=HTMLResponse)
async def entity_new_submit(request: Request, session: AsyncSession = Depends(get_db)) -> Any:
    categories = await entity_service.list_categories(session)
    raw = await request.form()
    form = _form_from_request(raw)
    category_id = _to_int(form["category_id"])
    category = next((c for c in categories if c.id == category_id), None)
    template = category.template if category else ""
    meta_values = _meta_values_from_form(raw, template) if template else {}
    meta_extra = _form_text(raw, "meta_extra")

    def error_response(message: str, status_code: int = 200) -> HTMLResponse:
        return _entity_form_context(
            request,
            categories=categories,
            form=form,
            meta_values=meta_values,
            meta_extra=meta_extra,
            selected_category_id=category_id,
            selected_template=template or None,
            error=message,
        )

    if category is None:
        return error_response("Выберите категорию")
    if not form["title"]:
        return error_response("Укажите название")
    try:
        year = _to_int(form["year"]) if form["year"] else None
        if form["year"] and year is None:
            raise ValidationError("Год должен быть числом")
        end_year = _to_int(form["end_year"]) if form["end_year"] else None
        if form["end_year"] and end_year is None:
            raise ValidationError("Год окончания должен быть числом")
        data = EntityCreate(
            category_id=category.id,
            title=form["title"],
            description=form["description"] or None,
            year=year,
            end_year=end_year,
            poster_url=form["poster_url"] or None,
            meta=_parse_meta(raw, template),
            titles=_parse_titles(form["titles_text"]),
            external_ids=_parse_external_ids(form["external_ids_text"]),
            force=_form_text(raw, "force").lower() in {"1", "true", "on", "yes"},
        )
    except DomainError as exc:
        return error_response(exc.detail)
    except ValueError as exc:
        return error_response(str(exc))
    try:
        created = await entity_service.create_entity(session, data)
    except DuplicateEntityError as exc:
        return _entity_form_context(
            request,
            categories=categories,
            form=form,
            meta_values=meta_values,
            meta_extra=meta_extra,
            selected_category_id=category_id,
            selected_template=template,
            candidates=list(exc.candidates),
            error="Похожие сущности уже есть в базе. Проверьте список ниже.",
        )
    except DomainError as exc:
        return error_response(exc.detail)
    await session.commit()
    return _redirect(f"/entity/{created.id}", notice="Сущность создана")


@router.get("/entity/{entity_id}/edit", response_class=HTMLResponse)
async def entity_edit_form(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    try:
        entity = await entity_service.get_entity_detail(session, entity_id)
    except NotFoundError:
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    categories = await entity_service.list_categories(session)
    meta_values, meta_extra = _meta_values_from_entity(entity.meta or {}, entity.template)
    titles_text = "\n".join(
        f"{t.title}" + (f" | {t.language_code}" if t.language_code else "")
        for t in entity.titles
        if not t.is_primary
    )
    external_text = "\n".join(
        f"{e.provider}:{e.external_id}" + (f" | {e.url}" if e.url else "") for e in entity.external_ids
    )
    form = {
        "category_id": str(entity.category_id),
        "title": entity.title,
        "year": str(entity.year) if entity.year is not None else "",
        "end_year": str(entity.end_year) if entity.end_year is not None else "",
        "description": entity.description or "",
        "poster_url": entity.poster_url or "",
        "titles_text": titles_text,
        "external_ids_text": external_text,
    }
    return _entity_form_context(
        request,
        categories=categories,
        form=form,
        meta_values=meta_values,
        meta_extra=meta_extra,
        selected_category_id=entity.category_id,
        selected_template=entity.template,
        entity=entity,
    )


@router.post("/entity/{entity_id}/edit", response_class=HTMLResponse)
async def entity_edit_submit(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    try:
        current = await entity_service.get_entity_detail(session, entity_id)
    except NotFoundError:
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    categories = await entity_service.list_categories(session)
    raw = await request.form()
    form = _form_from_request(raw)
    category_id = _to_int(form["category_id"]) or current.category_id
    category = next((c for c in categories if c.id == category_id), None)
    template = category.template if category else current.template
    meta_values = _meta_values_from_form(raw, template)
    meta_extra = _form_text(raw, "meta_extra")

    def error_response(message: str) -> HTMLResponse:
        return _entity_form_context(
            request,
            categories=categories,
            form=form,
            meta_values=meta_values,
            meta_extra=meta_extra,
            selected_category_id=category_id,
            selected_template=template,
            entity=current,
            error=message,
        )

    if category is None:
        return error_response("Категория не найдена")
    if not form["title"]:
        return error_response("Укажите название")
    try:
        year = _to_int(form["year"]) if form["year"] else None
        if form["year"] and year is None:
            raise ValidationError("Год должен быть числом")
        end_year = _to_int(form["end_year"]) if form["end_year"] else None
        if form["end_year"] and end_year is None:
            raise ValidationError("Год окончания должен быть числом")
        # Дополнительные поля (meta_extra) предзаполнены текущими значениями и парсятся заново.
        meta = _parse_meta(raw, template)
        update = EntityUpdate(
            category_id=category.id,
            title=form["title"],
            description=form["description"] or None,
            year=year,
            end_year=end_year,
            poster_url=form["poster_url"] or None,
            meta=meta,
            titles=_parse_titles(form["titles_text"]),
            external_ids=_parse_external_ids(form["external_ids_text"]),
        )
        await entity_service.update_entity(session, entity_id, update)
    except DomainError as exc:
        return error_response(exc.detail)
    except ValueError as exc:
        return error_response(str(exc))
    return _redirect(f"/entity/{entity_id}", notice="Изменения сохранены")


# ---------- Карточка сущности ----------


@router.get("/entity/{entity_id}", response_class=HTMLResponse)
async def entity_card(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    sort_param = (request.query_params.get("sort") or "release").strip().lower()
    if sort_param not in {"release", "watch"}:
        sort_param = "release"
    edit_order = (request.query_params.get("edit") or "").strip().lower() in {"1", "true", "yes"}
    try:
        context = await _entity_card_context(
            session,
            entity_id,
            composition_sort=sort_param,
            edit_watch_order=edit_order,
        )
    except NotFoundError:
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    return _render(request, "entity.html", context)


@router.get("/entity/{entity_id}/relations", response_class=HTMLResponse)
async def entity_relations_partial(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    """HTMX-фрагмент связей: одна группа по типу/направлению или полный список без параметров."""
    direction = (request.query_params.get("direction") or "").strip()
    relation_type = (request.query_params.get("relation_type") or "").strip()
    group_param = (request.query_params.get("group") or "").strip()
    if not direction and not relation_type and ":" in group_param:
        direction, relation_type = (part.strip() for part in group_param.split(":", 1))
    try:
        if direction or relation_type:
            if direction not in {"in", "out"} or not relation_type:
                raise ValidationError("Укажите направление и тип связи")
            typed_direction: Literal["out", "in"] = "out" if direction == "out" else "in"
            context = await _entity_relation_group_context(
                session, entity_id, direction=typed_direction, relation_type=relation_type
            )
            return _render(request, "partials/entity_relation_group.html", context)
        context = await _entity_relations_context(session, entity_id)
    except NotFoundError:
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    except DomainError as exc:
        return _render(request, "error.html", {"message": exc.detail}, status_code=400)
    return _render(request, "partials/entity_relations.html", context)


@router.get("/entity/{entity_id}/relation-form", response_class=HTMLResponse)
async def entity_relation_form_partial(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    try:
        context = await _entity_relation_form_context(session, entity_id)
    except NotFoundError:
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    return _render(request, "partials/entity_relation_form.html", context)


@router.post("/entity/{entity_id}/description")
async def entity_description_update(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _clean_next(_safe_next(form.get("next"), f"/entity/{entity_id}"))
    description = _form_text(form, "description")
    try:
        await entity_service.update_entity(session, entity_id, EntityUpdate(description=description or None))
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Описание сохранено")


@router.post("/entity/{entity_id}/delete")
async def entity_delete(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    try:
        await entity_service.delete_entity(session, entity_id)
    except DomainError as exc:
        return _redirect(f"/entity/{entity_id}", error=exc.detail)
    return _redirect("/search", notice="Сущность удалена")


@router.post("/entity/{entity_id}/poster")
async def entity_upload_poster(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        return _redirect(f"/entity/{entity_id}", error="Выберите файл изображения")
    data = await upload.read(15 * 1024 * 1024 + 1)
    try:
        entity = await entity_service.get_entity(session, entity_id)
    except DomainError as exc:
        return _redirect("/search", error=exc.detail)
    asset = await media_service.store_image_bytes(
        session, entity, data, role="poster", provider="upload", replace=True
    )
    if asset is None:
        await session.rollback()
        return _redirect(
            f"/entity/{entity_id}",
            error="Не удалось сохранить изображение: допустимы JPEG/PNG/WebP/GIF до 15 МБ и 40 Мп",
        )
    await session.commit()
    return _redirect(f"/entity/{entity_id}", notice="Обложка обновлена")


def _covers_panel_context(
    entity: Any,
    settings: Settings,
    *,
    provider: str = "",
    limit: int = 50,
    search_result: Any | None = None,
    search_error: str | None = None,
) -> dict[str, Any]:
    relevant = {(ext.provider or "").strip().lower() for ext in entity.external_ids}
    options: list[dict[str, Any]] = []
    for code in covers_service.COVER_PROVIDERS:
        if code not in relevant:
            continue
        info = PROVIDER_INFO.get(code)
        if info is None:
            continue
        options.append(
            {
                "code": code,
                "label": info.label,
                "configured": provider_configured(code, settings),
            }
        )
    if entity.template in covers_service.AUDIO_TEMPLATES:
        if not any(item["code"] == "deezer" for item in options):
            options.append({"code": "deezer", "label": "Deezer (фолбэк)", "configured": True})
        if not any(item["code"] == "itunes" for item in options):
            info = PROVIDER_INFO.get("itunes")
            if info is not None:
                options.append(
                    {
                        "code": "itunes",
                        "label": f"{info.label} (фолбэк)",
                        "configured": provider_configured("itunes", settings),
                    }
                )
    return {
        "entity": entity,
        "entity_id": entity.id,
        "provider_options": options,
        "selected_provider": provider,
        "limit": limit,
        "search_result": search_result,
        "search_error": search_error,
        "searched": search_result is not None or search_error is not None,
    }


@router.get("/entity/{entity_id}/covers", response_class=HTMLResponse)
async def entity_covers_panel(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Ленивая HTMX-панель обложек провайдеров в карточке сущности."""
    settings = get_settings()
    try:
        entity = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    except NotFoundError:
        if _is_htmx(request):
            return HTMLResponse("Сущность не найдена", status_code=404)
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    context = _covers_panel_context(entity, settings)
    if _is_htmx(request):
        return _render(request, "partials/covers_panel.html", context)
    return _render(request, "covers.html", context)


@router.post("/entity/{entity_id}/covers", response_class=HTMLResponse)
async def entity_covers_search(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Поиск обложек у провайдеров для существующей сущности."""
    settings = get_settings()
    form = await request.form()
    provider = _form_text(form, "provider")
    limit = _to_int(_form_text(form, "limit")) or 50
    limit = min(max(limit, 1), 100)
    try:
        entity = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    except NotFoundError:
        if _is_htmx(request):
            return HTMLResponse("Сущность не найдена", status_code=404)
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    search_result = None
    search_error: str | None = None
    try:
        search_result = await covers_service.cover_search(
            session,
            settings,
            entity_id,
            provider=provider or None,
            limit=limit,
        )
    except DomainError as exc:
        search_error = exc.detail
    context = _covers_panel_context(
        entity,
        settings,
        provider=provider,
        limit=limit,
        search_result=search_result,
        search_error=search_error,
    )
    if _is_htmx(request):
        return _render(request, "partials/covers_results.html", context)
    return _render(request, "covers.html", context)


@router.post("/entity/{entity_id}/covers/apply")
async def entity_covers_apply(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Заменяет обложку выбранного кандидата, не меняя остальные поля карточки."""
    settings = get_settings()
    form = await request.form()
    provider = _form_text(form, "provider")
    external_id = _form_text(form, "external_id")
    image_url = _form_text(form, "image_url")
    template = _form_text(form, "template") or None

    def error_response(message: str) -> Any:
        if _is_htmx(request):
            return _render(request, "partials/import_status.html", {"import_error": message})
        return _redirect(f"/entity/{entity_id}", error=message)

    if not provider or not external_id or not image_url:
        return error_response("Не выбран кандидат обложки")
    try:
        entity, asset = await covers_service.cover_apply(
            session,
            settings,
            entity_id,
            provider=provider,
            external_id=external_id,
            image_url=image_url,
            template=template,
        )
    except DomainError as exc:
        return error_response(exc.detail)
    notice = f"Обложка заменена: {asset.provider or provider}"
    if _is_htmx(request):
        return _render(
            request,
            "partials/import_status.html",
            {"import_error": None, "message": notice, "entity": entity},
        )
    return _redirect(f"/entity/{entity_id}", notice=notice)


def _collections_panel_context(
    entity: Any,
    *,
    query: str = "",
    limit: int = 10,
    search_result: Any | None = None,
    search_error: str | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    return {
        "entity": entity,
        "entity_id": entity.id,
        "query": query or entity.title,
        "limit": limit,
        "search_result": search_result,
        "search_error": search_error,
        "searched": search_result is not None or search_error is not None,
        "tmdb_configured": provider_configured("tmdb", settings),
    }


@router.get("/entity/{entity_id}/collections", response_class=HTMLResponse)
async def entity_collections_panel(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Ленивая HTMX-панель поиска коллекций для существующей сущности."""
    try:
        entity = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    except NotFoundError:
        if _is_htmx(request):
            return HTMLResponse("Сущность не найдена", status_code=404)
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    context = _collections_panel_context(entity)
    if _is_htmx(request):
        return _render(request, "partials/collections_panel.html", context)
    return _render(request, "collections.html", context)


@router.post("/entity/{entity_id}/collections", response_class=HTMLResponse)
async def entity_collections_search(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Поиск коллекций TMDB для существующей сущности."""
    settings = get_settings()
    form = await request.form()
    query = _form_text(form, "query")
    limit = _to_int(_form_text(form, "limit")) or 10
    limit = min(max(limit, 1), 50)
    try:
        entity = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    except NotFoundError:
        if _is_htmx(request):
            return HTMLResponse("Сущность не найдена", status_code=404)
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    search_result = None
    search_error: str | None = None
    if not query:
        search_error = "Введите запрос для поиска коллекций"
    else:
        try:
            search_result = await collections_service.collection_search(
                session,
                settings,
                entity_id,
                query=query,
                limit=limit,
            )
        except DomainError as exc:
            search_error = exc.detail
    context = _collections_panel_context(
        entity,
        query=query,
        limit=limit,
        search_result=search_result,
        search_error=search_error,
    )
    if _is_htmx(request):
        return _render(request, "partials/collections_results.html", context)
    return _render(request, "collections.html", context)


def _collection_report_notice(report: dict[str, Any]) -> str:
    title = str(report.get("collection_title") or "Коллекция")
    parts = [f"Коллекция «{title}» сохранена"]
    if report.get("collection_created"):
        parts.append("создана")
    if report.get("linked_current"):
        if report.get("attached_manually"):
            parts.append("текущая запись добавлена в состав вручную (в составе TMDB её нет)")
        else:
            parts.append("текущая запись входит в состав")
    else:
        parts.append("текущая запись не входит в состав")
    related_created = int(report.get("related_entities_created") or 0)
    if related_created:
        parts.append(f"создано частей: {related_created}")
    relations_created = int(report.get("relations_created") or 0)
    if relations_created:
        parts.append(f"добавлено связей: {relations_created}")
    notice = ", ".join(parts)
    warnings = report.get("warnings") or []
    if warnings:
        notice += f". Предупреждения: {'; '.join(str(w) for w in warnings[:3])}"
    return notice


@router.post("/entity/{entity_id}/collections/apply")
async def entity_collections_apply(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Сохраняет выбранную коллекцию TMDB и связывает её с текущей записью."""
    settings = get_settings()
    form = await request.form()
    provider = _form_text(form, "provider") or "tmdb"
    external_id = _form_text(form, "external_id")
    download_media = bool(form.get("download_media"))

    def error_response(message: str) -> Any:
        if _is_htmx(request):
            return _render(request, "partials/import_status.html", {"import_error": message})
        return _redirect(f"/entity/{entity_id}", error=message)

    if not external_id:
        return error_response("Не выбрана коллекция")
    try:
        _, collection, report = await collections_service.collection_apply(
            session,
            settings,
            entity_id,
            provider=provider,
            external_id=external_id,
            download_media=download_media,
        )
    except DomainError as exc:
        return error_response(exc.detail)
    notice = _collection_report_notice(report)
    if _is_htmx(request):
        return _render(
            request,
            "partials/import_status.html",
            {"import_error": None, "message": notice, "entity": collection},
        )
    return _redirect(f"/entity/{entity_id}", notice=notice)


def _enrich_page_context(
    entity: Any,
    settings: Settings,
    *,
    query: str = "",
    provider: str = "",
    candidates: list[Any] | None = None,
    errors: list[str] | None = None,
    search_error: str | None = None,
    searched: bool = False,
) -> dict[str, Any]:
    relevant = set(providers_for_template(entity.template))
    providers = [
        {
            "code": info.code,
            "label": info.label,
            "configured": provider_configured(info.code, settings),
            "relevant": info.code in relevant,
            "searchable": info.searchable,
        }
        for info in PROVIDER_INFO.values()
        if info.searchable
    ]
    return {
        "entity": entity,
        "entity_id": entity.id,
        "providers": providers,
        "query": query or entity.title,
        "selected_provider": provider,
        "candidates": candidates or [],
        "errors": errors or [],
        "search_error": search_error,
        "searched": searched,
        "relevant_providers": sorted(relevant),
    }


@router.get("/entity/{entity_id}/enrich", response_class=HTMLResponse)
async def entity_enrich_page(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    settings = get_settings()
    try:
        entity = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    except NotFoundError:
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    relevant = providers_for_template(entity.template)
    if not relevant:
        return _redirect(f"/entity/{entity_id}", error="Для этого типа сущностей нет провайдеров")
    context = _enrich_page_context(entity, settings, provider="")
    context["active"] = "import"
    return _render(request, "enrich.html", context)


@router.post("/entity/{entity_id}/enrich/search", response_class=HTMLResponse)
async def entity_enrich_search(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    settings = get_settings()
    form = await request.form()
    query = _form_text(form, "query")
    provider = _form_text(form, "provider")
    limit = _to_int(_form_text(form, "limit")) or 10
    limit = min(max(limit, 1), 50)
    try:
        entity = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    except NotFoundError:
        if _is_htmx(request):
            return HTMLResponse("Сущность не найдена", status_code=404)
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    candidates: list[Any] = []
    errors: list[str] = []
    search_error: str | None = None
    if not query:
        search_error = "Введите запрос для поиска"
    else:
        try:
            result = await rescan_service.rescan_search(
                session,
                settings,
                entity_id,
                query=query,
                provider=provider or None,
                limit=limit,
            )
            candidates = list(result.candidates)
            errors = list(result.errors)
        except (DomainError, ProviderError) as exc:
            search_error = exc.detail if isinstance(exc, DomainError) else str(exc)
    if _is_htmx(request):
        return _render(
            request,
            "partials/enrich_results.html",
            {
                "entity": entity,
                "entity_id": entity_id,
                "candidates": candidates,
                "errors": errors,
                "search_error": search_error,
                "query": query,
                "provider": provider,
                "limit": limit,
            },
        )
    context = _enrich_page_context(
        entity,
        settings,
        query=query,
        provider=provider,
        candidates=candidates,
        errors=errors,
        search_error=search_error,
        searched=True,
    )
    context["active"] = "import"
    return _render(request, "enrich.html", context)


@router.get("/entity/{entity_id}/enrich/preview", response_class=HTMLResponse)
async def entity_enrich_preview(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    settings = get_settings()
    params = request.query_params
    provider = (params.get("provider") or "").strip()
    external_id = (params.get("external_id") or "").strip()
    template = (params.get("template") or "").strip() or None
    source_url = (params.get("source_url") or "").strip() or None
    if not provider or not external_id:
        return _redirect(f"/entity/{entity_id}/enrich", error="Не выбран кандидат провайдера")
    try:
        preview = await review_service.build_enrichment_preview(
            session,
            settings,
            entity_id=entity_id,
            provider_name=provider,
            external_id=external_id,
            template=template,
            source_url=source_url,
        )
    except (DomainError, ProviderError, ValidationError) as exc:
        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
        return _redirect(f"/entity/{entity_id}/enrich", error=detail)
    preview.update(
        {
            "modes": (
                ("fill_empty", "Дополнить — только пустые поля"),
                ("merge", "Сложить — добавить все значения к существующим"),
                ("replace", "Заменить — переписать значения новыми"),
            ),
            "selected_mode": "fill_empty",
            "active": "import",
        }
    )
    return _render(request, "enrich_preview.html", preview)


@router.post("/entity/{entity_id}/enrich/apply")
async def entity_enrich_apply(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    settings = get_settings()
    form = await request.form()
    provider = _form_text(form, "provider")
    external_id = _form_text(form, "external_id")
    template = _form_text(form, "template") or None
    source_url = _form_text(form, "source_url") or None
    mode = _form_text(form, "mode") or "fill_empty"
    download_media = bool(form.get("download_media"))
    selected_fields = [str(value) for value in form.getlist("fields")]
    current_values: dict[str, str] = {}
    new_values: dict[str, str] = {}
    for key in form:
        raw_value = form.get(key)
        value = raw_value if isinstance(raw_value, str) else str(raw_value or "")
        if key.startswith("current__"):
            current_values[key[len("current__") :]] = value
        elif key.startswith("new__"):
            new_values[key[len("new__") :]] = value
    preview_query: dict[str, str] = {
        "provider": provider,
        "external_id": external_id,
    }
    if template:
        preview_query["template"] = template
    if source_url:
        preview_query["source_url"] = source_url
    preview_path = f"/entity/{entity_id}/enrich/preview?{urlencode(preview_query)}"
    if not provider or not external_id:
        return _redirect(preview_path, error="Не выбран кандидат провайдера")
    try:
        report = await review_service.apply_reviewed_enrichment(
            session,
            settings,
            entity_id=entity_id,
            provider_name=provider,
            external_id=external_id,
            template=template,
            mode=mode,
            selected_fields=selected_fields,
            current_values=current_values,
            new_values=new_values,
            download_media=download_media,
        )
    except (DomainError, ProviderError, ValidationError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
        return _redirect(preview_path, error=detail)
    parts = [f"Карточка «{report['title']}» обновлена ({report['mode_label']})"]
    if report["updated_fields"]:
        parts.append("изменено полей: " + ", ".join(report["updated_fields"][:8]))
    if report["removed_fields"]:
        parts.append("очищено полей: " + ", ".join(report["removed_fields"][:8]))
    if report["relations_removed"]:
        parts.append(f"удалено связей: {report['relations_removed']}")
    if report["relations_created"]:
        parts.append(f"добавлено связей: {report['relations_created']}")
    if report["media_action"]:
        parts.append(f"обложка: {report['media_action']}")
    notice = ", ".join(parts)
    if report["warnings"]:
        notice += f". Предупреждения: {'; '.join(str(w) for w in report['warnings'][:3])}"
    return _redirect(f"/entity/{entity_id}", notice=notice)


@router.post("/entity/{entity_id}/enrich/add-source")
async def entity_enrich_add_source(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    form = await request.form()
    provider = _form_text(form, "provider")
    external_id = _form_text(form, "external_id")
    url = _form_text(form, "url") or _form_text(form, "source_url") or None

    def error_response(message: str) -> Any:
        if _is_htmx(request):
            return _render(request, "partials/import_status.html", {"import_error": message})
        return _redirect(f"/entity/{entity_id}", error=message)

    if not provider or not external_id:
        return error_response("Не выбран источник провайдера")
    try:
        action, entity = await review_service.add_entity_source(
            session,
            entity_id=entity_id,
            provider_name=provider,
            external_id=external_id,
            url=url,
        )
    except (DomainError, ValidationError) as exc:
        return error_response(exc.detail)
    prefix = "Источник уже привязан: " if action == "existing" else "Источник добавлен: "
    notice = f"{prefix}{provider.strip().lower()}: {external_id.strip()}"
    if _is_htmx(request):
        return _render(
            request,
            "partials/import_status.html",
            {"import_error": None, "message": notice, "entity": entity},
        )
    return _redirect(f"/entity/{entity_id}", notice=notice)


@router.post("/entity/{entity_id}/enrich")
async def entity_enrich(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    settings = get_settings()
    try:
        entity = await entity_service.get_entity(session, entity_id)
    except DomainError as exc:
        return _redirect(f"/entity/{entity_id}", error=exc.detail)
    allowed = set(providers_for_template(entity.category.template))
    if not allowed:
        return _redirect(f"/entity/{entity_id}", error="Для этого типа сущностей нет провайдеров")
    items: list[dict[str, Any]] = [
        {"entity_id": entity.id, "provider": ext.provider, "external_id": ext.external_id}
        for ext in entity.external_ids
        if ext.provider in allowed
    ]
    if not items:
        # Провайдер подберёт запись по названию сущности (resolve) и заполнит пустые поля.
        items = [{"entity_id": entity.id}]
    if not any(provider_configured(name, settings) for name in allowed):
        return _redirect(f"/entity/{entity_id}", error="Нет настроенных провайдеров для этого типа")
    job = await jobs_service.create_job(
        session, "enrich_batch", {"items": items, "mode": "fill_empty", "download_media": True}
    )
    return _redirect("/jobs", notice=f"Задание #{job.id} на обогащение поставлено в очередь")


def _rescan_panel_context(
    entity: Any,
    categories: list[Any],
    settings: Settings,
    *,
    query: str,
    provider: str,
    category_id: int | None,
    limit: int,
    reference: str = "",
    search_result: Any | None = None,
    search_error: str | None = None,
) -> dict[str, Any]:
    relevant = set(providers_for_template(entity.template))
    providers = [
        {
            "code": info.code,
            "label": info.label,
            "configured": provider_configured(info.code, settings),
            "relevant": info.code in relevant,
        }
        for info in PROVIDER_INFO.values()
        if info.searchable
    ]
    return {
        "entity": entity,
        "entity_id": entity.id,
        "categories": categories,
        "providers": providers,
        "query": query,
        "reference": reference,
        "selected_provider": provider,
        "selected_category_id": category_id,
        "limit": limit,
        "search_result": search_result,
        "search_error": search_error,
        "searched": search_result is not None or search_error is not None,
        "active": "search",
    }


def _rescan_report_notice(report: dict[str, Any], title: str) -> str:
    action = "заменена данными провайдера" if report.get("mode") == "replace" else "обновлена"
    parts = [f"Сущность «{title}» {action}"]
    if report.get("category_changed"):
        parts.append("категория изменена")
    if report.get("updated_fields"):
        parts.append(f"изменено полей: {len(report['updated_fields'])}")
    if report.get("removed_fields"):
        parts.append(f"очищено полей: {len(report['removed_fields'])}")
    if report.get("relations_removed"):
        parts.append(f"удалено связей: {report['relations_removed']}")
    if report.get("relations_created"):
        parts.append(f"добавлено связей: {report['relations_created']}")
    if report.get("external_ids_removed"):
        parts.append(f"удалено внешних ID: {report['external_ids_removed']}")
    if report.get("media_removed"):
        parts.append("удалён старый постер")
    notice = ", ".join(parts)
    warnings = report.get("warnings") or []
    if warnings:
        notice += f". Предупреждения: {'; '.join(str(w) for w in warnings[:3])}"
    return notice


@router.get("/entity/{entity_id}/rescan", response_class=HTMLResponse)
async def entity_rescan_panel(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Форма пересканирования сущности у провайдеров (HTMX-панель в карточке)."""
    settings = get_settings()
    try:
        entity = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    except NotFoundError:
        if _is_htmx(request):
            return HTMLResponse("Сущность не найдена", status_code=404)
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    categories = await entity_service.list_categories(session)
    context = _rescan_panel_context(
        entity,
        categories,
        settings,
        query=entity.title,
        provider="",
        category_id=None,
        limit=10,
        reference="",
    )
    if _is_htmx(request):
        return _render(request, "partials/rescan_panel.html", context)
    return _render(request, "rescan.html", context)


@router.post("/entity/{entity_id}/rescan", response_class=HTMLResponse)
async def entity_rescan_search(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Поиск кандидатов провайдеров для существующей сущности."""
    settings = get_settings()
    form = await request.form()
    query = _form_text(form, "query")
    reference = _form_text(form, "reference")
    if not reference and query and _looks_like_provider_reference(query):
        reference = query
    provider = _form_text(form, "provider")
    category_id = _to_int(_form_text(form, "category_id"))
    limit = _to_int(_form_text(form, "limit")) or 10
    limit = min(max(limit, 1), 50)
    try:
        entity = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    except NotFoundError:
        if _is_htmx(request):
            return HTMLResponse("Сущность не найдена", status_code=404)
        return _render(request, "error.html", {"message": "Сущность не найдена"}, status_code=404)
    categories = await entity_service.list_categories(session)
    search_result = None
    search_error: str | None = None
    if reference:
        try:
            search_result = await rescan_service.rescan_reference(
                session,
                settings,
                entity_id,
                reference=reference,
                provider=provider or None,
                category_id=category_id,
            )
        except DomainError as exc:
            search_error = exc.detail
    elif not query:
        search_error = "Введите запрос для поиска"
    else:
        try:
            search_result = await rescan_service.rescan_search(
                session,
                settings,
                entity_id,
                query=query,
                provider=provider or None,
                category_id=category_id,
                limit=limit,
            )
        except DomainError as exc:
            search_error = exc.detail
    context = _rescan_panel_context(
        entity,
        categories,
        settings,
        query=query,
        reference=reference,
        provider=provider,
        category_id=category_id,
        limit=limit,
        search_result=search_result,
        search_error=search_error,
    )
    if _is_htmx(request):
        return _render(request, "partials/rescan_results.html", context)
    return _render(request, "rescan.html", context)


@router.post("/entity/{entity_id}/rescan/apply")
async def entity_rescan_apply(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Применяет выбранного кандидата к сущности (fill_empty или полная замена replace)."""
    settings = get_settings()
    form = await request.form()
    provider = _form_text(form, "provider")
    external_id = _form_text(form, "external_id")
    template = _form_text(form, "template") or None
    category_id = _to_int(_form_text(form, "category_id"))
    mode = _parse_apply_mode(_form_text(form, "mode"))
    download_media = bool(form.get("download_media"))

    def error_response(message: str) -> Any:
        if _is_htmx(request):
            return _render(request, "partials/import_status.html", {"import_error": message})
        return _redirect(f"/entity/{entity_id}", error=message)

    if not provider or not external_id:
        return error_response("Не выбрана запись провайдера")
    try:
        _, report = await enrichment.apply_provider_request(
            session,
            settings,
            ProviderApplyRequest(
                provider=provider,
                external_id=external_id,
                entity_id=entity_id,
                category_id=category_id,
                template=template,
                mode=mode,
                download_media=download_media,
            ),
        )
    except (DomainError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
        return error_response(detail)
    entity = await entity_service.get_entity(session, entity_id)
    notice = _rescan_report_notice(report, entity.title)
    if _is_htmx(request):
        return _render(
            request,
            "partials/import_status.html",
            {"import_error": None, "message": notice, "entity": entity},
        )
    return _redirect(f"/entity/{entity_id}", notice=notice)


@router.post("/entity/{entity_id}/seasons")
async def entity_load_seasons(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    raw_seasons = _form_text(form, "season_numbers")
    seasons = [int(number) for number in re.findall(r"\d+", raw_seasons)] or None
    download_media = bool(form.get("download_media"))
    try:
        entity = await entity_service.get_entity(session, entity_id)
    except DomainError as exc:
        return _redirect("/search", error=exc.detail)
    if entity.category.template != "series":
        return _redirect(f"/entity/{entity_id}", error="Сезоны можно загружать только у сериала")
    job = await jobs_service.create_job(
        session,
        "load_seasons",
        {"entity_id": entity_id, "season_numbers": seasons, "download_media": download_media},
    )
    return _redirect("/jobs", notice=f"Задание #{job.id} на загрузку сезонов поставлено в очередь")


@router.post("/entity/{entity_id}/episodes")
async def entity_load_episodes(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    raw_seasons = _form_text(form, "season_numbers")
    seasons = [int(number) for number in re.findall(r"\d+", raw_seasons)] or None
    download_media = bool(form.get("download_media"))
    try:
        entity = await entity_service.get_entity(session, entity_id)
    except DomainError as exc:
        return _redirect("/search", error=exc.detail)
    if entity.category.template not in {"series", "season"}:
        return _redirect(f"/entity/{entity_id}", error="Эпизоды можно загружать только у сериала или сезона")
    job = await jobs_service.create_job(
        session,
        "load_episodes",
        {"entity_id": entity_id, "season_numbers": seasons, "download_media": download_media},
    )
    return _redirect("/jobs", notice=f"Задание #{job.id} на загрузку эпизодов поставлено в очередь")


@router.post("/entity/{entity_id}/artist-members", response_class=HTMLResponse)
async def entity_artist_members(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Ищет состав группы у выбранного провайдера (HTMX-панель в карточке)."""
    settings = get_settings()
    form = await request.form()
    provider_name = _form_text(form, "provider") or "musicbrainz"
    result: dict[str, Any] | None = None
    error: str | None = None
    try:
        result = await enrichment.search_artist_members(
            session,
            settings,
            entity_id=entity_id,
            provider_name=provider_name,
            limit=100,
        )
    except DomainError as exc:
        error = exc.detail
    except ProviderError as exc:
        error = str(exc)
    if not _is_htmx(request):
        if error:
            return _redirect(f"/entity/{entity_id}", error=error)
        return _redirect(
            f"/entity/{entity_id}",
            notice="Участники найдены — отметьте нужных в карточке",
        )
    info = PROVIDER_INFO.get(provider_name)
    return _render(
        request,
        "partials/artist_members.html",
        {
            "entity_id": entity_id,
            "selected_provider": provider_name,
            "provider_label": info.label if info else provider_name,
            "artist_mbid": (result or {}).get("artist_mbid"),
            "artist_name": (result or {}).get("artist_name"),
            "candidates": (result or {}).get("candidates") or [],
            "error": error,
        },
    )


@router.post("/entity/{entity_id}/load-members")
async def entity_load_members(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Ставит в очередь загрузку выбранных участников состава группы."""
    form = await request.form()
    default_provider = _form_text(form, "provider") or "musicbrainz"
    selected_raw = [str(value) for value in form.getlist("selected")]
    selected_items: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for value in selected_raw:
        parsed = _parse_import_selection([value])
        if parsed:
            provider_name = str(parsed[0].get("provider") or default_provider).strip()
            external_id = str(parsed[0]["external_id"]).strip()
        else:
            provider_name = default_provider
            external_id = value.strip()
        key = (provider_name, external_id)
        if provider_name and external_id and key not in seen:
            seen.add(key)
            selected_items.append({"provider": provider_name, "external_id": external_id})
    download_media = bool(form.get("download_media"))
    error: str | None = None
    if not selected_items:
        error = "Отметьте хотя бы одного участника"
    elif len(selected_items) > 100:
        error = "За один раз можно загрузить не более 100 участников"
    if error:
        if _is_htmx(request):
            return _render(request, "partials/import_status.html", {"import_error": error})
        return _redirect(f"/entity/{entity_id}", error=error)
    selected_mbids = [item["external_id"] for item in selected_items if item["provider"] == "musicbrainz"]
    job = await jobs_service.create_job(
        session,
        "load_members",
        {
            "entity_id": entity_id,
            "provider": default_provider,
            "selected": selected_items,
            "selected_mbids": selected_mbids,
            "download_media": download_media,
        },
    )
    if _is_htmx(request):
        context = _job_status_context(job)
        context["requested_total"] = len(selected_items)
        return _render(request, "partials/job_status.html", context)
    return _redirect(
        "/jobs",
        notice=f"Загрузка состава ({len(selected_items)} чел.) поставлена в очередь (задание #{job.id})",
    )


@router.post("/entity/{entity_id}/artist-releases", response_class=HTMLResponse)
async def entity_artist_releases(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Ищет альбомы исполнителя у выбранного провайдера (HTMX-панель в карточке)."""
    settings = get_settings()
    form = await request.form()
    provider_name = _form_text(form, "provider") or "musicbrainz"
    result: dict[str, Any] | None = None
    error: str | None = None
    try:
        result = await enrichment.search_artist_releases(
            session,
            settings,
            entity_id=entity_id,
            provider_name=provider_name,
            limit=50,
        )
    except DomainError as exc:
        error = exc.detail
    except ProviderError as exc:
        error = str(exc)
    if not _is_htmx(request):
        if error:
            return _redirect(f"/entity/{entity_id}", error=error)
        return _redirect(f"/entity/{entity_id}", notice="Альбомы найдены — отметьте нужные в карточке")
    info = PROVIDER_INFO.get(provider_name)
    return _render(
        request,
        "partials/artist_releases.html",
        {
            "entity_id": entity_id,
            "selected_provider": provider_name,
            "provider_label": info.label if info else provider_name,
            "artist_mbid": (result or {}).get("artist_mbid"),
            "artist_name": (result or {}).get("artist_name"),
            "candidates": (result or {}).get("candidates") or [],
            "error": error,
        },
    )


@router.post("/entity/{entity_id}/load-releases")
async def entity_load_releases(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> Any:
    """Ставит в очередь загрузку выбранных альбомов вместе с треками."""
    form = await request.form()
    selected = [str(value) for value in form.getlist("selected")]
    download_media = bool(form.get("download_media"))
    items = _parse_import_selection(selected)
    for item in items:
        if not item.get("template"):
            item["template"] = "album"
    error: str | None = None
    if not items:
        error = "Отметьте хотя бы один альбом"
    elif len(items) > 100:
        error = "За один раз можно загрузить не более 100 альбомов"
    if error:
        if _is_htmx(request):
            return _render(request, "partials/import_status.html", {"import_error": error})
        return _redirect(f"/entity/{entity_id}", error=error)
    batch = ImportBatchRequest(items=items, mode="fill_empty", download_media=download_media)
    job = await jobs_service.create_job(session, "import_batch", batch.model_dump(mode="json"))
    if _is_htmx(request):
        context = _job_status_context(job)
        context["requested_total"] = len(items)
        return _render(request, "partials/job_status.html", context)
    return _redirect(
        "/jobs",
        notice=f"Загрузка альбомов ({len(items)} шт.) поставлена в очередь (задание #{job.id})",
    )


@router.post("/entity/{entity_id}/rating")
async def entity_set_rating(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _safe_next(form.get("next"), f"/entity/{entity_id}")
    score = _to_int(_form_text(form, "score"))
    if score is None:
        return _redirect(next_path, error="Оценка должна быть числом от 1 до 10")
    try:
        await lists_service.set_rating(session, entity_id, score)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice=f"Оценка {score}/10 сохранена")


@router.post("/entity/{entity_id}/rating/delete")
async def entity_clear_rating(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _safe_next(form.get("next"), f"/entity/{entity_id}")
    try:
        await lists_service.delete_rating(session, entity_id)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Оценка сброшена")


@router.post("/entity/{entity_id}/reviews")
async def entity_add_review(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _safe_next(form.get("next"), f"/entity/{entity_id}")
    body = _form_text(form, "body")
    if not body:
        return _redirect(next_path, error="Текст рецензии не может быть пустым")
    score_raw = _form_text(form, "normalized_score").replace(",", ".")
    normalized_score: float | None = None
    if score_raw:
        try:
            normalized_score = float(score_raw)
        except ValueError:
            return _redirect(next_path, error="Оценка в рецензии должна быть числом от 1 до 10")
        if not 1 <= normalized_score <= 10:
            return _redirect(next_path, error="Оценка в рецензии должна быть от 1 до 10")
    try:
        published_at = _parse_datetime_field(_form_text(form, "published_at"))
        data = ReviewCreate(
            source=_form_text(form, "source") or "local",
            external_id=_form_text(form, "external_id") or None,
            author=_form_text(form, "author") or None,
            title=_form_text(form, "title") or None,
            body=body,
            normalized_score=normalized_score,
            original_score=_form_text(form, "original_score") or None,
            url=_form_text(form, "url") or None,
            is_spoiler=bool(form.get("is_spoiler")),
            published_at=published_at,
        )
        await lists_service.add_review(session, entity_id, data)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Рецензия сохранена")


@router.post("/reviews/{review_id}/delete")
async def review_delete(
    review_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _safe_next(form.get("next"), "/")
    try:
        await lists_service.delete_review(session, review_id)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Рецензия удалена")


@router.post("/entity/{entity_id}/lists")
async def entity_add_to_list(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _safe_next(form.get("next"), f"/entity/{entity_id}")
    list_id = _to_int(_form_text(form, "list_id"))
    if list_id is None:
        return _redirect(next_path, error="Выберите список")
    try:
        dated_at = _parse_date_field(form, "dated_at")
        await lists_service.add_list_item(session, list_id, entity_id, dated_at)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Добавлено в список")


@router.post("/lists/{list_id}/items/{entity_id}/date")
async def list_item_date_update(
    list_id: int, entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    default = f"/lists/{list_id}"
    next_path = _clean_next(_safe_next(form.get("next"), default))
    try:
        dated_at = _parse_date_field(form, "dated_at")
        if dated_at is None:
            raise ValidationError("Укажите дату")
        await lists_service.update_list_item(session, list_id, entity_id, ListItemUpdate(dated_at=dated_at))
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Дата обновлена")


@router.post("/lists/{list_id}/items/{entity_id}/flags")
async def list_item_flags_update(
    list_id: int, entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _clean_next(_safe_next(form.get("next"), f"/lists/{list_id}"))
    field = _form_text(form, "field")
    raw_value = _form_text(form, "value").lower()
    value = raw_value in {"1", "on", "true", "yes"}
    if field == "to_download":
        data = ListItemUpdate(to_download=value)
    elif field == "downloaded":
        data = ListItemUpdate(downloaded=value)
    else:
        return _redirect(next_path, error="Неизвестное поле списка")
    try:
        await lists_service.update_list_item(session, list_id, entity_id, data)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path)


@router.post("/lists/{list_id}/items/{entity_id}/remove")
async def list_item_remove(
    list_id: int, entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _clean_next(_safe_next(form.get("next"), f"/lists/{list_id}"))
    try:
        await lists_service.remove_list_item(session, list_id, entity_id)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Удалено из списка")


@router.post("/entity/{entity_id}/composition/order")
async def entity_composition_order(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _clean_next(_safe_next(form.get("next"), f"/entity/{entity_id}?sort=watch"))
    relation_ids: list[int] = []
    try:
        for raw in form.getlist("order"):
            try:
                relation_ids.append(int(str(raw)))
            except (TypeError, ValueError) as exc:
                raise ValidationError("Некорректный порядок просмотра") from exc
        await entity_service.reorder_collection(session, entity_id, relation_ids)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Порядок просмотра сохранён")


@router.post("/entity/{entity_id}/relations")
async def entity_add_relation(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _safe_next(form.get("next"), f"/entity/{entity_id}")
    relation_type = _form_text(form, "relation_type")
    if await relation_types_service.get_relation_type_def(session, relation_type) is None:
        return _redirect(next_path, error="Выберите тип связи")
    try:
        attributes = _parse_relation_attributes(_form_text(form, "attributes"))
        position = _parse_relation_position(_form_text(form, "position"))
        target_id = _parse_entity_ref_value(form, "to_entity_ref")
        await entity_service.add_relation(
            session,
            entity_id,
            RelationCreate(
                relation_type=relation_type,
                to_entity_id=target_id,
                position=position,
                attributes=attributes,
            ),
        )
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Связь добавлена")


@router.post("/relations/{relation_id}/edit")
async def relation_edit(
    relation_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _clean_next(_safe_next(form.get("next"), "/settings/relations"))
    updates: dict[str, Any] = {}
    try:
        if "position" in form:
            updates["position"] = _parse_relation_position(_form_text(form, "position"))
        if "attributes" in form:
            updates["attributes"] = _parse_relation_attributes(_form_text(form, "attributes"))
        if not updates:
            raise ValidationError("Нет изменений для сохранения")
        await entity_service.update_relation(session, relation_id, RelationUpdate(**updates))
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Связь обновлена")


@router.post("/relations/{relation_id}/delete")
async def relation_delete(
    relation_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _clean_next(_safe_next(form.get("next"), "/"))
    try:
        await entity_service.delete_relation(session, relation_id)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Связь удалена")


@router.post("/entity/{entity_id}/merge")
async def entity_merge(
    entity_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    try:
        target_id = _parse_entity_ref_value(form, "target_ref")
        if target_id == entity_id:
            raise ValidationError("Нельзя объединить сущность с самой собой")
        from dwmb.services.dedup import merge_entities

        await merge_entities(session, entity_id, target_id)
    except DomainError as exc:
        return _redirect(f"/entity/{entity_id}/edit", error=exc.detail)
    return _redirect(f"/entity/{target_id}", notice="Сущности объединены")


# ---------- Списки ----------


@router.get("/lists", response_class=HTMLResponse)
async def lists_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    all_lists = await lists_service.list_lists(session)
    auto_lists = [item for item in all_lists if item.is_auto]
    system_lists = [item for item in all_lists if item.is_system and not item.is_auto]
    custom_lists = [item for item in all_lists if not item.is_system and not item.is_auto]
    return _render(
        request,
        "lists.html",
        {
            "auto_lists": auto_lists,
            "system_lists": system_lists,
            "custom_lists": custom_lists,
            "active": "lists",
        },
    )


@router.post("/lists")
async def list_create(request: Request, session: AsyncSession = Depends(get_db)) -> RedirectResponse:
    form = await request.form()
    name = _form_text(form, "name")
    description = _form_text(form, "description") or None
    if not name:
        return _redirect("/lists", error="Укажите название списка")
    try:
        created = await lists_service.create_list(session, ListCreate(name=name, description=description))
    except DomainError as exc:
        return _redirect("/lists", error=exc.detail)
    return _redirect(f"/lists/{created.slug}", notice="Список создан")


@router.get("/lists/{list_ref}", response_class=HTMLResponse)
async def list_detail_page(
    list_ref: str, request: Request, session: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    params = request.query_params
    sort = lists_service.normalize_list_sort(params.get("sort"))
    filters = lists_service.parse_list_filters(params.multi_items())
    try:
        detail = await lists_service.get_list_detail(session, list_ref, sort=sort, filters=filters)
        filter_categories = await lists_service.list_filter_categories(session, detail.id)
        sort_field, sort_direction = lists_service.list_sort_state(sort)
        if detail.is_auto and sort_field not in {field for field, _ in lists_service.AUTO_LIST_SORT_FIELDS}:
            sort = "title_asc"
            sort_field, sort_direction = lists_service.list_sort_state(sort)
            detail = await lists_service.get_list_detail(session, list_ref, sort=sort, filters=filters)
    except NotFoundError:
        return _render(request, "error.html", {"message": "Список не найден"}, status_code=404)
    sort_fields = lists_service.AUTO_LIST_SORT_FIELDS if detail.is_auto else lists_service.LIST_SORT_FIELDS
    sort_controls = []
    for field, label in sort_fields:
        active = field == sort_field
        next_sort = lists_service.toggle_list_sort(sort, field)
        sort_controls.append(
            {
                "field": field,
                "label": label,
                "active": active,
                "direction": sort_direction if active else "",
                "arrow": ("↑" if sort_direction == "asc" else "↓") if active else "",
                "code": next_sort,
                "url": lists_service.list_detail_url(detail.slug, next_sort, filters),
            }
        )
    next_path = lists_service.list_detail_url(detail.slug, sort, filters)
    context: dict[str, Any] = {
        "list_data": detail,
        "entity_options": await _entity_options(session),
        "sort": sort,
        "filters": filters,
        "filters_active": filters.active,
        "filter_categories": filter_categories,
        "rating_options": [
            ("1", "1"),
            ("2", "2"),
            ("3", "3"),
            ("4", "4"),
            ("5", "5"),
            ("6", "6"),
            ("7", "7"),
            ("8", "8"),
            ("9", "9"),
            ("10", "10"),
            ("none", "Без оценки"),
        ],
        "sort_controls": sort_controls,
        "next_path": next_path,
        "clear_filters_url": lists_service.list_detail_url(detail.slug, sort, lists_service.ListFilters()),
        "is_htmx": _is_htmx(request),
        "active": "lists",
    }
    if _is_htmx(request):
        return _render(request, "partials/list_results.html", context)
    return _render(request, "list_detail.html", context)


@router.post("/lists/{list_id}/update")
async def list_update(
    list_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    name = _form_text(form, "name")
    description = _form_text(form, "description")
    if not name:
        return _redirect(f"/lists/{list_id}", error="Укажите название списка")
    try:
        updated = await lists_service.update_list(
            session, list_id, ListUpdate(name=name, description=description or None)
        )
    except DomainError as exc:
        return _redirect(f"/lists/{list_id}", error=exc.detail)
    return _redirect(f"/lists/{updated.slug}", notice="Список обновлён")


@router.post("/lists/{list_id}/delete")
async def list_delete(
    list_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    try:
        await lists_service.delete_list(session, list_id)
    except DomainError as exc:
        return _redirect(f"/lists/{list_id}", error=exc.detail)
    return _redirect("/lists", notice="Список удалён")


@router.post("/lists/{list_id}/items")
async def list_add_item(
    list_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    next_path = _clean_next(_safe_next(form.get("next"), f"/lists/{list_id}"))
    try:
        entity_id = _parse_entity_ref_value(form, "entity_ref")
        dated_at = _parse_date_field(form, "dated_at")
        await lists_service.add_list_item(session, list_id, entity_id, dated_at)
    except DomainError as exc:
        return _redirect(next_path, error=exc.detail)
    return _redirect(next_path, notice="Добавлено в список")


# ---------- Статистика ----------


@router.get("/stats", response_class=HTMLResponse)
async def stats_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    stats = await get_stats(session)
    max_category = max((row.count for row in stats.by_category), default=1) or 1
    max_list = max((row.count for row in stats.by_list), default=1) or 1
    max_genre = max((row.count for row in stats.top_genres), default=1) or 1
    max_incomplete = max((row.count for row in stats.incomplete), default=1) or 1
    max_year = max((row.count for row in stats.by_year), default=1) or 1
    max_rating = max(stats.rating.distribution.values(), default=1) or 1
    return _render(
        request,
        "stats.html",
        {
            "stats": stats,
            "max_category": max_category,
            "max_list": max_list,
            "max_genre": max_genre,
            "max_incomplete": max_incomplete,
            "max_year": max_year,
            "max_rating": max_rating,
            "active": "stats",
        },
    )


# ---------- Категории ----------


@router.get("/categories", response_class=HTMLResponse)
async def categories_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    categories = await entity_service.list_categories(session)
    return _render(
        request,
        "categories.html",
        {"categories": categories, "active": "categories"},
    )


@router.post("/categories")
async def category_create(request: Request, session: AsyncSession = Depends(get_db)) -> RedirectResponse:
    form = await request.form()
    name = _form_text(form, "name")
    section = _form_text(form, "section")
    template = _form_text(form, "template")
    description = _form_text(form, "description") or None
    if not name:
        return _redirect("/categories", error="Укажите название категории")
    try:
        await entity_service.create_category(
            session,
            CategoryCreate(name=name, section=section, template=template, description=description),
        )
    except DomainError as exc:
        return _redirect("/categories", error=exc.detail)
    return _redirect("/categories", notice="Категория создана")


@router.post("/categories/{category_id}/delete")
async def category_delete(
    category_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    try:
        await entity_service.delete_category(session, category_id)
    except DomainError as exc:
        return _redirect("/categories", error=exc.detail)
    return _redirect("/categories", notice="Категория удалена")


# ---------- Настройки ----------


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    relations_total = int(await session.scalar(select(func.count(EntityRelation.id))) or 0)
    relation_types_total = await session.scalar(select(func.count(RelationType.id))) or 0
    entities_total = int(await session.scalar(select(func.count(Entity.id))) or 0)
    posters_total = int(
        await session.scalar(
            select(func.count(MediaAsset.id)).where(MediaAsset.role == posters_service.POSTER_ROLE)
        )
        or 0
    )
    providers_total = len(PROVIDER_INFO)
    providers_configured = sum(
        1 for info in PROVIDER_INFO.values() if provider_configured(info.code, settings)
    )
    refresh_stats = await refresh_service.refresh_missing_stats(session, settings)
    collection_stats = await collections_service.collection_stats(session, settings)
    return _render(
        request,
        "settings.html",
        {
            "relations_total": relations_total,
            "relation_types_total": int(relation_types_total),
            "entities_total": entities_total,
            "posters_total": posters_total,
            "providers_total": providers_total,
            "providers_configured": providers_configured,
            "refresh_stats": refresh_stats,
            "collection_stats": collection_stats,
            "active": "settings",
        },
    )


@router.get("/settings/relations", response_class=HTMLResponse)
async def settings_relations_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    relation_type = (request.query_params.get("relation_type") or "").strip()
    q = (request.query_params.get("q") or "").strip()
    from_entity = aliased(Entity)
    to_entity = aliased(Entity)
    from_category = aliased(Category)
    to_category = aliased(Category)
    stmt = (
        select(
            EntityRelation,
            from_entity.id,
            from_entity.title,
            from_category.template,
            to_entity.id,
            to_entity.title,
            to_category.template,
        )
        .join(from_entity, from_entity.id == EntityRelation.from_entity_id)
        .join(from_category, from_category.id == from_entity.category_id)
        .join(to_entity, to_entity.id == EntityRelation.to_entity_id)
        .join(to_category, to_category.id == to_entity.category_id)
    )
    if relation_type:
        stmt = stmt.where(EntityRelation.relation_type == relation_type)
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(or_(from_entity.title.ilike(pattern), to_entity.title.ilike(pattern)))
    rows = (
        await session.execute(
            stmt.order_by(
                EntityRelation.relation_type,
                func.lower(from_entity.title),
                EntityRelation.position,
                EntityRelation.id,
            ).limit(500)
        )
    ).all()
    definitions = await relation_types_service.get_relation_type_map(session)
    relations_rows: list[dict[str, Any]] = []
    for relation, from_id, from_title, from_template, to_id, to_title, to_template in rows:
        attrs = dict(relation.attributes or {})
        definition = definitions.get(relation.relation_type)
        relations_rows.append(
            {
                "id": relation.id,
                "relation_type": relation.relation_type,
                "type_label": definition.forward_label if definition else relation.relation_type,
                "from": {"id": from_id, "title": from_title, "template": from_template},
                "to": {"id": to_id, "title": to_title, "template": to_template},
                "position": relation.position,
                "attributes": attrs,
                "attributes_json": json.dumps(attrs, ensure_ascii=False) if attrs else "",
            }
        )
    ordered_definitions = sorted(definitions.values(), key=lambda item: (item.sort_order, item.forward_label))
    relation_type_options = [
        {"code": definition.code, "label": definition.forward_label, "reverse": definition.reverse_label}
        for definition in ordered_definitions
    ]
    settings = get_settings()
    refresh_stats = await refresh_service.refresh_missing_stats(session, settings)
    return _render(
        request,
        "settings_relations.html",
        {
            "relations": relations_rows,
            "relation_type_options": relation_type_options,
            "relation_type": relation_type,
            "q": q,
            "entity_options": await _entity_options(session),
            "refresh_stats": refresh_stats,
            "providers_ready": bool(refresh_service.provider_templates_ready(settings)),
            "active": "settings",
        },
    )


@router.post("/settings/relations")
async def settings_relation_create(
    request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    relation_type = _form_text(form, "relation_type")
    if await relation_types_service.get_relation_type_def(session, relation_type) is None:
        return _redirect("/settings/relations", error="Выберите тип связи")
    try:
        attributes = _parse_relation_attributes(_form_text(form, "attributes"))
        position = _parse_relation_position(_form_text(form, "position"))
        from_id = _parse_entity_ref_value(form, "from_entity_ref")
        to_id = _parse_entity_ref_value(form, "to_entity_ref")
        await entity_service.add_relation(
            session,
            from_id,
            RelationCreate(
                relation_type=relation_type,
                to_entity_id=to_id,
                position=position,
                attributes=attributes,
            ),
        )
    except DomainError as exc:
        return _redirect("/settings/relations", error=exc.detail)
    return _redirect("/settings/relations", notice="Связь создана")


def _parse_relation_type_form(form: Any, existing: RelationType | None = None) -> dict[str, Any]:
    forward_label = _form_text(form, "forward_label")
    reverse_label = _form_text(form, "reverse_label")
    if not forward_label or not reverse_label:
        raise ValidationError("Укажите прямую и обратную подписи типа связи")
    allowed_from = sorted(
        {str(value) for value in form.getlist("allowed_from") if str(value) in TEMPLATE_CODES}
    )
    allowed_to = sorted({str(value) for value in form.getlist("allowed_to") if str(value) in TEMPLATE_CODES})
    allowed_pairs: list[list[str]] | None
    if "pairs_present" in form:
        pairs: set[tuple[str, str]] = set()
        for raw in form.getlist("pairs"):
            text_value = str(raw)
            if ":" not in text_value:
                continue
            from_template, to_template = text_value.split(":", 1)
            if from_template in TEMPLATE_CODES and to_template in TEMPLATE_CODES:
                pairs.add((from_template, to_template))
        allowed_pairs = [[left, right] for left, right in sorted(pairs)] or None
    else:
        allowed_pairs = list(existing.allowed_pairs) if existing and existing.allowed_pairs else None
    raw_sort = _form_text(form, "sort_order")
    sort_order = _to_int(raw_sort)
    if sort_order is None:
        sort_order = existing.sort_order if existing is not None else 100
    code = _form_text(form, "code") or None
    if existing is not None and (code is None or code == existing.code):
        code = existing.code
    payload: dict[str, Any] = {
        "forward_label": forward_label,
        "reverse_label": reverse_label,
        "hierarchical": form.get("hierarchical") is not None,
        "allowed_from": allowed_from or None,
        "allowed_to": allowed_to or None,
        "allowed_pairs": allowed_pairs,
        "description": _form_text(form, "description") or None,
        "sort_order": sort_order,
    }
    if code:
        payload["code"] = code
    return payload


@router.get("/settings/relation-types", response_class=HTMLResponse)
async def settings_relation_types_page(
    request: Request, session: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    relation_types = await relation_types_service.list_relation_types(session)
    return _render(
        request,
        "settings_relation_types.html",
        {
            "relation_types": relation_types,
            "templates": TEMPLATES,
            "active": "settings",
        },
    )


@router.post("/settings/relation-types")
async def settings_relation_type_create(
    request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    try:
        payload = _parse_relation_type_form(form)
        await relation_types_service.create_relation_type(session, RelationTypeCreate(**payload))
    except (DomainError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
        return _redirect("/settings/relation-types", error=detail)
    return _redirect("/settings/relation-types", notice="Тип связи создан")


@router.post("/settings/relation-types/{relation_type_id}/edit")
@router.post("/settings/relation-types/{relation_type_id}/update")
@router.post("/settings/relation-types/{relation_type_id}")
async def settings_relation_type_update(
    relation_type_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    try:
        existing = await relation_types_service.get_relation_type_model(session, relation_type_id)
        payload = _parse_relation_type_form(form, existing)
        await relation_types_service.update_relation_type(
            session, relation_type_id, RelationTypeUpdate(**payload)
        )
    except (DomainError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
        return _redirect("/settings/relation-types", error=detail)
    return _redirect("/settings/relation-types", notice="Тип связи обновлён")


@router.post("/settings/relation-types/{relation_type_id}/delete")
async def settings_relation_type_delete(
    relation_type_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    try:
        await relation_types_service.delete_relation_type(session, relation_type_id)
    except DomainError as exc:
        return _redirect("/settings/relation-types", error=exc.detail)
    return _redirect("/settings/relation-types", notice="Тип связи удалён")


@router.get("/settings/providers", response_class=HTMLResponse)
async def settings_providers_page(request: Request) -> HTMLResponse:
    settings = get_settings()
    return _render(
        request,
        "settings_providers.html",
        {
            "providers": _provider_cards(settings),
            "provider_timeout": settings.provider_request_timeout,
            "active": "settings",
        },
    )


@router.get("/settings/interface", response_class=HTMLResponse)
async def settings_interface_page(request: Request) -> HTMLResponse:
    settings = get_settings()
    return _render(
        request,
        "settings_interface.html",
        {"timezone": settings.tz, "active": "settings"},
    )


@router.get("/settings/database", response_class=HTMLResponse)
async def settings_database_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    counts = await database_service.database_table_counts(session)
    return _render(
        request,
        "settings_database.html",
        {
            "counts": counts,
            "export_version": database_service.EXPORT_VERSION,
            "max_import_mb": database_service.MAX_IMPORT_MB,
            "active": "settings",
        },
    )


@router.get("/settings/database/export")
async def settings_database_export(session: AsyncSession = Depends(get_db)) -> Response:
    payload = await database_service.export_database(session)
    return Response(
        content=database_service.encode_database_export(payload),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{database_service.export_filename()}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/settings/database/import")
async def settings_database_import(
    request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        return _redirect("/settings/database", error="Выберите файл экспорта")
    data = await upload.read(database_service.MAX_IMPORT_BYTES + 1)
    try:
        payload = database_service.parse_database_import(data)
        counts = await database_service.import_database(session, payload)
    except DomainError as exc:
        return _redirect("/settings/database", error=exc.detail)
    return _redirect(
        "/settings/database",
        notice=(
            f"База данных импортирована: сущностей — {counts.get('entities', 0)}, "
            f"связей — {counts.get('entity_relations', 0)}, списков — {counts.get('lists', 0)}"
        ),
    )


def _optional_positive_int(value: str | None, *, label: str) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ValidationError(f"{label} должен быть целым числом") from exc
    if parsed < 1:
        raise ValidationError(f"{label} должен быть положительным")
    return parsed


@router.get("/settings/posters", response_class=HTMLResponse)
async def settings_posters_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    stats = await posters_service.poster_stats(session)
    refresh_stats = await refresh_service.refresh_missing_stats(session, settings)
    return _render(
        request,
        "settings_posters.html",
        {
            "stats": stats,
            "export_version": posters_service.POSTERS_VERSION,
            "max_archive_mb": posters_service.MAX_POSTER_ARCHIVE_MB,
            "refresh_stats": refresh_stats,
            "providers_ready": bool(refresh_service.provider_templates_ready(settings)),
            "active": "settings",
        },
    )


@router.get("/settings/posters/export")
async def settings_posters_export(request: Request, session: AsyncSession = Depends(get_db)) -> Response:
    try:
        from_id = _optional_positive_int(request.query_params.get("from_id"), label="Начальный ID")
        to_id = _optional_positive_int(request.query_params.get("to_id"), label="Конечный ID")
        manifest = await posters_service.collect_poster_manifest(session, from_id=from_id, to_id=to_id)
    except DomainError as exc:
        return _redirect("/settings/posters", error=exc.detail)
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


@router.post("/settings/posters/import")
async def settings_posters_import(
    request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        return _redirect("/settings/posters", error="Выберите ZIP-архив постеров")
    replace = str(form.get("replace") or "").lower() in {"1", "true", "on", "yes"}
    try:
        report = await posters_service.import_posters_archive(session, upload.file, replace=replace)
    except DomainError as exc:
        return _redirect("/settings/posters", error=exc.detail)
    finally:
        await upload.close()
    notice = (
        f"Постеры импортированы: добавлено — {report['created']}, "
        f"обновлено — {report['updated']}, пропущено (уже есть) — {report['skipped_existing']}, "
        f"без сущностей — {report['skipped_missing_entity']}"
    )
    return _redirect("/settings/posters", notice=notice)


@router.post("/settings/posters/reload")
async def settings_posters_reload(
    request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    raw_limit = str(form.get("limit") or "100").strip()
    try:
        limit = int(raw_limit)
    except ValueError:
        return _redirect("/settings/posters", error="Лимит должен быть целым числом")
    if limit < 1 or limit > 1000:
        return _redirect("/settings/posters", error="Лимит должен быть от 1 до 1000")
    job = await jobs_service.create_job(session, "reload_posters", {"limit": limit})
    return _redirect(
        "/settings/posters",
        notice=f"Задание #{job.id} на докачку отсутствующих постеров поставлено в очередь",
    )


def _parse_refresh_form(form: Any) -> tuple[int, bool]:
    raw_limit = str(form.get("limit") or "25").strip()
    try:
        limit = int(raw_limit)
    except ValueError as exc:
        raise ValidationError("Лимит должен быть целым числом") from exc
    if limit < 1 or limit > refresh_service.MAX_REFRESH_LIMIT:
        raise ValidationError(f"Лимит должен быть от 1 до {refresh_service.MAX_REFRESH_LIMIT}")
    retry_failed = str(form.get("retry_failed") or "").lower() in {"1", "true", "on", "yes"}
    return limit, retry_failed


async def _create_refresh_job(
    request: Request,
    session: AsyncSession,
    *,
    scope: str,
    error_path: str,
) -> RedirectResponse:
    form = await request.form()
    try:
        limit, retry_failed = _parse_refresh_form(form)
    except DomainError as exc:
        return _redirect(error_path, error=exc.detail)
    settings = get_settings()
    if not refresh_service.provider_templates_ready(settings):
        return _redirect(error_path, error="Нет настроенных провайдеров для обновления данных")
    job = await jobs_service.create_job(
        session,
        "refresh_missing",
        {"scope": scope, "limit": limit, "retry_failed": retry_failed},
    )
    if scope == "tags":
        notice = f"Задание #{job.id} на поиск и обновление жанров и тегов поставлено в очередь"
    else:
        label = "обложек" if scope == "posters" else "связей"
        notice = f"Задание #{job.id} на поиск недостающих {label} поставлено в очередь"
    return _redirect("/jobs", notice=notice)


@router.get("/settings/tags", response_class=HTMLResponse)
async def settings_tags_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    refresh_stats = await refresh_service.refresh_missing_stats(session, settings)
    return _render(
        request,
        "settings_tags.html",
        {
            "refresh_stats": refresh_stats,
            "providers_ready": bool(refresh_service.provider_templates_ready(settings, "tags")),
            "active": "settings",
        },
    )


@router.post("/settings/posters/enrich")
async def settings_posters_enrich(
    request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    return await _create_refresh_job(request, session, scope="posters", error_path="/settings/posters")


@router.post("/settings/relations/enrich")
async def settings_relations_enrich(
    request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    return await _create_refresh_job(request, session, scope="relations", error_path="/settings/relations")


@router.post("/settings/tags/enrich")
async def settings_tags_enrich(request: Request, session: AsyncSession = Depends(get_db)) -> RedirectResponse:
    return await _create_refresh_job(request, session, scope="tags", error_path="/settings/tags")


@router.get("/settings/collections", response_class=HTMLResponse)
async def settings_collections_page(
    request: Request, session: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    settings = get_settings()
    stats = await collections_service.collection_stats(session, settings)
    return _render(
        request,
        "settings_collections.html",
        {
            "stats": stats,
            "tmdb_configured": provider_configured("tmdb", settings),
            "active": "settings",
        },
    )


@router.post("/settings/collections/check")
async def settings_collections_check(
    request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    form = await request.form()
    try:
        limit, retry_failed = _parse_refresh_form(form)
    except DomainError as exc:
        return _redirect("/settings/collections", error=exc.detail)
    job = await jobs_service.create_job(
        session,
        "check_collections",
        {"limit": limit, "retry_failed": retry_failed},
    )
    return _redirect(
        "/jobs",
        notice=f"Задание #{job.id} на проверку связей с коллекциями поставлено в очередь",
    )


# ---------- Импорт из провайдеров ----------


def _provider_key_set(code: str, settings: Settings) -> bool:
    if code == "tmdb":
        return bool(settings.tmdb_api_key.strip())
    if code == "googlebooks":
        return bool(settings.google_books_api_key.strip())
    if code == "omdb":
        return bool(settings.omdb_api_key.strip())
    if code == "musicbrainz":
        return bool(settings.musicbrainz_user_agent.strip())
    if code == "discogs":
        return bool(settings.discogs_token.strip())
    return True


def _provider_cards(settings: Settings) -> list[dict[str, Any]]:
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
            "key_set": _provider_key_set(info.code, settings),
        }
        for info in PROVIDER_INFO.values()
    ]


@router.get("/import", response_class=HTMLResponse)
async def import_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    categories = await entity_service.list_categories(session)
    return _render(
        request,
        "import.html",
        {
            "providers": _provider_cards(settings),
            "categories": categories,
            "active": "import",
        },
    )


@router.post("/import/search", response_class=HTMLResponse)
async def import_search_partial(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    form = await request.form()
    provider = _form_text(form, "provider") or None
    query = _form_text(form, "query")
    category_id = _to_int(_form_text(form, "category_id"))
    limit = _to_int(_form_text(form, "limit")) or 10
    limit = min(max(limit, 1), 50)
    error: str | None = None
    candidates: list[Any] = []
    errors: list[str] = []
    if not query:
        error = "Введите запрос для поиска"
    else:
        try:
            response = await enrichment.provider_search(
                session,
                settings,
                ProviderSearchRequest(query=query, provider=provider, category_id=category_id, limit=limit),
            )
            candidates = list(response.candidates)
            errors = list(response.errors)
        except DomainError as exc:
            error = exc.detail
    return _render(
        request,
        "partials/provider_results.html",
        {
            "candidates": candidates,
            "errors": errors,
            "search_error": error,
            "provider": provider or "",
            "query": query,
            "category_id": category_id,
        },
    )


def _import_error_response(request: Request, message: str) -> Any:
    if _is_htmx(request):
        return _render(request, "partials/import_status.html", {"import_error": message})
    return _redirect("/import", error=message)


@router.post("/import/apply")
async def import_apply(request: Request, session: AsyncSession = Depends(get_db)) -> Any:
    settings = get_settings()
    form = await request.form()
    provider = _form_text(form, "provider")
    external_id = _form_text(form, "external_id")
    category_id = _to_int(_form_text(form, "category_id"))
    entity_id_input = _to_int(_form_text(form, "entity_id"))
    template = _form_text(form, "template") or None
    mode = _parse_apply_mode(_form_text(form, "mode"))
    download_media = bool(form.get("download_media"))
    if not provider or not external_id:
        return _import_error_response(request, "Не выбрана запись провайдера")
    try:
        entity_id, report = await enrichment.apply_provider_request(
            session,
            settings,
            ProviderApplyRequest(
                provider=provider,
                external_id=external_id,
                entity_id=entity_id_input,
                category_id=category_id,
                template=template,
                mode=mode,
                download_media=download_media,
            ),
        )
    except (DomainError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
        return _import_error_response(request, detail)
    entity = await entity_service.get_entity(session, entity_id)
    action = "создана" if report.get("action") == "created" else "обновлена"
    notice = (
        f"Сущность «{entity.title}» {action}; связанных сущностей создано: "
        f"{report.get('related_entities_created', 0)}, связей: {report.get('relations_created', 0)}"
    )
    warnings = report.get("warnings") or []
    if warnings:
        notice += f". Предупреждения: {'; '.join(warnings[:3])}"
    if _is_htmx(request):
        return _render(
            request,
            "partials/import_status.html",
            {"import_error": None, "message": notice, "entity": entity},
        )
    return _redirect(f"/entity/{entity.id}", notice=notice)


@router.post("/import/add-source")
async def import_add_source(request: Request, session: AsyncSession = Depends(get_db)) -> Any:
    form = await request.form()
    provider = _form_text(form, "provider")
    external_id = _form_text(form, "external_id")
    url = _form_text(form, "url") or _form_text(form, "source_url") or None
    entity_ref = _form_text(form, "entity_ref")
    entity_id_input = _to_int(_form_text(form, "entity_id"))

    def error_response(message: str) -> Any:
        if _is_htmx(request):
            return _render(request, "partials/import_status.html", {"import_error": message})
        return _redirect("/import", error=message)

    if not provider or not external_id:
        return error_response("Не выбран источник провайдера")
    try:
        if entity_id_input is not None:
            target = await entity_service.get_entity(session, entity_id_input)
        else:
            target = await _resolve_entity_by_ref(session, entity_ref)
        action, entity = await review_service.add_entity_source(
            session,
            entity_id=target.id,
            provider_name=provider,
            external_id=external_id,
            url=url,
        )
    except (DomainError, ValidationError) as exc:
        return error_response(exc.detail)
    prefix = "Источник уже привязан: " if action == "existing" else "Источник добавлен: "
    notice = f"{prefix}{provider.strip().lower()}: {external_id.strip()}"
    if _is_htmx(request):
        return _render(
            request,
            "partials/import_status.html",
            {"import_error": None, "message": notice, "entity": entity},
        )
    return _redirect(f"/entity/{entity.id}", notice=notice)


@router.post("/import/apply-bulk")
async def import_apply_bulk(request: Request, session: AsyncSession = Depends(get_db)) -> Any:
    """Фоновый импорт выбранных чекбоксами кандидатов (без перезагрузки списка)."""
    form = await request.form()
    selected = [str(value) for value in form.getlist("selected")]
    mode = _parse_apply_mode(_form_text(form, "mode"))
    download_media = bool(form.get("download_media"))
    items = _parse_import_selection(selected)
    error: str | None = None
    if not items:
        error = "Выберите хотя бы одну запись для импорта"
    elif len(items) > 100:
        error = "За один раз можно импортировать не более 100 записей"
    if error:
        if _is_htmx(request):
            return _render(request, "partials/import_status.html", {"import_error": error})
        return _redirect("/import", error=error)
    batch = ImportBatchRequest(items=items, mode=mode, download_media=download_media)
    job = await jobs_service.create_job(session, "import_batch", batch.model_dump(mode="json"))
    if _is_htmx(request):
        context = _job_status_context(job)
        context["requested_total"] = len(items)
        return _render(request, "partials/job_status.html", context)
    return _redirect(
        "/jobs", notice=f"Фоновый импорт {len(items)} записей поставлен в очередь (задание #{job.id})"
    )


def _parse_batch_lines(raw: str) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    problems: list[str] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            problems.append(f"Строка {number}: нужен формат «провайдер external_id [категория]»")
            continue
        item: dict[str, Any] = {"provider": parts[0], "external_id": parts[1]}
        if len(parts) >= 3:
            item["category"] = parts[2]
        rows.append(item)
    return rows, problems


@router.post("/import/by-id", response_class=HTMLResponse)
async def import_by_id_partial(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    form = await request.form()
    reference = _form_text(form, "reference")
    provider = _form_text(form, "provider") or None
    category_id = _to_int(_form_text(form, "category_id"))
    mode = _parse_apply_mode(_form_text(form, "mode"))
    download_media = bool(form.get("download_media"))
    dry_run = bool(form.get("dry_run"))

    def render_result(context: dict[str, Any]) -> HTMLResponse:
        return _render(request, "partials/import_by_id_result.html", context)

    parsed: ProviderReference | None = None
    try:
        category = None
        if category_id is not None:
            category = await entity_service.resolve_category(session, category_id, None)
        parsed = parse_provider_reference(
            reference,
            provider_hint=provider,
            template_hint=category.template if category is not None else None,
        )
    except (DomainError, ValidationError) as exc:
        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
        return render_result({"error": detail, "reference": reference})
    item: dict[str, Any] = {
        "provider": parsed.provider,
        "external_id": parsed.external_id,
    }
    if parsed.template:
        item["template"] = parsed.template
    if category_id is not None:
        item["category_id"] = category_id
    try:
        report = await enrichment.import_batch(
            session,
            settings,
            ImportBatchRequest(
                items=[item],
                mode=mode,
                download_media=download_media,
                dry_run=dry_run,
            ),
        )
    except (DomainError, ValidationError) as exc:
        detail = exc.detail if isinstance(exc, DomainError) else str(exc)
        return render_result({"error": detail, "parsed": parsed})
    if report["errors"]:
        detail = str(report["errors"][0].get("error") or "Ошибка импорта")
        return render_result({"error": detail, "parsed": parsed, "reference": reference})
    item_report = report["items"][0] if report["items"] else None
    if dry_run:
        return render_result(
            {
                "dry_run": True,
                "plan": item_report,
                "parsed": parsed,
            }
        )
    entity_id = item_report.get("entity_id") if item_report else None
    entity = None
    if entity_id is not None:
        try:
            entity = await entity_service.get_entity(session, int(entity_id))
        except DomainError:
            entity = None
    action = "создана" if item_report and item_report.get("action") == "created" else "обновлена"
    title = (
        str(item_report.get("title"))
        if item_report and item_report.get("title")
        else (entity.title if entity is not None else parsed.external_id)
    )
    notice = f"Сущность «{title}» {action} из {parsed.provider}: {parsed.external_id}"
    if item_report is not None:
        notice += (
            f"; связанных сущностей создано: {item_report.get('related_entities_created', 0)}, "
            f"связей: {item_report.get('relations_created', 0)}"
        )
    warnings = list(item_report.get("warnings") or []) if item_report is not None else []
    return render_result(
        {
            "dry_run": False,
            "entity": entity,
            "entity_id": entity.id if entity is not None else None,
            "notice": notice,
            "warnings": warnings,
            "report": item_report,
            "parsed": parsed,
        }
    )


@router.post("/import/batch", response_class=HTMLResponse)
async def import_batch_partial(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    form = await request.form()
    raw_lines = _form_text(form, "batch_lines")
    dry_run = bool(form.get("dry_run"))
    download_media = bool(form.get("download_media"))
    batch_mode = _parse_apply_mode(_form_text(form, "mode"))
    rows, problems = _parse_batch_lines(raw_lines)
    report: dict[str, Any] | None = None
    error: str | None = None
    if not rows and not problems:
        error = "Добавьте хотя бы одну строку"
    elif len(rows) > 100:
        error = "За один раз можно импортировать не более 100 записей"
    elif rows:
        try:
            report = await enrichment.import_batch(
                session,
                settings,
                ImportBatchRequest(
                    items=rows, mode=batch_mode, download_media=download_media, dry_run=dry_run
                ),
            )
        except DomainError as exc:
            error = exc.detail
    return _render(
        request,
        "partials/import_report.html",
        {"report": report, "problems": problems, "batch_error": error, "dry_run": dry_run},
    )


def _parse_resolve_lines(raw: str) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    problems: list[str] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        title = parts[0]
        if not title:
            problems.append(f"Строка {number}: пустое название")
            continue
        item: dict[str, Any] = {"title": title}
        if len(parts) > 1 and parts[1]:
            if parts[1][:4].isdigit():
                item["year"] = int(parts[1][:4])
            else:
                problems.append(f"Строка {number}: год указан не цифрами")
        rows.append(item)
    return rows, problems


@router.post("/import/resolve", response_class=HTMLResponse)
async def import_resolve_partial(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    settings = get_settings()
    form = await request.form()
    raw_lines = _form_text(form, "resolve_lines")
    provider = _form_text(form, "provider") or None
    category_id = _to_int(_form_text(form, "category_id"))
    rows, problems = _parse_resolve_lines(raw_lines)
    if category_id is not None:
        for row in rows:
            row["category_id"] = category_id
    result: dict[str, Any] | None = None
    error: str | None = None
    if not rows and not problems:
        error = "Добавьте хотя бы одну строку"
    elif len(rows) > 100:
        error = "За один раз можно обработать не более 100 строк"
    elif rows:
        try:
            result = await enrichment.resolve_import(
                session,
                settings,
                ResolveImportRequest(items=rows, provider=provider),
            )
        except DomainError as exc:
            error = exc.detail
    return _render(
        request,
        "partials/resolve_results.html",
        {
            "result": result,
            "problems": problems,
            "resolve_error": error,
            "category_id": category_id,
        },
    )


# ---------- Задания ----------


def _job_cards(jobs: list[Job]) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for job in jobs:
        cards.append(
            {
                "job": job,
                "payload_pretty": json.dumps(job.payload or {}, ensure_ascii=False, indent=2),
                "result_pretty": (json.dumps(job.result, ensure_ascii=False, indent=2) if job.result else ""),
            }
        )
    return cards


@router.get("/jobs", response_class=HTMLResponse)
async def jobs_page(request: Request, session: AsyncSession = Depends(get_db)) -> HTMLResponse:
    jobs = await jobs_service.list_jobs(session, limit=100)
    return _render(request, "jobs.html", {"jobs": _job_cards(jobs), "active": "jobs"})


@router.get("/jobs/{job_id}/status", response_class=HTMLResponse)
async def job_status_partial(
    job_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    """Фрагмент статуса задания для HTMX-опроса без перезагрузки страницы."""
    try:
        job = await jobs_service.get_job(session, job_id)
    except NotFoundError as exc:
        return _render(
            request,
            "partials/job_status.html",
            {"job": None, "job_error": exc.detail},
        )
    return _render(request, "partials/job_status.html", _job_status_context(job))


@router.post("/jobs/{job_id}/delete")
async def job_delete(
    job_id: int, request: Request, session: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    try:
        job = await jobs_service.get_job(session, job_id)
        if job.status == "running":
            return _redirect("/jobs", error="Нельзя удалить выполняющееся задание")
        await session.delete(job)
        await session.commit()
    except DomainError as exc:
        return _redirect("/jobs", error=exc.detail)
    return _redirect("/jobs", notice="Задание удалено")


@router.post("/admin/reindex")
async def admin_reindex(request: Request, session: AsyncSession = Depends(get_db)) -> RedirectResponse:
    job = await jobs_service.create_job(session, "reindex", {})
    return _redirect("/jobs", notice=f"Задание #{job.id} на переиндексацию поиска поставлено в очередь")
