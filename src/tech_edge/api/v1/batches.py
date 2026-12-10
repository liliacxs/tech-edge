import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, status

from tech_edge.schemas import BatchCreate, BatchCreated, BatchStatus

router = APIRouter(prefix="/batches", tags=["batches"])


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def create_batch(payload: BatchCreate) -> BatchCreated:
    """Accept a batch of article URLs for asynchronous processing.

    Skeleton only: nothing is persisted or queued yet.
    """
    # TODO: persist the batch and one job per URL, then enqueue the jobs.
    return BatchCreated(
        batch_id=f"batch_{uuid.uuid7().hex}",
        status=BatchStatus.PENDING,
        total_urls=len(payload.urls),
        created_at=datetime.now(UTC),
    )
