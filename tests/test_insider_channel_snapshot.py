"""Insider transactions execution-channel filter is exposed on MCP tools.

financial-reports/web#12015: US Form 4/5 code P covers both open-market buys and
share-offering / private-placement / off-market purchases. The API now exposes
`transaction_channel` (`open_market`, `offering`, `private_placement`, `off_market`)
on each row and as a comma-separated query filter on `/insider-transactions/`.
"""

from __future__ import annotations

EXPECTED_CHANNELS = ("open_market", "offering", "private_placement", "off_market")


def test_insider_transactions_exposes_transaction_channel_without_closed_enum(
    mcp_module,
) -> None:
    tool = mcp_module.mcp._tool_manager._tools["insider_transactions_list"]
    desc = tool.description or ""
    assert "`transaction_channel`" in desc, desc
    for channel in EXPECTED_CHANNELS:
        assert f"`{channel}`" in desc, (channel, desc)

    props = tool.parameters["properties"]
    assert "transaction_channel" in props, list(props)
    ch_prop = props["transaction_channel"]
    # Nullable string without a closed enum so CSV values (e.g. "offering,private_placement") pass.
    assert "enum" not in ch_prop, ch_prop
    for sub in ch_prop.get("anyOf", []):
        assert "enum" not in sub, ch_prop
