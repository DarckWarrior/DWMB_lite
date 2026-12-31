from __future__ import annotations

import json
import re
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.config import Settings
from dwmb.db.models import Entity, EntityRelation, ExternalId
from dwmb.domain import FIELD_LABELS, TEMPLATE_FIELDS, humanize_field
from dwmb.providers import PROVIDER_INFO, ProviderError, build_provider, make_http_client
from dwmb.providers.base import ProviderPayload
from dwmb.schemas import EntityUpdate, ExternalIdInput, TitleInput
from dwmb.services import enrichment
from dwmb.services import entities as entity_service
from dwmb.services import relation_types as relation_types_service
from dwmb.services.entities import (
    _ensure_external_ids_free,
    _normalize_external_inputs,
    get_entity,
    update_entity,
)
from dwmb.services.errors import ConflictError, DomainError, ValidationError
from dwmb.services.media import (
    delete_entity_role_media,
    existing_asset,
    fetch_and_store_image,
)
from dwmb.services.search import refresh_search_document

REVIEW_MODES: dict[str, str] = {
    "merge": "Сложить",
    "fill_empty": "Дополнить",
    "replace": "Заменить",
}

_LIST_META_KEYS = frozenset(
    {
        "genres",
        "keywords",
        "countries",
        "languages",
        "occupations",
        "external_ratings",
        "awards",
    }
)
_COMMA_MERGE_KEYS = frozenset({"studio", "network", "publisher", "label"})


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _meta_kind(key: str, current: Any, new: Any) -> str:
    if key in _LIST_META_KEYS or isinstance(current, (list, tuple)) or isinstance(new, (list, tuple)):
        return "list"
    if isinstance(current, dict) or isinstance(new, dict):
        return "json"
    if isinstance(current, bool) or isinstance(new, bool):
        return "bool"
    if isinstance(current, (int, float)) or isinstance(new, (int, float)):
        return "number"
    return "text"


def _serialize_meta(value: Any, kind: str) -> str:
    if _is_empty(value):
        return ""
    if kind == "list":
        if isinstance(value, (list, tuple)):
            return ", ".join(str(item).strip() for item in value if str(item).strip())
        return str(value)
    if kind == "json":
        return json.dumps(value, ensure_ascii=False, indent=2)
    if kind == "bool":
        return "да" if value else "нет"
    return str(value)


def _serialize_titles(titles: list[tuple[str, str | None]]) -> str:
    lines: list[str] = []
    for title, language_code in titles:
        clean = title.strip()
        if not clean:
            continue
        lines.append(f"{clean} | {language_code}" if language_code else clean)
    return "\n".join(lines)


def _parse_titles(raw: str) -> list[TitleInput]:
    result: list[TitleInput] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        language_code: str | None = None
        if "|" in text:
            text, language_raw = text.split("|", 1)
            text = text.strip()
            language_code = language_raw.strip() or None
        if text:
            result.append(TitleInput(title=text, language_code=language_code, title_type="alternative"))
    return result


def _serialize_external_ids(items: list[Any]) -> str:
    lines: list[str] = []
    for item in items:
        provider = str(getattr(item, "provider", "")).strip().lower()
        external_id = str(getattr(item, "external_id", "")).strip()
        if not provider or not external_id:
            continue
        url = str(getattr(item, "url", "") or "").strip()
        line = f"{provider}: {external_id}"
        if url:
            line += f" | {url}"
        lines.append(line)
    return "\n".join(lines)


def _parse_external_ids(raw: str) -> list[ExternalIdInput]:
    result: list[ExternalIdInput] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        url: str | None = None
        if "|" in text:
            text, url_raw = text.split("|", 1)
            text = text.strip()
            url = url_raw.strip() or None
        if ":" not in text:
            raise ValidationError(f"Неверный формат внешнего ID: {line.strip()}")
        provider, external_id = text.split(":", 1)
        provider = provider.strip().lower()
        external_id = external_id.strip()
        if not provider or not external_id:
            raise ValidationError(f"Неверный формат внешнего ID: {line.strip()}")
        result.append(ExternalIdInput(provider=provider, external_id=external_id, url=url))
    return result


