from fastapi import FastAPI

from tech_edge.api.v1.router import api_router
from tech_edge.config import get_settings


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version="0.1.0")
    app.include_router(api_router, prefix="/api/v1")
    return app


app = create_app()
