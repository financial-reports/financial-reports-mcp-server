"""Typed upstream errors + fail-closed credential guard (issue #32).

Pins three behaviors:
  1. Structured tools raise `UpstreamHTTPError` carrying `upstream_status`,
     `request_id`, and an actionable message — never an opaque RuntimeError.
  2. `_inject_auth` refuses to forward a JWT without a `kid` (the FastMCP
     HS256 proxy token must never reach the upstream API).
  3. `_jwt_fingerprint` produces a safe diagnostic string that never leaks
     the token itself.
"""
from __future__ import annotations

import ast
import base64
import builtins
import inspect
import json
import logging

import httpx
import pytest

from .conftest import TEST_API_BASE, TEST_CLIENT_ID


def _make_jwt(header: dict) -> str:
    """JWT-shaped string with a real JOSE header and dummy payload/signature."""
    h = base64.urlsafe_b64encode(json.dumps(header).encode()).rstrip(b"=").decode()
    return f"{h}.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"


HS256_PROXY_JWT = _make_jwt({"alg": "HS256", "typ": "JWT"})
RS256_COGNITO_JWT = _make_jwt({"alg": "RS256", "kid": "test-kid-1", "typ": "JWT"})


def _structured_tool(mcp_module, name="companies_list"):
    tool = mcp_module.mcp._tool_manager._tools[name]
    return getattr(tool, "fn", None) or getattr(tool, "function", None)


def _auth_as(mcp_module, monkeypatch, fake_access_token, token="real-access-token"):
    at = fake_access_token(client_id=TEST_CLIENT_ID, token=token)
    monkeypatch.setattr(mcp_module, "get_access_token", lambda: at)


# --- 1. typed upstream errors -----------------------------------------------


