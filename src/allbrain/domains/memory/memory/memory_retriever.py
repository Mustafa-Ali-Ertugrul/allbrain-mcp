from __future__ import annotations

from math import isfinite, sqrt

from allbrain.domains.memory.memory.dense import TextEncoder
from allbrain.domains.memory.memory.semantic_memory import MemoryItem, SemanticMemory


class MemoryRetriever:
    def __init__(self, items: list[MemoryItem], *, encoder: TextEncoder | None = None):
        self.items = items
        self.semantic = SemanticMemory()
        self.encoder = encoder

    def retrieve_similar_workflows(self, query: str, *, top_k: int = 5) -> list[dict[str, object]]:
        """Rank by query coverage, then kind, then similarity.

        ``score`` remains the cosine similarity for backward compatibility and
        ``match_coverage`` exposes the first sort key. The list is not
        necessarily sorted by ``score`` because coverage takes precedence.
        """
        return self._rank(query, kinds={"workflow", "session", "goal"}, top_k=top_k, prefer_experience=True)

    def retrieve_workflow_experience(self, query: str, *, top_k: int = 5) -> list[dict[str, object]]:
        return self._rank(query, kinds={"workflow"}, top_k=top_k)

    def retrieve_agent_experience(self, agent_id: str, *, top_k: int = 5) -> list[dict[str, object]]:
        """Return items for an agent; session items reflect the latest summary per session."""
        matches = [item for item in self.items if item.tags.get("agent") == agent_id]
        return [self._result(item, 1.0) for item in matches[:top_k]]

    def retrieve_failure_patterns(self, query: str = "", *, top_k: int = 5) -> list[dict[str, object]]:
        return self._rank(query or "failure pattern", kinds={"failure_pattern"}, top_k=top_k)

    def _rank(
        self,
        query: str,
        *,
        kinds: set[str],
        top_k: int,
        prefer_experience: bool = False,
    ) -> list[dict[str, object]]:
        if self.encoder is not None:
            return self._rank_dense(query, kinds=kinds, top_k=top_k, include_coverage=prefer_experience)
        query_tokens = self.semantic.tokens(query)
        if not query_tokens:
            return []
        query_embedding = self.semantic.embed(query)
        ranked: list[tuple[float, int, float, MemoryItem]] = []
        for item in self.items:
            kind = item.tags.get("kind", "")
            if kind not in kinds:
                continue
            content_tokens = self.semantic.tokens(item.content)
            if not query_tokens & content_tokens:
                continue
            match_tokens = (
                self.semantic.tokens(item.match_content) if item.match_content is not None else content_tokens
            )
            matched = query_tokens & match_tokens
            ranked.append(
                (
                    len(matched) / len(query_tokens),
                    _KIND_PRIORITY.get(kind, 0) if prefer_experience else 0,
                    self.semantic.similarity(query_embedding, item.embedding),
                    item,
                )
            )
        if prefer_experience:
            ranked.sort(key=lambda match: (-match[0], -match[1], -match[2], match[3].id))
            return [
                self._result(item, similarity, match_coverage=coverage)
                for coverage, _, similarity, item in ranked[:top_k]
            ]
        ranked.sort(key=lambda match: (-match[2], match[3].id))
        return [self._result(item, similarity) for _, _, similarity, item in ranked[:top_k]]

    def _rank_dense(
        self, query: str, *, kinds: set[str], top_k: int, include_coverage: bool
    ) -> list[dict[str, object]]:
        items = [item for item in self.items if item.tags.get("kind") in kinds]
        if not items or not query.strip():
            return []
        if self.encoder is None:
            raise ValueError("Dense ranking requires an encoder")
        vectors = self.encoder.encode([query, *(item.content for item in items)])
        if len(vectors) != len(items) + 1:
            raise ValueError("Encoder returned an invalid vector count")
        dimension = len(vectors[0])
        if not dimension:
            raise ValueError("Encoder returned empty vectors")
        normalized = []
        for vector in vectors:
            if len(vector) != dimension or not all(isfinite(value) for value in vector):
                raise ValueError("Encoder returned inconsistent or non-finite vectors")
            norm = sqrt(sum(value * value for value in vector))
            if not isfinite(norm) or norm == 0:
                raise ValueError("Encoder returned an invalid vector norm")
            normalized.append([value / norm for value in vector])
        ranked = sorted(
            (
                (self.semantic.similarity(normalized[0], vector), item)
                for vector, item in zip(normalized[1:], items, strict=True)
            ),
            key=lambda match: (-match[0], match[1].id),
        )
        tokens = self.semantic.tokens(query)
        return [
            self._result(
                item,
                score,
                match_coverage=len(tokens & self.semantic.tokens(item.match_content or item.content)) / len(tokens)
                if include_coverage and tokens
                else None,
            )
            for score, item in ranked[:top_k]
            if score > 0
        ]

    def _result(self, item: MemoryItem, score: float, *, match_coverage: float | None = None) -> dict[str, object]:
        data = item.to_dict()
        data["score"] = score
        if match_coverage is not None:
            data["match_coverage"] = match_coverage
        return data


_KIND_PRIORITY = {"workflow": 2, "goal": 1, "session": 0}
