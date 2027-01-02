from __future__ import annotations

import math


def estimate_tokens(text: str) -> int:
    """Estimate tokens from the UTF-8 size without a tokenizer; lone surrogates count as three bytes."""
    return math.ceil(len(text.encode("utf-8", "surrogatepass")) / 3.3)
