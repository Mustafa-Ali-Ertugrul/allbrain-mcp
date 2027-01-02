from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Callable
from functools import lru_cache
from typing import Any
from urllib.parse import unquote_plus

logger = logging.getLogger(__name__)


def _log_redaction(found_types: dict[str, int]) -> None:
    if found_types:
        logger.info(
            "secret_redacted",
            extra={
                "count": sum(found_types.values()),
                "types": sorted(found_types.keys()),
            },
        )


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

_BUILTIN_SECRET_RULES: list[tuple[re.Pattern, str, tuple[str, ...] | None]] = [
    (re.compile(r"sk-ant-[a-zA-Z0-9_-]{20,}", re.IGNORECASE), "anthropic", ("sk-ant-",)),
    (re.compile(r"sk-(?!ant-)[a-zA-Z0-9]{40,}", re.IGNORECASE), "openai", ("sk-",)),
    (re.compile(r"sk-(?:proj|svcacct|admin|or)-[a-zA-Z0-9_-]{20,}", re.IGNORECASE), "openai_project", ("sk-",)),
    (re.compile(r"ghp_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_pat", ("ghp_",)),
    (re.compile(r"gho_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_oauth", ("gho_",)),
    (re.compile(r"ghu_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_user", ("ghu_",)),
    (re.compile(r"ghr_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_refresh", ("ghr_",)),
    (re.compile(r"ghs_[a-zA-Z0-9]{36}", re.IGNORECASE), "github_server_to_server", ("ghs_",)),
    (
        re.compile(r"github_pat_[a-zA-Z0-9_-]{20,}", re.IGNORECASE),
        "github_pat_fine_grained",
        ("github_pat_",),
    ),
    (re.compile(r"glpat-[a-zA-Z0-9]{20,}", re.IGNORECASE), "gitlab_pat", ("glpat-",)),
    (re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}", re.IGNORECASE), "aws_access_key", ("akia", "asia")),
    (re.compile(r"xox[baprs]-[a-zA-Z0-9-]+", re.IGNORECASE), "slack_token", ("xox",)),
    # Extended patterns
    (re.compile(r"\beyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\b"), "jwt", ("eyj",)),
    (
        re.compile(
            r"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----"
            r"(?:(?!-----BEGIN)[\s\S])*?"
            r"-----END (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----",
            re.IGNORECASE,
        ),
        "ssh_private_key",
        ("-----begin",),
    ),
    (
        re.compile(r"(?:sk|rk)_(?:live|test)_[a-zA-Z0-9]{20,}"),
        "stripe",
        ("sk_live_", "sk_test_", "rk_live_", "rk_test_"),
    ),
    (re.compile(r"\bwhsec_[a-zA-Z0-9+/=]{20,}"), "stripe_webhook", ("whsec_",)),
    (re.compile(r"\bAC[a-fA-F0-9]{32}\b", re.IGNORECASE), "twilio", ("ac",)),
    (re.compile(r"AIza[0-9A-Za-z_-]{35}"), "google_api_key", ("aiza",)),
    (
        # In prose ("bearer authentication") the next word is no token: without the header name it needs a digit
        # or a length no word has.
        re.compile(
            r"\bauthorization:\s*bearer\s+[A-Za-z0-9._\-+/=]{10,}"
            r"|\bbearer\s+(?=[A-Za-z._\-+/=]*[0-9]|[A-Za-z._\-+/=]{21})[A-Za-z0-9._\-+/=]{10,}",
            re.IGNORECASE,
        ),
        "bearer_token",
        ("bearer",),
    ),
    (
        re.compile(
            r"(?i:\bauthorization)\s*:\s*(?:"
            r"(?i:basic)\s+(?=[A-Za-z0-9._\-+/=]{6,})(?=[A-Za-z0-9._\-+/=]*[A-Z0-9_+/=])"
            r"|(?i:token|api-?key)\s+"
            r")[A-Za-z0-9._\-+/=]{6,}"
        ),
        "authorization_header",
        ("authorization",),
    ),
]
_BUILTIN_SECRET_PATTERNS: list[tuple[re.Pattern, str]] = [
    (pattern, secret_type) for pattern, secret_type, _ in _BUILTIN_SECRET_RULES
]
_BUILTIN_SECRET_HINT_LITERALS: dict[re.Pattern, tuple[str, ...]] = {
    pattern: literals for pattern, _, literals in _BUILTIN_SECRET_RULES if literals is not None
}
_BUILTIN_SECRET_HINTS: dict[re.Pattern, re.Pattern] = {
    pattern: re.compile("|".join(re.escape(literal) for literal in literals), re.IGNORECASE)
    for pattern, literals in _BUILTIN_SECRET_HINT_LITERALS.items()
}
_HINT_LITERALS_ALL = tuple(
    sorted({literal for literals in _BUILTIN_SECRET_HINT_LITERALS.values() for literal in literals})
)
_BUILTIN_HINT_UNION: re.Pattern | None = (
    re.compile("|".join(re.escape(literal) for literal in _HINT_LITERALS_ALL), re.IGNORECASE)
    if all(literals is not None for _, _, literals in _BUILTIN_SECRET_RULES)
    else None
)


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
_PATTERN_PLAN: (
    tuple[list[tuple[re.Pattern, str]], re.Pattern | None, tuple[tuple[re.Pattern, str, re.Pattern | None], ...]] | None
) = None


def _secret_pattern_plan() -> tuple[re.Pattern | None, tuple[tuple[re.Pattern, str, re.Pattern | None], ...]]:
    global _PATTERN_PLAN
    plan = _PATTERN_PLAN
    if plan is not None and plan[0] == SECRET_PATTERNS:
        return plan[1], plan[2]
    source = list(SECRET_PATTERNS)  # one copy for the key and the plan: another thread may reload the list meanwhile
    items = tuple((pattern, secret_type, _BUILTIN_SECRET_HINTS.get(pattern)) for pattern, secret_type in source)
    union = _BUILTIN_HINT_UNION if items and all(hint is not None for _, _, hint in items) else None
    _PATTERN_PLAN = (source, union, items)
    return union, items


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


@lru_cache(maxsize=4096)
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


def _sensitive_name_pattern(name: str) -> str:
    return r"[_-]?".join(re.escape(part) for part in name.split("_"))


_ASSIGNMENT_NAME_SUFFIXES = "|".join(
    sorted(
        {
            *(_sensitive_name_pattern(name) for name in _SENSITIVE_FIELD_NAMES),
            "token",
            r"access[_-]?key(?:[_-]?id)?",
            r"auth[_-]?key",
        },
        key=len,
        reverse=True,
    )
)
_ASSIGNMENT_NAME = (
    r"(?P<dashes>-+)?_{0,2}(?:[A-Za-z0-9][A-Za-z0-9]{0,31}+[_-]+){0,64}[A-Za-z0-9]{0,32}?"
    rf"(?:{_ASSIGNMENT_NAME_SUFFIXES})"
)
_ASSIGNMENT_RE = re.compile(
    rf"""(?<![A-Za-z0-9_-])"""
    rf"""(?P<keyq>(?<!\\)\\{{0,15}}+["'])?(?P<name>{_ASSIGNMENT_NAME})(?(keyq)(?P=keyq))"""
    rf"""(?P<sep>(?:[ \t]*[=:](?!=)[ \t]*)|(?(dashes)(?:[ \t]+(?=(?!-)[^\s,;"'`=]+=+(?:\s|$)))|(?!)))"""
    r"""(?:(?P<open>\\{0,15}+["'])|(?P<unquoted>[^\s,;"'`]+))""",  # 15 backslashes: a quote in JSON nested 4 deep
    re.IGNORECASE,
)
_QUOTE_RUN_RE = {quote: re.compile(rf"(?<!\\)\\*+{quote}|\n") for quote in "\"'"}
_SINGLE_STOP_RE = re.compile(r"""(?P<boundary>"(?=[,:\}\]]))|(?P<quote>(?<!\\)\\*+'|\n)""")
_UNQUOTED_TOKEN_RE = re.compile(r"[^\s,;\"'`]+")
_ASSIGNMENT_FOLLOW_RE = re.compile(r"[ \t]*[=:]")
_ASSIGNMENT_REJECT_LIMIT = 64  # After this many rejected matches at one end, mask the rest of the run (fail closed).
# "dbPassword" and "PGPASSWORD" name a secret; "token" and "key" count only as a word of their own ("accessToken").
_SECRET_NAME_RE = re.compile(
    r"(?:password|passwd|passphrase)$"
    r"|(?:^|_)(?:secret|token|api_?key|access_?key(?:_?id)?|private_?key|secret_?key|auth_?key)$"
)
_TOKEN_SUFFIX_RE = re.compile(r"(?:^|_)token$")
_CREDENTIAL_SUFFIX_RE = re.compile(
    r"(?:password|passwd|passphrase|credential)$"
    r"|(?:^|_)(?:auth|refresh|access|api)_token$"
    r"|(?:^|_)(?:secret|api_?key|access_?key(?:_?id)?|private_?key|secret_?key|auth_?key)$"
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
_BAD_ASCII_RE = re.compile(r"[^A-Za-z_.\-:/\\]")


def _is_placeholder_like(value: str) -> bool:
    return bool(
        _PLACEHOLDER_VALUE_RE.fullmatch(value)
        or _WORD_VALUE_RE.fullmatch(value)
        or _PATH_VALUE_RE.fullmatch(value)
        or _VERSION_VALUE_RE.fullmatch(value)
    )


def _is_word_only_secret(name: str, value: str, key: str, *, quoted: bool) -> bool:
    env_name = name.isupper()
    if "pass" in key and value.count("-") + value.count(".") >= 2:
        return True  # correct-horse-battery
    if not quoted and not env_name:
        return False
    mixed = len(value) >= 16 and re.search(r"[a-z]", value) and re.search(r"[A-Z]", value)
    return bool((mixed and (quoted or env_name)) or (env_name and not quoted and not re.fullmatch(r"[A-Z_]+", value)))


def _is_secret_name(name: str) -> bool:
    """True when the field rules or any reading of *name* name a credential."""
    return _key_rule(name, False) >= 2 or any(
        _SECRET_NAME_RE.search(form) and form.lstrip("_") not in _SAFE_KEY_DENYLIST for form in _key_variants(name)
    )


def is_secret_value(name: str, value: str, *, quoted: bool) -> bool:
    """Tell a credential from ordinary text, code and placeholders."""
    if len(value) < 6 or value.split() != [value]:
        return False
    if _is_placeholder_like(value):
        return False
    if not quoted and _REFERENCE_VALUE_RE.fullmatch(value):
        return False
    key = _normalize_key(name)
    if any(form.endswith("token") for form in _key_variants(name)) and (len(value) < 12 or value.isdigit()):
        return False  # page numbers, cursors and counters
    if _BAD_ASCII_RE.search(value) if value.isascii() else re.search(r"\d", value) or re.search(r"[^\w.\-:/\\]", value):
        return True
    return _is_word_only_secret(name, value, key, quoted=quoted)


def _json_boundary_start(text: str, quote: int, floor: int) -> int:
    while quote > floor and text[quote - 1] == "\\":
        quote -= 1
    return quote


def _closing_quote(text: str, start: int, opening: str) -> tuple[tuple[int, int] | None, int | None]:
    """Return where the value that ``opening`` starts ends, and the position after its closing quote.

    Each level of JSON nesting doubles the backslashes and adds one, so a quote with ``k`` of them is closed by
    ``k + n * (k + 1)`` backslashes with an even ``n``; an odd ``n`` is a quote inside the value.
    """
    depth = len(opening) - 1
    if opening[-1] == "'":
        for found in _SINGLE_STOP_RE.finditer(text, start):
            if found.group("boundary") is not None:
                return None, _json_boundary_start(text, found.start(), start)
            if found.group() == "\n":
                return None, None
            extra = len(found.group()) - 1 - depth
            if extra < 0:
                return None, None
            if extra % (2 * (depth + 1)) == 0:
                return (found.end() - 1 - depth, found.end()), None
        return None, None
    boundary = None
    for found in _QUOTE_RUN_RE['"'].finditer(text, start):
        if found.group() == "\n":
            return None, boundary
        if boundary is None and found.end() < len(text) and text[found.end()] in ",:}]":
            boundary = _json_boundary_start(text, found.end() - 1, start)
        extra = len(found.group()) - 1 - depth
        if extra < 0:
            return None, boundary
        if extra % (2 * (depth + 1)) == 0:
            return (found.end() - 1 - depth, found.end()), None
    return None, boundary


def _unclosed_value(text: str, start: int, boundary: int | None) -> str | None:
    if boundary is not None and (raw := text[start:boundary]).split() == [raw]:
        return raw
    token = _UNQUOTED_TOKEN_RE.match(text, start)
    if token is None or (boundary is not None and token.end() > boundary):
        return None
    raw = token.group()
    return raw.rstrip("\\") if token.end() < len(text) and text[token.end()] in "\"'" else raw


def _quoted_assignment(text: str, match: re.Match[str]) -> tuple[int, int, int, str, bool, str] | None:
    opening = match.group("open")
    start = match.end()
    closing, boundary = _closing_quote(text, start, opening)
    if closing is not None:
        raw_end, stop = closing
        return start, raw_end, stop, text[start:raw_end], True, MASK
    raw = _unclosed_value(text, start, boundary)
    if raw is None:
        return None
    value = raw.rstrip(")]}>.:")
    stop = start + len(raw)
    return start, stop, stop, value, False, MASK


def _assignment_hides_nested_match(text: str, *, start: int, end: int, raw_end: int, stop: int, quoted: bool) -> bool:
    while end > start and text[end - 1] in ")]}>.:=":
        end -= 1
    if start >= end:
        return False
    part_start = start
    if not quoted:
        part_start = max(start, text.rfind("=", start, end) + 1, text.rfind(":", start, end) + 1)
    if part_start >= end:
        return False
    last_char = text[raw_end - 1] if raw_end > start else ""
    followed = last_char in "=:" or _ASSIGNMENT_FOLLOW_RE.match(text, stop) is not None
    return bool(followed and _is_secret_name(text[part_start:end]))


def mask_assignments(text: str) -> str:
    if "=" not in text and ":" not in text:
        return text
    pieces: list[str] = []
    last = search_from = 0
    rejected_end = -1
    rejected = 0
    while (match := _ASSIGNMENT_RE.search(text, search_from)) is not None:
        name = match.group("name")
        if match.group("open") is None:
            raw = match.group("unquoted")
            if match.end() < len(text) and text[match.end()] in "\"'":
                raw = raw.rstrip("\\")
            start = match.start("unquoted")
            stop = start + len(raw)
            keyq = match.group("keyq")
            sep = match.group("sep")
            mask = f"{keyq}{MASK}{keyq}" if keyq and sep.strip() == ":" else MASK
            parts: tuple[int, int, int, str, bool, str] | None = (start, stop, stop, raw.rstrip(")]}>.:"), False, mask)
        else:
            parts = _quoted_assignment(text, match)
        if parts is None:
            search_from = match.start() + 1
            continue
        start, raw_end, stop, value, quoted, mask = parts
        end = start + len(value)
        if (
            _is_secret_name(name)
            and is_secret_value(name, value, quoted=quoted)
            and not _assignment_hides_nested_match(
                text, start=start, end=end, raw_end=raw_end, stop=stop, quoted=quoted
            )
        ):
            pieces.extend((text[last:start], mask))
            last = end
            search_from = stop
            rejected_end, rejected = -1, 0
            continue
        if stop == rejected_end:
            rejected += 1
        else:
            rejected_end, rejected = stop, 1
        if rejected >= _ASSIGNMENT_REJECT_LIMIT:
            pieces.extend((text[last:start], MASK))
            last = stop
            search_from = last
            rejected_end, rejected = -1, 0
        else:
            search_from = match.start() + 1
    if not pieces:
        return text
    pieces.append(text[last:])
    return "".join(pieces)


def redact_strings(value: Any) -> Any:
    """Return an answer copy with credential text and fields masked, key names included."""
    found_types: dict[str, int] = {}
    result = _sanitize_payload_impl(value, found_types, max_depth=sys.maxsize)
    _log_redaction(found_types)
    return result


@lru_cache(maxsize=4096)
def _key_rule(key: str, for_query: bool) -> int:
    variants = _key_variants(key)
    # Value-based fallback for ambiguous generic keys like "key"/"keys":
    # These are too generic to flag by name alone, but if the value itself
    # matches a known secret pattern, the entire value should be masked.
    if any(form in ("key", "keys") for form in variants):
        return 1
    names = _SENSITIVE_QUERY_NAMES if for_query else _SENSITIVE_FIELD_NAMES
    matched_token = False
    matched_credential = False
    for normalized in variants:
        if normalized.lstrip("_") in _SAFE_KEY_DENYLIST:
            continue
        if normalized == "token":
            return 2
        if normalized in names or normalized.lstrip("_") in names:  # "--password-hash" reads "_password_hash"
            return 3
        # Strip common header prefixes after normalize (x-api-key → x_api_key already).
        if normalized.startswith("x_") and normalized[2:] in _SENSITIVE_FIELD_NAMES:
            return 3
        if _CREDENTIAL_SUFFIX_RE.search(normalized):
            matched_credential = True
        elif _TOKEN_SUFFIX_RE.search(normalized):
            matched_token = True
        elif normalized.endswith(_SENSITIVE_SUFFIXES):
            matched_credential = True
    if matched_credential:
        return 4
    return 5 if matched_token else 0


def _credential_suffix_value_is_sensitive(value: Any) -> bool:
    return not (value is None or isinstance(value, bool) or (isinstance(value, str) and not value))


def _token_suffix_value_is_sensitive(key: str, value: Any) -> bool:
    if isinstance(value, str):
        # "otp_token" always names a secret; "themeToken" and "cancelToken" are common in code, so the value decides.
        written_out = _key_variants(key)[0].endswith("_token")
        return bool(value) and (written_out or is_secret_value(key, value, quoted=True))
    return isinstance(value, list | dict) and bool(value)


def _key_rule_masks_value(key: str, value: Any, rule: int, *, for_query: bool) -> bool:
    if rule == 1:
        return value is not None and _matches_any_secret_pattern(value)
    if rule == 2:
        return for_query or (isinstance(value, str) and is_secret_value(key, value, quoted=True))
    if rule == 3:
        return True
    if rule == 4:
        return for_query or _credential_suffix_value_is_sensitive(value)
    return for_query or _token_suffix_value_is_sensitive(key, value)


def _is_sensitive_key(key: str, *, value: Any = None, for_query: bool = False) -> bool:
    if not isinstance(key, str) or not key:
        return False
    rule = _key_rule(key, for_query)
    if rule == 0:
        return False
    return _key_rule_masks_value(key, value, rule, for_query=for_query)


def _mask_query_pairs(text: str, found_types: dict[str, int]) -> str:
    def _replace(match: re.Match[str]) -> str:
        separator, name, value = match.groups()
        trailing = ""
        if match.end() < len(text) and text[match.end()] in "\"'":
            stripped = value.rstrip("\\")
            trailing = value[len(stripped) :]
            value = stripped
        plain = unquote_plus(value)
        if _is_sensitive_key(unquote_plus(name), value=plain, for_query=True) or (
            plain != value and _matches_any_secret_pattern(plain)
        ):
            found_types["query_param"] = found_types.get("query_param", 0) + 1
            return f"{separator}{name}={MASK}{trailing}"
        return match.group(0)

    return _QUERY_PAIR_RE.sub(_replace, text)


def _mask_embedded_url_userinfo(text: str, found_types: dict[str, int]) -> str:
    def _replace(match: re.Match[str]) -> str:
        found_types["url_userinfo"] = found_types.get("url_userinfo", 0) + 1
        return f"{match.group(1)}[REDACTED]@{match.group(3)}"

    return _EMBEDDED_URL_USERINFO_RE.sub(_replace, text)


def _mask_url_or_text(text: str, found_types: dict[str, int]) -> str:
    """Mask sensitive query params and userinfo of every URL in the text, then pattern-mask."""
    original = text
    first = original[:1]
    if first.isspace():
        first = original.lstrip()[:1]
    json_candidate = first in _JSON_START
    before = dict(found_types) if json_candidate else {}
    if "//" in text and "@" in text:
        text = _mask_embedded_url_userinfo(text, found_types)
    if "=" in text and any(separator in text for separator in "?&#"):
        text = _mask_query_pairs(text, found_types)
    text = _mask_secrets_patterns(text, found_types)
    masked = mask_assignments(text)
    if masked != text:
        found_types["assignment"] = found_types.get("assignment", 0) + 1
    if json_candidate and masked != original:
        return _repair_json(original, masked, found_types, before)
    return masked


def _mask_secrets_patterns(text: str, found_types: dict[str, int]) -> str:
    union, items = _secret_pattern_plan()
    lowered = text.lower() if text.isascii() else None
    if union is not None:
        if lowered is not None and not any(literal in lowered for literal in _HINT_LITERALS_ALL):
            return text
        if union.search(text) is None:
            return text
    for pattern, secret_type, hint in items:
        literals = _BUILTIN_SECRET_HINT_LITERALS.get(pattern)
        if literals is not None and lowered is not None:
            if not any(literal in lowered for literal in literals):
                continue
        elif hint is not None and hint.search(text) is None:
            continue
        match = pattern.search(text)
        if match:
            found_types[secret_type] = found_types.get(secret_type, 0) + 1
            text = pattern.sub(MASK, text)
    return text


_JSON_STRING_RE = re.compile(r'"(?:\\.|[^"\\])*"')
_JSON_START = ("{", "[", '"')


def _same_json_string(original: str, masked: Any) -> bool:
    if not isinstance(masked, str):
        return False
    if original == masked:
        return True
    if not original.lstrip().startswith(_JSON_START):
        return True
    try:
        original_inner = json.loads(original)
    except (json.JSONDecodeError, RecursionError):
        return True
    try:
        masked_inner = json.loads(masked)
    except (json.JSONDecodeError, RecursionError):
        return False
    return _same_json_shape(original_inner, masked_inner)


def _same_json_dict(original: dict[str, Any], masked: Any) -> bool:
    return masked == MASK or (
        isinstance(masked, dict)
        and list(original) == list(masked)
        and all(_same_json_shape(original[key], masked[key]) for key in original)
    )


def _same_json_list(original: list[Any], masked: Any) -> bool:
    return masked == MASK or (
        isinstance(masked, list)
        and len(original) == len(masked)
        and all(_same_json_shape(a, b) for a, b in zip(original, masked, strict=True))
    )


def _same_json_shape(original: Any, masked: Any) -> bool:
    if isinstance(original, str):
        return _same_json_string(original, masked)
    if isinstance(original, dict):
        return _same_json_dict(original, masked)
    if isinstance(original, list):
        return _same_json_list(original, masked)
    if isinstance(original, bool) or original is None:
        return type(masked) is type(original) and masked == original
    if isinstance(masked, int | float) and not isinstance(masked, bool):
        return True
    return masked == MASK


def _reaches_depth_limit(obj: Any, max_depth: int) -> bool:
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        value, depth = stack.pop()
        if depth >= max_depth:
            return True
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, list | tuple):
            stack.extend((child, depth + 1) for child in value)
    return False


def _repair_json(original: str, masked: str, found_types: dict[str, int], before: dict[str, int]) -> str:
    try:
        parsed = json.loads(original)
    except (json.JSONDecodeError, RecursionError):
        return masked
    try:
        masked_parsed = json.loads(masked)
    except RecursionError:
        return masked
    except json.JSONDecodeError:
        pass
    else:
        try:
            if _same_json_shape(parsed, masked_parsed):
                return masked
        except RecursionError:
            return masked
    max_depth = _get_max_sanitize_depth()
    if _reaches_depth_limit(parsed, max_depth):
        return masked
    repaired_types = dict(before)
    repaired = _sanitize_payload_impl(parsed, repaired_types, max_depth=max_depth)
    found_types.clear()
    found_types.update(repaired_types)
    separators = (",", ":") if re.search(r"[,:]\s", _JSON_STRING_RE.sub("", original)) is None else (", ", ": ")
    return json.dumps(repaired, ensure_ascii=original.isascii(), separators=separators)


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
        free_key: Callable[[Any], Any] | None = None
        for k, v in obj.items():
            key = _mask_url_or_text(k, found_types) if isinstance(k, str) else k
            if key in out:
                if free_key is None:
                    free_key = unique_keys(out)
                key = free_key(key)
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
    _log_redaction(found_types)
    return result


def mask_before_cut(text: str, limit: int) -> str:
    """Mask a text that is longer than ``limit`` before cutting it to ``limit`` characters."""
    if len(text) <= limit:
        return text
    return sanitize_text(text)[:limit]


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
    _log_redaction(found_types)
    return result
