"""MCP Apps server ``case-review``: read-only review of outputs/ and traces/ with human flagging.

Implements the MCP Apps extension (``io.modelcontextprotocol/ui``, spec 2026-01-26):
- ``review_case(case_id)`` -> ``ui://case-review/review.html`` (``text/html;profile=mcp-app``)
- ``flag_case(case_id, reason_code)`` restricted to ``visibility=["app"]`` and idempotent
- ``list_cases()`` and ``list_flagged()`` for model/host discovery
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import types
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from student_agent.cases import CASE_ID_PATTERN

UI_RESOURCE_URI = "ui://case-review/review.html"
UI_MIME_TYPE = "text/html;profile=mcp-app"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UI_HTML_PATH = Path(__file__).resolve().parent / "ui" / "review.html"


def validate_case_id(case_id: str) -> str:
    """Validate case_id against CASE_ID_PATTERN to prevent path traversal."""
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ToolError(
            f"Invalid case_id {case_id!r}: must match {CASE_ID_PATTERN.pattern}"
        )
    return case_id


def validate_reason_code(reason_code: str) -> str:
    """Validate uppercase reason_code pattern."""
    if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
        raise ToolError(
            f"Invalid reason_code {reason_code!r}: must match {REASON_CODE_PATTERN.pattern}"
        )
    return reason_code


def _load_flags(flags_path: Path) -> list[dict[str, Any]]:
    if not flags_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in flags_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def _load_trace_for_case(trace_path: Path, case_id: str) -> list[dict[str, Any]]:
    if not trace_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("case_id") == case_id:
            events.append(
                {
                    "occurred_at": event.get("occurred_at"),
                    "actor": event.get("actor"),
                    "event_type": event.get("event_type"),
                    "target": event.get("target"),
                    "tool_name": event.get("tool_name"),
                    "decision_code": event.get("decision_code"),
                    "evidence_refs": list(event.get("evidence_refs") or []),
                }
            )
    return events


def build_case_review_server(
    root: Path | None = None,
    *,
    outputs_dir: Path | None = None,
    trace_path: Path | None = None,
    flags_path: Path | None = None,
) -> MCPServer:
    """Create the ``case-review`` MCP server bound to local outputs/ and traces/."""
    resolved_root = (root or Path.cwd()).resolve()
    resolved_outputs = (outputs_dir or (resolved_root / "outputs")).resolve()
    resolved_trace = (trace_path or (resolved_root / "traces" / "trace.jsonl")).resolve()
    resolved_flags = (flags_path or (resolved_root / "review" / "flags.jsonl")).resolve()

    server = MCPServer(
        "case-review",
        instructions=(
            "Human-in-the-loop review server for Day 24 complaint outputs and traces. "
            "Read-only over outputs/ and traces/; writes operator flags to review/flags.jsonl."
        ),
    )

    @server.resource(
        UI_RESOURCE_URI,
        name="Case Review MCP App UI",
        description="Interactive HTML view for reviewing a case resolution, trace, and evidence.",
        mime_type=UI_MIME_TYPE,
    )
    def review_ui() -> str:
        return UI_HTML_PATH.read_text(encoding="utf-8")

    @server.tool(
        description="Inspect a case's output, trace timeline, and evidence-to-trace linkage.",
        meta={"ui": {"resourceUri": UI_RESOURCE_URI}},
        structured_output=True,
    )
    def review_case(case_id: str) -> types.CallToolResult:
        safe_id = validate_case_id(case_id)
        output_file = (resolved_outputs / f"{safe_id}.json").resolve()
        if output_file.parent != resolved_outputs or not output_file.is_file():
            raise ToolError(f"Output for case {safe_id!r} not found in outputs/")

        output = json.loads(output_file.read_text(encoding="utf-8"))
        timeline = _load_trace_for_case(resolved_trace, safe_id)

        consumers_by_ref: dict[str, list[str]] = {}
        tools_by_ref: dict[str, list[str]] = {}
        for event in timeline:
            if event.get("event_type") == "tool_result_consumed":
                actor = str(event.get("actor") or "unknown")
                tool_name = str(event.get("tool_name") or "")
                for ref in event.get("evidence_refs") or []:
                    consumers_by_ref.setdefault(ref, [])
                    if actor not in consumers_by_ref[ref]:
                        consumers_by_ref[ref].append(actor)
                    if tool_name:
                        tools_by_ref.setdefault(ref, [])
                        if tool_name not in tools_by_ref[ref]:
                            tools_by_ref[ref].append(tool_name)

        cited_refs: list[str] = list(output.get("evidence_refs") or [])
        evidence_links: list[dict[str, Any]] = []
        unlinked_refs: list[str] = []
        for ref in cited_refs:
            actors = consumers_by_ref.get(ref, [])
            linked = bool(actors)
            if not linked:
                unlinked_refs.append(ref)
            evidence_links.append(
                {
                    "evidence_ref": ref,
                    "linked": linked,
                    "consumed_by": actors,
                    "tools": tools_by_ref.get(ref, []),
                    "status_label": ", ".join(actors) if linked else "không liên kết",
                }
            )

        case_flags = [f for f in _load_flags(resolved_flags) if f.get("case_id") == safe_id]
        assessment = output.get("assessment") or {}
        financial = output.get("financial_resolution") or {}
        rca = output.get("root_cause_analysis") or {}
        structured = {
            "case_id": safe_id,
            "assessment": assessment,
            "affected_entities": output.get("affected_entities") or {},
            "financial_resolution": financial,
            "responsible_parties": rca.get("responsible_parties") or [],
            "ranked_causes": rca.get("ranked_causes") or [],
            "resolution_actions": output.get("resolution_actions") or [],
            "data_conflicts": output.get("data_conflicts") or [],
            "timeline": timeline,
            "evidence_links": evidence_links,
            "unlinked_evidence_refs": unlinked_refs,
            "existing_flags": case_flags,
        }
        summary_text = (
            f"Case {safe_id}: issue={assessment.get('primary_issue')}, "
            f"status={assessment.get('case_status')}, "
            f"confidence={assessment.get('confidence')}, "
            f"refund={financial.get('recommended_refund_brl', 0)} BRL, "
            f"events={len(timeline)}, refs={len(cited_refs)} "
            f"(unlinked={len(unlinked_refs)}), flags={len(case_flags)}."
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=summary_text)],
            structured_content=structured,
        )

    @server.tool(
        description="App-only tool: idempotently flag a case for manual review.",
        meta={"ui": {"visibility": ["app"]}},
        structured_output=True,
    )
    def flag_case(case_id: str, reason_code: str) -> types.CallToolResult:
        safe_id = validate_case_id(case_id)
        safe_reason = validate_reason_code(reason_code)
        output_file = (resolved_outputs / f"{safe_id}.json").resolve()
        if output_file.parent != resolved_outputs or not output_file.is_file():
            raise ToolError(f"Cannot flag unknown case {safe_id!r}")

        existing = _load_flags(resolved_flags)
        matched = next(
            (
                row
                for row in existing
                if row.get("case_id") == safe_id and row.get("reason_code") == safe_reason
            ),
            None,
        )
        if matched is not None:
            record = matched
            created = False
        else:
            now_iso = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
            record = {
                "case_id": safe_id,
                "reason_code": safe_reason,
                "flagged_at": now_iso,
            }
            resolved_flags.parent.mkdir(parents=True, exist_ok=True)
            with resolved_flags.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            existing.append(record)
            created = True

        case_flags = [row for row in existing if row.get("case_id") == safe_id]
        text = (
            f"Flagged {safe_id} with {safe_reason}"
            if created
            else f"Flag ({safe_id}, {safe_reason}) already recorded (idempotent)"
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content={
                "created": created,
                "flag": record,
                "all_case_flags": case_flags,
            },
        )

    @server.tool(
        description="List all reviewed case outputs available in outputs/.",
        structured_output=True,
    )
    def list_cases() -> types.CallToolResult:
        flagged_ids = {row.get("case_id") for row in _load_flags(resolved_flags)}
        items: list[dict[str, Any]] = []
        if resolved_outputs.is_dir():
            for path in sorted(resolved_outputs.glob("*.json")):
                if not CASE_ID_PATTERN.fullmatch(path.stem):
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
                assessment = data.get("assessment") or {}
                financial = data.get("financial_resolution") or {}
                items.append(
                    {
                        "case_id": path.stem,
                        "primary_issue": assessment.get("primary_issue"),
                        "case_status": assessment.get("case_status"),
                        "confidence": assessment.get("confidence"),
                        "recommended_refund_brl": financial.get("recommended_refund_brl", 0),
                        "has_conflicts": bool(data.get("data_conflicts")),
                        "flagged": path.stem in flagged_ids,
                    }
                )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"Found {len(items)} case outputs.")],
            structured_content={"cases": items, "count": len(items)},
        )

    @server.tool(
        description="List all cases flagged by human reviewers in review/flags.jsonl.",
        structured_output=True,
    )
    def list_flagged() -> types.CallToolResult:
        flags = _load_flags(resolved_flags)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"Found {len(flags)} flag record(s).")],
            structured_content={"flags": flags, "count": len(flags)},
        )

    return server


def main() -> None:
    """Run ``case-review`` over stdio for standard MCP hosts."""
    server = build_case_review_server()
    server.run()


if __name__ == "__main__":
    main()
