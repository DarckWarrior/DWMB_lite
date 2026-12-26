from __future__ import annotations

import re
import unicodedata

_TRANSLIT: dict[str, str] = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
}
_NON_WORD_RE = re.compile(r"[^\w\s-]", re.UNICODE)
_SPACES_RE = re.compile(r"\s+")


def normalize_title(value: str) -> str:
    """Нормализует название для дедупликации и нечёткого поиска."""
    text = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    text = "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))
    text = text.replace("&", " и ")
    text = _NON_WORD_RE.sub(" ", text)
    return _SPACES_RE.sub(" ", text).strip()


def slugify(value: str) -> str:
    text = (value or "").strip().casefold()
    out: list[str] = []
    for ch in text:
        if ch in _TRANSLIT:
            out.append(_TRANSLIT[ch])
        elif ch.isascii() and (ch.isalnum() or ch in "-_"):
            out.append(ch)
        elif ch.isspace() or ch in "/\\.,:;!?()[]{}+&":
            out.append("-")
    slug = re.sub(r"-{2,}", "-", "".join(out)).strip("-")
    return slug or "item"


def unique_slug(base: str, existing: set[str]) -> str:
    base_slug = slugify(base)
    if base_slug not in existing:
        return base_slug
    index = 2
    while f"{base_slug}-{index}" in existing:
        index += 1
    return f"{base_slug}-{index}"


def parse_list(value: str | None) -> list[str]:
    """Разбирает строку с перечислением через запятую/перенос строки в список уникальных значений."""
    if not value:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;\n]", value):
        item = part.strip()
        if not item:
            continue
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
