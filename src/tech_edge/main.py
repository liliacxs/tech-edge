import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from tech_edge.analysis.factory import build_analyser
from tech_edge.api import health
from tech_edge.api.errors import install_error_handlers
from tech_edge.api.v1.router import api_router
from tech_edge.config import Settings, get_settings
from tech_edge.processing.extraction_pool import ExtractionPool
from tech_edge.processing.fetcher import Fetcher
from tech_edge.processing.network_guard import DestinationPolicy, GuardedTransport
from tech_edge.processing.processor import BatchProcessor
from tech_edge.storage.postgres import PostgresRepository, check_database, create_engine

logger = logging.getLogger(__name__)


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )


def build_http_client(settings: Settings, policy: DestinationPolicy) -> httpx.AsyncClient:
    # No follow_redirects: the fetcher follows them itself, checking every hop.
    return httpx.AsyncClient(
        transport=GuardedTransport(
            policy, limits=httpx.Limits(max_connections=settings.max_concurrent_fetches)
        ),
        timeout=httpx.Timeout(
            settings.read_timeout_seconds, connect=settings.connect_timeout_seconds
        ),
        trust_env=False,
        headers={
            "User-Agent": settings.user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
        },
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.database_url is None:
        raise RuntimeError("DATABASE_URL is not set; see .env.example")
    if settings.api_key is None:
        logger.warning("API key check is off: set API_KEY to protect /api/v1")
    analyser = build_analyser(settings)  # fails fast on a misconfigured provider
    engine = create_engine(
        settings.database_url.get_secret_value(), pool_size=settings.database_pool_size
    )
    await check_database(engine)
    repository = PostgresRepository(engine)
    extraction = ExtractionPool(settings.extraction_executor, settings.extraction_workers)
    logger.info("extraction pool: %d %s workers", extraction.workers, extraction.kind)
    try:
        policy = DestinationPolicy(frozenset(settings.allowed_ports))
        async with build_http_client(settings, policy) as client:
            fetcher = Fetcher(
                client,
                max_concurrency=settings.max_concurrent_fetches,
                max_per_host=settings.max_concurrent_fetches_per_host,
                total_timeout=settings.total_fetch_timeout_seconds,
                max_bytes=settings.max_response_bytes,
                max_redirects=settings.max_redirects,
                policy=policy,
            )
            processor = BatchProcessor(
                fetcher,
                analyser,
                repository,
                extraction,
                max_in_flight=settings.max_articles_in_flight,
                lease_seconds=settings.lease_seconds,
                poll_interval=settings.queue_poll_seconds,
                article_timeout=settings.article_timeout_seconds,
                max_concurrent_analyses=settings.max_concurrent_analyses,
                max_attempts=settings.max_fetch_attempts,
                retry_base_delay=settings.retry_base_delay_seconds,
                retry_max_delay=settings.retry_max_delay_seconds,
                max_text_chars=settings.max_extracted_chars,
            )
            app.state.repository = repository
            app.state.processor = processor
            processor.start()
            yield
            # Let running articles finish before the HTTP client closes. Anything still
            # running is cancelled and handed back to the queue as pending.
            await processor.aclose(settings.shutdown_grace_seconds)
    finally:
        extraction.shutdown()
        await engine.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(api_router, prefix="/api/v1")
    return app


app = create_app()
