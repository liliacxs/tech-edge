from fastapi import APIRouter

from tech_edge.api.v1 import articles, batches

api_router = APIRouter()
api_router.include_router(batches.router)
api_router.include_router(articles.router)
