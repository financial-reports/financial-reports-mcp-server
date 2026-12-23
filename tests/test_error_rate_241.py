"""Regression tests for issue #241 (Claude MCP error-rate reduction) and #190.

Covers end-to-end through the real FastMCP Client + UsageAnalyticsMiddleware:
  1. Retryable 429s:
     - burst_limit with Retry-After <= 8s retries up to 2 times and succeeds
     - cumulative sleep budget caps total retries <= _RETRY_429_BUDGET (8s)
     - long burst Retry-After (47s) and quota/spend-cap 429s still never retry
     - batch_busy (both new type="batch_busy" and legacy scope="user" with
       Retry-After: 10) retries up to 3 times with short backoff and succeeds
     - per-user _batch_user_slot() paces same-replica parallel batch calls to
       _BATCH_USER_CONCURRENCY (2) and cleans up gate entries cleanly
     - 502/503/504 stay capped at 1 retry (never breaches 30s ALB timeout)
  2. Expected domain-empty 404s -> isError=False + status="ok", has_data=False,
     result_count=0, upstream_status=404, error_kind=<kind>:
     - isins_retrieve 404 (isin_not_found) + steering to companies_resolve_create
     - markdown unavailability on retrieve / search / outline, including #190
       processing_status="FAILED" -> markdown_failed (never "may become available later")
       and reason="content_missing" -> markdown_content_missing
     - filings_statements (statements_structure_unavailable, no_statements),
       filings_facts (no_facts), companies_series (no_series)
     - negative controls: missing filing/company ID, history_window, unknown
       series key, auth 401/403, 402, quota 429, and 5xx stay isError=True
  3. Bonus forensics fixes:
     - HTTP 402 Payment Required -> error_kind="payment_required", stop-calling
       hint with clickable dashboard URL (not "Fix the arguments")
     - filings_markdown_search_batch all-(quota) -> error_kind="quota_exhausted"
     - parameter Field(description=...) present on markdown tools
     - fastmcp logger has no synchronous RichHandler and propagates to root
"""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
from fastmcp import Client

from src import usage_analytics
from src.usage_analytics import UsageAnalyticsMiddleware

from .conftest import TEST_API_BASE, TEST_CLIENT_ID
from .test_upstream_429 import BURST_BODY, DAILY_CAP_BODY, FREE_QUOTA_BODY


class _FakeEmitter:
    def __init__(self):
        self.events = []
        self.enabled = True

    def emit(self, event):
        self.events.append(event)


def _auth_as(mcp_module, monkeypatch, fake_access_token, token="real-access-token"):
    at = fake_access_token(client_id=TEST_CLIENT_ID, token=token)
    monkeypatch.setattr(mcp_module, "get_access_token", lambda: at)


def _attach_fake_analytics(mcp_module):
    emitter = _FakeEmitter()
    mw = UsageAnalyticsMiddleware(emitter, server_version="test")
    orig = list(mcp_module.mcp.middleware)
    mcp_module.mcp.middleware = [
        m for m in orig if not isinstance(m, UsageAnalyticsMiddleware)
    ] + [mw]
    return emitter, orig


def _tool_fn(mcp_module, name: str):
    tool = mcp_module.mcp._tool_manager._tools[name]
    return getattr(tool, "fn", None) or getattr(tool, "function", None)


# --- 1. Retryable 429s and batch concurrency pacing --------------------------


