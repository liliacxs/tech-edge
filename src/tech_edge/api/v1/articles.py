from fastapi import APIRouter, HTTPException, status

from tech_edge.api.deps import ProcessorDep, RepositoryDep
from tech_edge.api.mappers import article_detail_out
from tech_edge.schemas import ArticleDetailOut
from tech_edge.storage.repository import ArticleNotRetryableError, NotFoundError

router = APIRouter(prefix="/articles", tags=["articles"])


@router.post(
    "/{article_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Article not found"},
        status.HTTP_409_CONFLICT: {"description": "Article is not in a failed state"},
    },
)
async def retry_article(
    article_id: str, repository: RepositoryDep, processor: ProcessorDep
) -> ArticleDetailOut:
    """Requeue one failed article. Its record and earlier attempts are kept."""
    try:
        article = await repository.reset_for_retry(article_id)
    except NotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Article not found") from None
    except ArticleNotRetryableError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    processor.submit([article.id])
    contents = await repository.get_contents([article.id])
    return article_detail_out(article, contents.get(article.id), None)
