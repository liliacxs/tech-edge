from typing import Annotated

from fastapi import Depends, Request

from tech_edge.processing.processor import BatchProcessor


def get_processor(request: Request) -> BatchProcessor:
    processor: BatchProcessor = request.app.state.processor
    return processor


ProcessorDep = Annotated[BatchProcessor, Depends(get_processor)]
