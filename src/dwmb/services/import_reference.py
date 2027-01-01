from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from dwmb.providers import PROVIDER_INFO
from dwmb.services.errors import ValidationError

_TMDB_PREFIX_TEMPLATES: dict[str, str] = {
    "movie": "movie",
    "tv": "series",
    "collection": "franchise",
    "season": "season",
}
_MUSICBRAINZ_TEMPLATES: dict[str, str] = {
    "artist": "artist",
    "album": "album",
    "release": "album",
    "song": "song",
    "recording": "song",
    "person": "person",
}
_KNOWN_HOSTS = (
    "themoviedb.org",
    "anilist.co",
    "openlibrary.org",
    "books.google.",
    "musicbrainz.org",
    "music.apple.com",
    "itunes.apple.com",
)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_OL_WORK_RE = re.compile(r"^OL\d+[A-Z]$", re.I)


@dataclass(frozen=True)
class ProviderReference:
    provider: str
    external_id: str
    template: str | None = None


def _looks_like_url(value: str) -> bool:
    lowered = value.casefold()
    if "://" in lowered:
        return True
    if any(host in lowered for host in _KNOWN_HOSTS):
        return True
    return bool(re.match(r"^[a-z0-9.-]+\.[a-z]{2,}/", lowered))


def _parse_url(value: str) -> ProviderReference | None:
    raw = value.strip()
    if not _looks_like_url(raw):
        return None
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    host = (parsed.hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    parts = [part for part in parsed.path.split("/") if part]
    if host == "themoviedb.org":
        if not parts:
            return None
        kind = parts[0].casefold()
        if kind in {"movie", "tv", "collection"} and len(parts) >= 2:
            match = re.match(r"^(\d+)", parts[1])
            if not match:
                return None
            entity_id = match.group(1)
            if kind == "tv" and len(parts) >= 4 and parts[2].casefold() == "season":
                season_match = re.match(r"^(\d+)", parts[3])
                if season_match:
                    return ProviderReference("tmdb", f"season:{entity_id}:{season_match.group(1)}", "season")
            return ProviderReference("tmdb", f"{kind}:{entity_id}", _TMDB_PREFIX_TEMPLATES[kind])
        return None
    if host == "anilist.co":
        if len(parts) >= 2 and parts[0].casefold() == "anime" and parts[1].isdigit():
            return ProviderReference("anilist", f"anilist:{parts[1]}", None)
        return None
    if host == "openlibrary.org":
        if len(parts) >= 2 and parts[0].casefold() == "works":
            return ProviderReference("openlibrary", parts[1], "book")
        return None
    if host == "books.google.com" or host.startswith("books.google."):
        volume_id = (parse_qs(parsed.query).get("id") or [""])[0].strip()
        if volume_id:
            return ProviderReference("googlebooks", volume_id, "book")
        return None
    if host == "musicbrainz.org":
        if len(parts) >= 2:
            kind = parts[0].casefold()
            if kind in {"artist", "release", "recording"}:
                return ProviderReference(
                    "musicbrainz",
                    parts[1],
                    _MUSICBRAINZ_TEMPLATES[kind],
                )
        return None
    if host in {"music.apple.com", "itunes.apple.com"}:
        if "artist" in {part.casefold() for part in parts}:
            artist_id = ""
            for part in reversed(parts):
                match = re.search(r"(?:id)?(\d+)$", part, re.I)
                if match:
                    artist_id = match.group(1)
                    break
            if artist_id.isdigit():
                return ProviderReference("itunes", f"artist:{artist_id}", "artist")
        track_id = (parse_qs(parsed.query).get("i") or [""])[0].strip()
        if not track_id:
            for part in reversed(parts):
                match = re.search(r"(?:id)?(\d+)$", part, re.I)
                if match:
                    track_id = match.group(1)
                    break
        if track_id.isdigit():
            return ProviderReference("itunes", f"clip:{track_id}", "clip")
        return None
    return None


def parse_provider_reference(
    raw: str,
    *,
    provider_hint: str | None = None,
    template_hint: str | None = None,
) -> ProviderReference:
    """Разбирает ссылку провайдера или внешний ID в (provider, external_id, template)."""
    text = (raw or "").strip()
    if not text:
        raise ValidationError("Укажите ссылку или внешний ID")
    url_ref = _parse_url(text)
    if url_ref is not None:
        return url_ref
    if _looks_like_url(text):
        raise ValidationError(
            "Не удалось распознать ссылку. Поддерживаются ссылки TMDB, AniList, Open Library, "
            "Google Books, MusicBrainz и iTunes/Apple Music"
        )
    provider = (provider_hint or "").strip().lower() or None
    if provider is not None and provider not in PROVIDER_INFO:
        raise ValidationError(f"Неизвестный провайдер: {provider}")
    if provider is None:
        parts = text.split(maxsplit=1)
        if len(parts) == 2 and parts[0].casefold() in PROVIDER_INFO:
            provider = parts[0].casefold()
            text = parts[1].strip()
        else:
            for candidate in PROVIDER_INFO:
                prefix = f"{candidate}:"
                if text.casefold().startswith(prefix):
                    provider = candidate
                    text = text[len(prefix) :].strip()
                    break
    if provider is None:
        lowered = text.casefold()
        if any(lowered.startswith(f"{kind}:") for kind in _TMDB_PREFIX_TEMPLATES):
            provider = "tmdb"
        elif lowered.startswith("anilist:"):
            return _parse_anilist(text, template_hint)
        elif lowered.startswith(("itunes:", "clip:")):
            return _parse_itunes(text)
        elif _OL_WORK_RE.match(text):
            return ProviderReference("openlibrary", text, "book")
        elif _UUID_RE.match(text):
            if template_hint in _MUSICBRAINZ_TEMPLATES.values():
                return ProviderReference("musicbrainz", text, template_hint)
            raise ValidationError(
                "MusicBrainz ID похож на MBID: укажите категорию (исполнитель/альбом/песня) "
                "или выберите провайдера MusicBrainz"
            )
    if provider is None and text.isdigit() and template_hint:
        if template_hint == "movie":
            provider = "tmdb"
            text = f"movie:{text}"
        elif template_hint == "series":
            provider = "tmdb"
            text = f"tv:{text}"
        elif template_hint == "franchise":
            provider = "tmdb"
            text = f"collection:{text}"
        elif template_hint == "clip":
            provider = "itunes"
            text = f"clip:{text}"
    if provider is None:
        raise ValidationError(
            "Не удалось определить провайдера. Вставьте ссылку или укажите ID вида "
            "«tmdb tv:57406», «tmdb movie:27205», «anilist:2205»"
        )
    for separator in (":", " "):
        prefix = f"{provider}{separator}"
        if text.casefold().startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    if provider == "tmdb":
        return _parse_tmdb(text, template_hint)
    if provider == "anilist":
        return _parse_anilist(text, template_hint)
    if provider == "openlibrary":
        value = text.strip().removeprefix("openlibrary:").strip()
        if not value:
            raise ValidationError("Open Library: пустой ID произведения")
        return ProviderReference("openlibrary", value.rsplit("/", 1)[-1], "book")
    if provider == "googlebooks":
        value = text.strip().removeprefix("googlebooks:").strip()
        if not value:
            raise ValidationError("Google Books: пустой ID тома")
        return ProviderReference("googlebooks", value, "book")
    if provider == "musicbrainz":
        return _parse_musicbrainz(text, template_hint)
    if provider == "itunes":
        return _parse_itunes(text)
    raise ValidationError(f"Провайдер {provider} не поддерживает импорт по ID")


def _parse_tmdb(text: str, template_hint: str | None) -> ProviderReference:
    value = text.strip()
    value = value.replace(" ", ":") if " " in value else value
    if value.casefold().startswith("tmdb:"):
        value = value.split(":", 1)[1].strip()
    if ":" in value:
        parts = value.split(":")
        prefix = parts[0].casefold()
        if prefix in _TMDB_PREFIX_TEMPLATES:
            if prefix == "season":
                if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                    return ProviderReference("tmdb", f"season:{parts[1]}:{parts[2]}", "season")
            elif len(parts) == 2 and parts[1].isdigit():
                return ProviderReference("tmdb", f"{prefix}:{parts[1]}", _TMDB_PREFIX_TEMPLATES[prefix])
        raise ValidationError(
            "TMDB: ожидается ссылка или ID вида movie:27205, tv:57406, collection:10, season:57406:1"
        )
    if value.isdigit() and template_hint in {"movie", "series", "franchise"}:
        prefix = {"movie": "movie", "series": "tv", "franchise": "collection"}[template_hint]
        return ProviderReference("tmdb", f"{prefix}:{value}", _TMDB_PREFIX_TEMPLATES[prefix])
    raise ValidationError(
        "TMDB: укажите ссылку или ID вида tv:57406, movie:27205, collection:10, season:57406:1"
    )


def _parse_anilist(text: str, template_hint: str | None) -> ProviderReference:
    value = text.strip()
    if value.casefold().startswith("anilist:"):
        value = value.split(":", 1)[1].strip()
    if not value.isdigit():
        raise ValidationError("AniList: ожидается ссылка или ID вида anilist:2205")
    template = template_hint if template_hint in {"movie", "series", "season", "clip"} else None
    return ProviderReference("anilist", f"anilist:{value}", template)


def _parse_musicbrainz(text: str, template_hint: str | None) -> ProviderReference:
    value = text.strip()
    if value.casefold().startswith("musicbrainz:"):
        value = value.split(":", 1)[1].strip()
    template = template_hint if template_hint in _MUSICBRAINZ_TEMPLATES.values() else None
    if ":" in value:
        prefix, rest = value.split(":", 1)
        maybe_template = _MUSICBRAINZ_TEMPLATES.get(prefix.casefold())
        if maybe_template and rest.strip() and not template:
            value = rest.strip()
            template = maybe_template
    if not value:
        raise ValidationError("MusicBrainz: пустой MBID")
    if template is None:
        raise ValidationError(
            "MusicBrainz: укажите категорию (исполнитель/альбом/песня) или ссылку "
            "musicbrainz.org/artist|release|recording/..."
        )
    return ProviderReference("musicbrainz", value, template)


def _parse_itunes(text: str) -> ProviderReference:
    value = text.strip()
    for prefix in ("itunes:", "clip:"):
        if value.casefold().startswith(prefix):
            value = value[len(prefix) :].strip()
            break
    if value.casefold().startswith("artist:"):
        artist_id = value.split(":", 1)[1].strip()
        if not artist_id.isdigit():
            raise ValidationError("iTunes: ожидается ID вида artist:123456789")
        return ProviderReference("itunes", f"artist:{artist_id}", "artist")
    if not value.isdigit():
        raise ValidationError("iTunes: ожидается ссылка или ID вида clip:123456789")
    return ProviderReference("itunes", f"clip:{value}", "clip")