def _parse_list_text(raw: str) -> list[str]:
    values = [part.strip() for part in re.split(r"[,\n]", raw) if part.strip()]
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _unique_list(existing: Any, extra: Any) -> list[Any]:
    result: list[Any] = []
    seen: set[str] = set()
    for source in (existing, extra):
        if _is_empty(source):
            continue
        values = list(source) if isinstance(source, (list, tuple)) else [source]
        for item in values:
            if _is_empty(item):
                continue
            key = str(item).strip().casefold()
            if key and key not in seen:
                seen.add(key)
                result.append(item)
    return result


def _parse_int_or_none(raw: str, label: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError as exc:
        raise ValidationError(f"Поле «{label}» должно быть целым числом") from exc


def _parse_number(raw: str, label: str) -> int | float | None:
    text = raw.strip().replace(",", ".")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise ValidationError(f"Поле «{label}» должно быть числом") from exc
    return int(value) if value.is_integer() else value


def _parse_bool(raw: str) -> bool | None:
    text = raw.strip().casefold()
    if not text:
        return None
    if text in {"да", "true", "1", "yes", "on"}:
        return True
    if text in {"нет", "false", "0", "no", "off"}:
        return False
    raise ValidationError(f"Некорректное логическое значение: {raw.strip()}")


def _parse_meta_value(raw: str, kind: str, label: str) -> Any:
    if kind == "list":
        return _parse_list_text(raw)
    if not raw.strip():
        return None
    if kind == "json":
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"Некорректный JSON в поле «{label}»") from exc
    if kind == "bool":
        return _parse_bool(raw)
    if kind == "number":
        return _parse_number(raw, label)
    return raw.strip()


def _merge_paragraphs(current: str | None, new: str | None) -> str | None:
    cur = (current or "").strip()
    incoming = (new or "").strip()
    if not cur:
        return incoming or None
    if not incoming:
        return cur
    if incoming.casefold() in cur.casefold():
        return cur
    return f"{cur}\n\n{incoming}"


def _merge_comma_text(current: str | None, new: str | None) -> str | None:
    cur = (current or "").strip()
    incoming = (new or "").strip()
    if not cur:
        return incoming or None
    if not incoming:
        return cur
    tokens = [part.strip() for part in re.split(r"[,\n]", f"{cur},{incoming}") if part.strip()]
    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            result.append(token)
    return ", ".join(result) if result else None


def _merge_meta_value(key: str, kind: str, current: Any, new: Any, mode: str) -> Any:
    if mode == "replace":
        return new
    if mode == "fill_empty":
        return current if not _is_empty(current) else new
    if kind == "list":
        return _unique_list(current, new)
    if kind == "text" and key in _COMMA_MERGE_KEYS:
        return _merge_comma_text(
            str(current) if not _is_empty(current) else None,
            str(new) if not _is_empty(new) else None,
        )
    if not _is_empty(current):
        return current
    return new


def _union_external_ids(
    current: list[ExternalIdInput], incoming: list[ExternalIdInput]
) -> list[ExternalIdInput]:
    result: list[ExternalIdInput] = []
    seen: set[tuple[str, str]] = set()
    for item in [*current, *incoming]:
        key = (item.provider.strip().lower(), item.external_id.strip())
        if key[0] and key[1] and key not in seen:
            seen.add(key)
            result.append(
                ExternalIdInput(
                    provider=key[0],
                    external_id=key[1],
                    url=item.url,
                )
            )
    return result


def _relation_lines(
    definitions: dict[str, Any],
    rows: list[tuple[str, str, dict[str, Any]]],
) -> str:
    lines: list[str] = []
    for relation_type, title, attrs in rows:
        definition = definitions.get(relation_type)
        label = definition.forward_label if definition is not None else relation_type
        attrs = attrs or {}
        extra = attrs.get("character") or attrs.get("role") or attrs.get("job")
        suffix = f" ({extra})" if extra else ""
        lines.append(f"{label} → {title}{suffix}")
    return "\n".join(lines)


