"""The API's X-FR-Notice header reaches the model as one extra text block.

The API sends a one-line account notice (e.g. 80% of the month's free credits
used, with a card link) as a response header. Models never see headers, so the
notice middleware appends it to the tool result.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from .conftest import TEST_API_BASE

_NOTE = (
    "You have used 80% of this month's free credits. Add a card: https://x.test/c/abc/"
)


class _Result:
    def __init__(self, content, structured_content=None, meta=None):
        self.content = content
        self.structured_content = structured_content
        self.meta = meta


def _call(mcp_module, monkeypatch, *, paths):
    """Run the middleware around a fake tool that GETs ``paths`` (in parallel)."""

    async def call_next(_context):
        await asyncio.gather(*(mcp_module._api_client.get(p) for p in paths))
        return _Result(content=[], structured_content={"ok": True})

    return asyncio.run(mcp_module._NoticeMiddleware().on_call_tool(None, call_next))


@pytest.mark.parametrize("paths", [["/a/"], ["/a/", "/b/"]])
def test_a_notice_header_becomes_one_text_block(
    mcp_module, monkeypatch, respx_router, paths
) -> None:
    for p in paths:
        respx_router.get(f"{TEST_API_BASE}{p}").mock(
            return_value=httpx.Response(200, json={}, headers={"X-FR-Notice": _NOTE})
        )
    out = _call(mcp_module, monkeypatch, paths=paths)
    texts = [c.text for c in out.content]
    assert texts == [_NOTE]  # once, even when two sub-requests carried it
    assert out.structured_content == {"ok": True}


def test_no_header_leaves_the_result_untouched(
    mcp_module, monkeypatch, respx_router
) -> None:
    respx_router.get(f"{TEST_API_BASE}/a/").mock(
        return_value=httpx.Response(200, json={})
    )
    out = _call(mcp_module, monkeypatch, paths=["/a/"])
    assert out.content == []


def test_a_notice_outside_a_tool_call_is_ignored(mcp_module) -> None:
    asyncio.run(
        mcp_module._capture_notice(httpx.Response(200, headers={"X-FR-Notice": _NOTE}))
    )
    assert mcp_module._notices.get() is None
