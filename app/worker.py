"""Background worker: retries model calls and delivers webhooks.

It runs as an asyncio task inside the API process (started in app.main), which keeps
`docker compose up` simple. All its state is in the database, so it could be moved to its own
process or container, and several could run at once (rows are claimed with SKIP LOCKED + a lease).
"""
import asyncio
import logging

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import webhooks
from app.config import Settings
from app.transactions import TransactionService

log = logging.getLogger(__name__)


async def run_once(settings: Settings, session_factory: async_sessionmaker,
                   service: TransactionService, http: httpx.AsyncClient) -> None:
    await service.retry_pending_models()
    await webhooks.deliver_due(session_factory, http, settings.webhook_max_attempts, settings.webhook_timeout_s)


async def run_forever(settings: Settings, session_factory: async_sessionmaker,
                      service: TransactionService, http: httpx.AsyncClient) -> None:
    log.info("background worker started")
    while True:
        try:
            await run_once(settings, session_factory, service, http)
        except asyncio.CancelledError:
            raise
        except Exception:  # never let one bad tick kill the worker
            log.exception("worker tick failed")
        await asyncio.sleep(settings.worker_poll_interval_s)