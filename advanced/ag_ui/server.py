"""AG-UI streaming server wrapping ``solve_case`` without modifying student workflow code.

Streams SSE events conforming to ``ag-ui-protocol``:
- ``RUN_STARTED`` -> ``STATE_SNAPSHOT`` -> ``STEP_*`` / ``TOOL_CALL_*`` / ``STATE_DELTA``
  -> ``TEXT_MESSAGE_*`` -> ``RUN_FINISHED`` (or ``RUN_ERROR`` on failure, with no events after).
- Writes demo traces exclusively to ``traces/agui-trace.jsonl`` so ``traces/trace.jsonl`` is
  never touched.
- Follow-up chat messages on the same ``threadId`` answer strictly from the stored case output
  via ``LLMGateway`` with a deterministic rule fallback.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import uvicorn
from ag_ui.core import (
    EventType,
    Role,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import AGUI_MEDIA_TYPE, EventEncoder

from student_agent.cases import CASE_ID_PATTERN
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.llm_gateway import build_llm_gateway_from_env
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import (
    EvidenceSource,
    GatewayStats,
    ResilientGateway,
    RetryPolicy,
    ToolOutcome,
)
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

SolverFn = Callable[[dict[str, Any], Any, TraceWriter], Awaitable[dict[str, Any]]]
SourceFactory = Callable[[], contextlib.AbstractAsyncContextManager[EvidenceSource]]

STATIC_HTML_PATH = Path(__file__).resolve().parent / "static" / "index.html"
CASE_ID_FINDER = re.compile(r"\bL3[AB]_[A-Z0-9_-]{3,50}\b|\b[A-Z][A-Z0-9]+_[A-Z0-9_-]{2,50}\b")


class RetryObservingSource:
    """Wraps an ``EvidenceSource`` to observe per-attempt transient errors inside retry loops."""

    def __init__(
        self,
        inner: EvidenceSource,
        on_attempt_error: Callable[[str, int, str], None],
    ) -> None:
        self._inner = inner
        self._on_attempt_error = on_attempt_error
        self._attempt_counts: dict[tuple[str, str], int] = {}

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        sig = (tool_name, json.dumps(arguments, sort_keys=True))
        attempt = self._attempt_counts.get(sig, 0) + 1
        self._attempt_counts[sig] = attempt
        try:
            return await self._inner.call(tool_name, case_id=case_id, **arguments)
        except Exception as exc:
            self._on_attempt_error(tool_name, attempt, type(exc).__name__)
            raise


class ObservingGateway:
    """``call`` / ``try_call`` wrapper around ``ResilientGateway``, emitting AG-UI tool events."""

    def __init__(
        self,
        inner: ResilientGateway,
        push_event: Callable[[Any], None],
    ) -> None:
        self._inner = inner
        self._push = push_event

    @property
    def stats(self) -> GatewayStats:
        return self._inner.stats

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    def forget_case(self, case_id: str) -> None:
        self._inner.forget_case(case_id)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        tc_id = f"tc_{secrets.token_hex(8)}"
        safe_args = {"case_id": case_id, **arguments}
        self._push(
            ToolCallStartEvent(
                type=EventType.TOOL_CALL_START,
                tool_call_id=tc_id,
                tool_call_name=tool_name,
            )
        )
        self._push(
            ToolCallArgsEvent(
                type=EventType.TOOL_CALL_ARGS,
                tool_call_id=tc_id,
                delta=json.dumps(safe_args, ensure_ascii=False),
            )
        )
        self._push(
            ToolCallEndEvent(
                type=EventType.TOOL_CALL_END,
                tool_call_id=tc_id,
            )
        )

        retries_before = self._inner.stats.retries
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except Exception as exc:
            call_retries = self._inner.stats.retries - retries_before
            error_summary = {
                "evidence_ref": None,
                "domain": None,
                "found": False,
                "retries": call_retries,
                "error": type(exc).__name__,
            }
            self._push(
                ToolCallResultEvent(
                    type=EventType.TOOL_CALL_RESULT,
                    message_id=f"msg_{tc_id}",
                    tool_call_id=tc_id,
                    role="tool",
                    content=json.dumps(error_summary, ensure_ascii=False),
                )
            )
            raise

        call_retries = self._inner.stats.retries - retries_before
        data = evidence.get("data") or {}
        summary = {
            "evidence_ref": evidence.get("evidence_ref"),
            "domain": evidence.get("domain"),
            "found": data.get("found", True) is not False,
            "retries": call_retries,
        }
        self._push(
            ToolCallResultEvent(
                type=EventType.TOOL_CALL_RESULT,
                message_id=f"msg_{tc_id}",
                tool_call_id=tc_id,
                role="tool",
                content=json.dumps(summary, ensure_ascii=False),
            )
        )
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        key = f"try_{case_id}_{tool_name}"
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except Exception as exc:
            kind = getattr(exc, "kind", None)
            return ToolOutcome(False, None, kind, str(exc), key)
        return ToolOutcome(True, evidence, None, None, key)


class ObservingTrace:
    """Writes validated trace events to a separate demo trace file and emits STEP_*/STATE_DELTA."""

    def __init__(
        self,
        inner: TraceWriter,
        push_event: Callable[[Any], None],
    ) -> None:
        self._inner = inner
        self._push = push_event
        self._open_steps: dict[str, str] = {}

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        event_type = event["event_type"]
        actor = str(event.get("actor") or "")

        if event_type == "task_assigned":
            target = str(event.get("target") or "specialist")
            code = str(event.get("decision_code") or "TASK")
            if target in self._open_steps:
                prev = self._open_steps.pop(target)
                self._push(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=prev))
            step_name = f"{target}:{code}"
            self._open_steps[target] = step_name
            self._push(StepStartedEvent(type=EventType.STEP_STARTED, step_name=step_name))

        public_trace = {
            "event_id": event["event_id"],
            "case_id": event["case_id"],
            "event_type": event_type,
            "occurred_at": event["occurred_at"],
            "actor": actor,
            "target": event.get("target"),
            "decision_code": event.get("decision_code"),
            "tool_name": event.get("tool_name"),
            "evidence_refs": list(event.get("evidence_refs") or []),
        }
        self._push(
            StateDeltaEvent(
                type=EventType.STATE_DELTA,
                delta=[{"op": "add", "path": "/timeline/-", "value": public_trace}],
            )
        )

        if event_type == "handoff" and actor in self._open_steps:
            step_name = self._open_steps.pop(actor)
            self._push(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=step_name))
        elif event_type == "verification_completed" and "verifier" in self._open_steps:
            step_name = self._open_steps.pop("verifier")
            self._push(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=step_name))

        return event

    def close_open_steps(self) -> None:
        while self._open_steps:
            _, step_name = self._open_steps.popitem()
            self._push(StepFinishedEvent(type=EventType.STEP_FINISHED, step_name=step_name))


def _format_summary_message(output: dict[str, Any]) -> str:
    cid = output.get("case_id", "")
    assessment = output.get("assessment") or {}
    fin = output.get("financial_resolution") or {}
    parties = (output.get("root_cause_analysis") or {}).get("responsible_parties") or []
    party_str = ", ".join(
        p["party_type"] + (f" ({p['party_id']})" if p.get("party_id") else "") for p in parties
    )
    conflicts = output.get("data_conflicts") or []
    refs = output.get("evidence_refs") or []
    return (
        f"Đã hoàn tất điều tra {cid}: primary_issue={assessment.get('primary_issue')}, "
        f"trạng thái={assessment.get('case_status')}, "
        f"confidence={assessment.get('confidence')}. "
        f"Đề xuất hoàn tiền: {fin.get('recommended_refund_brl', 0)} {fin.get('currency', 'BRL')}. "
        f"Bên chịu trách nhiệm: {party_str or 'unknown'}. "
        f"Số bằng chứng: {len(refs)} ref, xung đột nguồn: {len(conflicts)}."
    )


def answer_question_by_rules(question: str, output: dict[str, Any]) -> str:
    """Deterministic Q&A answering strictly from the investigated case output."""
    q = question.lower()
    cid = output.get("case_id", "")
    fin = output.get("financial_resolution") or {}
    rca = output.get("root_cause_analysis") or {}
    parties = rca.get("responsible_parties") or []
    refs = output.get("evidence_refs") or []
    conflicts = output.get("data_conflicts") or []
    actions = output.get("resolution_actions") or []

    if any(k in q for k in ("hoàn", "refund", "tiền", "brl", "bao nhiêu", "amount")):
        lines = fin.get("refund_lines") or []
        detail = (
            "; ".join(
                f"{line['reason_code']}: {line['amount_brl']} BRL (entity={line['entity_id']})"
                for line in lines
            )
            if lines
            else "không phát sinh dòng hoàn tiền"
        )
        return (
            f"[{cid}] Số tiền hoàn đề xuất là {fin.get('recommended_refund_brl', 0)} "
            f"{fin.get('currency', 'BRL')} ({detail})."
        )

    if any(k in q for k in ("trách nhiệm", "responsible", "ai ", "bên nào", "party", "fault")):
        party_desc = ", ".join(
            f"{p['party_type']}" + (f" (id={p['party_id']})" if p.get("party_id") else "")
            for p in parties
        )
        causes = ", ".join(c["cause_code"] for c in (rca.get("ranked_causes") or []))
        return (
            f"[{cid}] Bên chịu trách nhiệm: {party_desc or 'unknown'}. "
            f"Nguyên nhân gốc: {causes or '-'}."
        )

    if any(k in q for k in ("bằng chứng", "evidence", "ref", "trích dẫn")):
        return (
            f"[{cid}] Kết luận dựa trên {len(refs)} evidence_ref: "
            + (", ".join(refs) if refs else "không có")
            + "."
        )

    if any(k in q for k in ("xung đột", "conflict", "lệch", "nguồn")):
        if not conflicts:
            return f"[{cid}] Không có xung đột nguồn dữ liệu (data_conflicts rỗng)."
        desc = "; ".join(
            f"{c['field']} ({c['sources']} -> {c['selected_source']}, {c['resolution_code']})"
            for c in conflicts
        )
        return f"[{cid}] Phát hiện {len(conflicts)} xung đột dữ liệu: {desc}."

    if any(k in q for k in ("hành động", "action", "xử lý")):
        return f"[{cid}] Hành động đề xuất: {', '.join(actions) if actions else 'không có'}."

    return _format_summary_message(output)


async def answer_followup_question(question: str, output: dict[str, Any]) -> str:
    """Answer follow-up chat strictly from ``output`` via LLMGateway + rule fallback."""
    llm = build_llm_gateway_from_env()
    safe_context = json.dumps(output, ensure_ascii=False)
    res = await llm.complete(
        system=(
            "Answer the user's question concisely in Vietnamese using ONLY the provided case "
            "output JSON. Never invent numbers, entities, or evidence_refs."
        ),
        prompt=f"Case output JSON:\n{safe_context}\n\nQuestion: {question}",
        fallback=lambda: answer_question_by_rules(question, output),
    )
    return str(res.parsed).strip() or answer_question_by_rules(question, output)


def _extract_last_user_text(run_input: RunAgentInput) -> str:
    for msg in reversed(run_input.messages or []):
        if getattr(msg, "role", None) == "user":
            content = getattr(msg, "content", "")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                parts = [getattr(p, "text", "") for p in content if hasattr(p, "text")]
                return " ".join(parts).strip()
    return ""


def _resolve_requested_case_id(
    run_input: RunAgentInput, has_existing_output: bool
) -> tuple[str | None, str]:
    """Return ``(case_id_to_investigate, user_text)``."""
    props = run_input.forwarded_props if isinstance(run_input.forwarded_props, dict) else {}
    user_text = _extract_last_user_text(run_input)

    explicit = props.get("case_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip(), user_text

    if isinstance(run_input.state, dict) and isinstance(
        run_input.state.get("investigate_case_id"), str
    ):
        return run_input.state["investigate_case_id"].strip(), user_text

    if user_text and CASE_ID_PATTERN.fullmatch(user_text):
        return user_text, user_text

    if not has_existing_output and user_text:
        match = CASE_ID_FINDER.search(user_text)
        if match and CASE_ID_PATTERN.fullmatch(match.group(0)):
            return match.group(0), user_text

    return None, user_text


def _chunk_text(text: str, size: int = 48) -> list[str]:
    if not text:
        return [""]
    return [text[i : i + size] for i in range(0, len(text), size)]


class AGUIInvestigationService:
    """Stateful AG-UI runtime maintaining investigated case outputs per ``threadId``."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        solver: SolverFn = solve_case,
        source_factory: SourceFactory | None = None,
        retry_policy: RetryPolicy | None = None,
        trace_path: Path | None = None,
    ) -> None:
        self.root = (root or Path.cwd()).resolve()
        self.contracts = Contracts(self.root / "contracts" / "schemas")
        self.solver = solver
        self._source_factory = source_factory
        self._retry_policy = retry_policy
        self.trace_path = (
            trace_path or (self.root / "traces" / "agui-trace.jsonl")
        ).resolve()
        self.thread_outputs: dict[str, dict[str, Any]] = {}

    @contextlib.asynccontextmanager
    async def _open_source(self) -> AsyncIterator[EvidenceSource]:
        if self._source_factory is not None:
            async with self._source_factory() as src:
                yield src
            return
        settings = Settings.load(self.root)
        async with connect_gateway(
            settings.mcp_endpoint, settings.team_api_key, self.contracts
        ) as src:
            yield src

    def _load_case_input(self, case_id: str) -> dict[str, Any]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"Invalid case_id {case_id!r}")
        input_path = (self.root / "inputs" / f"{case_id}.json").resolve()
        if input_path.parent != (self.root / "inputs").resolve() or not input_path.is_file():
            raise FileNotFoundError(f"Case input {case_id!r} not found in inputs/")
        return json.loads(input_path.read_text(encoding="utf-8"))

    async def stream_run(self, run_input: RunAgentInput) -> AsyncIterator[str]:
        encoder = EventEncoder()
        thread_id = run_input.thread_id
        run_id = run_input.run_id

        yield encoder.encode(
            RunStartedEvent(type=EventType.RUN_STARTED, thread_id=thread_id, run_id=run_id)
        )

        existing_output = self.thread_outputs.get(thread_id)
        target_case_id, user_text = _resolve_requested_case_id(
            run_input, has_existing_output=existing_output is not None
        )

        # Mode B: Follow-up chat on an already-investigated case in this thread
        if target_case_id is None:
            if existing_output is None:
                yield encoder.encode(
                    RunErrorEvent(
                        type=EventType.RUN_ERROR,
                        message=(
                            "Chưa có case nào được điều tra trong thread này; "
                            "hãy chọn case_id trước."
                        ),
                        code="NO_ACTIVE_CASE",
                    )
                )
                return
            try:
                reply = await answer_followup_question(user_text or "tóm tắt", existing_output)
            except Exception as exc:
                yield encoder.encode(
                    RunErrorEvent(
                        type=EventType.RUN_ERROR,
                        message=f"Chat error: {type(exc).__name__}: {exc}",
                        code=type(exc).__name__,
                    )
                )
                return

            msg_id = f"msg_{secrets.token_hex(8)}"
            yield encoder.encode(
                TextMessageStartEvent(
                    type=EventType.TEXT_MESSAGE_START,
                    message_id=msg_id,
                    role="assistant",
                )
            )
            for chunk in _chunk_text(reply):
                yield encoder.encode(
                    TextMessageContentEvent(
                        type=EventType.TEXT_MESSAGE_CONTENT,
                        message_id=msg_id,
                        delta=chunk,
                    )
                )
            yield encoder.encode(
                TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=msg_id)
            )
            yield encoder.encode(
                RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=thread_id, run_id=run_id)
            )
            return

        # Mode A: Live case investigation streaming STEP_*, TOOL_CALL_*, STATE_DELTA
        try:
            case_data = self._load_case_input(target_case_id)
        except Exception as exc:
            yield encoder.encode(
                RunErrorEvent(
                    type=EventType.RUN_ERROR,
                    message=f"{type(exc).__name__}: {exc}",
                    code=type(exc).__name__,
                )
            )
            return

        initial_snapshot = {
            "case_id": target_case_id,
            "status": "running",
            "timeline": [],
            "retry_events": [],
            "retries": 0,
            "output": None,
        }
        yield encoder.encode(
            StateSnapshotEvent(type=EventType.STATE_SNAPSHOT, snapshot=initial_snapshot)
        )

        queue: asyncio.Queue[Any] = asyncio.Queue()
        done_sentinel = object()

        def push(ev: Any) -> None:
            queue.put_nowait(ev)

        async def run_investigation() -> dict[str, Any]:
            async with self._open_source() as raw_source:
                attempt_errors = 0

                def on_attempt_err(tool: str, attempt: int, err_name: str) -> None:
                    nonlocal attempt_errors
                    attempt_errors += 1
                    push(
                        StateDeltaEvent(
                            type=EventType.STATE_DELTA,
                            delta=[
                                {
                                    "op": "add",
                                    "path": "/retry_events/-",
                                    "value": {
                                        "tool": tool,
                                        "attempt": attempt,
                                        "error": err_name,
                                    },
                                }
                            ],
                        )
                    )

                observed_source = RetryObservingSource(raw_source, on_attempt_err)
                resilient = ResilientGateway(observed_source, policy=self._retry_policy)
                obs_gateway = ObservingGateway(resilient, push)
                trace_writer = TraceWriter(self.trace_path, self.contracts)
                obs_trace = ObservingTrace(trace_writer, push)

                obs_trace.emit(
                    case_id=target_case_id,
                    event_type="case_received",
                    actor="coordinator",
                )
                try:
                    result = await self.solver(case_data, obs_gateway, obs_trace)  # type: ignore[arg-type]
                finally:
                    obs_gateway.forget_case(target_case_id)
                self.contracts.validate_output(result, f"agui/{target_case_id}")
                obs_trace.close_open_steps()
                obs_trace.emit(
                    case_id=target_case_id,
                    event_type="case_finalized",
                    actor="coordinator",
                )
                push(
                    StateDeltaEvent(
                        type=EventType.STATE_DELTA,
                        delta=[
                            {"op": "replace", "path": "/output", "value": result},
                            {"op": "replace", "path": "/status", "value": "done"},
                            {
                                "op": "replace",
                                "path": "/retries",
                                "value": resilient.stats.retries,
                            },
                        ],
                    )
                )
                return result

        async def worker() -> None:
            try:
                res = await run_investigation()
                queue.put_nowait(("ok", res))
            except BaseException as exc:
                queue.put_nowait(("err", exc))
            finally:
                queue.put_nowait(done_sentinel)

        task = asyncio.create_task(worker())
        outcome_kind: str | None = None
        outcome_payload: Any = None

        try:
            while True:
                item = await queue.get()
                if item is done_sentinel:
                    break
                if isinstance(item, tuple) and len(item) == 2 and item[0] in ("ok", "err"):
                    outcome_kind, outcome_payload = item
                else:
                    yield encoder.encode(item)
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

        if outcome_kind == "err" or outcome_kind is None:
            exc = outcome_payload
            err_msg = f"{type(exc).__name__}: {exc}" if exc is not None else "Unknown run error"
            err_code = type(exc).__name__ if exc is not None else "RunError"
            yield encoder.encode(
                RunErrorEvent(type=EventType.RUN_ERROR, message=err_msg, code=err_code)
            )
            return

        final_output: dict[str, Any] = outcome_payload
        self.thread_outputs[thread_id] = final_output

        summary_msg = _format_summary_message(final_output)
        msg_id = f"msg_{secrets.token_hex(8)}"
        yield encoder.encode(
            TextMessageStartEvent(
                type=EventType.TEXT_MESSAGE_START,
                message_id=msg_id,
                role=Role.ASSISTANT if hasattr(Role, "ASSISTANT") else "assistant",  # type: ignore[arg-type]
            )
        )
        for chunk in _chunk_text(summary_msg):
            yield encoder.encode(
                TextMessageContentEvent(
                    type=EventType.TEXT_MESSAGE_CONTENT,
                    message_id=msg_id,
                    delta=chunk,
                )
            )
        yield encoder.encode(
            TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=msg_id)
        )
        yield encoder.encode(
            RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=thread_id, run_id=run_id)
        )


