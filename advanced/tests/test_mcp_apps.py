"""In-process MCP Client tests for Bonus 1 (MCP Apps ``case-review`` server)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from advanced.mcp_apps.server import UI_MIME_TYPE, UI_RESOURCE_URI, build_case_review_server
from mcp import Client


def _seed_workspace(tmp_path: Path) -> Path:
    outputs = tmp_path / "outputs"
    traces = tmp_path / "traces"
    outputs.mkdir(parents=True)
    traces.mkdir(parents=True)

    case_output = {
        "schema_version": "day24-l3a-output-v2",
        "case_id": "L3A_MOCK_021",
        "assessment": {
            "primary_issue": "late_delivery_logistics",
            "case_status": "action_required",
            "confidence": 0.92,
        },
        "affected_entities": {
            "order_ids": ["ord_1"],
            "item_ids": ["ord_1#1"],
            "seller_ids": ["sel_1"],
            "payment_references": [],
            "shipment_ids": ["shp_1"],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "CARRIER_DELAY", "rank": 1}],
            "responsible_parties": [
                {"party_type": "logistics_provider", "party_id": "carrier_loggi"}
            ],
        },
        "evidence_refs": [
            "ev_MOCK_linked_order_ref_000001",
            "ev_MOCK_unlinked_orphan_ref_0002",
        ],
        "data_conflicts": [
            {
                "field": "delivery_date",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "SHIPMENT_AUTHORITATIVE_PER_POLICY",
            }
        ],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": 14.1,
            "refund_lines": [
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_COMPENSATION",
                    "amount_brl": 14.1,
                    "entity_id": "ord_1",
                }
            ],
        },
        "resolution_actions": ["REFUND_SHIPPING_FREIGHT"],
    }
    (outputs / "L3A_MOCK_021.json").write_text(json.dumps(case_output), encoding="utf-8")

    trace_events = [
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_000000000001",
            "case_id": "L3A_MOCK_021",
            "event_type": "case_received",
            "occurred_at": "2026-12-10T09:00:00Z",
            "actor": "coordinator",
        },
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_000000000002",
            "case_id": "L3A_MOCK_021",
            "event_type": "tool_result_consumed",
            "occurred_at": "2026-12-10T09:00:01Z",
            "actor": "order-agent",
            "tool_name": "get_order",
            "evidence_refs": ["ev_MOCK_linked_order_ref_000001"],
        },
    ]
    (traces / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in trace_events) + "\n", encoding="utf-8"
    )
    return tmp_path


def test_list_tools_exposes_ui_metadata_and_app_visibility(tmp_path: Path) -> None:
    server = build_case_review_server(_seed_workspace(tmp_path))

    async def scenario() -> None:
        async with Client(server) as client:
            res = await client.list_tools()
            by_name = {tool.name: tool for tool in res.tools}
            assert {"review_case", "flag_case", "list_cases", "list_flagged"} <= set(by_name)
            assert by_name["review_case"].meta == {"ui": {"resourceUri": UI_RESOURCE_URI}}
            assert by_name["flag_case"].meta == {"ui": {"visibility": ["app"]}}

    asyncio.run(scenario())


def test_read_resource_returns_self_contained_mcp_app_html(tmp_path: Path) -> None:
    server = build_case_review_server(_seed_workspace(tmp_path))

    async def scenario() -> None:
        async with Client(server) as client:
            res = await client.read_resource(UI_RESOURCE_URI)
            assert len(res.contents) == 1
            item = res.contents[0]
            assert item.mime_type == UI_MIME_TYPE
            assert "ui/initialize" in item.text
            assert "ui/notifications/initialized" in item.text
            assert "event.source !== window.parent" in item.text
            assert "innerHTML" not in item.text

    asyncio.run(scenario())


def test_review_case_detects_unlinked_evidence_ref(tmp_path: Path) -> None:
    server = build_case_review_server(_seed_workspace(tmp_path))

    async def scenario() -> None:
        async with Client(server) as client:
            res = await client.call_tool("review_case", {"case_id": "L3A_MOCK_021"})
            assert not res.is_error
            assert res.content and "L3A_MOCK_021" in res.content[0].text
            sc = res.structured_content
            assert sc is not None
            assert sc["unlinked_evidence_refs"] == ["ev_MOCK_unlinked_orphan_ref_0002"]
            links = {row["evidence_ref"]: row for row in sc["evidence_links"]}
            assert links["ev_MOCK_linked_order_ref_000001"]["linked"] is True
            assert links["ev_MOCK_linked_order_ref_000001"]["consumed_by"] == ["order-agent"]
            assert links["ev_MOCK_unlinked_orphan_ref_0002"]["linked"] is False
            assert links["ev_MOCK_unlinked_orphan_ref_0002"]["status_label"] == "không liên kết"

    asyncio.run(scenario())


def test_path_traversal_case_id_is_rejected(tmp_path: Path) -> None:
    server = build_case_review_server(_seed_workspace(tmp_path))

    async def scenario() -> None:
        async with Client(server) as client:
            for bad_id in ("../secrets", "..\\env", "L3A_MOCK_021/../x", "lowercase_id"):
                res = await client.call_tool("review_case", {"case_id": bad_id})
                assert res.is_error
                flag_res = await client.call_tool(
                    "flag_case", {"case_id": bad_id, "reason_code": "MANUAL_AUDIT"}
                )
                assert flag_res.is_error

    asyncio.run(scenario())


def test_flag_case_is_idempotent_and_does_not_modify_outputs(tmp_path: Path) -> None:
    workspace = _seed_workspace(tmp_path)
    output_file = workspace / "outputs" / "L3A_MOCK_021.json"
    before_bytes = output_file.read_bytes()
    server = build_case_review_server(workspace)

    async def scenario() -> None:
        async with Client(server) as client:
            first = await client.call_tool(
                "flag_case",
                {"case_id": "L3A_MOCK_021", "reason_code": "DATA_CONFLICT_AUDIT"},
            )
            assert not first.is_error
            assert first.structured_content["created"] is True

            second = await client.call_tool(
                "flag_case",
                {"case_id": "L3A_MOCK_021", "reason_code": "DATA_CONFLICT_AUDIT"},
            )
            assert not second.is_error
            assert second.structured_content["created"] is False

            listed = await client.call_tool("list_flagged", {})
            assert listed.structured_content["count"] == 1

    asyncio.run(scenario())
    flags_lines = (workspace / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(flags_lines) == 1
    assert output_file.read_bytes() == before_bytes
