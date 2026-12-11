import logging

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from tech_edge.api.deps import RepositoryDep
from tech_edge.api.errors import error_response, responses

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


class HealthOut(BaseModel):
    status: str
    database: str


@router.get(
    "/health", responses=responses(status.HTTP_503_SERVICE_UNAVAILABLE), response_model=HealthOut
)
async def health(repository: RepositoryDep) -> HealthOut | JSONResponse:
    """Ready to serve: the process is up and the database answers."""
    try:
        await repository.ping()
    except Exception as exc:
        logger.warning("health check: database unreachable: %s", exc)
        return error_response(status.HTTP_503_SERVICE_UNAVAILABLE, "The database is unreachable.")
    return HealthOut(status="ok", database="ok")
