from __future__ import annotations

import os
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from typing import Protocol

from allbrain.models.schemas import UserInputError


class TextEncoder(Protocol):
    def encode(self, texts: list[str]) -> list[list[float]]: ...


class LocalSentenceEncoder:
    def __init__(self, model_path: str):
        try:
            sentence_transformer = import_module("sentence_transformers").SentenceTransformer
        except ImportError as exc:
            raise UserInputError("Dense memory requires the 'semantic' extra") from exc
        self.model = sentence_transformer(model_path, local_files_only=True, trust_remote_code=False, device="cpu")

    def encode(self, texts: list[str]) -> list[list[float]]:
        return self.model.encode(
            texts, normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False
        ).tolist()


@lru_cache(maxsize=1)
def _load_encoder(model_path: str) -> LocalSentenceEncoder:
    return LocalSentenceEncoder(model_path)


def load_local_encoder() -> TextEncoder:
    raw = os.environ.get("ALLBRAIN_EMBEDDING_MODEL_PATH", "")
    if not raw or not Path(raw).expanduser().is_dir():
        raise UserInputError("ALLBRAIN_EMBEDDING_MODEL_PATH must name an existing local model directory")
    return _load_encoder(str(Path(raw).expanduser().resolve()))
