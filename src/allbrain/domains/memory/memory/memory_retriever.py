from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime
from math import isfinite, log, sqrt

from allbrain.domains.memory.memory.dense import TextEncoder
from allbrain.domains.memory.memory.semantic_memory import (
    FINISHED_STATUSES,
    MemoryItem,
    SemanticMemory,
    _tokens,
    filter_query_tokens,
)

# BM25 constants and relevance = BM25 * (1 + boost * kind priority), times the factor for an unfinished workflow.
_BM25_K1 = 1.2
_BM25_B = 0.75
_KIND_RELEVANCE_BOOST = 1.0
_UNFINISHED_WORKFLOW_FACTOR = 0.5

_SIMILAR_WORKFLOW_KINDS: frozenset[str] = frozenset(
    {
        "workflow",
        "session",
        "goal",
        "decision",
        "gotcha",
        "bug_root_cause",
        "convention",
        "preference",
        "rejected_alternative",
        "fact",
        "runtime_final_decision",
    }
)

_KIND_PRIORITY: dict[str, int] = {
    "decision": 2,
    "gotcha": 2,
    "bug_root_cause": 2,
    "convention": 2,
    "preference": 2,
    "rejected_alternative": 2,
    "fact": 2,
    "workflow": 2,
    "runtime_final_decision": 1,
    "goal": 1,
    "session": 0,
}


def _experience_priority(item: MemoryItem) -> tuple[int, bool]:
    """Rank by kind; within workflows a finished one has an outcome, an open one only a progress note."""
    kind = item.tags.get("kind", "")
    finished = kind != "workflow" or item.tags.get("status") in FINISHED_STATUSES
    return _KIND_PRIORITY.get(kind, 0), finished


def _recency_epoch(timestamp: datetime | None) -> float:
    if timestamp is None:
        return 0.0
    aware = timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp.astimezone(UTC)
    return aware.timestamp()


def _lexical_why_matched(
    *,
    matched: set[str],
    content_matched: set[str],
    kind: str,
    importance_score: float,
) -> list[str]:
    reasons: list[str] = []
    if matched:
        reasons.append(f"matched:{','.join(sorted(matched)[:8])}")
    elif content_matched:
        reasons.append(f"content_matched:{','.join(sorted(content_matched)[:8])}")
    if kind:
        reasons.append(f"kind:{kind}")
    if importance_score >= 0.7:
        reasons.append(f"importance:{round(importance_score, 2)}")
    return reasons


def _effective_match_tokens(
    query: str,
    *,
    query_tokens: set[str],
    content_tokens: set[str],
    match_tokens: set[str],
    semantic: SemanticMemory,
) -> set[str]:
    inventory_only = content_tokens - match_tokens
    if not inventory_only:
        return query_tokens & match_tokens
    non_inventory_tokens: set[str] = set()
    for chunk in re.findall(r"\w+", query):
        stripped = chunk.strip("_").lower()
        if stripped and stripped in inventory_only:
            continue
        non_inventory_tokens.update(semantic.tokens(chunk))
    return (non_inventory_tokens & query_tokens) & match_tokens


def _lexical_candidate(
    query: str,
    *,
    query_tokens: set[str],
    item: MemoryItem,
    kind: str,
    content_tokens: set[str],
    match_tokens: set[str] | None,
    semantic: SemanticMemory,
) -> tuple[set[str], list[str]] | None:
    content_matched = query_tokens & content_tokens
    if not content_matched:
        return None
    if match_tokens is None:
        matched = content_matched
    else:
        matched = _effective_match_tokens(
            query,
            query_tokens=query_tokens,
            content_tokens=content_tokens,
            match_tokens=match_tokens,
            semantic=semantic,
        )
    why = _lexical_why_matched(
        matched=matched,
        content_matched=content_matched,
        kind=kind,
        importance_score=item.importance_score,
    )
    return matched, why


def _bm25_score(
    matched: set[str],
    *,
    counts: Counter[str],
    document_frequency: dict[str, int],
    document_count: int,
    document_length: int,
    average_length: float,
) -> float:
    if average_length <= 0:
        return 0.0
    norm = 1.0 - _BM25_B + _BM25_B * document_length / average_length
    score = 0.0
    for term in sorted(matched):
        term_frequency = counts.get(term, 0)
        if not term_frequency:
            continue
        df = document_frequency.get(term, 0)
        idf = log(1.0 + (document_count - df + 0.5) / (df + 0.5))
        score += idf * term_frequency * (_BM25_K1 + 1.0) / (term_frequency + _BM25_K1 * norm)
    return score


