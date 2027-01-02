"""One event with a long run of capital letters must not block the search."""

from __future__ import annotations

import re
import time

import pytest

from allbrain.domains.memory.memory.semantic_memory import _CAMEL_BOUNDARY_2
from allbrain.storage.memory_repository import _CAMEL_BOUNDARY_2 as NOTE_BOUNDARY
from allbrain.storage.memory_repository import tokenize_code_aware

BOUNDARIES = pytest.mark.parametrize("boundary", [_CAMEL_BOUNDARY_2, NOTE_BOUNDARY])


@BOUNDARIES
def test_words_are_split_as_before(boundary: re.Pattern[str]) -> None:
    old = re.compile(r"([A-Z]+)([A-Z][a-z])")
    for text in ("HTTPServer", "parseJSONData", "ABC", "aB", "IOError XMLHttpRequest", "ÇATIKatı ABc1DEf"):
        assert boundary.sub(" ", text) == old.sub(r"\1 \2", text)


@BOUNDARIES
def test_long_capitals_take_linear_time(boundary: re.Pattern[str]) -> None:
    started = time.process_time()  # processor time: other tests run at the same moment
    boundary.sub(" ", "A" * 200_000)
    assert time.process_time() - started < 2


def test_a_note_with_long_capitals_is_tokenized_quickly() -> None:
    started = time.process_time()
    assert tokenize_code_aware("A" * 100_000) == ["a" * 100_000]
    assert time.process_time() - started < 2