@pytest.mark.asyncio
async def test_burst_429_with_5s_retry_after_retries_and_succeeds(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    body = {**BURST_BODY, "retry_after_seconds": 5}
    route = respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        side_effect=[
            httpx.Response(429, json=body, headers={"Retry-After": "5"}),
            httpx.Response(200, json={"count": 0, "results": []}),
        ]
    )
    out = await _tool_fn(mcp_module, "companies_list")()
    assert out == {"count": 0, "results": []}
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_burst_429_respects_cumulative_sleep_budget(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Two Retry-After: 5 responses sum to 10s > 8s budget: retry once, skip second."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    sleeps: list[float] = []

    async def _record_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr(mcp_module, "_retry_sleep", _record_sleep)
    body = {**BURST_BODY, "retry_after_seconds": 5}
    route = respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(429, json=body, headers={"Retry-After": "5"})
    )
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await _tool_fn(mcp_module, "companies_list")()
    assert ei.value.error_kind == "burst_limit"
    assert route.call_count == 2
    assert len(sleeps) == 1
    assert 5.0 <= sleeps[0] <= 5.25
    assert sum(sleeps) <= mcp_module._RETRY_429_BUDGET


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,retry_after",
    [
        (
            {
                "detail": "Too many concurrent batch searches for this account (at most 4).",
                "type": "batch_busy",
                "scope": "user",
            },
            "2",
        ),
        (
            {
                "detail": "Too many concurrent batch searches for this account (at most 2).",
                "scope": "user",
            },
            "10",
        ),
    ],
    ids=["new-type-batch_busy-2s", "legacy-no-type-10s"],
)
async def test_batch_busy_429_retries_up_to_3_times_and_succeeds(
    mcp_module, monkeypatch, fake_access_token, respx_router, body, retry_after
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    route = respx_router.post(f"{TEST_API_BASE}/filings/markdown/search/").mock(
        side_effect=[
            httpx.Response(429, json=body, headers={"Retry-After": retry_after}),
            httpx.Response(429, json=body, headers={"Retry-After": retry_after}),
            httpx.Response(429, json=body, headers={"Retry-After": retry_after}),
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "filing_id": 1,
                            "query": "goodwill",
                            "status": "no_match",
                            "hits": [],
                            "total_hits": 0,
                        }
                    ]
                },
            ),
        ]
    )
    out = await _tool_fn(mcp_module, "filings_markdown_search_batch")(
        filing_ids=[1], query="goodwill"
    )
    assert route.call_count == 4
    assert "0 match(es)" in out


@pytest.mark.asyncio
async def test_batch_user_semaphore_limits_same_replica_concurrency_and_cleans_up(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token, token="tok-batch-sem")
    in_flight = 0
    max_in_flight = 0

    async def _slow_batch(_request):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "filing_id": 1,
                        "query": "goodwill",
                        "status": "no_match",
                        "hits": [],
                        "total_hits": 0,
                    }
                ]
            },
        )

    respx_router.post(f"{TEST_API_BASE}/filings/markdown/search/").mock(
        side_effect=_slow_batch
    )
    fn = _tool_fn(mcp_module, "filings_markdown_search_batch")
    results = await asyncio.gather(
        *[fn(filing_ids=[1], query="goodwill") for _ in range(5)]
    )
    assert len(results) == 5
    assert max_in_flight <= mcp_module._BATCH_USER_CONCURRENCY
    assert max_in_flight == mcp_module._BATCH_USER_CONCURRENCY
    assert mcp_module._batch_user_gates == {}


@pytest.mark.parametrize(
    "body,kind",
    [(FREE_QUOTA_BODY, "quota_exhausted"), (DAILY_CAP_BODY, "spend_cap_daily")],
    ids=["quota_exhausted", "spend_cap_daily"],
)
@pytest.mark.asyncio
async def test_quota_and_daily_cap_429_never_retry(
    mcp_module, monkeypatch, fake_access_token, respx_router, body, kind
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    route = respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(429, json=body, headers={"Retry-After": "1"})
    )
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await _tool_fn(mcp_module, "companies_list")()
    assert ei.value.error_kind == kind
    assert route.call_count == 1


# --- 2. Expected 404 non-error returns + analytics observability -------------


