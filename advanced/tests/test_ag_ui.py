"""Event-ordering, JSON-Patch state, follow-up chat, and error-stream tests for Bonus 2 (AG-UI)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from advanced.ag_ui.server import AGUIInvestigationService
from ag_ui.core import RunAgentInput

from student_agent.resilience import RetryPolicy

REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeCaseEvidenceSource:
    """In-process EvidenceSource for testing AG-UI event streams deterministically."""

    def __init__(self, transient_failures_on_first_call: int = 0) -> None:
        self.calls = 0
        self._remaining_faults = transient_failures_on_first_call

    async def list_tools(self) -> list[str]:
        return [
            "get_customer",
            "get_order",
            "get_order_items",
            "get_payments",
            "get_policy",
            "get_product",
            "get_refunds",
            "get_seller",
            "get_shipment",
        ]

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        self.calls += 1
        if self._remaining_faults > 0:
            self._remaining_faults -= 1
            raise RuntimeError("503 service unavailable, try again")

        payloads: dict[str, tuple[str, dict[str, Any]]] = {
            "get_order": (
                "order",
                {
                    "order_id": "ord_test_21",
                    "customer_id": "cust_secret_pii_should_not_leak",
                    "order_status": "delivered",
                    "order_delivered_customer_date": "2018-01-08 17:35:24",
                    "order_estimated_delivery_date": "2017-12-18 00:00:00",
                },
            ),
            "get_shipment": (
                "shipment",
                {
                    "shipment_id": "shp_test_21",
                    "order_id": "ord_test_21",
                    "carrier_id": "carrier_loggi",
                    "handed_to_carrier_at": "2017-11-29 18:59:01",
                    "estimated_delivery_date": "2017-12-18 00:00:00",
                    "delivered_at": "2018-01-09 19:35:24",
                    "status": "delivered",
                },
            ),
            "get_order_items": (
                "item",
                {
                    "order_id": "ord_test_21",
                    "found": True,
                    "items": [
                        {
                            "item_id": "ord_test_21#1",
                            "product_id": "prod_1",
                            "seller_id": "sel_test_1",
                            "shipping_limit_date": "2017-12-04 03:31:44",
                            "price": 29.99,
                            "freight_value": 14.1,
                        }
                    ],
                },
            ),
            "get_policy": (
                "policy",
                {
                    "topic": arguments.get("topic", "late_delivery"),
                    "rule": "shipment_authoritative",
                },
            ),
        }
        domain, data = payloads[tool_name]
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        suffix = f"{tool_name}_{self.calls:04d}_0000000000000000"[:28]
        return {
            "schema_version": "day24-mcp-evidence-v1",
            "evidence_ref": f"ev_MOCK_{suffix}",
            "result_hash": f"sha256:{digest}",
            "domain": domain,
            "data": data,
        }


def _seed_agui_workspace(tmp_path: Path) -> Path:
    schemas_src = REPO_ROOT / "contracts" / "schemas"
    schemas_dst = tmp_path / "contracts" / "schemas"
    schemas_dst.mkdir(parents=True)
    for schema_file in schemas_src.glob("*.schema.json"):
        (schemas_dst / schema_file.name).write_bytes(schema_file.read_bytes())

    inputs_dir = tmp_path / "inputs"
    inputs_dir.mkdir(parents=True)
    case_payload = {
        "case_id": "L3A_MOCK_021",
        "channel": "email",
        "received_at": "2018-01-11T19:35:24Z",
        "customer_id": "cust_secret_pii_should_not_leak",
        "referenced_order_ids": ["ord_test_21"],
        "customer_message": "Order ord_test_21 arrived 22 days late. I want compensation.",
    }
    (inputs_dir / "L3A_MOCK_021.json").write_text(json.dumps(case_payload), encoding="utf-8")
    return tmp_path


def _parse_sse_events(chunks: list[str]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for raw in "".join(chunks).split("\n\n"):
        for line in raw.splitlines():
            if line.startswith("data:"):
                body = line[5:].strip()
                if body:
                    events.append(json.loads(body))
    return events


def _apply_json_patch(state: dict[str, Any], delta: list[dict[str, Any]]) -> None:
    for op in delta:
        parts = op["path"].split("/")[1:]
        cur: Any = state
        for seg in parts[:-1]:
            cur = cur[seg]
        last = parts[-1]
        if op["op"] == "add":
            if isinstance(cur, list) and last == "-":
                cur.append(op["value"])
            else:
                cur[last] = op["value"]
        elif op["op"] == "replace":
            cur[last] = op["value"]


def _build_input(
    thread_id: str,
    run_id: str,
    user_message: str,
    forwarded_props: dict[str, Any] | None = None,
) -> RunAgentInput:
    return RunAgentInput.model_validate(
        {
            "threadId": thread_id,
            "runId": run_id,
            "state": {},
            "messages": [{"id": f"m_{run_id}", "role": "user", "content": user_message}],
            "tools": [],
            "context": [],
            "forwardedProps": forwarded_props or {},
        }
    )


def test_investigation_stream_obeys_all_agui_ordering_invariants(tmp_path: Path) -> None:
    workspace = _seed_agui_workspace(tmp_path)
    fake_source = FakeCaseEvidenceSource(transient_failures_on_first_call=1)

    @contextlib.asynccontextmanager
    async def factory() -> AsyncIterator[FakeCaseEvidenceSource]:
        yield fake_source

    service = AGUIInvestigationService(
        workspace,
        source_factory=factory,
        retry_policy=RetryPolicy(max_attempts=3, base_delay=0.001, max_delay=0.002),
    )

    async def scenario() -> list[dict[str, Any]]:
        inp = _build_input("thread_1", "run_1", "Investigate", {"case_id": "L3A_MOCK_021"})
        chunks = [chunk async for chunk in service.stream_run(inp)]
        return _parse_sse_events(chunks)

    events = asyncio.run(scenario())
    types = [e["type"] for e in events]

    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_FINISHED"
    assert "RUN_ERROR" not in types

    # Every toolCallId has START -> ARGS -> END -> RESULT, and RESULT is sanitized summary only
    tool_phases: dict[str, list[str]] = {}
    retried_results = 0
    for ev in events:
        if ev["type"].startswith("TOOL_CALL_"):
            tc_id = ev["toolCallId"]
            tool_phases.setdefault(tc_id, []).append(ev["type"])
            if ev["type"] == "TOOL_CALL_RESULT":
                summary = json.loads(ev["content"])
                assert set(summary.keys()) <= {"evidence_ref", "domain", "found", "retries"}
                assert "cust_secret_pii_should_not_leak" not in ev["content"]
                if summary.get("retries", 0) > 0:
                    retried_results += 1
    assert tool_phases
    for phases in tool_phases.values():
        assert phases == [
            "TOOL_CALL_START",
            "TOOL_CALL_ARGS",
            "TOOL_CALL_END",
            "TOOL_CALL_RESULT",
        ]
    assert retried_results == 1

    # STEP_STARTED and STEP_FINISHED match stepName
    open_steps: set[str] = set()
    completed_steps = 0
    for ev in events:
        if ev["type"] == "STEP_STARTED":
            assert ev["stepName"] not in open_steps
            open_steps.add(ev["stepName"])
        elif ev["type"] == "STEP_FINISHED":
            assert ev["stepName"] in open_steps
            open_steps.remove(ev["stepName"])
            completed_steps += 1
    assert completed_steps >= 4
    assert not open_steps

    # TEXT_MESSAGE_START -> CONTENT+ -> END with matching messageId
    msg_queue: deque[str] = deque()
    active_msg: str | None = None
    content_count = 0
    for ev in events:
        if ev["type"] == "TEXT_MESSAGE_START":
            assert active_msg is None
            active_msg = ev["messageId"]
            content_count = 0
        elif ev["type"] == "TEXT_MESSAGE_CONTENT":
            assert ev["messageId"] == active_msg
            content_count += 1
        elif ev["type"] == "TEXT_MESSAGE_END":
            assert ev["messageId"] == active_msg
            assert content_count >= 1
            msg_queue.append(active_msg)
            active_msg = None
    assert active_msg is None
    assert len(msg_queue) == 1

    # Separate demo trace file, submission trace untouched
    assert (workspace / "traces" / "agui-trace.jsonl").is_file()
    assert not (workspace / "traces" / "trace.jsonl").exists()


def test_state_snapshot_and_deltas_reconstruct_complete_case_state(tmp_path: Path) -> None:
    workspace = _seed_agui_workspace(tmp_path)
    fake_source = FakeCaseEvidenceSource()

    @contextlib.asynccontextmanager
    async def factory() -> AsyncIterator[FakeCaseEvidenceSource]:
        yield fake_source

    service = AGUIInvestigationService(workspace, source_factory=factory)

    async def scenario() -> list[dict[str, Any]]:
        inp = _build_input("thread_state", "run_state", "L3A_MOCK_021")
        return _parse_sse_events([c async for c in service.stream_run(inp)])

    events = asyncio.run(scenario())
    state: dict[str, Any] = {}
    for ev in events:
        if ev["type"] == "STATE_SNAPSHOT":
            state = json.loads(json.dumps(ev["snapshot"]))
        elif ev["type"] == "STATE_DELTA":
            _apply_json_patch(state, ev["delta"])

    assert state["status"] == "done"
    assert state["output"]["case_id"] == "L3A_MOCK_021"
    assert state["output"]["assessment"]["primary_issue"] == "late_delivery_logistics"
    assert state["output"]["financial_resolution"]["recommended_refund_brl"] == 14.1

    timeline_types = {item["event_type"] for item in state["timeline"]}
    required_workflow_events = {
        "case_received",
        "task_assigned",
        "handoff",
        "verification_completed",
        "case_finalized",
    }
    assert required_workflow_events <= timeline_types


def test_followup_chat_in_same_thread_answers_strictly_from_output(tmp_path: Path) -> None:
    workspace = _seed_agui_workspace(tmp_path)
    fake_source = FakeCaseEvidenceSource()

    @contextlib.asynccontextmanager
    async def factory() -> AsyncIterator[FakeCaseEvidenceSource]:
        yield fake_source

    service = AGUIInvestigationService(workspace, source_factory=factory)

    async def scenario() -> tuple[int, int, str]:
        first = _build_input("thread_chat", "run_1", "Investigate", {"case_id": "L3A_MOCK_021"})
        _ = [c async for c in service.stream_run(first)]
        calls_after_run = fake_source.calls

        followup = _build_input("thread_chat", "run_2", "Hoàn bao nhiêu tiền BRL?")
        events = _parse_sse_events([c async for c in service.stream_run(followup)])
        assert events[0]["type"] == "RUN_STARTED"
        assert events[-1]["type"] == "RUN_FINISHED"
        text = "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
        return calls_after_run, fake_source.calls, text

    before, after, answer = asyncio.run(scenario())
    assert before == after  # Zero new MCP calls during follow-up chat
    assert "14.1" in answer
    assert "BRL" in answer


def test_solver_exception_terminates_stream_with_run_error(tmp_path: Path) -> None:
    workspace = _seed_agui_workspace(tmp_path)
    fake_source = FakeCaseEvidenceSource()

    @contextlib.asynccontextmanager
    async def factory() -> AsyncIterator[FakeCaseEvidenceSource]:
        yield fake_source

    async def broken_solver(case: dict[str, Any], gateway: Any, trace: Any) -> dict[str, Any]:
        del case, gateway, trace
        raise NotImplementedError("starter solver is not implemented")

    service = AGUIInvestigationService(
        workspace, solver=broken_solver, source_factory=factory
    )

    async def scenario() -> list[dict[str, Any]]:
        inp = _build_input("thread_err", "run_err", "L3A_MOCK_021")
        return _parse_sse_events([c async for c in service.stream_run(inp)])

    events = asyncio.run(scenario())
    assert events[0]["type"] == "RUN_STARTED"
    assert events[-1]["type"] == "RUN_ERROR"
    assert "NotImplementedError" in events[-1]["message"]
    assert sum(1 for e in events if e["type"] in ("RUN_ERROR", "RUN_FINISHED")) == 1
