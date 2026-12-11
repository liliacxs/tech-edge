from fastapi import APIRouter

from tech_edge.api.errors import responses
from tech_edge.api.v1 import articles, batches

# Every route can fail validation or hit an unexpected error; both use ErrorResponse.
api_router = APIRouter(responses=responses(422, 500))
api_router.include_router(batches.router)
api_router.include_router(articles.router)
