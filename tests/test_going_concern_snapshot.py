"""Going-concern doubt fields and filters are exposed on MCP tools without closed enums.

financial-reports/web#12016: annual and interim reports (10-K, 10-K-ESEF, IR, AR)
are classified for genuine going-concern doubt distinct from standard auditor
boilerplate. The API exposes:
- `filings_list`: query filters `going_concern_doubt` (bool) and
  `going_concern_status` (CSV extensible string), plus `going_concern_doubt` and
  `going_concern_status` on FilingSummary output rows.
- `filings_retrieve`: `going_concern_doubt`, `going_concern_status`,
  `going_concern_source`, `going_concern_evidence` on Filing output.
- `companies_list`: query filter `has_going_concern_doubt` (bool).
- `companies_retrieve`: `latest_going_concern` (CompanyGoingConcern | null) on
  Company output.
"""

from __future__ import annotations

import jsonschema
import pytest

EXPECTED_STATUSES = (
    "none",
    "material_uncertainty",
    "substantial_doubt",
    "non_going_concern_basis",
)


def _property_nodes(schema: dict, prop: str) -> list[dict]:
    found: list[dict] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if prop in node.get("properties", {}):
                found.append(node["properties"][prop])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(schema)
    return found


def _validator(root: dict, node: dict) -> jsonschema.Draft202012Validator:
    wrapped = dict(node)
    for key in ("$defs", "definitions"):
        if key in root:
            wrapped[key] = root[key]
    return jsonschema.Draft202012Validator(wrapped)


def _assert_no_closed_enum(prop_schema: dict) -> None:
    assert "enum" not in prop_schema, prop_schema
    for sub in prop_schema.get("anyOf", []):
        assert "enum" not in sub, prop_schema


def test_filings_list_exposes_going_concern_params_without_closed_enum(
    mcp_module,
) -> None:
    tool = mcp_module.mcp._tool_manager._tools["filings_list"]
    desc = tool.description or ""
    assert "going_concern_doubt" in desc, desc
    assert "going_concern_status" in desc, desc

    props = tool.parameters["properties"]
    assert "going_concern_doubt" in props, sorted(props)
    assert "going_concern_status" in props, sorted(props)

    status_prop = props["going_concern_status"]
    _assert_no_closed_enum(status_prop)
    status_desc = status_prop.get("description", "")
    assert "400" in status_desc, status_desc
    for status in EXPECTED_STATUSES:
        assert f"`{status}`" in status_desc, (status, status_desc)


def test_companies_list_exposes_has_going_concern_doubt(mcp_module) -> None:
    tool = mcp_module.mcp._tool_manager._tools["companies_list"]
    desc = tool.description or ""
    assert "has_going_concern_doubt" in desc, desc

    props = tool.parameters["properties"]
    assert "has_going_concern_doubt" in props, sorted(props)


@pytest.mark.parametrize(
    "tool_name,expected_fields",
    [
        ("filings_list", ("going_concern_doubt", "going_concern_status")),
        (
            "filings_retrieve",
            (
                "going_concern_doubt",
                "going_concern_status",
                "going_concern_source",
                "going_concern_evidence",
            ),
        ),
    ],
)
def test_filing_output_schemas_accept_null_and_extensible_going_concern_values(
    mcp_module, tool_name: str, expected_fields: tuple[str, ...]
) -> None:
    schema = mcp_module.mcp._tool_manager._tools[tool_name].output_schema
    assert schema is not None, tool_name
    for field in expected_fields:
        nodes = _property_nodes(schema, field)
        assert nodes, f"{tool_name}: {field} missing from output_schema"
        for node in nodes:
            _assert_no_closed_enum(node)
            validator = _validator(schema, node)
            assert validator.is_valid(None), f"{tool_name}.{field} rejected null: {node!r}"
            if field == "going_concern_doubt":
                assert validator.is_valid(True)
                assert validator.is_valid(False)
            else:
                assert validator.is_valid("material_uncertainty")
                assert validator.is_valid("future_status_added_later")


def test_companies_retrieve_output_schema_exposes_nullable_latest_going_concern(
    mcp_module,
) -> None:
    schema = mcp_module.mcp._tool_manager._tools["companies_retrieve"].output_schema
    assert schema is not None
    nodes = _property_nodes(schema, "latest_going_concern")
    assert nodes, "companies_retrieve: latest_going_concern missing from output_schema"

    for node in nodes:
        validator = _validator(schema, node)
        assert validator.is_valid(None), f"latest_going_concern rejected null: {node!r}"
        sample = {
            "doubt": True,
            "status": "material_uncertainty",
            "source": "auditor",
            "evidence_quote": "A material uncertainty exists.",
            "filing_id": 12345,
            "filing_type": "10-K",
            "release_datetime": "2026-03-01T12:00:00Z",
            "checked_at": "2026-03-02T00:00:00Z",
        }
        assert validator.is_valid(sample), list(validator.iter_errors(sample))
        extensible_sample = {
            **sample,
            "status": "future_status_added_later",
            "source": "future_source_added_later",
        }
        assert validator.is_valid(extensible_sample), list(
            validator.iter_errors(extensible_sample)
        )

    for field in ("status", "source"):
        sub_nodes = _property_nodes(schema, field)
        for sub in sub_nodes:
            _assert_no_closed_enum(sub)
