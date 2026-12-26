from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://dwmb:dwmb@127.0.0.1:5433/dwmb_test"
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["MEDIA_DIR"] = tempfile.mkdtemp(prefix="dwmb-test-media-")
os.environ["SEED_DEMO_DATA"] = "false"
ROOT_DIR = Path(__file__).resolve().parent.parent

TRUNCATE_TABLES = (
    "enrichment_attempts, app_state, jobs, source_records, media_assets, list_items, reviews, "
    "user_ratings, entity_search_documents, entity_titles, external_ids, entity_relations, "
    "entities, lists, categories, relation_types"
)


async def _recreate_database() -> None:
    url = make_url(TEST_DATABASE_URL)
    connection = await asyncpg.connect(
        user=url.username,
        password=url.password,
        host=url.host,
        port=url.port or 5432,
        database="postgres",
    )
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)')
        await connection.execute(f'CREATE DATABASE "{url.database}"')
    finally:
        await connection.close()


def _run_migrations() -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = TEST_DATABASE_URL
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Alembic upgrade failed:\n{result.stdout}\n{result.stderr}")


@pytest.fixture(scope="session", autouse=True)
def _prepare_database() -> None:
    asyncio.run(_recreate_database())
    _run_migrations()


@pytest_asyncio.fixture(autouse=True)
async def _reset_engine() -> AsyncIterator[None]:
    from dwmb.db.session import dispose_engine

    await dispose_engine()
    yield
    await dispose_engine()


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[object]:
    from dwmb.db.session import get_sessionmaker
    from dwmb.services.seed import seed_defaults

    async with get_sessionmaker()() as session:
        await session.execute(text(f"TRUNCATE {TRUNCATE_TABLES} RESTART IDENTITY CASCADE"))
        await session.commit()
        await seed_defaults(session)
        yield session


@pytest_asyncio.fixture
async def client(db_session: object) -> AsyncIterator[AsyncClient]:
    from dwmb.main import app

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client,
    ):
        yield test_client
