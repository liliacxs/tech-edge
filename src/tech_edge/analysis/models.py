"""The analyser's output contract, validated with Pydantic whatever produced it."""

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator


class Category(StrEnum):
    AI_MACHINE_LEARNING = "AI & Machine Learning"
    STARTUPS_VENTURE_CAPITAL = "Startups & Venture Capital"
    CYBERSECURITY = "Cybersecurity"
    SOFTWARE_DEVELOPMENT = "Software Development"
    CLOUD_INFRASTRUCTURE = "Cloud & Infrastructure"
    HARDWARE = "Hardware"
    BIG_TECH = "Big Tech"
    SCIENCE_RESEARCH = "Science & Research"
    OTHER = "Other"


class Sentiment(StrEnum):
    POSITIVE = "positive"
    NEUTRAL = "neutral"
    NEGATIVE = "negative"
    MIXED = "mixed"


type Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
type Takeaway = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


def _match_enum[E: StrEnum](enum: type[E], value: object) -> object:
    """Accept enum values case-insensitively, since LLMs often vary capitalisation."""
    if isinstance(value, str):
        folded = value.strip().casefold()
        for member in enum:
            if member.value.casefold() == folded:
                return member
    return value


class ArticleAnalysis(BaseModel):
    # Unknown keys are dropped rather than rejected: harmless drift from a model
    # should not fail an otherwise valid analysis.
    model_config = ConfigDict(extra="ignore", frozen=True)

    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    category: Category
    sentiment: Sentiment
    companies: list[Name] = Field(default_factory=list, max_length=25)
    technologies: list[Name] = Field(default_factory=list, max_length=25)
    key_takeaways: list[Takeaway] = Field(min_length=1, max_length=10)

    @field_validator("category", mode="before")
    @classmethod
    def _category(cls, value: object) -> object:
        return _match_enum(Category, value)

    @field_validator("sentiment", mode="before")
    @classmethod
    def _sentiment(cls, value: object) -> object:
        return _match_enum(Sentiment, value)

    @field_validator("companies", "technologies")
    @classmethod
    def _dedupe(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        unique = []
        for value in values:
            if value.casefold() not in seen:
                seen.add(value.casefold())
                unique.append(value)
        return unique
