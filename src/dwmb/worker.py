from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from dwmb.config import get_settings
from dwmb.db.session import dispose_engine, get_sessionmaker
from dwmb.services.demo_seed import seed_demo_data
from dwmb.services.jobs import claim_next_job, execute_job
from dwmb.services.seed import seed_defaults

logger = logging.getLogger("dwmb.worker")


async def run_once() -> bool:
    """Обрабатывает одно задание из очереди. Возвращает True, если задание было."""
    settings = get_settings()
    async with get_sessionmaker()() as session:
        job = await claim_next_job(session)
        if job is None:
            return False
        logger.info("Взято задание id=%s type=%s", job.id, job.type)
        # claim_next_job уже перевёл задание в running, поэтому execute_job просто выполняет его.
        await execute_job(session, settings, job.id)
        logger.info("Задание id=%s завершено", job.id)
        return True


async def worker_loop(poll_interval: float, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            processed = await run_once()
        except Exception:
            logger.exception("Ошибка цикла обработчика заданий")
            processed = False
        if not processed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = get_settings()
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    async with get_sessionmaker()() as session:
        await seed_defaults(session)
        if settings.seed_demo_data:
            seeded = await seed_demo_data(session)
            if seeded is not None:
                logger.info("Демонстрационные данные созданы: %s", seeded)
    # Догоняем задания, которые остались в running после аварийной остановки.
    from sqlalchemy import update

    from dwmb.db.models import Job

    async with get_sessionmaker()() as session:
        await session.execute(
            update(Job).where(Job.status == "running").values(status="queued", started_at=None, result=None)
        )
        await session.commit()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)
    logger.info("Фоновый обработчик запущен (poll=%s c)", settings.worker_poll_interval)
    await worker_loop(settings.worker_poll_interval, stop_event)
    logger.info("Фоновый обработчик остановлен")
    await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
