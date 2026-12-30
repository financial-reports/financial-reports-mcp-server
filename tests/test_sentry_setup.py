"""Unit tests for GlitchTip / Sentry SDK initialization and secret scrubbing."""

from __future__ import annotations

import sentry_sdk
from sentry_sdk.transport import Transport

from src import sentry_setup


class _MemoryTransport(Transport):
    """Test transport subclass (avoids deprecated function-transport warnings)."""

    def __init__(self, sink: list[dict]) -> None:
        super().__init__()
        self._sink = sink

    def capture_envelope(self, envelope) -> None:
        for item in envelope:
            if item.headers.get("type") == "event":
                self._sink.append(item.get_bytes().decode("utf-8"))


def test_init_sentry_skips_when_dsn_unset(monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: calls.append(kw))

    assert sentry_setup.init_sentry(release="1.4.240", allow_in_pytest=True) is False
    assert calls == []


def test_init_sentry_skips_automatically_under_pytest(monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.setenv("SENTRY_DSN", "https://pub@errors.financialfilings.com/2")
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: calls.append(kw))

    assert sentry_setup.init_sentry(release="1.4.240") is False
    assert calls == []


def test_init_sentry_fails_safe_on_malformed_dsn(caplog) -> None:
    bad_dsn = "not-a-valid-dsn-secret-value"
    assert (
        sentry_setup.init_sentry(dsn=bad_dsn, release="", allow_in_pytest=True) is False
    )
    assert bad_dsn not in caplog.text


def test_init_sentry_enforces_hardened_defaults(monkeypatch) -> None:
    captured: dict = {}
    monkeypatch.setenv("SENTRY_DSN", "https://pub@errors.financialfilings.com/2")
    monkeypatch.setenv("K_SERVICE", "mcp-connector")
    monkeypatch.delenv("SENTRY_ENVIRONMENT", raising=False)
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: captured.update(kw))

    assert sentry_setup.init_sentry(release="", allow_in_pytest=True) is True
    assert captured["dsn"] == "https://pub@errors.financialfilings.com/2"
    assert captured["release"] == "dev"
    assert captured["environment"] == "production"
    assert captured["auto_enabling_integrations"] is False
    assert captured["send_default_pii"] is False
    assert captured["include_local_variables"] is False
    assert captured["max_request_body_size"] == "never"
    assert captured["traces_sample_rate"] == 0.0
    assert captured["trace_propagation_targets"] == []
    assert captured["before_send"] is sentry_setup.before_send
    assert captured["before_breadcrumb"] is sentry_setup.before_breadcrumb
    integration_names = {type(i).__name__ for i in captured["integrations"]}
    assert integration_names == {
        "StarletteIntegration",
        "FastApiIntegration",
        "HttpxIntegration",
    }


