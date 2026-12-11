"""A deterministic, offline analyser for development and tests. No credentials needed.

It uses keyword heuristics, so its output is plausible but shallow. It returns the
same validated ArticleAnalysis as a real LLM, so it can be swapped out freely.
"""

import re

from tech_edge.analysis.models import ArticleAnalysis, Category, Sentiment
from tech_edge.processing.extractor import ExtractedArticle

KNOWN_COMPANIES = (
    "OpenAI", "Anthropic", "Microsoft", "Google", "Alphabet", "Apple", "Amazon", "Meta",
    "Nvidia", "Intel", "AMD", "IBM", "Samsung", "Tesla", "Oracle", "Salesforce", "Netflix",
    "TSMC", "Qualcomm", "Arm", "Cisco", "SpaceX", "GitHub", "Mistral", "xAI",
)  # fmt: skip

TECHNOLOGY_PATTERNS = {
    "Artificial Intelligence": r"\bAI\b|artificial intelligence",
    "Machine Learning": r"machine learning|\bML\b",
    "Large Language Models": r"\bLLMs?\b|language models?",
    "AI Agents": r"\bagents?\b|agentic",
    "Cloud Computing": r"\bcloud\b",
    "Semiconductors": r"\bchips?\b|semiconductors?|\bGPUs?\b",
    "Cybersecurity": r"security|ransomware|malware|vulnerabilit",
    "Quantum Computing": r"quantum",
    "Open Source": r"open[- ]source",
    "Robotics": r"robot",
    "Blockchain": r"blockchain|crypto",
}

CATEGORY_PATTERNS = {
    Category.AI_MACHINE_LEARNING: r"\bAI\b|artificial intelligence|machine learning|\bLLMs?\b",
    Category.STARTUPS_VENTURE_CAPITAL: r"startup|funding|series [a-e]\b|venture|valuation|raised",
    Category.CYBERSECURITY: r"security|breach|ransomware|malware|hack|vulnerabilit|exploit",
    Category.SOFTWARE_DEVELOPMENT: r"developer|programming|software|\bAPI\b|framework|python|code",
    Category.CLOUD_INFRASTRUCTURE: r"\bcloud\b|data ?cent(er|re)|kubernetes|infrastructure|\bAWS\b",
    Category.HARDWARE: r"\bchips?\b|semiconductor|\bGPUs?\b|processor|device|laptop|smartphone",
    Category.BIG_TECH: r"\b(Apple|Google|Microsoft|Amazon|Meta|Alphabet)\b|antitrust",
    Category.SCIENCE_RESEARCH: r"research|scientist|study|university|paper|physics|biology",
}  # fmt: skip

POSITIVE_WORDS = (
    r"growth", r"breakthrough", r"launch(es|ed)?", r"record", r"improv\w*", r"success\w*",
    r"gains?", r"wins?", r"innovat\w*", r"faster", r"better",
)  # fmt: skip
NEGATIVE_WORDS = (
    r"breach\w*", r"layoffs?", r"lawsuits?", r"declin\w*", r"loss(es)?", r"fail\w*",
    r"vulnerab\w*", r"outages?", r"bans?", r"fines?", r"risks?", r"worse",
)  # fmt: skip
POSITIVE = rf"\b({'|'.join(POSITIVE_WORDS)})\b"
NEGATIVE = rf"\b({'|'.join(NEGATIVE_WORDS)})\b"

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _count(pattern: str, text: str) -> int:
    return len(re.findall(pattern, text, flags=re.IGNORECASE))


class MockAnalyser:
    def __init__(self, *, print_preview: bool = True, preview_words: int = 100) -> None:
        self._print_preview = print_preview
        self._preview_words = preview_words

    async def analyse(self, article: ExtractedArticle) -> ArticleAnalysis:
        if self._print_preview:
            preview = " ".join(article.text.split()[: self._preview_words])
            print(f"\n=== {article.title or '(untitled)'}\n{preview}\n", flush=True)

        text = article.text
        sentences = [s.strip() for s in _SENTENCE_END.split(" ".join(text.split())) if s.strip()]

        scores = {
            category: _count(pattern, text) for category, pattern in CATEGORY_PATTERNS.items()
        }
        best = max(scores, key=lambda category: scores[category])
        category = best if scores[best] > 0 else Category.OTHER

        positive, negative = _count(POSITIVE, text), _count(NEGATIVE, text)
        if positive and negative and min(positive, negative) * 2 >= max(positive, negative):
            sentiment = Sentiment.MIXED
        elif positive > negative:
            sentiment = Sentiment.POSITIVE
        elif negative > positive:
            sentiment = Sentiment.NEGATIVE
        else:
            sentiment = Sentiment.NEUTRAL

        summary = " ".join(sentences[:2])[:400] or article.title or "No summary available."
        takeaways = [s[:300] for s in sentences[2:5] or sentences[:1]] or ["No takeaways."]
        return ArticleAnalysis.model_validate(
            {
                "summary": summary,
                "category": category,
                "sentiment": sentiment,
                "companies": [c for c in KNOWN_COMPANIES if re.search(rf"\b{c}\b", text)],
                "technologies": [
                    name
                    for name, pattern in TECHNOLOGY_PATTERNS.items()
                    if re.search(pattern, text, flags=re.IGNORECASE)
                ],
                "key_takeaways": takeaways,
            }
        )
