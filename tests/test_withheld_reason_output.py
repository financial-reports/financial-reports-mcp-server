"""`withheld_reason` is an extensible string: a new reason must not fail the result.

financial-reports/web#11632: the snapshot still carried the selected line
item's `withheld_reason` as the closed `enum: ["derived_unconfirmed"]` after the
API (web#11080) made it an extensible string and started returning
`verified_defect`. FastMCP validates structured output against the tool's
`output_schema`, so an E.ON FY2020 balance sheet with one withheld line came
back as `Output validation error: 'verified_defect' is not one of
['derived_unconfirmed']` and the caller lost the whole statement.
"""
from __future__ import annotations

import jsonschema
import pytest


def _line_item_nodes(schema):
    """Every `withheld_reason` property node in the schema, wherever it sits
    (selected lines, `first_reported` and `vintages` lines)."""
    found = []

    def walk(node):
        if isinstance(node, dict):
            if "withheld_reason" in node.get("properties", {}):
                found.append(node["properties"]["withheld_reason"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(schema)
    return found


@pytest.mark.parametrize("reason", ["derived_unconfirmed", "scale_conflict", "verified_defect",
                                    "a_reason_added_later"])
def test_every_withheld_reason_passes_output_validation(mcp_module, reason) -> None:
    schema = mcp_module.mcp._tool_manager._tools["companies_financials_retrieve"].output_schema
    nodes = _line_item_nodes(schema)
    # Selected line items, `first_reported` lines and `vintages` lines.
    assert len(nodes) >= 3, nodes
    for node in nodes:
        assert "enum" not in node, f"closed enum on withheld_reason: {node!r}"
        jsonschema.Draft202012Validator(node).validate(reason)
