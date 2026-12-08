"""FastAPI application: wiring, startup and shutdown."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request

from app import db, worker
from app.config import Settings, get_settings
from app.ratelimit import create_rate_limiter
from app.routes import api_keys, blocklist, rules, transactions, usage
from app.scoring import ScoringClient
from app.transactions import TransactionService

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per model call is too noisy


def create_app(settings: Settings | None = None, scoring_client: ScoringClient | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_engine(settings.database_url)
        await db.create_tables()
        scoring = scoring_client or ScoringClient(settings.scoring_model_url)
        webhook_http = httpx.AsyncClient()

        app.state.settings = settings
        app.state.rate_limiter = create_rate_limiter(settings.redis_url)
        app.state.transaction_service = TransactionService(settings, db.SessionLocal, scoring)

        worker_task = None
        if settings.run_worker:
            worker_task = asyncio.create_task(
                worker.run_forever(settings, db.SessionLocal, app.state.transaction_service, webhook_http))
        yield
        if worker_task:
            worker_task.cancel()
        await app.state.transaction_service.shutdown()
        await app.state.rate_limiter.aclose()
        await webhook_http.aclose()
        await scoring.aclose()
        await db.engine.dispose()

    app = FastAPI(
        title="Vantrace transaction-monitoring API",
        version="1.0.0",
        description="Scores transactions for fraud/AML risk with partner-configurable rules and an ML model. "
                    "Authenticate with the `X-API-Key` header (create one with POST /v1/api-keys).",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def start_clock(request: Request, call_next):
        # The latency budget starts here, before auth and body parsing.
        request.state.started = time.monotonic()
        return await call_next(request)

    @app.get("/health", tags=["Health"])
    async def health():
        return {"status": "ok"}

    for router in (api_keys.router, transactions.router, rules.router, blocklist.router, usage.router):
        app.include_router(router)
    return app


app = create_app()