import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status

from tech_edge.api.deps import ProcessorDep, RepositoryDep
from tech_edge.api.mappers import article_out
from tech_edge.domain import Article, ArticleStatus, Batch, BatchStatus
from tech_edge.schemas import (
    ArticleListOut,
    BatchCreate,
    BatchCreated,
    BatchProgressOut,
    Pagination,
)

router = APIRouter(prefix="/batches", tags=["batches"])

NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"description": "Batch not found"}
}


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def create_batch(
    payload: BatchCreate, repository: RepositoryDep, processor: ProcessorDep
) -> BatchCreated:
    """Accept a batch of article URLs and start processing them in the background."""
    now = datetime.now(UTC)
    batch_id = f"batch_{uuid.uuid7().hex}"
    articles = [
        Article(id=f"article_{uuid.uuid7().hex}", batch_id=batch_id, url=str(url), created_at=now)
        for url in payload.urls
    ]
    batch = Batch(id=batch_id, created_at=now, article_ids=[a.id for a in articles])
    await repository.create_batch(batch, articles)
    processor.submit(batch.article_ids)
    return BatchCreated(
        batch_id=batch_id, status=BatchStatus.PENDING, total_urls=len(articles), created_at=now
    )


@router.get("/{batch_id}", responses=NOT_FOUND)
async def get_batch(batch_id: str, repository: RepositoryDep) -> BatchProgressOut:
    """Aggregate progress for a batch, derived from its articles' current statuses."""
    batch = await repository.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Batch not found")
    progress = await repository.get_progress(batch_id)
    return BatchProgressOut(
        batch_id=batch.id,
        status=progress.status,
        total_urls=progress.total,
        completed=progress.counts.get(ArticleStatus.COMPLETED, 0),
        failed=progress.counts.get(ArticleStatus.FAILED, 0),
        pending=progress.counts.get(ArticleStatus.PENDING, 0),
        processing=progress.counts.get(ArticleStatus.PROCESSING, 0),
        created_at=batch.created_at,
        completed_at=progress.completed_at,
    )


@router.get("/{batch_id}/articles", responses=NOT_FOUND)
async def list_batch_articles(
    batch_id: str,
    repository: RepositoryDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    status_filter: Annotated[ArticleStatus | None, Query(alias="status")] = None,
) -> ArticleListOut:
    """Every article in the batch with its status, analysis or error. Safe to call mid-batch."""
    if await repository.get_batch(batch_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Batch not found")
    articles, total = await repository.list_articles(
        batch_id, status=status_filter, limit=limit, offset=offset
    )
    ids = [article.id for article in articles]
    contents = await repository.get_contents(ids)
    analyses = await repository.get_analyses(ids)
    next_offset = offset + limit if offset + limit < total else None
    return ArticleListOut(
        batch_id=batch_id,
        articles=[article_out(a, contents.get(a.id), analyses.get(a.id)) for a in articles],
        pagination=Pagination(total=total, limit=limit, offset=offset, next_offset=next_offset),
    )