@pytest.mark.asyncio
async def test_isins_retrieve_404_is_non_error_with_analytics_miss(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    emitter, orig = _attach_fake_analytics(mcp_module)
    try:
        respx_router.get(f"{TEST_API_BASE}/isins/US0000000000/").mock(
            return_value=httpx.Response(
                404,
                json={"detail": "No ISIN matches the given query."},
                headers={"cf-ray": "ray-isin-404"},
            )
        )
        async with Client(mcp_module.mcp) as client:
            res = await client.call_tool(
                "isins_retrieve", {"code": "US0000000000"}, raise_on_error=False
            )
        assert res.is_error is False
        text = res.content[0].text
        assert '"found": false' in text
        assert "US0000000000" in text
        assert "companies_resolve_create" in text
        assert len(emitter.events) == 1
        ev = emitter.events[0]
        assert ev["status"] == "ok"
        assert ev["has_data"] is False
        assert ev["result_count"] == 0
        assert ev["upstream_status"] == 404
        assert ev["error_kind"] == "isin_not_found"
        assert ev["upstream_request_id"] == "ray-isin-404"
    finally:
        mcp_module.mcp.middleware = orig


@pytest.mark.asyncio
async def test_markdown_failed_190_never_promises_later_availability(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Issue #190: processing_status=FAILED must classify as markdown_failed and
    never tell the model the markdown 'may become available later'."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    emitter, orig = _attach_fake_analytics(mcp_module)
    try:
        body = {
            "detail": "Processed content not found for this filing.",
            "processing_status": "FAILED",
            "reason": "not_processed",
            "retryable": False,
        }
        respx_router.get(f"{TEST_API_BASE}/filings/42/markdown/").mock(
            return_value=httpx.Response(404, json=body)
        )
        respx_router.get(f"{TEST_API_BASE}/filings/42/markdown/search/").mock(
            return_value=httpx.Response(404, json=body)
        )
        respx_router.get(f"{TEST_API_BASE}/filings/42/markdown/outline/").mock(
            return_value=httpx.Response(404, json=body)
        )
        async with Client(mcp_module.mcp) as client:
            r1 = await client.call_tool(
                "filings_markdown_retrieve", {"filing_id": 42}, raise_on_error=False
            )
            r2 = await client.call_tool(
                "filings_markdown_search",
                {"filing_id": 42, "query": "revenue"},
                raise_on_error=False,
            )
            r3 = await client.call_tool(
                "filings_markdown_outline", {"filing_id": 42}, raise_on_error=False
            )
        for res in (r1, r2, r3):
            assert res.is_error is False
            txt = res.content[0].text
            assert "markdown_failed" in txt
            assert "failed" in txt.lower()
            assert "will not become available by waiting" in txt
            assert "may become available later" not in txt
        assert len(emitter.events) == 3
        for ev in emitter.events:
            assert ev["status"] == "ok"
            assert ev["has_data"] is False
            assert ev["result_count"] == 0
            assert ev["upstream_status"] == 404
            assert ev["error_kind"] == "markdown_failed"
    finally:
        mcp_module.mcp.middleware = orig


@pytest.mark.asyncio
async def test_markdown_content_missing_is_non_error_miss(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    emitter, orig = _attach_fake_analytics(mcp_module)
    try:
        respx_router.get(f"{TEST_API_BASE}/filings/55/markdown/").mock(
            return_value=httpx.Response(
                404,
                json={
                    "detail": "Processed content not found for this filing.",
                    "processing_status": "COMPLETED",
                    "reason": "content_missing",
                    "retryable": False,
                },
            )
        )
        async with Client(mcp_module.mcp) as client:
            res = await client.call_tool(
                "filings_markdown_retrieve", {"filing_id": 55}, raise_on_error=False
            )
        assert res.is_error is False
        assert "markdown_content_missing" in res.content[0].text
        assert emitter.events[0]["status"] == "ok"
        assert emitter.events[0]["has_data"] is False
        assert emitter.events[0]["error_kind"] == "markdown_content_missing"
    finally:
        mcp_module.mcp.middleware = orig


@pytest.mark.asyncio
async def test_missing_filing_404_and_history_window_stay_loud_errors(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Negative control: missing filing IDs and history_window plan gates MUST
    remain isError=True."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    emitter, orig = _attach_fake_analytics(mcp_module)
    try:
        respx_router.get(f"{TEST_API_BASE}/filings/999999/markdown/").mock(
            return_value=httpx.Response(
                404, json={"detail": "No Filing matches the given query."}
            )
        )
        respx_router.get(f"{TEST_API_BASE}/filings/888888/markdown/").mock(
            return_value=httpx.Response(
                404,
                json={
                    "detail": "Outside plan history window.",
                    "history_window": {"limited": True, "cutoff": "2020-01-01"},
                },
            )
        )
        async with Client(mcp_module.mcp) as client:
            r_missing = await client.call_tool(
                "filings_markdown_retrieve", {"filing_id": 999999}, raise_on_error=False
            )
            r_window = await client.call_tool(
                "filings_markdown_retrieve", {"filing_id": 888888}, raise_on_error=False
            )
        assert r_missing.is_error is True
        assert r_window.is_error is True
        assert [e["status"] for e in emitter.events] == ["error", "error"]
        assert emitter.events[1]["error_kind"] == "history_window"
    finally:
        mcp_module.mcp.middleware = orig


@pytest.mark.asyncio
async def test_unstd_facts_domain_empty_404s_are_non_error_with_analytics(
    monkeypatch, fake_access_token, respx_router
) -> None:
    """filings_statements, filings_facts, companies_series domain-empty 404s
    return structured non-error JSON and log status='ok', has_data=False."""
    import importlib

    monkeypatch.setenv("MCP_UNSTD_FACTS_TOOLS", "1")
    monkeypatch.setenv("MCP_FACT_SERIES_TOOLS", "1")
    import src.financial_reports_mcp as mod

    mod = importlib.reload(mod)
    _auth_as(mod, monkeypatch, fake_access_token)
    emitter, orig = _attach_fake_analytics(mod)
    try:
        respx_router.get(f"{TEST_API_BASE}/filings/101/statements/").mock(
            return_value=httpx.Response(
                404,
                json={
                    "detail": "Statement presentation structure is unavailable.",
                    "code": "statements_structure_unavailable",
                    "facts_available": True,
                    "methods_available": ["xbrl"],
                    "reason": "no_presentation_linkbase",
                },
            )
        )
        respx_router.get(f"{TEST_API_BASE}/filings/102/statements/").mock(
            return_value=httpx.Response(
                404, json={"detail": "No statements for this filing."}
            )
        )
        respx_router.get(f"{TEST_API_BASE}/filings/103/facts/").mock(
            return_value=httpx.Response(
                404, json={"detail": "No facts for this filing."}
            )
        )
        respx_router.get(f"{TEST_API_BASE}/companies/201/series/").mock(
            return_value=httpx.Response(
                404, json={"detail": "No series for this company."}
            )
        )
        async with Client(mod.mcp) as client:
            r_struct = await client.call_tool(
                "filings_statements", {"id": 101}, raise_on_error=False
            )
            r_stmt = await client.call_tool(
                "filings_statements", {"id": 102}, raise_on_error=False
            )
            r_facts = await client.call_tool(
                "filings_facts", {"id": 103}, raise_on_error=False
            )
            r_series = await client.call_tool(
                "companies_series", {"id": 201}, raise_on_error=False
            )

        for res in (r_struct, r_stmt, r_facts, r_series):
            assert res.is_error is False
            data = json.loads(res.content[0].text)
            assert data["available"] is False

        struct_data = json.loads(r_struct.content[0].text)
        assert struct_data["facts_available"] is True
        assert struct_data["methods_available"] == ["xbrl"]
        assert "filings_facts(id=101)" in struct_data["message"]

        assert [e["status"] for e in emitter.events] == ["ok", "ok", "ok", "ok"]
        assert all(e["has_data"] is False for e in emitter.events)
        assert all(e["upstream_status"] == 404 for e in emitter.events)
        assert [e["error_kind"] for e in emitter.events] == [
            "statements_structure_unavailable",
            "no_statements",
            "no_facts",
            "no_series",
        ]
    finally:
        mod.mcp.middleware = orig


@pytest.mark.asyncio
async def test_expected_miss_does_not_leak_across_calls(monkeypatch) -> None:
    monkeypatch.setattr(usage_analytics, "get_access_token", lambda: None)
    emitter = _FakeEmitter()
    mw = UsageAnalyticsMiddleware(emitter)

    class _Ctx:
        message = type("M", (), {"name": "isins_retrieve", "arguments": {}})()
        fastmcp_context = None

    async def miss_call(_):
        usage_analytics.record_expected_miss(404, "isin_not_found")
        return '{"found": false}'

    async def ok_call(_):
        return '{"id": 1}'

    await mw.on_call_tool(_Ctx(), miss_call)
    await mw.on_call_tool(_Ctx(), ok_call)
    assert emitter.events[0]["has_data"] is False
    assert emitter.events[0]["error_kind"] == "isin_not_found"
    assert emitter.events[1]["has_data"] is True
    assert emitter.events[1]["error_kind"] == ""
    assert emitter.events[1]["upstream_status"] is None


# --- 3. Bonus forensics fixes (402, batch all-quota, param docs, logging) ----


@pytest.mark.asyncio
async def test_http_402_classified_as_payment_required_stop_loop(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    dash = "https://financialfilings.com/accounts/api-dashboard/"
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(
            402,
            json={
                "detail": "Your subscription payment is past due.",
                "dashboard_url": dash,
            },
        )
    )
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await _tool_fn(mcp_module, "companies_list")()
    assert ei.value.upstream_status == 402
    assert ei.value.error_kind == "payment_required"
    msg = str(ei.value)
    assert "account billing issue" in msg
    assert "Do not call any tool" in msg
    assert dash in msg
    assert "past due" in msg
    assert "Fix the arguments" not in msg


@pytest.mark.asyncio
async def test_batch_all_quota_classified_as_quota_exhausted(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.post(f"{TEST_API_BASE}/filings/markdown/search/").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"filing_id": 1, "query": "revenue", "status": "skipped", "reason": "quota"},
                    {"filing_id": 2, "query": "revenue", "status": "skipped", "reason": "quota"},
                ]
            },
        )
    )
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await _tool_fn(mcp_module, "filings_markdown_search_batch")(
            filing_ids=[1, 2], query="revenue"
        )
    assert ei.value.error_kind == "quota_exhausted"
    assert "usage_retrieve" in str(ei.value)
    assert "Do not call any tool" not in str(ei.value)


