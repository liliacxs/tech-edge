from typing import Annotated

from fastapi import Depends, Request

from tech_edge.processing.processor import BatchProcessor
from tech_edge.storage.repository import Repository


def get_processor(request: Request) -> BatchProcessor:
    processor: BatchProcessor = request.app.state.processor
    return processor


def get_repository(request: Request) -> Repository:
    repository: Repository = request.app.state.repository
    return repository


ProcessorDep = Annotated[BatchProcessor, Depends(get_processor)]
RepositoryDep = Annotated[Repository, Depends(get_repository)]
