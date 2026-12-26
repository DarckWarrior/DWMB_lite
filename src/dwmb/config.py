from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "DWMB lite"
    app_version: str = "1.0"
    app_env: str = "development"
    database_url: str = "postgresql+asyncpg://dwmb:dwmb@127.0.0.1:5433/dwmb"
    media_dir: Path = Path("./data/media")
    tz: str = "Europe/Moscow"
    seed_demo_data: bool = True

    tmdb_api_key: str = ""
    google_books_api_key: str = ""
    hardcover_api_token: str = ""
    omdb_api_key: str = ""
    musicbrainz_user_agent: str = "DWMB-lite/1.0 (local-media-library)"
    discogs_token: str = ""

    worker_poll_interval: float = 2.0
    provider_request_timeout: float = 25.0

    @property
    def templates_dir(self) -> Path:
        return PACKAGE_DIR / "templates"

    @property
    def static_dir(self) -> Path:
        return PACKAGE_DIR / "static"


@lru_cache
def get_settings() -> Settings:
    return Settings()
