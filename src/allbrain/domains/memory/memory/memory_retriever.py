from __future__ import annotations

from allbrain.domains.memory.memory.semantic_memory import MemoryItem, SemanticMemory


class MemoryRetriever:
    def __init__(self, items: list[MemoryItem]):
        self.items = items
        self.semantic = SemanticMemory()

    def retrieve_similar_workflows(self, query: str, *, top_k: int = 5) -> list[dict[str, object]]:
        return self._rank(query, kinds={"workflow", "session", "goal"}, top_k=top_k)

    def retrieve_workflow_experience(self, query: str, *, top_k: int = 5) -> list[dict[str, object]]:
        return self._rank(query, kinds={"workflow"}, top_k=top_k)

    def retrieve_agent_experience(self, agent_id: str, *, top_k: int = 5) -> list[dict[str, object]]:
        matches = [item for item in self.items if item.tags.get("agent") == agent_id]
        return [self._result(item, 1.0) for item in matches[:top_k]]

    def retrieve_failure_patterns(self, query: str = "", *, top_k: int = 5) -> list[dict[str, object]]:
        return self._rank(query or "failure pattern", kinds={"failure_pattern"}, top_k=top_k)

    def _rank(self, query: str, *, kinds: set[str], top_k: int) -> list[dict[str, object]]:
        query_tokens = self.semantic.tokens(query)
        if not query_tokens:
            return []
        query_embedding = self.semantic.embed(query)
        ranked = [
            (self.semantic.similarity(query_embedding, item.embedding), item)
            for item in self.items
            if item.tags.get("kind") in kinds and query_tokens & self.semantic.tokens(item.content)
        ]
        ranked.sort(key=lambda match: (-match[0], match[1].id))
        return [self._result(item, score) for score, item in ranked[:top_k]]

    def _result(self, item: MemoryItem, score: float) -> dict[str, object]:
        data = item.to_dict()
        data["score"] = score
        return data
