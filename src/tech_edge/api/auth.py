"""API key check for the /api/v1 routes.

Clients send a shared secret in the ``X-API-Key`` header. It is compared in constant
time, so response timing reveals nothing about the key. With no API_KEY configured the
check is off, for local development. REQUIRE_API_KEY=true makes startup fail without a
key (see config.py), so a deployment cannot be left open by a missing secret.
"""

import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader
from pydantic import SecretStr

from tech_edge.config import get_settings

# auto_error=False: a missing header gets our own 401 in the standard error shape.
# Declaring it with Security also adds an "Authorize" button to /docs.
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def get_api_key() -> SecretStr | None:
    """The configured key. A dependency, so tests can override it."""
    return get_settings().api_key


async def require_api_key(
    provided: Annotated[str | None, Security(api_key_header)],
    expected: Annotated[SecretStr | None, Depends(get_api_key)],
) -> None:
    if expected is None:
        return
    if provided is None or not secrets.compare_digest(
        provided.encode(), expected.get_secret_value().encode()
    ):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Missing or invalid API key.",
            headers={"WWW-Authenticate": "APIKey"},
        )
