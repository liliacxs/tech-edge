from typing import Annotated
from uuid import UUID

from fastapi import Path

# Ids are UUIDs, but a malformed one is treated as an unknown id (404), not a
# validation error (422): to the client, both mean "no such resource".
IdPath = Annotated[str, Path(description="UUID", examples=["019b0f3e-7a9c-7d21-9c4e-3f1a2b3c4d5e"])]


def parse_id(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None
