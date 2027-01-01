from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote_plus

logger = logging.getLogger(__name__)

_MAX_ENV_PATTERN_LENGTH = 512
# Nested quantifiers / heavy alternation — common catastrophic-backtracking shapes.
_REDOS_RISKY = re.compile(
    r"\([^)]*[+*][^)]*\)[+*{]"  # (x+)+ / (x*)* / (x+){2,}
    r"|\([^)]*\|[^)]*\)[+*]"  # (a|a)+ / (a|b)*
)


def _get_max_sanitize_depth() -> int:
    """Read max sanitize depth from env (ALLBRAIN_SANITIZE_MAX_DEPTH), default 32.

    Bounds-checked to [1, 256] to prevent misconfiguration DoS.
    """
    raw = os.environ.get("ALLBRAIN_SANITIZE_MAX_DEPTH", "").strip()
    if not raw:
        return 32
    try:
        val = int(raw)
    except ValueError:
        return 32
    return max(1, min(256, val))


# Import-time snapshot (backward-compatible for tests); the runtime walker
# reads the env var lazily so operator changes take effect without reload.
_MAX_SANITIZE_DEPTH = _get_max_sanitize_depth()

_BUILTIN_SECRET_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"sk-ant-[a-zA-Z0-9_-]{20,}", re.IGNORECASE), "anthropic"),
    (re.compile(r"sk-(?!ant-)[a-zA-Z0-9]{40,}", re.IGNORECASE), "openai"),
    (re.compile(r"sk-(?:proj|svcacct|admin|or)-[a-zA-Z0-9_-]{20,}", re.IGNORECASE), "openai_project"),
    (re.compile(r"ghp_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_pat"),
    (re.compile(r"gho_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_oauth"),
    (re.compile(r"ghu_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_user"),
    (re.compile(r"ghr_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_refresh"),
    (re.compile(r"ghs_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_server_to_server"),
    (re.compile(r"github_pat_[a-zA-Z0-9_-]{20,}", re.IGNORECASE), "github_pat_fine_grained"),
    (re.compile(r"glpat-[a-zA-Z0-9]{20,}", re.IGNORECASE), "gitlab_pat"),
    (re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}", re.IGNORECASE), "aws_access_key"),
    (re.compile(r"xox[baprs]-[a-zA-Z0-9-]+", re.IGNORECASE), "slack_token"),
    # Extended patterns
    (re.compile(r"\beyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\b"), "jwt"),
    (
        re.compile(
            r"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----"
            r"(?:(?!-----BEGIN)[\s\S])*?"
            r"-----END (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----",
            re.IGNORECASE,
        ),
        "ssh_private_key",
    ),
    (re.compile(r"(?:sk|rk)_(?:live|test)_[a-zA-Z0-9]{20,}"), "stripe"),
    (re.compile(r"\bwhsec_[a-zA-Z0-9+/=]{20,}"), "stripe_webhook"),
    (re.compile(r"\bAC[a-fA-F0-9]{32}\b", re.IGNORECASE), "twilio"),
    (re.compile(r"AIza[0-9A-Za-z_-]{35}"), "google_api_key"),
    (
        # In prose ("bearer authentication") the next word is no token: without the header name it needs a digit
        # or a length no word has.
        re.compile(
            r"\bauthorization:\s*bearer\s+[A-Za-z0-9._\-+/=]{10,}"
            r"|\bbearer\s+(?=[A-Za-z._\-+/=]*[0-9]|[A-Za-z._\-+/=]{21})[A-Za-z0-9._\-+/=]{10,}",
            re.IGNORECASE,
        ),
        "bearer_token",
    ),
    (
        re.compile(r"\bauthorization\s*:\s*(?:basic|token|api-?key)\s+[A-Za-z0-9._\-+/=]{6,}", re.IGNORECASE),
        "authorization_header",
    ),
]


def _is_risky_env_pattern(pattern: str) -> bool:
    """Heuristic ReDoS guard for operator-supplied env regexes (no third-party deps)."""
    if _REDOS_RISKY.search(pattern):
        return True
    return pattern.count("*") + pattern.count("+") > 8


def _load_env_secret_patterns() -> list[tuple[re.Pattern, str]]:
    """Load optional extra patterns from ALLBRAIN_SECRET_PATTERNS_JSON."""
    raw = os.environ.get("ALLBRAIN_SECRET_PATTERNS_JSON", "").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("ALLBRAIN_SECRET_PATTERNS_JSON is not valid JSON; ignoring")
        return []
    if not isinstance(payload, list):
        logger.warning("ALLBRAIN_SECRET_PATTERNS_JSON must be a JSON list; ignoring")
        return []
    loaded: list[tuple[re.Pattern, str]] = []
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            logger.warning("ALLBRAIN_SECRET_PATTERNS_JSON[%s] must be an object; skipping", index)
            continue
        pattern = item.get("pattern")
        name = item.get("name") or f"env_pattern_{index}"
        if not isinstance(pattern, str) or not pattern:
            logger.warning("ALLBRAIN_SECRET_PATTERNS_JSON[%s] missing pattern; skipping", index)
            continue
        if len(pattern) > _MAX_ENV_PATTERN_LENGTH:
            logger.warning(
                "ALLBRAIN_SECRET_PATTERNS_JSON[%s] pattern exceeds %s chars; skipping",
                index,
                _MAX_ENV_PATTERN_LENGTH,
            )
            continue
        if _is_risky_env_pattern(pattern):
            logger.warning(
                "ALLBRAIN_SECRET_PATTERNS_JSON[%s] looks ReDoS-prone; skipping",
                index,
            )
            continue
        if not isinstance(name, str) or not name:
            name = f"env_pattern_{index}"
        try:
            loaded.append((re.compile(pattern), name))
        except re.error as exc:
            logger.warning(
                "ALLBRAIN_SECRET_PATTERNS_JSON[%s] invalid regex (%s); skipping",
                index,
                exc,
            )
    return loaded


SECRET_PATTERNS: list[tuple[re.Pattern, str]] = [
    *_BUILTIN_SECRET_PATTERNS,
    *_load_env_secret_patterns(),
]


def reload_secret_patterns() -> None:
    """Rebuild SECRET_PATTERNS from builtins + current env (for tests)."""
    SECRET_PATTERNS[:] = [*_BUILTIN_SECRET_PATTERNS, *_load_env_secret_patterns()]


# Dict key names that indicate sensitive values (after normalization).
_SENSITIVE_FIELD_NAMES: set[str] = {
    "secret",
    "password",
    "passwd",
    "passphrase",
    "credential",
    "api_key",
    "api_secret",
    "access_key",
    "access_token",
    "secret_key",
    "private_key",
    "auth_token",
    "refresh_token",
    "apikey",
    "bearer",
    "client_secret",
    "authorization",
    "password_hash",
    "proxy_authorization",
    "x_api_key",
    "x_auth_token",
}

# Query/header bare names that are sensitive as params but too broad as JSON fields
# (e.g. pagination ``token`` values should not wipe entire objects).
_SENSITIVE_QUERY_NAMES: set[str] = _SENSITIVE_FIELD_NAMES | {
    "token",
    "auth",
    "signature",
    "sig",
}

# Normalized keys that end with these suffixes are treated as sensitive
# (token-boundary style: my_password, user_secret, app_api_key).
_SENSITIVE_SUFFIXES: tuple[str, ...] = (
    "_password",
    "_passwd",
    "_passphrase",
    "_secret",
    "_token",
    "_api_key",
    "_access_key",
    "_private_key",
    "_auth_token",
    "_refresh_token",
    "_client_secret",
)

# Exact normalized names that look suffix-sensitive but are not secrets.
# NOTE: "key" and "keys" removed from denylist — they are handled by
# value-based fallback in _is_sensitive_key to avoid false positives on
# safe values like {"key": "user-theme"} while still catching secrets
# like {"key": "sk-ant-api03-..."}.
_SAFE_KEY_DENYLIST: set[str] = {
    "task_key",
    "foreign_key",
    "metric_key",
    "primary_key",
    "public_key",
    "keyboard",
    # Cursors and control objects of APIs, not credentials.
    "pagination_token",
    "page_token",
    "next_page_token",
    "next_token",
    "continuation_token",
    "resume_token",
    "cancellation_token",
    "ast_token",
    "max_token",
}

MASK = "********"

# One ``name=value`` pair of a URL query or fragment, wherever the URL stands in the text.
_QUERY_PAIR_RE = re.compile(r"([?&#])([^=&?#\s\"'<>]+)=([^&#\s\"'<>]*)")
# Without a scheme ("//user:pass@host") the colon is required, so a comment like "//me@host" stays.
_EMBEDDED_URL_USERINFO_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]{0,30}://|(?<![:/])//(?=[^\s/?#'\"@:]*:))([^\s/?#'\"]+@)([^\s/?#@'\"]+)"
)


_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _key_variants(key: str) -> tuple[str, ...]:
    """Plain lower-case and camel-split readings of a name; a secret name matches either."""
    stripped = key.strip()
    plain = re.sub(r"[-.\s]+", "_", stripped.lower())
    split = re.sub(r"[-.\s]+", "_", _CAMEL_BOUNDARY_RE.sub("_", stripped).lower())
    return (plain,) if plain == split else (plain, split)


def _normalize_key(key: str) -> str:
    """Lowercase and map separators so header/query/camelCase variants match field rules."""
    return _key_variants(key)[-1]


def _matches_any_secret_pattern(value: Any) -> bool:
    """Check if a string value matches any known secret pattern."""
    if not isinstance(value, str):
        return False
    return any(pattern.search(value) for pattern, _ in SECRET_PATTERNS)


_ASSIGNMENT_NAME = (
    r"_{0,2}(?:[A-Za-z][A-Za-z0-9]{0,31}[_-]){0,8}[A-Za-z0-9]{0,32}?"
    r"(?:password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key(?:[_-]id)?|private[_-]?key|secret[_-]?key|auth[_-]?key)"
)
_ASSIGNMENT_RE = re.compile(
    rf"""(?<![A-Za-z0-9_])(["']?)({_ASSIGNMENT_NAME})\1([ \t]*[=:](?!=)[ \t]*)"""
    r"""(?:"((?:\\.|[^"\\\n])*)"|'((?:\\.|[^'\\\n])*)'|([^\s,;"'`]+))""",
    re.IGNORECASE,
)
# "dbPassword" and "PGPASSWORD" name a secret; "token" and "key" count only as a word of their own ("accessToken").
_SECRET_NAME_RE = re.compile(
    r"(?:password|passwd|passphrase)$"
    r"|(?:^|_)(?:secret|token|api_?key|access_?key(?:_?id)?|private_?key|secret_?key|auth_?key)$"
)
_PLACEHOLDER_VALUE_RE = re.compile(
    # One way to match each letter only: two would make a long value take exponential time.
    r"(?i)(?:your|enter|example|dummy|change|replace|insert|todo|xxx|test|sample|placeholder|redacted|set)"
    r"[a-z]*(?:[ _-][a-z]+)*"
    r"|[$<%{*\[].*|\.{3}.*"
)
_WORD_VALUE_RE = re.compile(
    r"(?i)undefined|required|optional|string|boolean|integer|object|missing|invalid|expired|unknown|disabled|enabled|hidden"
    r"|argon2(?:id|i|d)?|bcrypt|scrypt|pbkdf2|md5|sha-?\d+|hs\d+|rs\d+|aes-?\d+(?:-[a-z]{3})?|chacha20(?:-poly1305)?|oauth-?2?|base64"
)
# a.b.c, call(...), items[0]
_REFERENCE_VALUE_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+|[A-Za-z_][\w.]*[(\[].*")
_PATH_VALUE_RE = re.compile(r"(?:~|\.{1,2})?[\\/][\w.].*|[A-Za-z]:[\\/].*")
_VERSION_VALUE_RE = re.compile(r"v?\d+(?:\.\d+)+\S*")


def _is_placeholder_like(value: str) -> bool:
    return bool(
        _PLACEHOLDER_VALUE_RE.fullmatch(value)
        or _WORD_VALUE_RE.fullmatch(value)
        or _PATH_VALUE_RE.fullmatch(value)
        or _VERSION_VALUE_RE.fullmatch(value)
    )


def _is_word_only_secret(name: str, value: str, key: str, *, quoted: bool) -> bool:
    env_name = name.isupper()
    if "pass" in key and len(re.findall(r"[-.]", value)) >= 2:
        return True  # correct-horse-battery
    mixed = len(value) >= 16 and re.search(r"[a-z]", value) and re.search(r"[A-Z]", value)
    return bool((mixed and (quoted or env_name)) or (env_name and not quoted and not re.fullmatch(r"[A-Z_]+", value)))


def _is_secret_name(name: str) -> bool:
    """True when any reading of *name* ends like a credential field."""
    return any(_SECRET_NAME_RE.search(form) and form not in _SAFE_KEY_DENYLIST for form in _key_variants(name))


def is_secret_value(name: str, value: str, *, quoted: bool) -> bool:
    """Tell a credential from ordinary text, code and placeholders."""
    if len(value) < 6 or re.search(r"\s", value):
        return False
    if _is_placeholder_like(value):
        return False
    if not quoted and _REFERENCE_VALUE_RE.fullmatch(value):
        return False
    key = _normalize_key(name)
    if any(form.endswith("token") for form in _key_variants(name)) and (len(value) < 12 or value.isdigit()):
        return False  # page numbers, cursors and counters
    if re.search(r"\d", value) or re.search(r"[^\w.\-:/\\]", value):
        return True
    return _is_word_only_secret(name, value, key, quoted=quoted)


def mask_assignments(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(2)
        group = next(number for number in (4, 5, 6) if match.group(number) is not None)
        value = match.group(group)
        if group == 6:
            value = value.rstrip(")]}>.:")
        if not _is_secret_name(name) or not is_secret_value(name, value, quoted=group != 6):
            return match.group(0)
        start = match.start(group) - match.start()
        whole = match.group(0)
        return whole[:start] + MASK + whole[start + len(value) :]

    return _ASSIGNMENT_RE.sub(replace, text)


def redact_strings(value: Any) -> Any:
    """Return an answer copy in which every text went through ``sanitize_text``; names and structure stay."""
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        return {key: redact_strings(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact_strings(item) for item in value]
    return value


def _is_sensitive_key(key: str, *, value: Any = None, for_query: bool = False) -> bool:
    if not isinstance(key, str) or not key:
        return False
    variants = _key_variants(key)
    # Value-based fallback for ambiguous generic keys like "key"/"keys":
    # These are too generic to flag by name alone, but if the value itself
    # matches a known secret pattern, the entire value should be masked.
    if any(form in ("key", "keys") for form in variants):
        return value is not None and _matches_any_secret_pattern(value)
    names = _SENSITIVE_QUERY_NAMES if for_query else _SENSITIVE_FIELD_NAMES
    for normalized in variants:
        if normalized in _SAFE_KEY_DENYLIST:
            continue
        if normalized == "token":
            if for_query or (isinstance(value, str) and is_secret_value(key, value, quoted=True)):
                return True
            continue
        if normalized in names:
            return True
        # Strip common header prefixes after normalize (x-api-key → x_api_key already).
        if normalized.startswith("x_") and normalized[2:] in _SENSITIVE_FIELD_NAMES:
            return True
        if any(normalized.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES):
            return True
    return False


def _mask_query_pairs(text: str, found_types: dict[str, int]) -> str:
    def _replace(match: re.Match[str]) -> str:
        separator, name, value = match.groups()
        plain = unquote_plus(value)
        if _is_sensitive_key(unquote_plus(name), for_query=True) or (
            plain != value and _matches_any_secret_pattern(plain)
        ):
            found_types["query_param"] = found_types.get("query_param", 0) + 1
            return f"{separator}{name}={MASK}"
        return match.group(0)

    return _QUERY_PAIR_RE.sub(_replace, text)


def _mask_embedded_url_userinfo(text: str, found_types: dict[str, int]) -> str:
    def _replace(match: re.Match[str]) -> str:
        found_types["url_userinfo"] = found_types.get("url_userinfo", 0) + 1
        return f"{match.group(1)}[REDACTED]@{match.group(3)}"

    return _EMBEDDED_URL_USERINFO_RE.sub(_replace, text)


def _mask_url_or_text(text: str, found_types: dict[str, int]) -> str:
    """Mask sensitive query params and userinfo of every URL in the text, then pattern-mask."""
    if "//" in text and "@" in text:
        text = _mask_embedded_url_userinfo(text, found_types)
    if "=" in text:
        text = _mask_query_pairs(text, found_types)
    text = _mask_secrets_patterns(text, found_types)
    masked = mask_assignments(text)
    if masked != text:
        found_types["assignment"] = found_types.get("assignment", 0) + 1
    return masked


def _mask_secrets_patterns(text: str, found_types: dict[str, int]) -> str:
    for pattern, secret_type in SECRET_PATTERNS:
        match = pattern.search(text)
        if match:
            found_types[secret_type] = found_types.get(secret_type, 0) + 1
            text = pattern.sub(MASK, text)
    return text


def unique_keys(taken: dict[Any, Any]) -> Callable[[Any], Any]:
    """Return a function that numbers a key already in *taken*, so a masked key overwrites no other entry."""
    numbers: dict[Any, int] = {}

    def free(key: Any) -> Any:
        if key not in taken:
            return key
        number = max(numbers.get(key, 0), len(taken))
        while f"{key}#{number}" in taken:
            number += 1
        numbers[key] = number + 1  # go on from here: many equal keys must not search the same numbers again
        return f"{key}#{number}"

    return free


def _sanitize_payload_impl(
    obj: Any, found_types: dict[str, int], *, depth: int = 0, max_depth: int | None = None
) -> Any:
    """Core recursive walk with field-name redaction."""
    if max_depth is None:
        max_depth = _get_max_sanitize_depth()
    if depth >= max_depth:
        found_types["depth_limit"] = found_types.get("depth_limit", 0) + 1
        logger.warning(
            "sanitize_depth_limit_reached",
            extra={
                "depth": depth,
                "max_depth": max_depth,
                "count": found_types["depth_limit"],
            },
        )
        return MASK
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        free_key = unique_keys(out)
        for k, v in obj.items():
            key = free_key(_mask_url_or_text(k, found_types) if isinstance(k, str) else k)
            if isinstance(k, str) and _is_sensitive_key(k, value=v):
                found_types["field_name"] = found_types.get("field_name", 0) + 1
                out[key] = MASK
            elif isinstance(v, str):
                out[key] = _mask_url_or_text(v, found_types)
            else:
                out[key] = _sanitize_payload_impl(v, found_types, depth=depth + 1, max_depth=max_depth)
        return out
    if isinstance(obj, list | tuple):
        return [_sanitize_payload_impl(v, found_types, depth=depth + 1, max_depth=max_depth) for v in obj]
    if isinstance(obj, str):
        return _mask_url_or_text(obj, found_types)
    return obj


def _mask_secrets(text: str, found_types: dict[str, int]) -> str:
    """Apply URL-aware then pattern masking to a single string."""
    return _mask_url_or_text(text, found_types)


def sanitize_text(text: str) -> str:
    """Sanitize a single string by masking known secret patterns.

    Returns the text with secret patterns replaced by ``MASK``.
    Intended for use on free-form text such as git command output,
    log messages, or AI-generated content.
    """
    found_types: dict[str, int] = {}
    result = _mask_secrets(text, found_types)
    if found_types:
        logger.info(
            "secret_redacted",
            extra={
                "count": sum(found_types.values()),
                "types": sorted(found_types.keys()),
            },
        )
    return result


# Pattern to strip ``input=...`` from Pydantic ValidationError detail lines
# without losing the error type / location.  Example match:
#   "Input should be a valid string [type=string_type, input_value='sk-abc...', input_type=str]"
#   → "Input should be a valid string [type=string_type, input_type=str]"
_PYDANTIC_INPUT_RE = re.compile(r"(?:,\s*)?input_value=(?:.*(?=,\s*input_type=)|[^\n]*)")


def sanitize_valerr_msg(msg: str) -> str:
    """Strip user-supplied input values from a Pydantic ``ValidationError`` message.

    Removes ``input_value=...`` fragments, then runs the result through
    ``sanitize_text`` so that any remaining secret patterns are also masked.
    """
    cleaned = _PYDANTIC_INPUT_RE.sub("", msg)
    return sanitize_text(cleaned)


def sanitize_payload(payload: Any) -> Any:
    """Recursively walk a payload and mask known secret patterns.

    Also masks entire values under dict keys whose names match
    sensitive field names (e.g. ``{\"api_key\": \"sk-...\"}`` → value
    masked regardless of content).

    The actual secret values are **never** logged — only a summary
    of how many redactions occurred and which types were found.

    Returns the sanitised copy (original is not mutated).
    """
    found_types: dict[str, int] = {}
    result = _sanitize_payload_impl(payload, found_types)
    if found_types:
        logger.info(
            "secret_redacted",
            extra={
                "count": sum(found_types.values()),
                "types": sorted(found_types.keys()),
            },
        )
    return result
