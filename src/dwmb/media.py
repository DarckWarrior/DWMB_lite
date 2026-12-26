from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from dwmb.config import get_settings

MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
THUMBNAIL_SIZE = (420, 630)

_FORMAT_EXT: dict[str, tuple[str, str]] = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "WEBP": (".webp", "image/webp"),
    "GIF": (".gif", "image/gif"),
}


class MediaError(ValueError):
    pass


@dataclass(frozen=True)
class StoredImage:
    path: str
    thumbnail_path: str
    mime_type: str
    width: int
    height: int
    sha256: str


class LocalMediaStorage:
    """Локальное файловое хранилище обложек. Пути в БД — относительные, от media_dir."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def resolve(self, relative_path: str) -> Path:
        candidate = (self.root / relative_path).resolve()
        if not candidate.is_relative_to(self.root):
            raise MediaError("Недопустимый путь к медиафайлу")
        return candidate

    def _write(self, relative_path: str, data: bytes) -> None:
        target = self.resolve(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def delete(self, relative_path: str | None) -> None:
        if not relative_path:
            return
        try:
            target = self.resolve(relative_path)
        except MediaError:
            return
        target.unlink(missing_ok=True)

    def save_image(self, data: bytes, *, entity_id: int) -> StoredImage:
        if not data:
            raise MediaError("Пустой файл изображения")
        if len(data) > MAX_IMAGE_BYTES:
            raise MediaError("Изображение больше допустимого размера (15 МБ)")
        try:
            with Image.open(io.BytesIO(data)) as probe:
                width, height = probe.size
                fmt = (probe.format or "").upper()
                if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                    raise MediaError("Недопустимые размеры изображения")
                probe.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                if fmt not in _FORMAT_EXT:
                    buffer = io.BytesIO()
                    image.convert("RGB").save(buffer, "JPEG", quality=90)
                    data = buffer.getvalue()
                    fmt = "JPEG"
                ext, mime = _FORMAT_EXT[fmt]
                thumb = image.convert("RGB")
                thumb.thumbnail(THUMBNAIL_SIZE)
                thumb_buffer = io.BytesIO()
                thumb.save(thumb_buffer, "JPEG", quality=82, optimize=True)
        except (UnidentifiedImageError, OSError) as exc:
            raise MediaError("Файл не является корректным изображением") from exc

        digest = hashlib.sha256(data).hexdigest()
        stem = digest[:20]
        relative = f"posters/{entity_id}/{stem}{ext}"
        thumbnail = f"thumbs/{entity_id}/{stem}.jpg"
        self._write(relative, data)
        self._write(thumbnail, thumb_buffer.getvalue())
        return StoredImage(
            path=relative,
            thumbnail_path=thumbnail,
            mime_type=mime,
            width=width,
            height=height,
            sha256=digest,
        )


def get_storage() -> LocalMediaStorage:
    return LocalMediaStorage(get_settings().media_dir)
