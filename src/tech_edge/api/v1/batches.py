import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, status

from tech_edge.api.deps import ProcessorDep
from tech_edge.schemas import BatchCreate, BatchCreated, BatchStatus

router = APIRouter(prefix="/batches", tags=["batches"])


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def create_batch(payload: BatchCreate, processor: ProcessorDep) -> BatchCreated:
    """Accept a batch of article URLs and start processing them in the background."""
    batch_id = f"batch_{uuid.uuid7().hex}"
    # TODO: persist the batch and one job per URL before starting work.
    processor.submit(batch_id, [str(url) for url in payload.urls])
    return BatchCreated(
        batch_id=batch_id,
        status=BatchStatus.PENDING,
        total_urls=len(payload.urls),
        created_at=datetime.now(UTC),
    )
