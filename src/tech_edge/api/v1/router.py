from fastapi import APIRouter, Depends

from tech_edge.api.auth import require_api_key
from tech_edge.api.errors import responses
from tech_edge.api.v1 import articles, batches

# Every route needs the API key, can fail validation or hit an unexpected error; all
# three use ErrorResponse. /health sits outside this router, so it stays public.
api_router = APIRouter(dependencies=[Depends(require_api_key)], responses=responses(401, 422, 500))
api_router.include_router(batches.router)
api_router.include_router(articles.router)