async def _build_rows(
    session: AsyncSession,
    entity: Entity,
    payload: ProviderPayload,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def add_row(
        key: str,
        label: str,
        kind: str,
        current_text: str,
        new_text: str,
    ) -> None:
        rows.append(
            {
                "key": key,
                "label": label,
                "kind": kind,
                "current_text": current_text,
                "new_text": new_text,
                "changed": current_text != new_text,
                "multiline": kind in {"longtext", "titles", "external_ids", "relations", "json"},
                "readonly": kind == "relations",
            }
        )

    add_row("title", "Название", "text", _text(entity.title), _text(payload.title))
    current_titles = [
        (title.title, title.language_code)
        for title in entity.titles
        if not title.is_primary and title.title.strip()
    ]
    new_titles = [(item.title, item.language_code) for item in payload.titles if item.title.strip()]
    add_row(
        "titles",
        "Другие названия",
        "titles",
        _serialize_titles(current_titles),
        _serialize_titles(new_titles),
    )
    add_row(
        "description",
        "Описание",
        "longtext",
        _text(entity.description),
        _text(payload.description),
    )
    add_row("year", "Год", "number", _text(entity.year), _text(payload.year))
    add_row("end_year", "Год окончания", "number", _text(entity.end_year), _text(payload.end_year))
    add_row(
        "poster_url",
        "Ссылка на обложку",
        "text",
        _text(entity.poster_url),
        _text(payload.poster_url),
    )
    add_row(
        "external_ids",
        "Внешние ID",
        "external_ids",
        _serialize_external_ids(list(entity.external_ids)),
        _serialize_external_ids(list(payload.all_external_ids())),
    )

    current_meta = dict(entity.meta or {})
    new_meta = dict(payload.meta or {})
    ordered_keys: list[str] = []
    for template_field in TEMPLATE_FIELDS.get(entity.category.template, ()):
        if template_field.key in current_meta or template_field.key in new_meta:
            ordered_keys.append(template_field.key)
    for key in sorted(set(current_meta) | set(new_meta)):
        if key not in ordered_keys:
            ordered_keys.append(key)
    for key in ordered_keys:
        current_value = current_meta.get(key)
        new_value = new_meta.get(key)
        if _is_empty(current_value) and _is_empty(new_value):
            continue
        kind = _meta_kind(key, current_value, new_value)
        label = FIELD_LABELS.get(key, humanize_field(key))
        add_row(
            f"meta:{key}",
            label,
            kind,
            _serialize_meta(current_value, kind),
            _serialize_meta(new_value, kind),
        )

    definitions = await relation_types_service.get_relation_type_map(session)
    relation_rows = (
        await session.execute(
            select(EntityRelation.relation_type, Entity.title, EntityRelation.attributes)
            .join(Entity, Entity.id == EntityRelation.to_entity_id)
            .where(EntityRelation.from_entity_id == entity.id)
            .order_by(EntityRelation.id)
        )
    ).all()
    current_relation_rows = [
        (str(row.relation_type), str(row.title), dict(row.attributes or {})) for row in relation_rows
    ]
    new_relation_rows = [
        (related.relation_type, related.title, dict(related.attributes or {})) for related in payload.related
    ]
    add_row(
        "relations",
        "Связи",
        "relations",
        _relation_lines(definitions, current_relation_rows),
        _relation_lines(definitions, new_relation_rows),
    )
    return rows


async def _provider_payload(
    settings: Settings,
    client: httpx.AsyncClient,
    provider_name: str,
    external_id: str,
    template: str | None,
) -> ProviderPayload:
    code = provider_name.strip().lower()
    if code not in PROVIDER_INFO:
        raise DomainError(f"Неизвестный провайдер: {provider_name}")
    provider = build_provider(code, settings, client)
    if not provider.is_configured():
        info = PROVIDER_INFO.get(code)
        env_hint = info.env_var if info else ""
        raise DomainError(f"Провайдер {code} не настроен ({env_hint})")
    try:
        return await provider.fetch(external_id.strip(), template=template)
    except ProviderError as exc:
        raise DomainError(str(exc)) from exc


async def build_enrichment_preview(
    session: AsyncSession,
    settings: Settings,
    *,
    entity_id: int,
    provider_name: str,
    external_id: str,
    template: str | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    entity = await get_entity(session, entity_id)
    detail = await entity_service.get_entity_detail(session, entity_id, include_relations=False)
    code = provider_name.strip().lower()
    async with make_http_client(settings) as client:
        payload = await _provider_payload(
            settings,
            client,
            code,
            external_id,
            template or entity.category.template,
        )
    rows = await _build_rows(session, entity, payload)
    info = PROVIDER_INFO.get(code)
    return {
        "entity": detail,
        "provider": code,
        "provider_label": info.label if info else code,
        "external_id": payload.external_id,
        "template": entity.category.template,
        "payload_title": payload.title,
        "payload_year": payload.year,
        "source_url": source_url or None,
        "rows": rows,
    }


async def add_entity_source(
    session: AsyncSession,
    *,
    entity_id: int,
    provider_name: str,
    external_id: str,
    url: str | None = None,
) -> tuple[str, Entity]:
    entity = await get_entity(session, entity_id)
    code = provider_name.strip().lower()
    ext_id = external_id.strip()
    if not code or not ext_id:
        raise ValidationError("Не указан провайдер или внешний ID")
    existing = await session.scalar(
        select(ExternalId).where(
            ExternalId.provider == code,
            ExternalId.external_id == ext_id,
        )
    )
    if existing is not None:
        if existing.entity_id != entity.id:
            owner = await get_entity(session, int(existing.entity_id))
            raise ConflictError(
                f"Внешний ID {code}:{ext_id} уже привязан к сущности «{owner.title}» (id={owner.id})",
                extra={"existing_entity_id": owner.id, "existing_entity_title": owner.title},
            )
        if url and not existing.url:
            existing.url = url
            await session.commit()
        return "existing", entity
    session.add(
        ExternalId(
            entity_id=entity.id,
            provider=code,
            external_id=ext_id,
            url=(url or "").strip() or None,
        )
    )
    await session.flush()
    await refresh_search_document(session, entity.id)
    await session.commit()
    return "created", await get_entity(session, entity.id)


async def apply_reviewed_enrichment(
    session: AsyncSession,
    settings: Settings,
    *,
    entity_id: int,
    provider_name: str,
    external_id: str,
    template: str | None,
    mode: str,
    selected_fields: list[str],
    current_values: dict[str, str],
    new_values: dict[str, str],
    download_media: bool = True,
) -> dict[str, Any]:
    if mode not in REVIEW_MODES:
        raise ValidationError(f"Неизвестный режим обогащения: {mode}")
    selected = set(selected_fields)
    if not selected:
        raise ValidationError("Выберите хотя бы одно поле для сохранения")
    entity = await get_entity(session, entity_id)
    code = provider_name.strip().lower()
    old_poster_url = entity.poster_url
    warnings: list[str] = []
    updated_fields: list[str] = []
    removed_fields: list[str] = []
    async with make_http_client(settings) as client:
        payload = await _provider_payload(
            settings,
            client,
            code,
            external_id,
            template or entity.category.template,
        )
        rows = await _build_rows(session, entity, payload)
        row_by_key = {row["key"]: row for row in rows}

        def field_text(prefix: str, key: str) -> str:
            source = current_values if prefix == "current" else new_values
            if key in source:
                return source[key]
            row = row_by_key.get(key)
            if row is None:
                return ""
            return str(row[f"{prefix}_text"])

        update_data: dict[str, Any] = {}
        final_title = entity.title
        new_title_raw = field_text("new", "title").strip()
        if "title" in selected:
            current_title_raw = field_text("current", "title").strip()
            final_title = new_title_raw if mode == "replace" else current_title_raw or new_title_raw
            if not final_title:
                raise ValidationError("Название не может быть пустым")
            update_data["title"] = final_title
            if final_title != entity.title:
                updated_fields.append("title")

        extra_titles: list[TitleInput] = []
        if (
            "title" in selected
            and mode == "merge"
            and new_title_raw
            and new_title_raw.casefold() != final_title.casefold()
        ):
            extra_titles.append(TitleInput(title=new_title_raw, title_type="alternative"))
        if "titles" in selected or extra_titles:
            current_titles = _parse_titles(field_text("current", "titles"))
            new_titles = _parse_titles(field_text("new", "titles"))
            if "titles" in selected:
                if mode == "merge":
                    combined_titles = [*current_titles, *new_titles, *extra_titles]
                elif mode == "fill_empty":
                    combined_titles = current_titles if current_titles else new_titles
                else:
                    combined_titles = new_titles
            else:
                combined_titles = [*current_titles, *extra_titles]
            seen_titles: set[str] = {final_title.casefold()}
            final_titles: list[TitleInput] = []
            for item in combined_titles:
                key = item.title.strip().casefold()
                if key and key not in seen_titles:
                    seen_titles.add(key)
                    final_titles.append(item)
            update_data["titles"] = final_titles
            if "titles" in selected:
                old_titles = sorted(
                    title.title.strip().casefold() for title in entity.titles if not title.is_primary
                )
                new_title_keys = sorted(item.title.strip().casefold() for item in final_titles)
                if old_titles != new_title_keys:
                    updated_fields.append("titles")

        if "description" in selected:
            current_description = field_text("current", "description").strip()
            new_description = field_text("new", "description").strip()
            if mode == "replace":
                final_description = new_description or None
            elif mode == "merge":
                final_description = _merge_paragraphs(current_description, new_description)
            else:
                final_description = current_description or new_description or None
            update_data["description"] = final_description
            if final_description != entity.description:
                updated_fields.append("description")

        for field_name, label in (("year", "Год"), ("end_year", "Год окончания")):
            if field_name not in selected:
                continue
            current_number = _parse_int_or_none(field_text("current", field_name), label)
            new_number = _parse_int_or_none(field_text("new", field_name), label)
            if mode == "replace":
                final_number = new_number
            else:
                final_number = current_number if current_number is not None else new_number
            update_data[field_name] = final_number
            if final_number != getattr(entity, field_name):
                updated_fields.append(field_name)

        if "poster_url" in selected:
            current_poster = field_text("current", "poster_url").strip() or None
            new_poster = field_text("new", "poster_url").strip() or None
            final_poster = new_poster if mode == "replace" else current_poster or new_poster
            update_data["poster_url"] = final_poster
            if final_poster != entity.poster_url:
                updated_fields.append("poster_url")

        if "external_ids" in selected:
            current_ext = _parse_external_ids(field_text("current", "external_ids"))
            new_ext = _parse_external_ids(field_text("new", "external_ids"))
            if mode == "merge":
                final_ext = _union_external_ids(current_ext, new_ext)
            elif mode == "fill_empty":
                final_ext = current_ext if current_ext else new_ext
            else:
                final_ext = new_ext
            normalized_ext = _normalize_external_inputs(final_ext)
            await _ensure_external_ids_free(session, normalized_ext, entity_id=entity.id)
            update_data["external_ids"] = normalized_ext
            old_ext_keys = {(item.provider, item.external_id) for item in entity.external_ids}
            new_ext_keys = {(item.provider, item.external_id) for item in normalized_ext}
            if old_ext_keys != new_ext_keys:
                updated_fields.append("external_ids")

        selected_meta_keys = [key.split(":", 1)[1] for key in selected if key.startswith("meta:")]
        new_meta = dict(entity.meta or {})
        if selected_meta_keys:
            for meta_key in selected_meta_keys:
                row_key = f"meta:{meta_key}"
                row = row_by_key.get(row_key)
                if row is None:
                    continue
                kind = str(row["kind"])
                label = str(row["label"])
                current_meta_value = _parse_meta_value(field_text("current", row_key), kind, label)
                new_meta_value = _parse_meta_value(field_text("new", row_key), kind, label)
                merged_value = _merge_meta_value(meta_key, kind, current_meta_value, new_meta_value, mode)
                if _is_empty(merged_value):
                    if meta_key in new_meta:
                        new_meta.pop(meta_key, None)
                        removed_fields.append(f"meta.{meta_key}")
                elif new_meta.get(meta_key) != merged_value:
                    new_meta[meta_key] = merged_value
                    updated_fields.append(f"meta.{meta_key}")
            update_data["meta"] = new_meta

        updated_entity = await update_entity(session, entity.id, EntityUpdate(**update_data))

        media_action: str | None = None
        final_poster_url = (
            update_data.get("poster_url") if "poster_url" in update_data else updated_entity.poster_url
        )
        if download_media and "poster_url" in selected:
            if final_poster_url:
                existing_poster = await existing_asset(session, updated_entity.id, "poster")
                if final_poster_url != old_poster_url or existing_poster is None:
                    asset, warning = await fetch_and_store_image(
                        session,
                        updated_entity,
                        client,
                        final_poster_url,
                        provider=code,
                        role="poster",
                        replace=True,
                    )
                    if warning:
                        warnings.append(warning)
                        media_action = "failed"
                    elif asset is not None:
                        media_action = "stored"
                        await session.commit()
            elif mode == "replace" and old_poster_url:
                removed_media = await delete_entity_role_media(session, updated_entity.id, "poster")
                if removed_media:
                    media_action = "removed"
                    await session.commit()

        relations_removed = 0
        relations_created = 0
        relations_existing = 0
        relations_invalid = 0
        related_entities_created = 0
        if "relations" in selected:
            relation_definitions = await relation_types_service.get_relation_type_map(session)
            updated_entity = await get_entity(session, entity_id)
            if mode == "replace":
                relations_removed, _old_neighbors = await enrichment._clear_replaced_relations(
                    session,
                    updated_entity,
                    payload,
                    old_template=updated_entity.category.template,
                    new_template=updated_entity.category.template,
                    relation_definitions=relation_definitions,
                )
            for related in payload.related:
                try:
                    related_entity, was_created = await enrichment.find_or_create_related(session, related)
                except DomainError as exc:
                    warnings.append(f"Связанная сущность «{related.title}» пропущена: {exc.detail}")
                    continue
                if was_created:
                    related_entities_created += 1
                outcome = await enrichment._ensure_relation(
                    session,
                    updated_entity,
                    related_entity,
                    related,
                    overwrite=mode in {"merge", "replace"},
                    relation_definitions=relation_definitions,
                )
                if outcome == "created":
                    relations_created += 1
                elif outcome == "existing":
                    relations_existing += 1
                elif outcome == "invalid":
                    relations_invalid += 1
                if download_media and related.image_url:
                    _, media_warning = await fetch_and_store_image(
                        session,
                        related_entity,
                        client,
                        related.image_url,
                        provider=code,
                        role="poster",
                        replace=False,
                    )
                    if media_warning:
                        warnings.append(f"Обложка «{related_entity.title}»: {media_warning}")
            await session.flush()
            await refresh_search_document(session, updated_entity.id)
            await session.commit()
            updated_entity = await get_entity(session, updated_entity.id)

    return {
        "entity_id": updated_entity.id,
        "title": updated_entity.title,
        "mode": mode,
        "mode_label": REVIEW_MODES[mode],
        "updated_fields": list(dict.fromkeys(updated_fields)),
        "removed_fields": list(dict.fromkeys(removed_fields)),
        "relations_removed": relations_removed,
        "relations_created": relations_created,
        "relations_existing": relations_existing,
        "relations_invalid": relations_invalid,
        "related_entities_created": related_entities_created,
        "media_action": media_action,
        "warnings": warnings,
    }
