"""One event with a long run of capital letters must not block the search."""

from __future__ import annotations

import re
import time

from allbrain.domains.memory.memory.semantic_memory import _CAMEL_BOUNDARY_2


def test_words_are_split_as_before() -> None:
    old = re.compile(r"([A-Z]+)([A-Z][a-z])")
    for text in ("HTTPServer", "parseJSONData", "ABC", "aB", "IOError XMLHttpRequest", "ÇATIKatı ABc1DEf"):
        assert _CAMEL_BOUNDARY_2.sub(" ", text) == old.sub(r"\1 \2", text)


def test_long_capitals_take_linear_time() -> None:
    started = time.perf_counter()
    _CAMEL_BOUNDARY_2.sub(" ", "A" * 200_000)
    assert time.perf_counter() - started < 2