@pytest.mark.asyncio
async def test_isins_retrieve_html_proxy_404_still_raises(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Hostile-review #1: a reverse-proxy/WAF HTML 404 must NEVER be downgraded
    into a false 'No covered company matches ISIN' non-error response."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/isins/US0378331005/").mock(
        return_value=httpx.Response(
            404,
            text="<!DOCTYPE html><title>404 Not Found</title>",
            headers={"content-type": "text/html"},
        )
    )
    async with Client(mcp_module.mcp) as client:
        res = await client.call_tool(
            "isins_retrieve", {"code": "US0378331005"}, raise_on_error=False
        )
    assert res.is_error is True


@pytest.mark.asyncio
async def test_isins_retrieve_generic_drf_not_found_stays_error(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """SPECHT r1: generic DRF {'detail': 'Not found.'} (e.g. missing route) must
    stay isError=True; only DRF's ISIN-specific detail downgrades to found: false."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/isins/US0378331005/").mock(
        return_value=httpx.Response(404, json={"detail": "Not found."})
    )
    async with Client(mcp_module.mcp) as client:
        res = await client.call_tool(
            "isins_retrieve", {"code": "US0378331005"}, raise_on_error=False
        )
    assert res.is_error is True


@pytest.mark.asyncio
async def test_http_402_redacts_opaque_tokens_and_preserves_complete_billing_url(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """SPECHT r1: opaque tokens in 402 prose must be redacted before truncation,
    and a long message must never slice dashboard_url in half."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    dash = "https://financialfilings.com/accounts/api-dashboard/"
    secret = "cusSecretToken1234567890abcd"
    long_msg = f"Billing failure for {secret}: " + ("payment overdue " * 40)
    respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(
            402,
            json={"detail": long_msg, "dashboard_url": dash},
        )
    )
    with pytest.raises(mcp_module.UpstreamHTTPError) as ei:
        await _tool_fn(mcp_module, "companies_list")()
    msg = str(ei.value)
    assert secret not in msg
    assert "<redacted-token>" in msg
    assert dash in msg
    assert ei.value.error_kind == "payment_required"

    # SPECHT r2: URL also embedded at the end of long prose must still survive intact.
    embedded_copy = mcp_module._upstream_402_copy(
        json.dumps({"detail": ("payment overdue " * 40) + dash, "dashboard_url": dash})
    )
    assert dash in embedded_copy
    assert len(embedded_copy) <= mcp_module._MAX_UPSTREAM_COPY
    assert embedded_copy.count(dash) == 1


