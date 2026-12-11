from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from tech_edge.api.deps import ProcessorDep, RepositoryDep
from tech_edge.api.ids import IdPath, parse_id
from tech_edge.api.mappers import article_out
from tech_edge.domain import ArticleStatus, Batch, new_batch
from tech_edge.schemas import (
    ArticleListOut,
    BatchCreate,
    BatchCreated,
    BatchProgressOut,
    Pagination,
)
from tech_edge.storage.repository import Repository

router = APIRouter(prefix="/batches", tags=["batches"])

NOT_FOUND: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"description": "Batch not found"}
}


async def find_batch(repository: Repository, batch_id: str) -> Batch:
    parsed: UUID | None = parse_id(batch_id)
    batch = await repository.get_batch(parsed) if parsed else None
    if batch is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Batch not found")
    return batch


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def create_batch(
    payload: BatchCreate, repository: RepositoryDep, processor: ProcessorDep
) -> BatchCreated:
    """Accept a batch of article URLs and start processing them in the background."""
    batch, articles = new_batch([str(url) for url in payload.urls], datetime.now(UTC))
    await repository.create_batch(batch, articles)
    processor.submit([article.id for article in articles])
    return BatchCreated(
        batch_id=batch.id,
        status=batch.status,
        total_urls=batch.total_urls,
        created_at=batch.created_at,
    )


@router.get("/{batch_id}", responses=NOT_FOUND)
async def get_batch(batch_id: IdPath, repository: RepositoryDep) -> BatchProgressOut:
    """The batch's status and how many of its articles are in each state."""
    batch = await find_batch(repository, batch_id)
    counts = await repository.count_by_status(batch.id)
    return BatchProgressOut(
        batch_id=batch.id,
        status=batch.status,
        total_urls=batch.total_urls,
        completed=counts[ArticleStatus.COMPLETED],
        failed=counts[ArticleStatus.FAILED],
        pending=counts[ArticleStatus.PENDING],
        processing=counts[ArticleStatus.PROCESSING],
        created_at=batch.created_at,
        completed_at=batch.completed_at,
    )


@router.get("/{batch_id}/articles", responses=NOT_FOUND)
async def list_batch_articles(
    batch_id: IdPath,
    repository: RepositoryDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    status_filter: Annotated[ArticleStatus | None, Query(alias="status")] = None,
) -> ArticleListOut:
    """Every article in the batch with its status, analysis or error. Safe to call mid-batch."""
    batch = await find_batch(repository, batch_id)
    articles, total = await repository.list_articles(
        batch.id, status=status_filter, limit=limit, offset=offset
    )
    analyses = await repository.get_analyses([article.id for article in articles])
    next_offset = offset + limit if offset + limit < total else None
    return ArticleListOut(
        batch_id=batch.id,
        articles=[article_out(a, analyses.get(a.id)) for a in articles],
        pagination=Pagination(total=total, limit=limit, offset=offset, next_offset=next_offset),
    )
