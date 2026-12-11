import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from tech_edge.analysis.factory import build_analyser
from tech_edge.api.v1.router import api_router
from tech_edge.config import Settings, get_settings
from tech_edge.processing.extraction_pool import ExtractionPool
from tech_edge.processing.fetcher import Fetcher
from tech_edge.processing.network_guard import DestinationPolicy, GuardedTransport
from tech_edge.processing.processor import BatchProcessor
from tech_edge.storage.memory import InMemoryRepository
from tech_edge.storage.postgres import PostgresRepository, check_database, create_engine
from tech_edge.storage.repository import Repository

logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s: %(message)s")
logger = logging.getLogger(__name__)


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
    analyser = build_analyser(settings)  # fails fast on a misconfigured provider
    engine = None
    repository: Repository
    if settings.database_url:
        engine = create_engine(
            settings.database_url.get_secret_value(), pool_size=settings.database_pool_size
        )
        await check_database(engine)
        repository = PostgresRepository(engine)
    else:
        logger.warning("DATABASE_URL is not set: storing data in memory; a restart loses it")
        repository = InMemoryRepository()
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
        if engine is not None:
            await engine.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    app.include_router(api_router, prefix="/api/v1")
    return app


app = create_app()