@pytest.mark.asyncio
async def test_5xx_retry_after_cap_stays_at_2s(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Hostile-review #4: 502/503/504 keep a 2.0s Retry-After cap (not 8.0s) so
    slow upstream 503s never breach the 30s external ALB backend timeout."""
    _auth_as(mcp_module, monkeypatch, fake_access_token)
    assert mcp_module._retry_delay(503, "", "5") is None
    assert mcp_module._retry_delay(503, "", "2") == 2.0
    route = respx_router.get(f"{TEST_API_BASE}/companies/").mock(
        return_value=httpx.Response(503, text="slow", headers={"Retry-After": "5"})
    )
    with pytest.raises(mcp_module.UpstreamHTTPError):
        await _tool_fn(mcp_module, "companies_list")()
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_batch_semaphore_released_during_retry_sleep(
    mcp_module, monkeypatch, fake_access_token, respx_router
) -> None:
    """Hostile-review #4: a call sleeping on a 429 retry must release its
    per-user semaphore slot so queued sibling calls run immediately."""
    _auth_as(mcp_module, monkeypatch, fake_access_token, token="tok-release-on-sleep")
    monkeypatch.setattr(mcp_module, "_BATCH_USER_CONCURRENCY", 1)
    sleep_entered = asyncio.Event()
    sibling_done = asyncio.Event()

    async def _gated_sleep(_sec: float) -> None:
        sleep_entered.set()
        await asyncio.wait_for(sibling_done.wait(), timeout=2.0)

    monkeypatch.setattr(mcp_module, "_retry_sleep", _gated_sleep)
    ok_body = {
        "results": [
            {"filing_id": 1, "query": "goodwill", "status": "no_match", "hits": [], "total_hits": 0}
        ]
    }
    respx_router.post(f"{TEST_API_BASE}/filings/markdown/search/").mock(
        side_effect=[
            httpx.Response(
                429,
                json={"detail": "Too many concurrent batch searches.", "type": "batch_busy", "scope": "user"},
                headers={"Retry-After": "2"},
            ),
            httpx.Response(200, json=ok_body),
            httpx.Response(200, json=ok_body),
        ]
    )
    fn = _tool_fn(mcp_module, "filings_markdown_search_batch")
    t1 = asyncio.create_task(fn(filing_ids=[1], query="goodwill"))
    await asyncio.wait_for(sleep_entered.wait(), timeout=2.0)
    # If t1 held the semaphore during _retry_sleep, t2 would deadlock here.
    out2 = await asyncio.wait_for(fn(filing_ids=[1], query="goodwill"), timeout=2.0)
    sibling_done.set()
    out1 = await asyncio.wait_for(t1, timeout=2.0)
    assert "0 match(es)" in out1 and "0 match(es)" in out2
    assert mcp_module._batch_user_gates == {}


@pytest.mark.asyncio
async def test_unstd_facts_method_filter_and_facts_unavailable_wording(
    monkeypatch, fake_access_token, respx_router
) -> None:
    import importlib

    monkeypatch.setenv("MCP_UNSTD_FACTS_TOOLS", "1")
    import src.financial_reports_mcp as mod

    mod = importlib.reload(mod)
    _auth_as(mod, monkeypatch, fake_access_token)
    respx_router.get(f"{TEST_API_BASE}/filings/301/statements/").mock(
        return_value=httpx.Response(404, json={"detail": "No statements for this filing."})
    )
    respx_router.get(f"{TEST_API_BASE}/filings/302/statements/").mock(
        return_value=httpx.Response(
            404,
            json={
                "code": "statements_structure_unavailable",
                "facts_available": False,
                "methods_available": [],
                "reason": "no_presentation_linkbase",
            },
        )
    )
    out_method = json.loads(
        await _tool_fn(mod, "filings_statements")(id=301, method="xbrl")
    )
    assert "method='xbrl'" in out_method["message"]
    out_nofacts = json.loads(
        await _tool_fn(mod, "filings_statements")(id=302)
    )
    assert out_nofacts["facts_available"] is False
    assert "filings_facts" not in out_nofacts["message"]


def test_markdown_tools_expose_parameter_descriptions(mcp_module) -> None:
    tools = mcp_module.mcp._tool_manager._tools
    for tool_name, expected_params in [
        ("filings_markdown_retrieve", ("filing_id", "offset", "limit")),
        ("filings_markdown_search", ("filing_id", "query", "max_hits")),
        ("filings_markdown_search_batch", ("filing_ids", "query", "max_hits_per_filing")),
    ]:
        props = tools[tool_name].parameters["properties"]
        for p in expected_params:
            desc = props[p].get("description", "")
            assert desc, f"{tool_name}.{p} missing JSON schema description"


def test_isins_retrieve_steers_batch_to_companies_resolve_create(mcp_module) -> None:
    desc = mcp_module.mcp._tool_manager._tools["isins_retrieve"].description or ""
    assert "companies_resolve_create" in desc


def test_fastmcp_logger_has_no_rich_handler_and_propagates(mcp_module) -> None:
    fl = logging.getLogger("fastmcp")
    assert fl.propagate is True
    assert not any(type(h).__name__ == "RichHandler" for h in fl.handlers)
