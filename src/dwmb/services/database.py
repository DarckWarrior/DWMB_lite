from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Integer,
    Numeric,
    Table,
    Text,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from dwmb.db.base import Base
from dwmb.db.models import Entity
from dwmb.services.errors import ValidationError
from dwmb.services.search import refresh_search_document

EXPORT_FORMAT = "dwmb-lite-db"
EXPORT_VERSION = 1
MAX_IMPORT_BYTES = 100 * 1024 * 1024
MAX_IMPORT_MB = MAX_IMPORT_BYTES // (1024 * 1024)

# Порядок таблиц учитывает внешние ключи: родительские таблицы идут первыми.
# entity_search_documents не экспортируется: документ пересобирается из данных
# сущностей, названий и связей после импорта.
EXPORT_TABLES: tuple[str, ...] = (
    "categories",
    "relation_types",
    "entities",
    "entity_titles",
    "external_ids",
    "entity_relations",
    "media_assets",
    "user_ratings",
    "reviews",
    "lists",
    "list_items",
    "source_records",
    "jobs",
)
SEARCH_TABLE = "entity_search_documents"


def _table(name: str) -> Table:
    return Base.metadata.tables[name]


IDENTITY_TABLES: tuple[str, ...] = tuple(
    name for name in EXPORT_TABLES if any(column.identity is not None for column in _table(name).columns)
)


