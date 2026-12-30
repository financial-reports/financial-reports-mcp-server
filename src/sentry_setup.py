"""Optional GlitchTip / Sentry error tracking for the FinancialFilings MCP server.

Initializes ``sentry-sdk`` ONLY when ``SENTRY_DSN`` is set in the environment
(and never automatically under pytest). Enforces strict privacy, secret
hygiene, and startup safety:
  - ``auto_enabling_integrations=False`` (explicitly enables only Starlette,
    FastAPI, and httpx so ``RedisIntegration`` never records raw OAuth code /
    transaction Redis keys and ``MCPIntegration`` does not double-capture tool
    4xx responses).
  - ``send_default_pii=False``, ``include_local_variables=False``,
    ``max_request_body_size="never"``, ``traces_sample_rate=0.0``.
  - ``before_send`` and ``before_breadcrumb`` scrub ``Authorization``,
    ``X-API-Key``, ``Payment-Signature``, ``X-Payment``, cookies, client IP
    headers (including RFC 7239 ``Forwarded``), query strings (both full URLs
    and relative paths like ``/auth/callback?code=...``), request bodies,
    embedded URL credentials (including passwords containing ``/``), Bearer /
    Basic tokens, JWTs, ``fr_pat_*`` keys, inline secret key=value pairs, and
    sensitive dict keys.
  - Malformed ``SENTRY_DSN`` values fail safe (log a warning without echoing
    the DSN and return ``False``) instead of crashing container boot.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import urllib.parse
from typing import Any

logger = logging.getLogger("financial-reports-mcp.sentry")

_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "x-internal-token",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-forwarded-authorization",
        "payment-signature",
        "x-payment",
        "x-csrftoken",
        "x-csrf-token",
        "cf-connecting-ip",
        "true-client-ip",
        "x-client-ip",
        "x-cluster-client-ip",
        "x-forwarded-for",
        "x-real-ip",
        "forwarded",
        "referer",
        "referrer",
    }
)

_SENSITIVE_HEADER_SUBSTRINGS = (
    "auth",
    "token",
    "secret",
    "key",
    "cookie",
    "signature",
    "referer",
    "referrer",
    "password",
    "csrf",
)

_SENSITIVE_ENV_KEYS = frozenset(
    {
        "HTTP_AUTHORIZATION",
        "HTTP_X_API_KEY",
        "HTTP_X_INTERNAL_TOKEN",
        "HTTP_COOKIE",
        "HTTP_PROXY_AUTHORIZATION",
        "HTTP_X_FORWARDED_AUTHORIZATION",
        "HTTP_PAYMENT_SIGNATURE",
        "HTTP_X_PAYMENT",
        "HTTP_X_CSRFTOKEN",
        "HTTP_X_CSRF_TOKEN",
        "HTTP_CF_CONNECTING_IP",
        "HTTP_TRUE_CLIENT_IP",
        "HTTP_X_CLIENT_IP",
        "HTTP_X_CLUSTER_CLIENT_IP",
        "HTTP_X_FORWARDED_FOR",
        "HTTP_X_REAL_IP",
        "HTTP_FORWARDED",
        "HTTP_REFERER",
        "HTTP_REFERRER",
        "REMOTE_ADDR",
        "QUERY_STRING",
        "RAW_URI",
        "REQUEST_URI",
    }
)

_SENSITIVE_KEY_EXACT = frozenset(
    {
        "code",
        "assertion",
        "state",
    }
)

_SENSITIVE_KEY_SUBSTRINGS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "x-api-key",
    "authorization",
    "cookie",
    "session",
    "csrf",
    "signature",
    "code_verifier",
    "private_key",
    "email",
    "referer",
    "referrer",
)

_BREADCRUMB_DROP_KEYS = frozenset(
    {
        "query_string",
        "http.query",
        "http.fragment",
        "query",
        "cookies",
    }
)

_USER_PII_KEYS = ("email", "username", "ip_address", "name", "geo")

# Matches scheme://userinfo@ even when the password contains '/' or '@' within
# a single non-whitespace token.
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s'\"<>]*@")
_INLINE_URL_RE = re.compile(r"(?:https?|rediss?)://[^\s'\"<>]+", re.IGNORECASE)
_RELATIVE_QUERY_RE = re.compile(
    r"(?<![A-Za-z0-9_])(/[A-Za-z0-9._~/%-]*)\?[^\s'\"<>]+"
)
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{6,}")
_BASIC_RE = re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{6,}")
_FR_PAT_RE = re.compile(r"\bfr_pat_[A-Za-z0-9_-]+")
_INLINE_KV_SECRET_RE = re.compile(
    r"(?i)\b(code|code_verifier|state|client_secret|refresh_token|access_token|"
    r"id_token|api_key|apikey|password|passwd|assertion|token)=[^\s&'\"<>]+"
)
_INLINE_HEADER_SECRET_RE = re.compile(
    r"(?i)\b(x-api-key|x-internal-token|payment-signature|x-payment|"
    r"cookie|set-cookie)\s*[:=]\s*[^\s,;'\"]+"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def _is_sensitive_header(name: str) -> bool:
    lowered = name.lower()
    if lowered in _SENSITIVE_HEADERS:
        return True
    return any(sub in lowered for sub in _SENSITIVE_HEADER_SUBSTRINGS)


def _is_sensitive_env_key(name: str) -> bool:
    upper = name.upper()
    if upper in _SENSITIVE_ENV_KEYS:
        return True
    if upper.startswith("HTTP_"):
        return _is_sensitive_header(upper[5:].replace("_", "-"))
    return False


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _SENSITIVE_HEADERS or lowered in _SENSITIVE_KEY_EXACT:
        return True
    return any(sub in lowered for sub in _SENSITIVE_KEY_SUBSTRINGS)


def _scrub_url(url: Any) -> Any:
    """Strip embedded credentials (including '/' in passwords), query, and fragment."""
    if not isinstance(url, str) or not url:
        return url
    try:
        no_userinfo = _URL_USERINFO_RE.sub(r"\1***@", url)
        parts = urllib.parse.urlsplit(no_userinfo)
        netloc = parts.netloc
        if "@" in netloc:
            netloc = "***@" + netloc.rsplit("@", 1)[1]
        return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except Exception:
        return "?"


def _scrub_text(text: str) -> str:
    """Scrub credentials, URL/relative queries, tokens, and emails from text."""
    scrubbed = _URL_USERINFO_RE.sub(r"\1***@", text)
    scrubbed = _INLINE_URL_RE.sub(lambda m: _scrub_url(m.group(0)), scrubbed)
    scrubbed = _RELATIVE_QUERY_RE.sub(r"\1", scrubbed)
    scrubbed = _JWT_RE.sub("[redacted-jwt]", scrubbed)
    scrubbed = _BEARER_RE.sub("Bearer [redacted]", scrubbed)
    scrubbed = _BASIC_RE.sub("Basic [redacted]", scrubbed)
    scrubbed = _FR_PAT_RE.sub("[redacted-api-key]", scrubbed)
    scrubbed = _INLINE_KV_SECRET_RE.sub(r"\1=[redacted]", scrubbed)
    scrubbed = _INLINE_HEADER_SECRET_RE.sub(r"\1: [redacted]", scrubbed)
    if "@" in scrubbed:
        scrubbed = _EMAIL_RE.sub("[redacted-email]", scrubbed)
    return scrubbed


def _scrub_headers(headers: Any) -> Any:
    if isinstance(headers, dict):
        cleaned: dict[Any, Any] = {}
        for k, v in headers.items():
            if _is_sensitive_header(str(k)):
                continue
            cleaned[k] = _scrub_text(v) if isinstance(v, str) else v
        return cleaned
    if isinstance(headers, list):
        cleaned_list: list[Any] = []
        for pair in headers:
            if (
                isinstance(pair, (list, tuple))
                and len(pair) >= 1
                and _is_sensitive_header(str(pair[0]))
            ):
                continue
            if (
                isinstance(pair, (list, tuple))
                and len(pair) >= 2
                and isinstance(pair[1], str)
            ):
                new_pair = [pair[0], _scrub_text(pair[1]), *pair[2:]]
                cleaned_list.append(
                    tuple(new_pair) if isinstance(pair, tuple) else new_pair
                )
            else:
                cleaned_list.append(pair)
        return cleaned_list
    return headers


def _scrub_mapping(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[Any, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            lowered = key_str.lower()
            if lowered == "headers":
                cleaned[k] = _scrub_headers(v)
            elif _is_sensitive_key(key_str):
                cleaned[k] = "[Filtered]"
            elif lowered in ("url", "http.url"):
                cleaned[k] = _scrub_url(v)
            else:
                cleaned[k] = _scrub_mapping(v)
        return cleaned
    if isinstance(obj, list):
        return [_scrub_mapping(item) for item in obj]
    if isinstance(obj, tuple):
        return [_scrub_mapping(item) for item in obj]
    if isinstance(obj, str):
        return _scrub_text(obj)
    return obj


def _scrub_tags(tags: Any) -> Any:
    if isinstance(tags, dict):
        return _scrub_mapping(tags)
    if isinstance(tags, list):
        cleaned: list[Any] = []
        for pair in tags:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                k, v = pair[0], pair[1]
                new_v = (
                    "[Filtered]"
                    if _is_sensitive_key(str(k))
                    else (_scrub_text(v) if isinstance(v, str) else v)
                )
                cleaned.append([k, new_v])
            else:
                cleaned.append(_scrub_mapping(pair))
        return cleaned
    return tags


def _strip_stacktrace_vars(stack: Any) -> None:
    if isinstance(stack, dict) and isinstance(stack.get("frames"), list):
        for frame in stack["frames"]:
            if isinstance(frame, dict):
                frame.pop("vars", None)


def _scrub_crumb(crumb: dict[str, Any]) -> dict[str, Any]:
    # Defense-in-depth: never let Redis breadcrumbs leak raw OAuth keys even if
    # RedisIntegration is ever manually enabled.
    if crumb.get("category") == "redis" or crumb.get("type") == "redis":
        crumb["message"] = "[redacted-redis-command]"
        data = crumb.get("data")
        if isinstance(data, dict):
            crumb["data"] = {
                k: v
                for k, v in data.items()
                if str(k) in ("db.system", "db.operation")
            }
        return crumb

    if isinstance(crumb.get("message"), str):
        crumb["message"] = _scrub_text(crumb["message"])
    data = crumb.get("data")
    if isinstance(data, dict):
        for drop_key in _BREADCRUMB_DROP_KEYS:
            data.pop(drop_key, None)
        for key in list(data.keys()):
            if _is_sensitive_header(str(key)):
                data.pop(key, None)
        crumb["data"] = _scrub_mapping(data)
    return crumb


_EXPECTED_CLIENT_ERROR_KINDS = frozenset(
    {
        "quota_exhausted",
        "spend_cap_daily",
        "spend_ceiling_monthly",
    }
)


def _is_expected_client_exc(exc: BaseException) -> bool:
    exc_name = type(exc).__name__
    if exc_name in {"AuthenticationError", "ToolInputError"}:
        return True
    if exc_name == "UpstreamHTTPError":
        status = getattr(exc, "upstream_status", None)
        if status is None:
            status = getattr(exc, "status_code", None)
        if (
            isinstance(status, int)
            and not isinstance(status, bool)
            and 400 <= status < 500
        ):
            return True
        if (
            status is None
            and getattr(exc, "error_kind", None) in _EXPECTED_CLIENT_ERROR_KINDS
        ):
            return True
    return False


def _is_expected_client_error(hint: Any) -> bool:
    """Drop expected 4xx tool/auth/input errors so GlitchTip tracks real faults."""
    if not isinstance(hint, dict):
        return False
    exc_info = hint.get("exc_info")
    if not isinstance(exc_info, tuple) or len(exc_info) < 2:
        return False
    exc = exc_info[1]
    if exc is None:
        return False
    if _is_expected_client_exc(exc):
        return True
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, BaseException) and _is_expected_client_exc(cause):
        return True
    return False


def before_breadcrumb(crumb: Any, hint: Any) -> Any:
    """Scrub sensitive HTTP and Redis details from breadcrumbs at capture time."""
    if not isinstance(crumb, dict):
        return crumb
    return _scrub_crumb(crumb)


def before_send(event: Any, hint: Any) -> Any:
    """Scrub credentials, cookies, query strings, bodies, and PII before send."""
    if _is_expected_client_error(hint):
        return None
    if not isinstance(event, dict):
        return event

    req = event.get("request")
    if isinstance(req, dict):
        if "headers" in req:
            req["headers"] = _scrub_headers(req["headers"])

        req.pop("cookies", None)
        req.pop("query_string", None)
        req.pop("data", None)
        req.pop("fragment", None)

        if "url" in req:
            req["url"] = _scrub_url(req["url"])

        env_map = req.get("env")
        if isinstance(env_map, dict):
            req["env"] = {
                k: (_scrub_text(v) if isinstance(v, str) else v)
                for k, v in env_map.items()
                if not _is_sensitive_env_key(str(k))
            }

    txn = event.get("transaction")
    if isinstance(txn, str) and ("?" in txn or "://" in txn):
        event["transaction"] = _scrub_url(txn)

    if isinstance(event.get("message"), str):
        event["message"] = _scrub_text(event["message"])

    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for field in ("formatted", "message"):
            if isinstance(logentry.get(field), str):
                logentry[field] = _scrub_text(logentry[field])
        if "params" in logentry:
            logentry["params"] = _scrub_mapping(logentry["params"])

    for mapping_field in ("extra", "contexts"):
        if isinstance(event.get(mapping_field), dict):
            event[mapping_field] = _scrub_mapping(event[mapping_field])

    if "tags" in event:
        event["tags"] = _scrub_tags(event["tags"])

    user_data = event.get("user")
    if isinstance(user_data, dict):
        for pii_key in _USER_PII_KEYS:
            user_data.pop(pii_key, None)
        event["user"] = _scrub_mapping(user_data)

    breadcrumbs = event.get("breadcrumbs")
    crumb_list = (
        breadcrumbs.get("values") if isinstance(breadcrumbs, dict) else breadcrumbs
    )
    if isinstance(crumb_list, list):
        for crumb in crumb_list:
            if isinstance(crumb, dict):
                _scrub_crumb(crumb)

    exc_block = event.get("exception")
    if isinstance(exc_block, dict) and isinstance(exc_block.get("values"), list):
        for exc_val in exc_block["values"]:
            if not isinstance(exc_val, dict):
                continue
            if isinstance(exc_val.get("value"), str):
                exc_val["value"] = _scrub_text(exc_val["value"])
            _strip_stacktrace_vars(exc_val.get("stacktrace"))

    threads_block = event.get("threads")
    if isinstance(threads_block, dict) and isinstance(
        threads_block.get("values"), list
    ):
        for thread_val in threads_block["values"]:
            if isinstance(thread_val, dict):
                _strip_stacktrace_vars(thread_val.get("stacktrace"))

    _strip_stacktrace_vars(event.get("stacktrace"))

    return event


def _is_running_under_pytest() -> bool:
    return "pytest" in sys.modules


def init_sentry(
    *,
    dsn: str | None = None,
    release: str = "dev",
    environment: str | None = None,
    allow_in_pytest: bool = False,
    _transport: Any = None,
) -> bool:
    """Initialize sentry-sdk ONLY when SENTRY_DSN is valid and non-empty."""
    if not allow_in_pytest and _is_running_under_pytest():
        return False

    raw_dsn = os.environ.get("SENTRY_DSN", "") if dsn is None else dsn
    clean_dsn = (raw_dsn or "").strip()
    if not clean_dsn:
        return False

    clean_release = (release or "").strip() or "dev"
    env_name = (
        (environment or "").strip()
        or os.environ.get("SENTRY_ENVIRONMENT", "").strip()
        or ("production" if os.environ.get("K_SERVICE") else "development")
    )

    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.httpx import HttpxIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration

    init_kwargs: dict[str, Any] = {
        "dsn": clean_dsn,
        "release": clean_release,
        "environment": env_name,
        "auto_enabling_integrations": False,
        "integrations": [
            StarletteIntegration(),
            FastApiIntegration(),
            HttpxIntegration(),
        ],
        "send_default_pii": False,
        "include_local_variables": False,
        "max_request_body_size": "never",
        "traces_sample_rate": 0.0,
        "trace_propagation_targets": [],
        "before_send": before_send,
        "before_breadcrumb": before_breadcrumb,
    }
    if _transport is not None:
        init_kwargs["transport"] = _transport

    try:
        sentry_sdk.init(**init_kwargs)
    except Exception as exc:
        # Never echo clean_dsn in case credentials were mistakenly pasted into it.
        logger.warning(
            "Sentry/GlitchTip init skipped due to %s", exc.__class__.__name__
        )
        return False
    return True
