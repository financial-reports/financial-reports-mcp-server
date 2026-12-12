"""Insider transactions and major holdings ordering fields are documented on MCP tools.

financial-reports/web#12014: `ordering=-value` and `ordering=-quantity` were silently
ignored by DRF's default OrderingFilter. The API now supports `value` and `quantity`
on `/insider-transactions/` (and `percent_of_class` / `aggregate_owned` on
`/major-holdings/`), returns HTTP 400 naming allowed fields on invalid values, and
lists the allowed fields in the endpoint description without tightening `ordering`
to a closed enum (preserving comma-separated multi-field orderings).
"""

from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    "tool_name,expected_fields",
    [
        (
            "insider_transactions_list",
            ("release_datetime", "transaction_date", "value", "quantity", "id"),
        ),
        (
            "major_holdings_list",
            (
                "release_datetime",
                "event_date",
                "percent_of_class",
                "aggregate_owned",
                "id",
            ),
        ),
    ],
)
def test_insider_tools_document_ordering_fields_without_closed_enum(
    mcp_module, tool_name: str, expected_fields: tuple[str, ...]
) -> None:
    tool = mcp_module.mcp._tool_manager._tools[tool_name]
    desc = tool.description or ""
    for field in expected_fields:
        assert f"`{field}`" in desc, (tool_name, field, desc)

    ordering_prop = tool.parameters["properties"]["ordering"]
    # Nullable string without a closed enum so multi-field CSV orderings (e.g. "-value,-id") pass.
    assert "enum" not in ordering_prop, ordering_prop
    for sub in ordering_prop.get("anyOf", []):
        assert "enum" not in sub, ordering_prop
