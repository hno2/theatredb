"""Run with python -m backend.crawling.worker; initialize missing schema on startup."""

import argparse
import asyncio
import logging
import uuid

from backend.crawling.queue import EASY_EDIT_TASK_NAME, REVIEW_TASK_NAME, TASK_NAME, worker_app
from backend.crawling.runner import execute
from backend.crawling.service import schedule_daily_karlsruhe
from backend.easy_edit_jobs import execute_extraction
from backend.reconciliation_jobs import execute_keep_both
from backend.user_management import init_db


@worker_app().task(name=TASK_NAME)
async def crawl(run_id: str) -> None:
    """Execute one source-owned crawl; retries happen at the HTTP layer."""
    await execute(uuid.UUID(run_id))


@worker_app().periodic(cron="0 5 * * *")  # pyrefly: ignore[bad-argument-type]
@worker_app().task(name="theaterdb.daily_karlsruhe")
async def daily_karlsruhe(timestamp: int) -> None:
    """Refresh published calendars daily at 05:00 UTC while the worker is running."""
    await asyncio.to_thread(schedule_daily_karlsruhe)


@worker_app().task(name=REVIEW_TASK_NAME)
async def review_keep_both(case_id: str, revision: str, actor_id: str) -> None:
    """Apply a queued reconciliation decision without blocking the crawler."""
    await asyncio.to_thread(execute_keep_both, case_id, revision, actor_id)


@worker_app().task(name=EASY_EDIT_TASK_NAME)
async def easy_edit(case_id: str) -> None:
    """Run local AI extraction without blocking the worker's event loop."""
    await asyncio.to_thread(execute_extraction, case_id)


async def _worker() -> None:
    async with worker_app().open_async():
        await worker_app().run_worker_async(concurrency=2)


def main() -> None:
    """Ensure database/queue tables exist, then optionally start the worker."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--init-schema", action="store_true", help="Ensure missing schema exists, then exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    init_db()
    if not args.init_schema:
        asyncio.run(_worker())


if __name__ == "__main__":
    main()