class MemoryRetriever:
    def __init__(
        self,
        items: list[MemoryItem],
        *,
        encoder: TextEncoder | None = None,
        include_embeddings: bool = False,
    ):
        self.items = items
        self.semantic = SemanticMemory()
        self.encoder = encoder
        self.include_embeddings = include_embeddings

    def retrieve_similar_workflows(
        self,
        query: str,
        *,
        top_k: int = 5,
        kinds: set[str] | None = None,
        include_embeddings: bool | None = None,
    ) -> list[dict[str, object]]:
        """Rank by BM25 relevance with a kind boost and a lower weight for open workflows.

        Kind priority, finished before open work, similarity, importance, and
        recency break remaining ties. ``score`` remains the cosine similarity
        for backward compatibility, ``relevance`` is the number that orders the
        list, and ``match_coverage`` is the share of matched query words
        remaining after function words are dropped. The list is not necessarily
        sorted by ``score`` because lexical relevance takes precedence.
        """
        target_kinds = kinds if kinds is not None else set(_SIMILAR_WORKFLOW_KINDS)
        return self._rank(
            query,
            kinds=target_kinds,
            top_k=top_k,
            prefer_experience=True,
            include_embeddings=include_embeddings,
        )

    @staticmethod
    def _query_tokens(query: str) -> set[str]:
        return set(filter_query_tokens(_tokens(query)))

    def retrieve_workflow_experience(
        self,
        query: str,
        *,
        top_k: int = 5,
        include_embeddings: bool | None = None,
    ) -> list[dict[str, object]]:
        return self._rank(query, kinds={"workflow"}, top_k=top_k, include_embeddings=include_embeddings)

    def retrieve_agent_experience(
        self,
        agent_id: str,
        *,
        top_k: int = 5,
        include_embeddings: bool | None = None,
    ) -> list[dict[str, object]]:
        """Return items for an agent; session items reflect the latest summary per session."""
        matches = [item for item in self.items if item.tags.get("agent") == agent_id]
        return [
            self._result(
                item,
                1.0,
                why_matched=[f"agent:{agent_id}"],
                include_embeddings=include_embeddings,
            )
            for item in matches[:top_k]
        ]

    def retrieve_failure_patterns(
        self,
        query: str = "",
        *,
        top_k: int = 5,
        include_embeddings: bool | None = None,
    ) -> list[dict[str, object]]:
        return self._rank(
            query or "failure pattern",
            kinds={"failure_pattern"},
            top_k=top_k,
            include_embeddings=include_embeddings,
        )

    def _rank(
        self,
        query: str,
        *,
        kinds: set[str],
        top_k: int,
        prefer_experience: bool = False,
        include_embeddings: bool | None = None,
    ) -> list[dict[str, object]]:
        if self.encoder is not None:
            return self._rank_dense(
                query,
                kinds=kinds,
                top_k=top_k,
                include_coverage=prefer_experience,
                include_embeddings=include_embeddings,
            )
        query_tokens = self._query_tokens(query)
        if not query_tokens:
            return []
        query_embedding = self.semantic.embed(query)
        if prefer_experience:
            return self._rank_experience(
                query,
                query_tokens=query_tokens,
                query_embedding=query_embedding,
                kinds=kinds,
                top_k=top_k,
                include_embeddings=include_embeddings,
            )
        ranked: list[tuple[float, float, float, list[str], MemoryItem]] = []
        for item in self.items:
            kind = item.tags.get("kind", "")
            if kind not in kinds:
                continue
            match_tokens = self.semantic.tokens(item.match_content) if item.match_content is not None else None
            candidate = _lexical_candidate(
                query,
                query_tokens=query_tokens,
                item=item,
                kind=kind,
                content_tokens=self.semantic.tokens(item.content),
                match_tokens=match_tokens,
                semantic=self.semantic,
            )
            if candidate is None:
                continue
            _, why = candidate
            ranked.append(
                (
                    self.semantic.similarity(query_embedding, item.embedding),
                    item.importance_score,
                    _recency_epoch(item.timestamp),
                    why,
                    item,
                )
            )
        ranked.sort(key=lambda match: (-match[0], -match[1], -match[2], match[4].id))
        return [
            self._result(item, similarity, why_matched=why, include_embeddings=include_embeddings)
            for similarity, _, _, why, item in ranked[:top_k]
        ]

    def _rank_experience(
        self,
        query: str,
        *,
        query_tokens: set[str],
        query_embedding: list[float],
        kinds: set[str],
        top_k: int,
        include_embeddings: bool | None = None,
    ) -> list[dict[str, object]]:
        prepared: list[tuple[MemoryItem, str, set[str], set[str] | None, list[str]]] = []
        document_frequency: dict[str, int] = {}
        total_length = 0
        for item in self.items:
            kind = item.tags.get("kind", "")
            if kind not in kinds:
                continue
            content_tokens_list = _tokens(item.content)
            content_tokens = set(content_tokens_list)
            if item.match_content is not None:
                document_tokens = _tokens(item.match_content)
                match_tokens: set[str] | None = set(document_tokens)
                document_token_set = match_tokens
            else:
                document_tokens = content_tokens_list
                match_tokens = None
                document_token_set = content_tokens
            for term in query_tokens:
                if term in document_token_set:
                    document_frequency[term] = document_frequency.get(term, 0) + 1
            total_length += len(document_tokens)
            prepared.append((item, kind, content_tokens, match_tokens, document_tokens))
        if not prepared:
            return []
        document_count = len(prepared)
        average_length = total_length / document_count
        ranked: list[tuple[float, tuple[int, bool], float, float, float, list[str], MemoryItem, float]] = []
        for item, kind, content_tokens, match_tokens, document_tokens in prepared:
            candidate = _lexical_candidate(
                query,
                query_tokens=query_tokens,
                item=item,
                kind=kind,
                content_tokens=content_tokens,
                match_tokens=match_tokens,
                semantic=self.semantic,
            )
            if candidate is None:
                continue
            matched, why = candidate
            priority, finished = _experience_priority(item)
            bm25 = _bm25_score(
                matched,
                counts=Counter(document_tokens),
                document_frequency=document_frequency,
                document_count=document_count,
                document_length=len(document_tokens),
                average_length=average_length,
            )
            relevance = round(
                bm25 * (1.0 + _KIND_RELEVANCE_BOOST * priority) * (1.0 if finished else _UNFINISHED_WORKFLOW_FACTOR),
                6,
            )
            ranked.append(
                (
                    relevance,
                    (priority, finished),
                    self.semantic.similarity(query_embedding, item.embedding),
                    item.importance_score,
                    _recency_epoch(item.timestamp),
                    why,
                    item,
                    len(matched) / len(query_tokens),
                )
            )
        ranked.sort(
            key=lambda match: (
                -match[0],
                -match[1][0],
                not match[1][1],
                -match[2],
                -match[3],
                -match[4],
                match[6].id,
            )
        )
        return [
            self._result(
                item,
                similarity,
                relevance=relevance,
                match_coverage=coverage,
                why_matched=why,
                include_embeddings=include_embeddings,
            )
            for relevance, _, similarity, _, _, why, item, coverage in ranked[:top_k]
        ]

    def _rank_dense(
        self,
        query: str,
        *,
        kinds: set[str],
        top_k: int,
        include_coverage: bool,
        include_embeddings: bool | None = None,
    ) -> list[dict[str, object]]:
        items = [item for item in self.items if item.tags.get("kind") in kinds]
        if not items or not query.strip():
            return []
        if self.encoder is None:
            raise ValueError("Dense ranking requires an encoder")
        vectors = self.encoder.encode([query, *(item.match_content or item.content for item in items)])
        if len(vectors) != len(items) + 1:
            raise ValueError("Encoder returned an invalid vector count")
        dimension = len(vectors[0])
        if not dimension:
            raise ValueError("Encoder returned empty vectors")
        normalized = self._normalize_vectors(vectors, dimension)
        ranked = sorted(
            (
                (self.semantic.similarity(normalized[0], vector), item)
                for vector, item in zip(normalized[1:], items, strict=True)
            ),
            key=lambda match: (
                -match[0],
                tuple(-part for part in _experience_priority(match[1])) if include_coverage else (),
                -match[1].importance_score,
                -_recency_epoch(match[1].timestamp),
                match[1].id,
            ),
        )
        tokens = self._query_tokens(query)
        results: list[dict[str, object]] = []
        for score, item in ranked[:top_k]:
            if score <= 0:
                continue
            matched = tokens & self.semantic.tokens(item.match_content or item.content) if tokens else set()
            why = ["dense_semantic"]
            if matched:
                why.append(f"matched:{','.join(sorted(matched)[:8])}")
            results.append(
                self._result(
                    item,
                    score,
                    match_coverage=(len(matched) / len(tokens)) if include_coverage and tokens else None,
                    why_matched=why,
                    include_embeddings=include_embeddings,
                )
            )
        return results

    @staticmethod
    def _normalize_vectors(vectors: list[list[float]], dimension: int) -> list[list[float]]:
        normalized: list[list[float]] = []
        for vector in vectors:
            if len(vector) != dimension or not all(isfinite(value) for value in vector):
                raise ValueError("Encoder returned inconsistent or non-finite vectors")
            norm = sqrt(sum(value * value for value in vector))
            if not isfinite(norm) or norm == 0:
                raise ValueError("Encoder returned an invalid vector norm")
            normalized.append([value / norm for value in vector])
        return normalized

    def _result(
        self,
        item: MemoryItem,
        score: float,
        *,
        relevance: float | None = None,
        match_coverage: float | None = None,
        why_matched: list[str] | None = None,
        include_embeddings: bool | None = None,
    ) -> dict[str, object]:
        emit_embedding = self.include_embeddings if include_embeddings is None else include_embeddings
        data: dict[str, object] = item.to_dict(include_embedding=emit_embedding)
        data["score"] = score
        data["relevance"] = score if relevance is None else relevance
        if match_coverage is not None:
            data["match_coverage"] = match_coverage
        if why_matched is not None:
            data["why_matched"] = why_matched
        return data
