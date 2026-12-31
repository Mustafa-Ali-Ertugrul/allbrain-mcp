from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from math import sqrt
from typing import Any

VECTOR_SIZE = 32


@dataclass(frozen=True)
class MemoryItem:
    id: str
    content: str
    embedding: list[float]
    tags: dict[str, str] = field(default_factory=dict)
    timestamp: datetime | None = None
    importance_score: float = 0.5
    source_event_ids: list[str] = field(default_factory=list)
    match_content: str | None = None

    def to_dict(self, *, include_embedding: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "content": self.content,
            "tags": self.tags,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "importance_score": self.importance_score,
            "source_event_ids": self.source_event_ids,
        }
        if include_embedding:
            data["embedding"] = self.embedding
        return data


class SemanticMemory:
    def embed(self, content: str) -> list[float]:
        vector = [0.0] * VECTOR_SIZE
        for token in _tokens(content):
            vector[_vector_index(token)] += 1.0
        norm = sqrt(sum(value * value for value in vector)) or 1.0
        return [round(value / norm, 6) for value in vector]

    def make_item(
        self,
        *,
        id: str,
        content: str,
        tags: dict[str, str] | None = None,
        timestamp: datetime | None = None,
        importance_score: float = 0.5,
        source_event_ids: list[str] | None = None,
        match_content: str | None = None,
    ) -> MemoryItem:
        return MemoryItem(
            id=id,
            content=content,
            embedding=self.embed(content),
            tags=tags or {},
            timestamp=timestamp,
            importance_score=importance_score,
            source_event_ids=source_event_ids or [],
            match_content=match_content,
        )

    def similarity(self, left: list[float], right: list[float]) -> float:
        return round(sum(a * b for a, b in zip(left, right, strict=False)), 6)

    def tokens(self, content: str) -> set[str]:
        return set(_tokens(content))


@lru_cache(maxsize=16_384)
def _vector_index(token: str) -> int:
    return hashlib.sha256(token.encode("utf-8")).digest()[0] % VECTOR_SIZE


# Statuses of workflow items whose task has ended.
FINISHED_STATUSES = frozenset({"success", "failed"})

_TURKISH_TRANSLATION = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
# A file extension says nothing about the topic, but the same word in prose ("the lock", "a JSON log") does.
_FILE_EXTENSION_RE = re.compile(
    r"(?<=\w)\.(?:pyi?|jsx?|tsx?|mjs|cjs|md|txt|rst|jsonl?|ya?ml|toml|ini|cfg|xml|html?|s?css|lock|csv|log|bak|tmp|db|sql)"
    r"\b(?!\()",
    re.IGNORECASE,
)
# Function words that carry no retrieval signal. Used only to filter query tokens
# for keyword scoring, so they cannot match memories on a trivial shared word.
QUERY_STOPWORDS: frozenset[str] = frozenset(
    {
        # English
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "to",
        "of",
        "in",
        "on",
        "at",
        "by",
        "for",
        "with",
        "and",
        "or",
        "not",
        "it",
        "this",
        "that",
        "as",
        "from",
        "if",
        "so",
        "do",
        "does",
        "did",
        "has",
        "have",
        "had",
        # Turkish
        "ve",
        "bir",
        "bu",
        "da",
        "de",
        "ile",
        "için",
        "icin",
    }
)
_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")
# Only positions are matched: with "([A-Z]+)" a long run of capitals took quadratic time.
_CAMEL_BOUNDARY_2 = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")


def filter_query_tokens(tokens: list[str]) -> list[str]:
    """Drop single letters and ``QUERY_STOPWORDS`` from query tokens; digits stay, as in "phase 2" or "1.2.0".

    If every token is filtered out, the original tokens are returned so that
    stopword-only queries keep their lexical behaviour.
    """
    kept = [token for token in tokens if (len(token) >= 2 or token.isdigit()) and token not in QUERY_STOPWORDS]
    return kept if kept else tokens


def normalize_search_text(content: str) -> str:
    """Fold accents and Turkish letters to ASCII and drop file extensions."""
    if not content.isascii():
        content = unicodedata.normalize("NFKD", content.translate(_TURKISH_TRANSLATION))
    if not content.isascii():
        content = "".join(character for character in content if not unicodedata.combining(character))
    return _FILE_EXTENSION_RE.sub(" ", content)


@lru_cache(maxsize=16_384)  # the same words come back in thousands of events
def _split_code_identifier(raw: str) -> tuple[str, ...]:
    stripped = raw.strip("_")
    subtokens: list[str] = []
    for part in stripped.split("_"):
        if not part:
            continue
        expanded = _CAMEL_BOUNDARY_2.sub(" ", _CAMEL_BOUNDARY_1.sub(r"\1 \2", part))
        for piece in expanded.split():
            lowered = piece.lower()
            if lowered:
                subtokens.append(lowered)
    compound = stripped.lower()
    if len(subtokens) > 1 and compound not in subtokens:
        return (compound, *subtokens)
    return tuple(subtokens)


def _tokens(content: str) -> list[str]:
    tokens: list[str] = []
    for raw in re.findall(r"\w+", normalize_search_text(content)):
        tokens.extend(_split_code_identifier(raw))
    return tokens