def _export_value(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


async def export_database(session: AsyncSession) -> dict[str, Any]:
    """Возвращает согласованный снимок всех таблиц БД (кроме поискового индекса)."""
    tables_data: dict[str, list[dict[str, Any]]] = {}
    try:
        # REPEATABLE READ гарантирует, что все таблицы сняты на одном снимке,
        # даже если worker в этот момент создаёт или изменяет сущности.
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        for name in EXPORT_TABLES:
            table = _table(name)
            result = await session.execute(select(table).order_by(*table.primary_key.columns))
            tables_data[name] = [
                {key: _export_value(value) for key, value in row.items()} for row in result.mappings()
            ]
    finally:
        await session.rollback()
    return {
        "app": "DWMB lite",
        "format": EXPORT_FORMAT,
        "format_version": EXPORT_VERSION,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "tables": tables_data,
    }


def export_filename(now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d_%H%M%S")
    return f"dwmb-lite-db-{stamp}.json"


def encode_database_export(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Недопустимое значение {token} в JSON")


def parse_database_import(data: bytes) -> dict[str, Any]:
    if not data:
        raise ValidationError("Файл экспорта пуст")
    if len(data) > MAX_IMPORT_BYTES:
        raise ValidationError(f"Файл экспорта слишком большой (максимум {MAX_IMPORT_MB} МБ)")
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        payload = json.loads(data, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        if isinstance(exc, json.JSONDecodeError):
            detail = f"Файл не является корректным JSON (строка {exc.lineno}, столбец {exc.colno})"
        else:
            detail = "Файл не является корректным JSON в кодировке UTF-8"
        raise ValidationError(detail) from exc
    except ValueError as exc:
        raise ValidationError("Файл содержит недопустимые числовые значения JSON") from exc
    if not isinstance(payload, dict):
        raise ValidationError("Некорректный формат файла: ожидается JSON-объект экспорта DWMB lite")
    return payload


def _convert_value(value: Any, column: Any, context: str) -> Any:
    if value is None:
        if not column.nullable:
            raise ValidationError(f"{context}: поле «{column.name}» не может быть пустым")
        return None
    col_type = column.type
    if isinstance(col_type, DateTime):
        if not isinstance(value, str):
            raise ValidationError(f"{context}: поле «{column.name}» должно быть датой-временем ISO 8601")
        try:
            return datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValidationError(
                f"{context}: поле «{column.name}» содержит некорректную дату-время"
            ) from exc
    if isinstance(col_type, Date):
        if not isinstance(value, str):
            raise ValidationError(f"{context}: поле «{column.name}» должно быть датой ISO 8601")
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValidationError(f"{context}: поле «{column.name}» содержит некорректную дату") from exc
    if isinstance(col_type, Boolean):
        if not isinstance(value, bool):
            raise ValidationError(f"{context}: поле «{column.name}» должно быть логическим")
        return value
    if isinstance(col_type, Integer | BigInteger):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(f"{context}: поле «{column.name}» должно быть целым числом")
        return value
    if isinstance(col_type, Numeric):
        if isinstance(value, bool) or not isinstance(value, int | float | str):
            raise ValidationError(f"{context}: поле «{column.name}» должно быть числом")
        try:
            parsed = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValidationError(f"{context}: поле «{column.name}» содержит некорректное число") from exc
        if not parsed.is_finite():
            raise ValidationError(f"{context}: поле «{column.name}» содержит некорректное число")
        return parsed
    if isinstance(col_type, Text):
        if not isinstance(value, str):
            raise ValidationError(f"{context}: поле «{column.name}» должно быть строкой")
        return value
    if isinstance(col_type, JSONB):
        return value
    return value


def _validate_database_payload(payload: Any) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise ValidationError("Некорректный формат файла: ожидается JSON-объект экспорта DWMB lite")
    if payload.get("format") != EXPORT_FORMAT:
        raise ValidationError("Неизвестный формат файла: ожидается экспорт базы данных DWMB lite")
    version = payload.get("format_version")
    if isinstance(version, bool) or version != EXPORT_VERSION:
        raise ValidationError(
            f"Неподдерживаемая версия формата {version!r}; поддерживается версия {EXPORT_VERSION}"
        )
    raw_tables = payload.get("tables")
    if not isinstance(raw_tables, dict):
        raise ValidationError("В файле отсутствует раздел tables с таблицами базы данных")

    expected = set(EXPORT_TABLES)
    actual = set(raw_tables)
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing:
        raise ValidationError(
            "В файле не хватает таблиц: "
            + ", ".join(missing)
            + " (возможно, файл создан другой версией DWMB lite)"
        )
    if extra:
        raise ValidationError("В файле есть неизвестные таблицы: " + ", ".join(extra))

    converted: dict[str, list[dict[str, Any]]] = {}
    for name in EXPORT_TABLES:
        raw_rows = raw_tables[name]
        if not isinstance(raw_rows, list):
            raise ValidationError(f"Таблица «{name}» должна быть массивом строк")
        columns = {column.name: column for column in _table(name).columns}
        column_names = set(columns)
        rows: list[dict[str, Any]] = []
        for index, raw_row in enumerate(raw_rows, start=1):
            context = f"Таблица «{name}», строка {index}"
            if not isinstance(raw_row, dict):
                raise ValidationError(f"{context}: ожидается объект")
            keys = set(raw_row)
            if keys != column_names:
                missing_cols = sorted(column_names - keys)
                extra_cols = sorted(keys - column_names)
                details: list[str] = []
                if missing_cols:
                    details.append("не хватает полей: " + ", ".join(missing_cols))
                if extra_cols:
                    details.append("лишние поля: " + ", ".join(extra_cols))
                raise ValidationError(f"{context}: " + "; ".join(details))
            rows.append(
                {
                    col_name: _convert_value(raw_row[col_name], column, context)
                    for col_name, column in columns.items()
                }
            )
        converted[name] = rows
    return converted


async def database_table_counts(session: AsyncSession) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in EXPORT_TABLES:
        table = _table(name)
        value = await session.scalar(select(func.count()).select_from(table))
        counts[name] = int(value or 0)
    return counts


async def _reset_identity_sequences(session: AsyncSession) -> None:
    for name in IDENTITY_TABLES:
        await session.execute(
            text(
                f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), "
                f"COALESCE((SELECT max(id) FROM {name}), 0) + 1, false)"
            )
        )


async def import_database(session: AsyncSession, payload: Any) -> dict[str, int]:
    """Полностью заменяет данные БД содержимым экспорта в одной транзакции."""
    tables = _validate_database_payload(payload)
    truncate_names = ", ".join((*EXPORT_TABLES, SEARCH_TABLE))
    try:
        await session.execute(text(f"TRUNCATE TABLE {truncate_names} CASCADE"))
        for name in EXPORT_TABLES:
            rows = tables[name]
            if rows:
                await session.execute(insert(_table(name)), rows)
        entity_ids = list((await session.scalars(select(Entity.id).order_by(Entity.id))).all())
        for entity_id in entity_ids:
            await refresh_search_document(session, int(entity_id))
        await _reset_identity_sequences(session)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        detail = str(getattr(exc, "orig", exc))[:400]
        raise ValidationError(f"Данные не прошли проверку целостности БД: {detail}") from exc
    except SQLAlchemyError as exc:
        await session.rollback()
        detail = str(getattr(exc, "orig", exc))[:400]
        raise ValidationError(f"Ошибка импорта в базу данных: {detail}") from exc
    except Exception:
        await session.rollback()
        raise
    return {name: len(tables[name]) for name in EXPORT_TABLES}