def test_before_send_scrubs_headers_cookies_query_strings_and_tokens() -> None:
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.signaturepart123456"
    event = {
        "request": {
            "url": "https://mcp.financialfilings.com/auth/callback?code=SECRET_CODE_99&state=st_123",
            "query_string": "code=SECRET_CODE_99&state=st_123",
            "fragment": "frag_secret",
            "cookies": {"sessionid": "cookie_secret_val"},
            "data": {"client_secret": "oauth_client_secret", "refresh_token": "rt_999"},
            "headers": {
                "Authorization": f"Bearer {jwt}",
                "X-API-Key": "fr_pat_supersecret123456",
                "Cookie": "sessionid=cookie_secret_val",
                "Set-Cookie": "sid=xyz",
                "Payment-Signature": "x402_sig_secret",
                "X-Payment": "x402_v1_secret",
                "Proxy-Authorization": "Basic Y2xpZW50OnNlY3JldA==",
                "Forwarded": "for=198.51.100.8;proto=https",
                "Location": "https://claude.ai/cb?code=LOC_CODE_777&state=loc_st",
                "X-Original-URL": "/auth/callback?code=ORIG_URL_666",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            "env": {
                "HTTP_AUTHORIZATION": f"Bearer {jwt}",
                "HTTP_X_API_KEY": "fr_pat_supersecret123456",
                "HTTP_COOKIE": "sid=xyz",
                "HTTP_FORWARDED": "for=198.51.100.8",
                "HTTP_LOCATION": "https://claude.ai/cb?code=ENV_LOC_888",
                "QUERY_STRING": "code=SECRET_CODE_99",
                "REMOTE_ADDR": "203.0.113.42",
                "SERVER_NAME": "mcp.financialfilings.com",
            },
        },
        "transaction": "/auth/callback?code=SECRET_CODE_99",
        "message": (
            f"Upstream failed with Authorization: Bearer {jwt} and "
            "Basic Y2xpZW50OnNlY3JldA== connecting to rediss://:pass/word@10.0.0.5:6380/3 "
            "for alice@example.com at https://api.financialreports.eu/v1/filings/?api_key=k999 "
            "GET /auth/callback?code=REL_CODE_123&state=REL_ST_456 "
            "client_secret=form_sec_555 X-API-Key: fr_pat_inlinekey999"
        ),
        "logentry": {
            "formatted": f"JWT leaked: {jwt}",
            "message": "Auth failed for %s",
            "params": ["alice@example.com"],
        },
        "extra": {
            "client_secret": "oauth_client_secret",
            "code": "SECRET_CODE_99",
            "code_verifier": "pkce_verifier_secret",
            "tool": "companies_list",
        },
        "tags": [
            ["client_secret", "tag_secret_val"],
            ["route", "/auth/callback?code=TAG_CODE_111"],
        ],
        "user": {
            "id": "sub-123",
            "email": "alice@example.com",
            "username": "alice",
            "name": "Alice Analyst",
            "ip_address": "203.0.113.42",
            "geo": {"city": "London"},
            "data": {"token": "user_data_tok"},
        },
        "breadcrumbs": {
            "values": [
                {
                    "category": "httpx",
                    "message": "GET https://api.financialreports.eu/api/v1/companies/?token=secret_q",
                    "data": {
                        "url": "https://api.financialreports.eu/api/v1/companies/?token=secret_q",
                        "http.query": "token=secret_q",
                        "query_string": "token=secret_q",
                        "headers": {
                            "Authorization": f"Bearer {jwt}",
                            "X-API-Key": "fr_pat_supersecret123456",
                            "User-Agent": "FinancialReports-MCP",
                        },
                        "status_code": 500,
                    },
                },
                {
                    "category": "redis",
                    "type": "redis",
                    "message": "GET 'mcp-authorization-codes::RAW_REDIS_OAUTH_CODE_999'",
                    "data": {
                        "db.system": "redis",
                        "db.operation": "GET",
                        "redis.key": "mcp-authorization-codes::RAW_REDIS_OAUTH_CODE_999",
                    },
                },
            ]
        },
        "exception": {
            "values": [
                {
                    "type": "RuntimeError",
                    "value": "Failed calling https://mcp.financialfilings.com/auth/callback?code=SECRET_CODE_99",
                    "stacktrace": {
                        "frames": [
                            {
                                "filename": "src/financial_reports_mcp.py",
                                "vars": {"token": "should_never_escape"},
                            }
                        ]
                    },
                }
            ]
        },
        "threads": {
            "values": [
                {
                    "stacktrace": {
                        "frames": [
                            {"filename": "t.py", "vars": {"k": "thread_var_secret"}}
                        ]
                    }
                }
            ]
        },
    }

    scrubbed = sentry_setup.before_send(event, {})
    serialized = str(scrubbed)

    for forbidden in (
        jwt,
        "SECRET_CODE_99",
        "st_123",
        "frag_secret",
        "cookie_secret_val",
        "oauth_client_secret",
        "rt_999",
        "fr_pat_supersecret123456",
        "fr_pat_inlinekey999",
        "x402_sig_secret",
        "x402_v1_secret",
        "Y2xpZW50OnNlY3JldA==",
        "198.51.100.8",
        "LOC_CODE_777",
        "ORIG_URL_666",
        "ENV_LOC_888",
        "pass/word",
        "alice@example.com",
        "Alice Analyst",
        "London",
        "user_data_tok",
        "203.0.113.42",
        "k999",
        "REL_CODE_123",
        "REL_ST_456",
        "form_sec_555",
        "pkce_verifier_secret",
        "tag_secret_val",
        "TAG_CODE_111",
        "secret_q",
        "RAW_REDIS_OAUTH_CODE_999",
        "should_never_escape",
        "thread_var_secret",
    ):
        assert (
            forbidden not in serialized
        ), f"Leaked secret/PII in scrubbed event: {forbidden}"

    assert scrubbed["request"]["url"] == "https://mcp.financialfilings.com/auth/callback"
    assert "cookies" not in scrubbed["request"]
    assert "query_string" not in scrubbed["request"]
    assert "data" not in scrubbed["request"]
    assert "fragment" not in scrubbed["request"]
    assert scrubbed["request"]["headers"] == {
        "Location": "https://claude.ai/cb",
        "X-Original-URL": "/auth/callback",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    assert scrubbed["request"]["env"] == {
        "HTTP_LOCATION": "https://claude.ai/cb",
        "SERVER_NAME": "mcp.financialfilings.com",
    }
    assert scrubbed["transaction"] == "/auth/callback"
    assert scrubbed["extra"]["tool"] == "companies_list"
    assert scrubbed["extra"]["client_secret"] == "[Filtered]"
    assert scrubbed["tags"] == [["client_secret", "[Filtered]"], ["route", "/auth/callback"]]
    assert scrubbed["user"] == {"id": "sub-123", "data": {"token": "[Filtered]"}}
    crumb = scrubbed["breadcrumbs"]["values"][0]
    assert crumb["data"]["url"] == "https://api.financialreports.eu/api/v1/companies/"
    assert crumb["data"]["headers"] == {"User-Agent": "FinancialReports-MCP"}
    assert crumb["data"]["status_code"] == 500
    redis_crumb = scrubbed["breadcrumbs"]["values"][1]
    assert redis_crumb["message"] == "[redacted-redis-command]"
    assert redis_crumb["data"] == {"db.system": "redis", "db.operation": "GET"}
    assert "vars" not in scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert "vars" not in scrubbed["threads"]["values"][0]["stacktrace"]["frames"][0]


def test_before_send_drops_expected_4xx_and_keeps_5xx_errors() -> None:
    class UpstreamHTTPError(Exception):
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    class AuthenticationError(Exception):
        pass

    assert (
        sentry_setup.before_send(
            {"message": "429"},
            {"exc_info": (UpstreamHTTPError, UpstreamHTTPError(429), None)},
        )
        is None
    )
    assert (
        sentry_setup.before_send(
            {"message": "auth"},
            {"exc_info": (AuthenticationError, AuthenticationError("bad"), None)},
        )
        is None
    )
    kept = sentry_setup.before_send(
        {"message": "502"},
        {"exc_info": (UpstreamHTTPError, UpstreamHTTPError(502), None)},
    )
    assert kept is not None and kept["message"] == "502"


def test_before_send_filters_real_upstream_http_error_by_upstream_status(
    mcp_module,
) -> None:
    """REGRESSION (#246 / GlitchTip #472): real UpstreamHTTPError stores
    `upstream_status`, not `status_code`. Expected 4xx/429 and batch quota
    exhaustion must be dropped, while real 5xx, transport timeouts, and
    malformed-200 contract bugs must still reach GlitchTip."""
    from fastmcp.exceptions import ToolError

    UpstreamHTTPError = mcp_module.UpstreamHTTPError

    for status in (400, 401, 402, 403, 404, 429):
        exc = UpstreamHTTPError(f"status {status}", upstream_status=status)
        assert (
            sentry_setup.before_send(
                {"message": f"{status}"},
                {"exc_info": (UpstreamHTTPError, exc, None)},
            )
            is None
        ), f"Expected real UpstreamHTTPError(upstream_status={status}) to be dropped"

    # Batch all-(quota) error has upstream_status=None, error_kind="quota_exhausted"
    batch_quota = UpstreamHTTPError(
        "no remaining quota", upstream_status=None, error_kind="quota_exhausted"
    )
    assert (
        sentry_setup.before_send(
            {"message": "batch quota"},
            {"exc_info": (UpstreamHTTPError, batch_quota, None)},
        )
        is None
    )

    # Wrapped cause: ToolError(...) from UpstreamHTTPError(upstream_status=429)
    try:
        try:
            raise UpstreamHTTPError("429", upstream_status=429)
        except UpstreamHTTPError as inner:
            raise ToolError(f"wrapped: {inner}") from inner
    except ToolError as wrapped:
        assert (
            sentry_setup.before_send(
                {"message": "wrapped 429"},
                {"exc_info": (ToolError, wrapped, None)},
            )
            is None
        )

    # Real faults MUST NOT be dropped: 503, transport timeout (None/unknown), malformed 200
    for exc, label in (
        (UpstreamHTTPError("503", upstream_status=503, error_kind="transient"), "503"),
        (UpstreamHTTPError("timeout", upstream_status=None, error_kind="unknown"), "timeout"),
        (UpstreamHTTPError("bad 200 shape", upstream_status=200), "bad-200"),
    ):
        kept = sentry_setup.before_send(
            {"message": label},
            {"exc_info": (UpstreamHTTPError, exc, None)},
        )
        assert kept is not None and kept["message"] == label, (
            f"Real fault ({label}) was wrongly dropped by before_send"
        )


def test_end_to_end_client_429_does_not_emit_sentry_event_but_503_does(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """End-to-end GlitchTip guard: a real tool call hitting upstream 429/400/402/403
    must produce zero GlitchTip events, while upstream 503 still emits one."""
    import asyncio

    import httpx
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from .conftest import TEST_API_BASE, TEST_CLIENT_ID

    at = fake_access_token(client_id=TEST_CLIENT_ID, token="real-access-token")
    monkeypatch.setattr(mcp_module, "get_access_token", lambda: at)

    sent_payloads: list[str] = []
    ok = sentry_setup.init_sentry(
        dsn="https://pub@errors.financialfilings.com/2",
        release="1.4.246",
        allow_in_pytest=True,
        _transport=_MemoryTransport(sent_payloads),
    )
    assert ok is True

    async def _run() -> None:
        async with Client(mcp_module.mcp) as client:
            for status in (400, 402, 403, 429):
                respx_router.get(f"{TEST_API_BASE}/companies/").mock(
                    return_value=httpx.Response(status, json={"detail": f"err {status}"})
                )
                try:
                    await client.call_tool("companies_list", {})
                except ToolError:
                    pass
            assert len(sent_payloads) == 0, (
                f"Expected 0 GlitchTip events for 4xx/429, got {len(sent_payloads)}"
            )

            respx_router.get(f"{TEST_API_BASE}/companies/").mock(
                return_value=httpx.Response(503, text="upstream outage")
            )
            try:
                await client.call_tool("companies_list", {})
            except ToolError:
                pass
            assert len(sent_payloads) == 1, (
                f"Expected 1 GlitchTip event for 503, got {len(sent_payloads)}"
            )
            import json

            ev = json.loads(sent_payloads[0])
            assert ev.get("exception", {}).get("values"), (
                "Expected 503 GlitchTip event to carry exception + stacktrace for grouping"
            )
            assert "companies_list" in ev.get("logentry", {}).get("formatted", "")

    try:
        asyncio.run(_run())
    finally:
        sentry_sdk.init(dsn="")


def test_before_send_scrubs_list_shaped_headers_and_before_breadcrumb() -> None:
    event = {
        "request": {
            "headers": [
                ["Authorization", "Bearer tok_1234567890"],
                ["X-API-Key", "fr_pat_secret"],
                ["Cookie", "sid=abc"],
                ["Location", "https://claude.ai/cb?code=LIST_LOC_55"],
                ["Content-Type", "application/json"],
            ]
        }
    }
    scrubbed = sentry_setup.before_send(event, {})
    assert scrubbed["request"]["headers"] == [
        ["Location", "https://claude.ai/cb"],
        ["Content-Type", "application/json"],
    ]

    crumb = sentry_setup.before_breadcrumb(
        {
            "message": "POST https://mcp.financialfilings.com/token?client_secret=s1",
            "data": {
                "http.url": "https://mcp.financialfilings.com/token?client_secret=s1",
                "http.query": "client_secret=s1",
                "Authorization": "Bearer secret_abc123",
                "X-API-Key": "secret_key",
                "method": "POST",
            },
        },
        {},
    )
    assert "s1" not in str(crumb)
    assert "secret_abc123" not in str(crumb)
    assert "secret_key" not in str(crumb)
    assert crumb["data"]["http.url"] == "https://mcp.financialfilings.com/token"
    assert crumb["data"]["method"] == "POST"


def test_generated_module_wires_sentry_init_and_sdk_scrubs_end_to_end(
    mcp_module,
) -> None:
    """Verify generated module calls _init_sentry, disables Redis/MCP auto-integrations,
    and scrubs real captured exceptions without leaking local variables."""
    import inspect
    import json

    src = inspect.getsource(mcp_module)
    assert "_init_sentry(release=MCP_VERSION)" in src

    sent_payloads: list[str] = []
    ok = sentry_setup.init_sentry(
        dsn="https://pub@errors.financialfilings.com/2",
        release="1.4.240",
        allow_in_pytest=True,
        _transport=_MemoryTransport(sent_payloads),
    )
    assert ok is True
    try:
        client = sentry_sdk.get_client()
        assert "redis" not in client.integrations
        assert "mcp" not in client.integrations

        dyn_code = "LIVE_" + "CODE_777"
        dyn_jwt = "eyJhbGciOiJSUzI1NiJ9." + "eyJzdWIiOiIxIn0." + "sig12345"
        dyn_local_secret = "fr_pat_" + "local_var_must_not_leak_999"
        try:
            raise RuntimeError(
                f"Boom at https://mcp.financialfilings.com/auth/callback?code={dyn_code} "
                f"with Bearer {dyn_jwt}"
            )
        except RuntimeError as exc:
            _ = dyn_local_secret
            sentry_sdk.capture_exception(exc)
    finally:
        sentry_sdk.init(dsn="")

    assert len(sent_payloads) == 1
    payload = json.loads(sent_payloads[0])
    exc_val = payload["exception"]["values"][0]
    assert dyn_code not in exc_val["value"]
    assert dyn_jwt not in exc_val["value"]
    assert "https://mcp.financialfilings.com/auth/callback" in exc_val["value"]
    for frame in exc_val["stacktrace"]["frames"]:
        assert "vars" not in frame
    assert dyn_local_secret not in sent_payloads[0]