async def _read_body(receive: Any) -> bytes:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def build_agui_asgi_app(service: AGUIInvestigationService) -> Any:
    """Create the ASGI application serving the 2-pane AG-UI web app and ``POST /agui`` SSE."""

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        path = scope.get("path", "/")
        method = scope.get("method", "GET")

        if method == "GET" and path == "/":
            raw = STATIC_HTML_PATH.read_bytes()
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/html; charset=utf-8"),
                        (b"content-length", str(len(raw)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": raw})
            return

        if method == "GET" and path == "/api/cases":
            inputs_dir = service.root / "inputs"
            case_ids = (
                sorted(
                    p.stem for p in inputs_dir.glob("*.json") if CASE_ID_PATTERN.fullmatch(p.stem)
                )
                if inputs_dir.is_dir()
                else []
            )
            raw = json.dumps({"case_ids": case_ids}).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(raw)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": raw})
            return

        if method == "POST" and path == "/agui":
            raw_body = await _read_body(receive)
            try:
                payload = json.loads(raw_body.decode("utf-8") or "{}")
                run_input = RunAgentInput.model_validate(payload)
            except Exception as exc:
                err = json.dumps({"error": str(exc)}).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 400,
                        "headers": [(b"content-type", b"application/json; charset=utf-8")],
                    }
                )
                await send({"type": "http.response.body", "body": err})
                return

            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", AGUI_MEDIA_TYPE.encode("ascii")),
                        (b"cache-control", b"no-cache"),
                        (b"connection", b"keep-alive"),
                    ],
                }
            )
            async for chunk in service.stream_run(run_input):
                await send(
                    {
                        "type": "http.response.body",
                        "body": chunk.encode("utf-8"),
                        "more_body": True,
                    }
                )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        not_found = b'{"error":"not_found"}'
        await send(
            {
                "type": "http.response.start",
                "status": 404,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": not_found})

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Day 24 AG-UI real-time web app")
    parser.add_argument("--root", default=".", help="Repository root")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8012)
    args = parser.parse_args()
    service = AGUIInvestigationService(Path(args.root).resolve())
    app = build_agui_asgi_app(service)
    print(f"AG-UI Real-Time Investigation App: http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
