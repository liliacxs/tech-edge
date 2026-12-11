"""Errors raised while processing a single URL.

Each error carries a stable ``code`` for clients and a ``retryable`` flag that drives
the retry policy. Transient errors are retried; everything else fails the job at once.
"""


class ProcessingError(Exception):
    code = "processing_error"
    retryable = False


class TransientError(ProcessingError):
    """A failure worth another attempt, optionally after a server-requested delay."""

    code = "transient_error"
    retryable = True

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TransientFetchError(TransientError):
    """Timeouts, connection failures, 429 and 5xx responses from the article's site."""

    code = "fetch_transient"


class FetchError(ProcessingError):
    """The page could not be fetched and retrying will not help."""

    code = "fetch_failed"


class AccessDeniedError(FetchError):
    """401, 402, 403 or 451: usually a login wall or paywall."""

    code = "access_denied"


class UnsupportedContentTypeError(FetchError):
    code = "unsupported_content_type"


class ResponseTooLargeError(FetchError):
    code = "response_too_large"


class BlockedDestinationError(FetchError):
    """The URL, a redirect, or a DNS answer points somewhere we must not connect to:
    this machine, a private network, a cloud metadata service, or a disallowed port."""

    code = "blocked_destination"


class DnsNotFoundError(FetchError):
    """The host name does not exist. Unlike a DNS timeout, retrying will not help."""

    code = "dns_not_found"


class ArticleTimeoutError(ProcessingError):
    """The whole pipeline for one article, retries included, ran past its time limit."""

    code = "article_timeout"


class ExtractionError(ProcessingError):
    """The page was fetched but no readable article could be extracted."""

    code = "extraction_failed"


class AnalysisError(ProcessingError):
    """The analyser gave no valid analysis, even after asking it to correct itself."""

    code = "analysis_failed"


class LLMProviderError(TransientError):
    """The LLM provider was unreachable, rate limited or returned a server error."""

    code = "analysis_provider_unavailable"