@pytest.mark.asyncio
async def test_structured_403_raises_typed_error_with_context(
    mcp_module, monkeypatch, fake_access_token, respx_router, caplog
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(
            403,
            json={"detail": "Authentication error: Invalid token header. No kid provided."},
            headers={"x-request-id": "req-test-123"},
        )
    )

    fn = _structured_tool(mcp_module)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
            await fn()

    exc = ei.value
    assert exc.upstream_status == 403
    assert exc.request_id == "req-test-123"
    msg = str(exc)
    assert "upstream companies_list returned 403" in msg
    assert "reconnect" in msg.lower()  # actionable for the LLM/user
    assert "req-test-123" in msg
    # The upstream body is logged server-side, never echoed to the client.
    assert "No kid provided" not in msg
    assert any("upstream companies_list" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_structured_503_message_says_the_server_already_retried(
    mcp_module, monkeypatch, fake_access_token, respx_router, _no_retry_sleep
) -> None:
    """Copy contract changed with #75: the server retries transient GETs itself.

    Telling the caller to "retry once" would invite a third attempt against an
    upstream that has already failed twice, so the message states what happened
    instead.
    """
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    route = respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(503, text="upstream blip")
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn()

    assert ei.value.upstream_status == 503
    assert "already retried" in str(ei.value).lower()
    assert route.call_count == 2  # the retry bounded at exactly one


@pytest.mark.asyncio
async def test_structured_429_message_mentions_rate_limit(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(429, text="slow down")
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn()

    assert ei.value.upstream_status == 429
    assert "rate limit" in str(ei.value).lower()


@pytest.mark.asyncio
async def test_structured_timeout_raises_typed_error_without_url(
    mcp_module, monkeypatch, fake_access_token, respx_router, _no_retry_sleep
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        side_effect=httpx.ConnectTimeout("connection timed out")
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn()

    exc = ei.value
    assert exc.upstream_status is None
    msg = str(exc)
    assert "ConnectTimeout" in msg
    assert "already retried" in msg.lower()
    # No internal hostnames in client-facing text.
    assert "api.test.invalid" not in msg


@pytest.mark.asyncio
async def test_structured_tool_still_releases_context_on_typed_error(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(500, text="boom")
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError):
        await fn()

    assert mcp_module._current_token.get() == ""


# --- 2. fail-closed kid guard ------------------------------------------------


@pytest.mark.asyncio
async def test_inject_auth_refuses_jwt_without_kid(
    mcp_module, monkeypatch, fake_access_token, respx_router, caplog
) -> None:
    """The HS256 proxy token (no kid) must never be forwarded upstream."""
    _auth_as(mcp_module, monkeypatch, fake_access_token, token=HS256_PROXY_JWT)
    route = respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(200, json={"count": 0, "results": []})
    )

    fn = _structured_tool(mcp_module)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(mcp_module.AuthenticationError) as ei:
            await fn()

    assert "reconnect" in str(ei.value).lower()
    assert route.call_count == 0  # failed closed BEFORE the request left
    assert HS256_PROXY_JWT not in caplog.text  # token never logged


@pytest.mark.asyncio
async def test_inject_auth_forwards_jwt_with_kid(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token, token=RS256_COGNITO_JWT)
    captured = {}

    def _respond(request):
        captured["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"count": 0, "results": []})

    respx_router.get(f"{TEST_API_BASE}/companies/").mock(side_effect=_respond)

    fn = _structured_tool(mcp_module)
    out = await fn()
    assert out == {"count": 0, "results": []}
    assert captured["auth"] == f"Bearer {RS256_COGNITO_JWT}"


@pytest.mark.asyncio
async def test_inject_auth_forwards_opaque_token(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Non-JWT bearers (test/dev opaque tokens) are not the issue-#32 failure
    mode and must keep working."""
    _auth_as(mcp_module, monkeypatch, fake_access_token, token="real-access-token")
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(200, json={"count": 0, "results": []})
    )

    fn = _structured_tool(mcp_module)
    out = await fn()
    assert out == {"count": 0, "results": []}


@pytest.mark.asyncio
async def test_text_tool_surfaces_guard_message(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """On the text path the guard's actionable message reaches the LLM
    instead of the generic 'see server logs' string."""
    _auth_as(mcp_module, monkeypatch, fake_access_token, token=HS256_PROXY_JWT)

    tool = mcp_module.mcp._tool_manager._tools["filing_types_list"]
    fn = getattr(tool, "fn", None) or getattr(tool, "function", None)
    out = await fn()
    assert "reconnect" in out.lower()
    assert "see server logs" not in out.lower()


# --- 3. JWT fingerprint -------------------------------------------------------


def test_jwt_fingerprint_never_leaks_token(mcp_module) -> None:
    fp = mcp_module._jwt_fingerprint(HS256_PROXY_JWT)
    assert "alg=HS256" in fp
    assert "kid=missing" in fp
    for segment in HS256_PROXY_JWT.split("."):
        assert segment not in fp

    fp_rs = mcp_module._jwt_fingerprint(RS256_COGNITO_JWT)
    assert "alg=RS256" in fp_rs
    assert "kid=present" in fp_rs


def test_jwt_fingerprint_handles_non_jwt_inputs(mcp_module) -> None:
    assert mcp_module._jwt_fingerprint("") == "absent"
    fp = mcp_module._jwt_fingerprint("real-access-token")
    assert fp.startswith("opaque")
    assert "real-access-token" not in fp


# --- hardening (adversarial-review findings) ----------------------------------


@pytest.mark.asyncio
async def test_upstream_error_log_redacts_token_in_body(
    mcp_module, monkeypatch, fake_access_token, respx_router, caplog
) -> None:
    """If the upstream ever echoes a bearer in its error body, the server-side
    log line must carry the redacted form, never the token."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    echoed_jwt = (
        "eyJhbGciOiJSUzI1NiIsImtpZCI6ImFiYzEyMyJ9."
        "eyJzdWIiOiJzZWNyZXQtdXNlciJ9.c2lnbmF0dXJlLWJ5dGVz"
    )
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(
            403, json={"detail": "rejected", "echo": f"Bearer {echoed_jwt}"}
        )
    )

    fn = _structured_tool(mcp_module)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(mcp_module.UpstreamHTTPError):
            await fn()

    assert echoed_jwt not in caplog.text
    assert "<redacted" in caplog.text


def test_jose_header_rejects_oversized_header(mcp_module) -> None:
    """A multi-KB JOSE header must not be base64/JSON-decoded per call."""
    huge = "A" * 5000 + ".payload.sig"
    assert mcp_module._jose_header(huge) is None
    assert mcp_module._jwt_fingerprint(huge).startswith("opaque")
    assert mcp_module._jwt_lacks_kid(huge) is False


# --- 403 sub-case classification (issue: "User profile not found" path) ------


@pytest.mark.asyncio
async def test_403_missing_profile_body_gives_signup_hint(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Upstream 403 with 'User profile not found' must direct the user to
    sign up — NOT to 'disconnect and reconnect' (which is a dead-end loop)."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(
            403, json={"detail": "User profile not found for the provided token."}
        )
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn()

    exc = ei.value
    assert exc.upstream_status == 403
    assert exc.error_kind == "missing_profile"
    msg = str(exc)
    assert "financialfilings.com/accounts/register/" in msg
    # /signup 404s on the live site; a user following it dead-ends.
    assert "/signup" not in msg
    assert "support@financialreports.eu" in msg
    # The old hint must not appear — it would loop the user.
    assert "disconnect and reconnect" not in msg.lower()


@pytest.mark.asyncio
async def test_403_expired_token_body_gives_session_hint(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Upstream 403 'Token has expired' (the upstream's own message) gets
    the reconnect hint — that one IS the right next step."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(
            403, json={"detail": "Token has expired. Please re-authenticate."}
        )
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn()

    exc = ei.value
    assert exc.error_kind == "expired_token"
    msg = str(exc).lower()
    assert "session has expired" in msg or "session expired" in msg
    assert "reconnect" in msg


@pytest.mark.asyncio
async def test_403_malformed_body_falls_back_to_default_hint(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Defensive: a malformed body must not raise during classification —
    falls back to the generic credentials-rejected hint."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(403, text="not json at all {{{")
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn()

    exc = ei.value
    assert exc.error_kind == "invalid_credentials"
    assert "reconnect" in str(exc).lower()


@pytest.mark.asyncio
async def test_5xx_error_kind_is_transient(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(503, text="blip")
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn()

    assert ei.value.error_kind == "transient"


@pytest.mark.asyncio
async def test_401_error_kind_is_expired_token(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(401, json={"detail": "auth required"})
    )

    fn = _structured_tool(mcp_module)
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn()

    assert ei.value.error_kind == "expired_token"


# ---------------------------------------------------------------------------
# Builtin-shadowing tool parameters (issue #80)
# ---------------------------------------------------------------------------
# `filings_list` declares an OpenAPI query parameter literally named `type`,
# which shadows the builtin inside the emitted body. The transport-error handler
# used to call `type(exc).__name__`, so with `type` left at its None default the
# HANDLER itself crashed with "'NoneType' object is not callable", destroying the
# real upstream error and surfacing an opaque ToolError instead.
#
# Prod: 4 events, every one with latency_ms ~61000 (the httpx timeout=60.0
# boundary), spanning 4 server versions and both hosting platforms. Fully
# deterministic on the transport branch — the rarity came only from how rarely
# the upstream transport fails.
#
# Note that test_structured_timeout_raises_typed_error_without_url above covers
# the same branch on `companies_list`, which has no shadowing parameter — which
# is exactly why it never caught this. Keep both.


@pytest.mark.parametrize(
    "transport_exc",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("no route to host"),
        httpx.RemoteProtocolError(
            "<StreamReset stream_id:499, error_code:1, remote_reset:True>"
        ),
    ],
    ids=["ReadTimeout", "ConnectError", "RemoteProtocolError"],
)
@pytest.mark.asyncio
async def test_transport_error_on_tool_that_shadows_a_builtin(
    mcp_module, monkeypatch, fake_access_token, respx_router, transport_exc
) -> None:
    """The real exception class must survive the handler on a shadowing tool.

    These three classes are the ones actually observed in prod: a 60 s read
    timeout, a connect failure, and the HTTP/2 stream reset behind the
    2026-07-31 pair.
    """
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/filings/").mock(side_effect=transport_exc)

    fn = _structured_tool(mcp_module, "filings_list")
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn(company=12345, ordering="-release_datetime", page_size=3)

    assert transport_exc.__class__.__name__ in str(ei.value)
    # No internal hostnames in client-facing text.
    assert "api.test.invalid" not in str(ei.value)


@pytest.mark.asyncio
async def test_transport_error_survives_an_explicit_type_argument(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Control case: passing `type=` used to yield "'str' object is not callable".

    Worth its own test because this is what proved the diagnosis — the failure
    tracked the shadowing argument's *value*, not anything about the client or
    the upstream.
    """
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/filings/").mock(
        side_effect=httpx.ReadTimeout("timed out")
    )

    fn = _structured_tool(mcp_module, "filings_list")
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await fn(type="10-K", page_size=3)

    assert "ReadTimeout" in str(ei.value)


def test_no_generated_tool_calls_a_builtin_its_signature_shadows(mcp_module) -> None:
    """Structural guard for the whole bug class, not just this one instance.

    A tool parameter may legitimately shadow a builtin — `type` and `id` are real
    upstream query-parameter names and renaming them would be a breaking
    tool-schema change. What is never acceptable is *calling* that name inside
    the body, because its value is caller-controlled and defaults to None.

    This is the assertion that earns its keep: 16 other tools shadow `id`,
    harmless today only because no template calls `id()`. It fails the moment one
    does, which no per-tool behavioral test would catch.
    """
    tree = ast.parse(inspect.getsource(mcp_module))
    builtin_names = set(dir(builtins))
    offenders: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        args = node.args
        shadowed = {
            a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        } & builtin_names
        if not shadowed:
            continue
        offenders.extend(
            f"{node.name}() calls shadowed builtin {inner.func.id!r} "
            f"at line {inner.lineno}"
            for inner in ast.walk(node)
            if isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Name)
            and inner.func.id in shadowed
        )

    assert not offenders, "\n".join(offenders)


# ---------------------------------------------------------------------------
# Client 4xx/429 log severity downgrade vs 5xx ERROR retention (#246)
# ---------------------------------------------------------------------------


def test_upstream_http_error_subclasses_fastmcp_tool_error_and_runtime_error(
    mcp_module,
) -> None:
    """UpstreamHTTPError must subclass FastMCP ToolError so ToolManager does
    not emit an ERROR traceback on every client 4xx/429, while keeping
    RuntimeError for backwards compatibility."""
    from fastmcp.exceptions import ToolError

    assert issubclass(mcp_module.UpstreamHTTPError, ToolError)
    assert issubclass(mcp_module.UpstreamHTTPError, RuntimeError)


@pytest.mark.parametrize("status", [400, 402, 403, 404, 429])
@pytest.mark.asyncio
async def test_structured_tool_client_4xx_logs_warning_not_error(
    mcp_module, monkeypatch, fake_access_token, respx_router, caplog, status
) -> None:
    """Structured tool 4xx/429 calls through real FastMCP dispatch must log at
    WARNING (zero ERROR records) while preserving isError + analytics."""
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(
            status,
            json={"detail": f"client error {status}"},
            headers={"cf-ray": f"ray-{status}-FRA"},
        )
    )
    captured: list[dict] = []
    monkeypatch.setattr(mcp_module._usage_emitter, "emit", lambda ev: captured.append(ev))

    with caplog.at_level(logging.WARNING):
        async with Client(mcp_module.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("companies_list", {})

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not error_records, (
        f"Unexpected ERROR log on client {status}: {[r.getMessage() for r in error_records]}"
    )
    warning_records = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and f"status={status}" in r.getMessage()
    ]
    assert len(warning_records) == 1, (
        f"Expected exactly 1 WARNING log containing status={status}, got {len(warning_records)}"
    )
    assert captured and captured[-1]["status"] == "error"
    assert captured[-1]["upstream_status"] == status


@pytest.mark.parametrize("status", [400, 402, 403, 404, 429])
@pytest.mark.asyncio
async def test_text_tool_client_4xx_logs_warning_not_error(
    mcp_module, monkeypatch, fake_access_token, respx_router, caplog, status
) -> None:
    """Text tool 4xx/429 calls through real FastMCP dispatch must log at
    WARNING (zero ERROR records) while preserving isError + analytics."""
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    _auth_as(mcp_module, monkeypatch, fake_access_token)
    echoed_pat = "fr_pat_secretkey1234567890abcdef"
    respx_router.get(f"{TEST_API_BASE}/filing-types/").mock(
        return_value=httpx.Response(
            status,
            json={"detail": f"client error {status} echoing {echoed_pat}"},
            headers={"cf-ray": f"ray-text-{status}-FRA"},
        )
    )
    captured: list[dict] = []
    monkeypatch.setattr(mcp_module._usage_emitter, "emit", lambda ev: captured.append(ev))

    with caplog.at_level(logging.WARNING):
        async with Client(mcp_module.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("filing_types_list", {})

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not error_records, (
        f"Unexpected ERROR log on text tool {status}: {[r.getMessage() for r in error_records]}"
    )
    warning_records = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and f"status={status}" in r.getMessage()
    ]
    assert len(warning_records) == 1, (
        f"Expected exactly 1 WARNING log containing status={status}, got {len(warning_records)}"
    )
    assert echoed_pat not in caplog.text, "Opaque API key leaked into server WARNING log"
    assert captured and captured[-1]["status"] == "error"
    assert captured[-1]["upstream_status"] == status


@pytest.mark.asyncio
async def test_direct_unlogged_4xx_raise_logs_warning_not_error(
    mcp_module, monkeypatch, fake_access_token, respx_router, caplog
) -> None:
    """Direct _logged=False UpstreamHTTPError with 400 <= upstream_status < 500
    (e.g. filings_markdown_outline HTML 404 -> _outline_unavailable) must hit
    _ToolErrorLoggingMiddleware's 4xx branch and log exactly 1 WARNING, 0 ERROR."""
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/filings/99/markdown/outline/").mock(
        return_value=httpx.Response(404, text="<html>Not Found</html>")
    )

    with caplog.at_level(logging.WARNING):
        async with Client(mcp_module.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("filings_markdown_outline", {"filing_id": 99})

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not error_records, (
        f"Unexpected ERROR log on direct 404: {[r.getMessage() for r in error_records]}"
    )
    warning_records = [
        r for r in caplog.records
        if r.levelno == logging.WARNING
        and "filings_markdown_outline" in r.getMessage()
        and "status=404" in r.getMessage()
    ]
    assert len(warning_records) == 1, (
        f"Expected exactly 1 middleware WARNING for direct 404, got {len(warning_records)}"
    )


@pytest.mark.asyncio
async def test_batch_all_quota_logs_warning_not_error(
    mcp_module, monkeypatch, fake_access_token, respx_router, caplog
) -> None:
    """filings_markdown_search_batch all-(quota) raises UpstreamHTTPError with
    upstream_status=None and error_kind='quota_exhausted'; must log WARNING,
    never ERROR."""
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.post(f"{TEST_API_BASE}/filings/markdown/search/").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "filing_id": 101,
                        "query": "revenue",
                        "status": "skipped",
                        "reason": "quota",
                    },
                    {
                        "filing_id": 102,
                        "query": "revenue",
                        "status": "skipped",
                        "reason": "quota",
                    },
                ]
            },
        )
    )

    with caplog.at_level(logging.WARNING):
        async with Client(mcp_module.mcp) as client:
            with pytest.raises(ToolError) as ei:
                await client.call_tool(
                    "filings_markdown_search_batch",
                    {"filing_ids": [101, 102], "query": "revenue"},
                )

    assert "remaining quota" in str(ei.value).lower()
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not error_records, (
        f"Unexpected ERROR log on batch quota: {[r.getMessage() for r in error_records]}"
    )
    warning_records = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "quota_exhausted" in r.getMessage()
    ]
    assert len(warning_records) == 1


@pytest.mark.asyncio
async def test_upstream_5xx_and_transport_errors_still_log_error(
    mcp_module, monkeypatch, fake_access_token, respx_router, caplog
) -> None:
    """Real server faults (5xx on structured and text tools, plus transport
    timeouts) must continue to emit exactly 1 ERROR log with tool name and
    traceback so Cloud Logging and GlitchTip alert and group properly."""
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(503, text="upstream down")
    )
    respx_router.get(f"{TEST_API_BASE}/filing-types/").mock(
        return_value=httpx.Response(502, text="bad gateway")
    )

    # Structured 503 -> exactly 1 ERROR with tool name + exc_info traceback
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        async with Client(mcp_module.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("companies_list", {})
    err_503 = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(err_503) == 1
    assert "companies_list" in err_503[0].getMessage()
    assert "status=503" in err_503[0].getMessage()
    assert err_503[0].exc_info is not None

    # Text tool 502 -> exactly 1 ERROR with tool name + exc_info traceback
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        async with Client(mcp_module.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("filing_types_list", {})
    err_502 = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(err_502) == 1
    assert "filing_types_list" in err_502[0].getMessage()
    assert "status=502" in err_502[0].getMessage()
    assert err_502[0].exc_info is not None

    # Transport timeout -> exactly 1 ERROR with tool name + exc_info traceback
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        side_effect=httpx.ConnectTimeout("timed out")
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        async with Client(mcp_module.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("companies_list", {})
    err_timeout = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(err_timeout) == 1
    assert "companies_list" in err_timeout[0].getMessage()
    assert err_timeout[0].exc_info is not None
