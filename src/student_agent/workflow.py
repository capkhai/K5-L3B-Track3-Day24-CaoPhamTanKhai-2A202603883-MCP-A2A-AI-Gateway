"""Multi-agent complaint investigation workflow over the MCP Evidence Gateway.

Architecture:
- ``coordinator``: parses the complaint (via ``LLMGateway`` with deterministic rule fallback),
  dispatches domain tasks, and assembles the draft resolution without touching MCP tools.
- Specialist agents (each restricted to its own MCP tool allowlist):
  - ``order-agent``: ``get_order``, ``get_order_items``, ``get_seller``
  - ``payment-agent``: ``get_payments``
  - ``shipment-agent``: ``get_shipment``
  - ``refund-agent``: ``get_refunds``
  - ``policy-agent``: ``get_policy``
- ``verifier``: checks schema/entity/money/responsibility/evidence invariants without calling
  MCP tools, downgrading to ``insufficient_evidence`` / ``needs_investigation`` on violation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import FALLBACK_CONFIDENCE, insufficient_evidence_output
from .llm_gateway import LLMGateway, build_llm_gateway_from_env, json_object_validator
from .resilience import ResilientGateway, ToolOutcome
from .trace import TraceWriter

VALID_INTENTS = frozenset(
    {"refund_status", "canceled_charge", "unavailable", "payment", "delivery", "general"}
)

AGENT_ALLOWED_TOOLS: dict[str, frozenset[str]] = {
    "coordinator": frozenset(),
    "order-agent": frozenset({"get_order", "get_order_items", "get_seller"}),
    "payment-agent": frozenset({"get_payments"}),
    "shipment-agent": frozenset({"get_shipment"}),
    "refund-agent": frozenset({"get_refunds"}),
    "policy-agent": frozenset({"get_policy"}),
    "verifier": frozenset(),
}

_LLM_GATEWAY: LLMGateway | None = None


def _get_llm_gateway() -> LLMGateway:
    global _LLM_GATEWAY
    if _LLM_GATEWAY is None:
        _LLM_GATEWAY = build_llm_gateway_from_env()
    return _LLM_GATEWAY


def _parse_timestamp(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    return datetime.fromisoformat(cleaned)


def classify_intent_by_rules(message: str) -> str:
    """Deterministic keyword classifier used directly or as LLM fallback."""
    lower = message.lower()
    if "unavailable" in lower or "out of stock" in lower:
        return "unavailable"
    if "canceled" in lower or "cancelled" in lower:
        if "haven't received my refund" in lower or "where is the refund" in lower:
            return "refund_status"
        return "canceled_charge"
    if any(
        phrase in lower
        for phrase in (
            "haven't received my refund",
            "where is the refund",
            "refund pending",
            "refund failed",
        )
    ):
        return "refund_status"
    if any(
        phrase in lower
        for phrase in (
            "charged twice",
            "same charge twice",
            "double charge",
            "more than one charge",
            "several payments",
            "charged more than",
            "amount taken",
            "does not match what i bought",
            "wrong with the payment",
        )
    ):
        return "payment"
    if any(
        phrase in lower
        for phrase in (
            "after the promised date",
            "days late",
            "week late",
            "arrived late",
            "never received",
        )
    ):
        return "delivery"
    return "general"


async def _classify_complaint_intent(case: dict[str, Any]) -> str:
    """Classify customer complaint intent via LLMGateway with mandatory rule fallback."""
    message = str(case.get("customer_message") or "")
    llm = _get_llm_gateway()
    base_validator = json_object_validator("intent")

    def validate_intent(text: str) -> dict[str, Any]:
        parsed = base_validator(text)
        if parsed.get("intent") not in VALID_INTENTS:
            raise ValueError(f"unsupported intent: {parsed.get('intent')!r}")
        return parsed

    result = await llm.complete(
        system=(
            "Classify the e-commerce complaint message into one JSON object "
            '{"intent": "<refund_status|canceled_charge|unavailable|payment|delivery|general>"}.'
        ),
        prompt=message,
        validate=validate_intent,
        fallback=lambda: {"intent": classify_intent_by_rules(message)},
    )
    return str(result.parsed["intent"])


@dataclass
class CaseLedger:
    """Per-case evidence and trace helper; never shared across cases."""

    case_id: str
    gateway: ResilientGateway
    trace: TraceWriter
    consumed_refs: list[str] = field(default_factory=list)
    evidence_by_ref: dict[str, dict[str, Any]] = field(default_factory=dict)
    known_order_ids: set[str] = field(default_factory=set)
    known_item_ids: set[str] = field(default_factory=set)
    known_seller_ids: set[str] = field(default_factory=set)
    known_payment_refs: set[str] = field(default_factory=set)
    known_shipment_ids: set[str] = field(default_factory=set)

    def assign(self, target: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def handoff(self, actor: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
        )

    def policy_decided(self, decision_code: str, evidence_ref: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=[evidence_ref],
        )

    def _record_evidence(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> None:
        ref = evidence["evidence_ref"]
        self.evidence_by_ref[ref] = evidence
        if ref not in self.consumed_refs:
            self.consumed_refs.append(ref)
        self.trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        data = evidence.get("data") or {}
        if data.get("found", True) is not False:
            if isinstance(data.get("order_id"), str) and tool_name == "get_order":
                self.known_order_ids.add(data["order_id"])
            for item in data.get("items") or []:
                if isinstance(item.get("item_id"), str):
                    self.known_item_ids.add(item["item_id"])
                if isinstance(item.get("seller_id"), str):
                    self.known_seller_ids.add(item["seller_id"])
            if isinstance(data.get("seller_id"), str) and tool_name == "get_seller":
                self.known_seller_ids.add(data["seller_id"])
            for pay in data.get("payments") or []:
                if isinstance(pay.get("payment_reference"), str):
                    self.known_payment_refs.add(pay["payment_reference"])
            for ref_row in data.get("refunds") or []:
                if isinstance(ref_row.get("payment_reference"), str):
                    self.known_payment_refs.add(ref_row["payment_reference"])
            if isinstance(data.get("shipment_id"), str):
                self.known_shipment_ids.add(data["shipment_id"])

    def _check_permission(self, actor: str, tool_name: str) -> None:
        allowed = AGENT_ALLOWED_TOOLS.get(actor, frozenset())
        if tool_name not in allowed:
            raise PermissionError(f"Actor {actor!r} is not allowed to call MCP tool {tool_name!r}")

    async def call_tool(self, actor: str, tool_name: str, **arguments: str) -> dict[str, Any]:
        self._check_permission(actor, tool_name)
        evidence = await self.gateway.call(tool_name, case_id=self.case_id, **arguments)
        self._record_evidence(actor, tool_name, evidence)
        return evidence

    async def try_call_tool(self, actor: str, tool_name: str, **arguments: str) -> ToolOutcome:
        self._check_permission(actor, tool_name)
        outcome = await self.gateway.try_call(tool_name, case_id=self.case_id, **arguments)
        if outcome.ok and outcome.evidence is not None:
            self._record_evidence(actor, tool_name, outcome.evidence)
        return outcome


# --- Specialist Agents -------------------------------------------------------------------


async def _run_order_lookup(ledger: CaseLedger, order_id: str) -> dict[str, Any]:
    ledger.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await ledger.call_tool("order-agent", "get_order", order_id=order_id)
    found = order_ev["data"].get("found", True) is not False
    ledger.handoff("order-agent", "ORDER_FOUND" if found else "ORDER_NOT_FOUND")
    return order_ev


async def _run_order_items_lookup(
    ledger: CaseLedger, order_id: str, *, fetch_seller_if_present: bool = False
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ledger.assign("order-agent", "LOOKUP_ORDER_ITEMS")
    items_ev = await ledger.call_tool("order-agent", "get_order_items", order_id=order_id)
    items: list[dict[str, Any]] = list(items_ev["data"].get("items") or [])
    seller_evs: list[dict[str, Any]] = []
    if fetch_seller_if_present and items:
        seen_sellers: list[str] = list(
            dict.fromkeys(i["seller_id"] for i in items if i.get("seller_id"))
        )
        for seller_id in seen_sellers:
            outcome = await ledger.try_call_tool("order-agent", "get_seller", seller_id=seller_id)
            if outcome.ok and outcome.evidence is not None:
                seller_evs.append(outcome.evidence)
    ledger.handoff("order-agent", "ITEMS_FOUND" if items else "ITEMS_EMPTY")
    return items_ev, seller_evs


async def _run_payment_agent(ledger: CaseLedger, order_id: str) -> dict[str, Any]:
    ledger.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await ledger.call_tool("payment-agent", "get_payments", order_id=order_id)
    payments = pay_ev["data"].get("payments") or []
    ledger.handoff("payment-agent", "PAYMENTS_FOUND" if payments else "NO_PAYMENTS")
    return pay_ev


async def _run_refund_agent(ledger: CaseLedger, order_id: str) -> dict[str, Any]:
    ledger.assign("refund-agent", "CHECK_REFUNDS")
    refund_ev = await ledger.call_tool("refund-agent", "get_refunds", order_id=order_id)
    refunds = refund_ev["data"].get("refunds") or []
    ledger.handoff("refund-agent", "REFUNDS_FOUND" if refunds else "NO_REFUNDS")
    return refund_ev


async def _run_shipment_agent(ledger: CaseLedger, order_id: str) -> dict[str, Any]:
    ledger.assign("shipment-agent", "CHECK_SHIPMENT")
    ship_ev = await ledger.call_tool("shipment-agent", "get_shipment", order_id=order_id)
    found = ship_ev["data"].get("found", True) is not False
    ledger.handoff("shipment-agent", "SHIPMENT_FOUND" if found else "SHIPMENT_NOT_FOUND")
    return ship_ev


async def _run_policy_agent(
    ledger: CaseLedger, topic: str, assign_code: str, policy_code: str
) -> dict[str, Any]:
    ledger.assign("policy-agent", assign_code)
    policy_ev = await ledger.call_tool("policy-agent", "get_policy", topic=topic)
    ledger.policy_decided(policy_code, policy_ev["evidence_ref"])
    ledger.handoff("policy-agent", "POLICY_APPLIED")
    return policy_ev


# --- Output Construction & Verifier ------------------------------------------------------


def _build_output(
    *,
    case_id: str,
    primary_issue: str,
    case_status: str,
    confidence: float,
    order_ids: list[str] | None = None,
    item_ids: list[str] | None = None,
    seller_ids: list[str] | None = None,
    payment_references: list[str] | None = None,
    shipment_ids: list[str] | None = None,
    cause_code: str,
    responsible_parties: list[dict[str, Any]],
    evidence_refs: list[str],
    data_conflicts: list[dict[str, Any]] | None = None,
    refund_lines: list[dict[str, Any]] | None = None,
    resolution_actions: list[str],
) -> dict[str, Any]:
    lines = list(refund_lines or [])
    total_refund = round(sum(float(line["amount_brl"]) for line in lines), 2)
    unique_refs = list(dict.fromkeys(evidence_refs))[:30]
    unique_actions = list(dict.fromkeys(resolution_actions))[:8]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": round(confidence, 4),
        },
        "affected_entities": {
            "order_ids": list(dict.fromkeys(order_ids or [])),
            "item_ids": list(dict.fromkeys(item_ids or [])),
            "seller_ids": list(dict.fromkeys(seller_ids or [])),
            "payment_references": list(dict.fromkeys(payment_references or [])),
            "shipment_ids": list(dict.fromkeys(shipment_ids or [])),
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
            "responsible_parties": responsible_parties,
        },
        "evidence_refs": unique_refs,
        "data_conflicts": list(data_conflicts or []),
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": total_refund,
            "refund_lines": lines,
        },
        "resolution_actions": unique_actions,
    }


def _verify_output(ledger: CaseLedger, draft: dict[str, Any]) -> dict[str, Any]:
    """Verifier agent: checks invariants without calling MCP tools; downgrades on violation."""
    ledger.assign("verifier", "VERIFY_OUTPUT")
    reasons: list[str] = []

    assessment = draft.get("assessment") or {}
    primary_issue = assessment.get("primary_issue")
    case_status = assessment.get("case_status")
    confidence = assessment.get("confidence")

    if not isinstance(confidence, int | float) or not (0.0 <= float(confidence) <= 1.0):
        reasons.append("CONFIDENCE_OUT_OF_RANGE")
    if primary_issue == "insufficient_evidence" and float(confidence or 0.0) > 0.4:
        reasons.append("INSUFFICIENT_EVIDENCE_HIGH_CONFIDENCE")

    cited_refs = draft.get("evidence_refs") or []
    if not cited_refs or any(ref not in ledger.evidence_by_ref for ref in cited_refs):
        reasons.append("UNVERIFIED_EVIDENCE_REF")
    if len(cited_refs) != len(set(cited_refs)):
        reasons.append("DUPLICATE_EVIDENCE_REF")

    fin = draft.get("financial_resolution") or {}
    rec_refund = round(float(fin.get("recommended_refund_brl", 0.0)), 2)
    refund_lines = fin.get("refund_lines") or []
    lines_sum = round(sum(float(line.get("amount_brl", 0.0)) for line in refund_lines), 2)
    if rec_refund < 0 or abs(rec_refund - lines_sum) > 0.009:
        reasons.append("REFUND_TOTAL_MISMATCH")

    actions = draft.get("resolution_actions") or []
    if len(actions) != len(set(actions)):
        reasons.append("DUPLICATE_ACTIONS")
    if case_status == "no_action" and (rec_refund > 0 or refund_lines):
        reasons.append("NO_ACTION_WITH_REFUND")
    if primary_issue == "insufficient_evidence" and (rec_refund > 0 or refund_lines):
        reasons.append("INSUFFICIENT_EVIDENCE_WITH_REFUND")
    if rec_refund > 0 and case_status != "action_required":
        reasons.append("REFUND_WITHOUT_ACTION_STATUS")
    if case_status == "action_required" and not actions:
        reasons.append("ACTION_REQUIRED_EMPTY_ACTIONS")

    entities = draft.get("affected_entities") or {}
    if not set(entities.get("order_ids") or []).issubset(ledger.known_order_ids):
        reasons.append("OUT_OF_SCOPE_ORDER_ID")
    if not set(entities.get("item_ids") or []).issubset(ledger.known_item_ids):
        reasons.append("OUT_OF_SCOPE_ITEM_ID")
    if not set(entities.get("seller_ids") or []).issubset(ledger.known_seller_ids):
        reasons.append("OUT_OF_SCOPE_SELLER_ID")
    if not set(entities.get("payment_references") or []).issubset(ledger.known_payment_refs):
        reasons.append("OUT_OF_SCOPE_PAYMENT_REF")
    if not set(entities.get("shipment_ids") or []).issubset(ledger.known_shipment_ids):
        reasons.append("OUT_OF_SCOPE_SHIPMENT_ID")

    parties = (draft.get("root_cause_analysis") or {}).get("responsible_parties") or []
    seller_ids_set = set(entities.get("seller_ids") or [])
    for party in parties:
        if party.get("party_type") == "seller" and party.get("party_id") not in seller_ids_set:
            reasons.append("SELLER_PARTY_MISMATCH")
    if primary_issue == "late_delivery_seller" and not any(
        p.get("party_type") == "seller" for p in parties
    ):
        reasons.append("MISSING_SELLER_RESPONSIBILITY")
    if primary_issue == "late_delivery_logistics" and not any(
        p.get("party_type") == "logistics_provider" for p in parties
    ):
        reasons.append("MISSING_LOGISTICS_RESPONSIBILITY")

    if reasons:
        reason_code = f"DOWNGRADED_{reasons[0]}"[:80]
        safe_refs = [r for r in ledger.consumed_refs if r in ledger.evidence_by_ref]
        downgraded = insufficient_evidence_output(
            ledger.case_id, reason=reason_code, evidence_refs=safe_refs
        )
        ledger.trace.emit(
            case_id=ledger.case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code=reason_code,
            evidence_refs=downgraded["evidence_refs"],
        )
        return downgraded

    ledger.trace.emit(
        case_id=ledger.case_id,
        event_type="verification_completed",
        actor="verifier",
        decision_code="PASS",
        evidence_refs=draft["evidence_refs"],
    )
    return draft


# --- Domain Resolution Helpers -----------------------------------------------------------


async def _resolve_unavailable_order(
    ledger: CaseLedger, order_id: str, order_ev: dict[str, Any]
) -> dict[str, Any]:
    items_ev, seller_evs = await _run_order_items_lookup(
        ledger, order_id, fetch_seller_if_present=True
    )
    pay_ev = await _run_payment_agent(ledger, order_id)
    policy_ev = await _run_policy_agent(
        ledger, "refund", "CHECK_REFUND_POLICY", "APPLY_UNAVAILABLE_ORDER_FULL_REFUND"
    )

    items = items_ev["data"].get("items") or []
    item_ids = [i["item_id"] for i in items if i.get("item_id")]
    seller_ids = [i["seller_id"] for i in items if i.get("seller_id")]
    payments = [p for p in (pay_ev["data"].get("payments") or []) if p.get("status") == "captured"]
    pay_refs = [p["payment_reference"] for p in payments if p.get("payment_reference")]
    captured_total = round(sum(float(p["payment_value"]) for p in payments), 2)

    if seller_ids:
        parties = [{"party_type": "seller", "party_id": sid} for sid in dict.fromkeys(seller_ids)]
    else:
        parties = [{"party_type": "platform", "party_id": None}]

    refs = [
        order_ev["evidence_ref"],
        items_ev["evidence_ref"],
        *(ev["evidence_ref"] for ev in seller_evs),
        pay_ev["evidence_ref"],
        policy_ev["evidence_ref"],
    ]
    refund_lines = (
        [
            {
                "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                "amount_brl": captured_total,
                "entity_id": order_id,
            }
        ]
        if captured_total > 0
        else []
    )
    return _build_output(
        case_id=ledger.case_id,
        primary_issue="unavailable_order_paid",
        case_status="action_required" if captured_total > 0 else "needs_investigation",
        confidence=0.95 if captured_total > 0 else FALLBACK_CONFIDENCE,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        payment_references=pay_refs,
        cause_code="ITEM_UNAVAILABLE_AFTER_PAYMENT",
        responsible_parties=parties,
        evidence_refs=refs,
        refund_lines=refund_lines,
        resolution_actions=["ISSUE_FULL_ORDER_REFUND"],
    )


async def _resolve_canceled_order(
    ledger: CaseLedger, order_id: str, order_ev: dict[str, Any], intent: str
) -> dict[str, Any]:
    if intent == "refund_status":
        refund_ev = await _run_refund_agent(ledger, order_id)
        refunds = refund_ev["data"].get("refunds") or []
        if refunds:
            policy_ev = await _run_policy_agent(
                ledger,
                "refund_sla",
                "CHECK_REFUND_SLA_POLICY",
                "APPLY_FAILED_REFUND_REISSUE"
                if any(r.get("status") == "failed" for r in refunds)
                else "APPLY_REFUND_PENDING_WITHIN_SLA",
            )
            pay_refs = [
                r["payment_reference"]
                for r in refunds
                if isinstance(r.get("payment_reference"), str)
            ]
            failed = [r for r in refunds if r.get("status") == "failed"]
            refs = [order_ev["evidence_ref"], refund_ev["evidence_ref"], policy_ev["evidence_ref"]]
            if failed:
                refund_lines = [
                    {
                        "reason_code": "REISSUE_FAILED_REFUND",
                        "amount_brl": round(float(r["amount"]), 2),
                        "entity_id": r["refund_id"],
                    }
                    for r in failed
                ]
                return _build_output(
                    case_id=ledger.case_id,
                    primary_issue="refund_failed",
                    case_status="action_required",
                    confidence=0.95,
                    order_ids=[order_id],
                    payment_references=pay_refs,
                    cause_code="REFUND_EXECUTION_FAILED_AT_PROVIDER",
                    responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                    evidence_refs=refs,
                    refund_lines=refund_lines,
                    resolution_actions=["REISSUE_FAILED_REFUND"],
                )
            return _build_output(
                case_id=ledger.case_id,
                primary_issue="refund_pending",
                case_status="no_action",
                confidence=0.95,
                order_ids=[order_id],
                payment_references=pay_refs,
                cause_code="REFUND_PENDING_WITHIN_SLA",
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                evidence_refs=refs,
                refund_lines=[],
                resolution_actions=["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"],
            )

    pay_ev = await _run_payment_agent(ledger, order_id)
    policy_ev = await _run_policy_agent(
        ledger, "refund", "CHECK_REFUND_POLICY", "APPLY_CANCELED_ORDER_FULL_REFUND"
    )
    payments = [p for p in (pay_ev["data"].get("payments") or []) if p.get("status") == "captured"]
    pay_refs = [p["payment_reference"] for p in payments if p.get("payment_reference")]
    captured_total = round(sum(float(p["payment_value"]) for p in payments), 2)
    refund_lines = (
        [
            {
                "reason_code": "CANCELED_ORDER_FULL_REFUND",
                "amount_brl": captured_total,
                "entity_id": order_id,
            }
        ]
        if captured_total > 0
        else []
    )
    return _build_output(
        case_id=ledger.case_id,
        primary_issue="canceled_order_paid",
        case_status="action_required" if captured_total > 0 else "needs_investigation",
        confidence=0.95 if captured_total > 0 else FALLBACK_CONFIDENCE,
        order_ids=[order_id],
        payment_references=pay_refs,
        cause_code="CANCELED_ORDER_CHARGED_WITHOUT_REFUND",
        responsible_parties=[{"party_type": "platform", "party_id": None}],
        evidence_refs=[
            order_ev["evidence_ref"],
            pay_ev["evidence_ref"],
            policy_ev["evidence_ref"],
        ],
        refund_lines=refund_lines,
        resolution_actions=["ISSUE_FULL_ORDER_REFUND"],
    )


async def _resolve_payment_complaint(
    ledger: CaseLedger, order_id: str, order_ev: dict[str, Any]
) -> dict[str, Any] | None:
    items_ev, _ = await _run_order_items_lookup(ledger, order_id)
    pay_ev = await _run_payment_agent(ledger, order_id)

    items = items_ev["data"].get("items") or []
    item_ids = [i["item_id"] for i in items if i.get("item_id")]
    seller_ids = [i["seller_id"] for i in items if i.get("seller_id")]
    items_total = round(sum(float(i["price"]) + float(i["freight_value"]) for i in items), 2)

    payments = [p for p in (pay_ev["data"].get("payments") or []) if p.get("status") == "captured"]
    pay_refs = [p["payment_reference"] for p in payments if p.get("payment_reference")]
    captured_total = round(sum(float(p["payment_value"]) for p in payments), 2)

    seen_auth_amount: set[tuple[str | None, float]] = set()
    duplicates: list[dict[str, Any]] = []
    for payment in payments:
        sig = (payment.get("authorization_id"), round(float(payment["payment_value"]), 2))
        if sig in seen_auth_amount:
            duplicates.append(payment)
        else:
            seen_auth_amount.add(sig)

    if duplicates:
        policy_ev = await _run_policy_agent(
            ledger, "payments", "CHECK_PAYMENTS_POLICY", "APPLY_DUPLICATE_CAPTURE_REFUND"
        )
        refs = [
            order_ev["evidence_ref"],
            items_ev["evidence_ref"],
            pay_ev["evidence_ref"],
            policy_ev["evidence_ref"],
        ]
        refund_lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE_REFUND",
                "amount_brl": round(float(dup["payment_value"]), 2),
                "entity_id": dup["payment_reference"],
            }
            for dup in duplicates
        ]
        return _build_output(
            case_id=ledger.case_id,
            primary_issue="duplicate_charge",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=pay_refs,
            cause_code="DUPLICATE_AUTHORIZATION_CAPTURE",
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=refs,
            refund_lines=refund_lines,
            resolution_actions=["REFUND_DUPLICATE_CAPTURE"],
        )

    if captured_total > items_total + 0.009:
        policy_ev = await _run_policy_agent(
            ledger, "payments", "CHECK_PAYMENTS_POLICY", "APPLY_OVERCHARGE_DIFFERENCE_REFUND"
        )
        diff = round(captured_total - items_total, 2)
        target_entity = pay_refs[0] if len(pay_refs) == 1 else order_id
        refs = [
            order_ev["evidence_ref"],
            items_ev["evidence_ref"],
            pay_ev["evidence_ref"],
            policy_ev["evidence_ref"],
        ]
        return _build_output(
            case_id=ledger.case_id,
            primary_issue="payment_mismatch",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=pay_refs,
            cause_code="CAPTURED_AMOUNT_EXCEEDS_ORDER_TOTAL",
            responsible_parties=[{"party_type": "platform", "party_id": None}],
            evidence_refs=refs,
            refund_lines=[
                {
                    "reason_code": "OVERCHARGE_DIFFERENCE_REFUND",
                    "amount_brl": diff,
                    "entity_id": target_entity,
                }
            ],
            resolution_actions=["REFUND_OVERCHARGE_DIFFERENCE"],
        )

    if len(payments) >= 2 and abs(captured_total - items_total) <= 0.01:
        policy_ev = await _run_policy_agent(
            ledger, "payments", "CHECK_PAYMENTS_POLICY", "CONFIRM_VALID_SPLIT_PAYMENT"
        )
        refs = [
            order_ev["evidence_ref"],
            items_ev["evidence_ref"],
            pay_ev["evidence_ref"],
            policy_ev["evidence_ref"],
        ]
        return _build_output(
            case_id=ledger.case_id,
            primary_issue="valid_split_payment",
            case_status="no_action",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=pay_refs,
            cause_code="VALID_MULTI_INSTRUMENT_SPLIT_PAYMENT",
            responsible_parties=[
                {"party_type": "customer", "party_id": order_ev["data"].get("customer_id")}
            ],
            evidence_refs=refs,
            refund_lines=[],
            resolution_actions=["EXPLAIN_SPLIT_PAYMENT_BREAKDOWN"],
        )

    return None


async def _resolve_delivery_complaint(
    ledger: CaseLedger, order_id: str, order_ev: dict[str, Any]
) -> dict[str, Any]:
    ship_ev = await _run_shipment_agent(ledger, order_id)
    ship_data = ship_ev["data"]
    order_data = order_ev["data"]

    if ship_data.get("found", True) is False:
        return insufficient_evidence_output(
            ledger.case_id,
            reason="SHIPMENT_NOT_FOUND",
            evidence_refs=[order_ev["evidence_ref"], ship_ev["evidence_ref"]],
        )

    shipment_ids = [ship_data["shipment_id"]] if ship_data.get("shipment_id") else []
    refs = [order_ev["evidence_ref"], ship_ev["evidence_ref"]]
    data_conflicts: list[dict[str, Any]] = []

    order_del = order_data.get("order_delivered_customer_date")
    ship_del = ship_data.get("delivered_at")
    if order_del != ship_del:
        ledger.assign("policy-agent", "RESOLVE_DATA_SOURCE_CONFLICT")
        ds_outcome = await ledger.try_call_tool(
            "policy-agent", "get_policy", topic="data_sources"
        )
        if ds_outcome.ok and ds_outcome.evidence is not None:
            ds_ref = ds_outcome.evidence["evidence_ref"]
            ledger.policy_decided("SELECT_SHIPMENT_DELIVERY_DATE", ds_ref)
            ledger.handoff("policy-agent", "CONFLICT_RESOLVED")
            refs.append(ds_ref)
            data_conflicts.append(
                {
                    "field": "delivery_date",
                    "sources": ["order", "shipment"],
                    "selected_source": "shipment",
                    "resolution_code": "SHIPMENT_AUTHORITATIVE_PER_POLICY",
                }
            )
        else:
            ledger.handoff("policy-agent", "CONFLICT_POLICY_UNAVAILABLE")
            return _build_output(
                case_id=ledger.case_id,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=FALLBACK_CONFIDENCE,
                order_ids=[order_id],
                shipment_ids=shipment_ids,
                cause_code="UNRESOLVED_DELIVERY_DATE_CONFLICT",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                evidence_refs=refs,
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
            )

    delivered_raw = ship_del or order_del
    estimated_raw = (
        ship_data.get("estimated_delivery_date") or order_data.get("order_estimated_delivery_date")
    )
    if not delivered_raw or not estimated_raw:
        return insufficient_evidence_output(
            ledger.case_id, reason="MISSING_DELIVERY_TIMESTAMPS", evidence_refs=refs
        )

    delivered_day = _parse_timestamp(delivered_raw).date()
    estimated_day = _parse_timestamp(estimated_raw).date()

    if delivered_day <= estimated_day:
        policy_ev = await _run_policy_agent(
            ledger, "late_delivery", "CHECK_LATE_DELIVERY_POLICY", "CONFIRM_ON_TIME_DELIVERY"
        )
        refs.append(policy_ev["evidence_ref"])
        return _build_output(
            case_id=ledger.case_id,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.92 if data_conflicts else 0.95,
            order_ids=[order_id],
            shipment_ids=shipment_ids,
            cause_code="DELIVERED_ON_OR_BEFORE_ESTIMATED_DATE",
            responsible_parties=[
                {"party_type": "customer", "party_id": order_data.get("customer_id")}
            ],
            evidence_refs=refs,
            data_conflicts=data_conflicts,
            refund_lines=[],
            resolution_actions=["REJECT_UNSUPPORTED_DELIVERY_CLAIM"],
        )

    items_ev, _ = await _run_order_items_lookup(ledger, order_id)
    refs.append(items_ev["evidence_ref"])
    items = items_ev["data"].get("items") or []
    if not items or not ship_data.get("handed_to_carrier_at"):
        return insufficient_evidence_output(
            ledger.case_id, reason="MISSING_HANDOFF_OR_ITEM_LIMITS", evidence_refs=refs
        )

    item_ids = [i["item_id"] for i in items if i.get("item_id")]
    seller_ids = list(dict.fromkeys(i["seller_id"] for i in items if i.get("seller_id")))
    freight_total = round(sum(float(i["freight_value"]) for i in items), 2)
    latest_limit = max(_parse_timestamp(i["shipping_limit_date"]) for i in items)
    handed_at = _parse_timestamp(ship_data["handed_to_carrier_at"])

    if handed_at > latest_limit:
        policy_ev = await _run_policy_agent(
            ledger,
            "late_delivery",
            "CHECK_LATE_DELIVERY_POLICY",
            "APPLY_LATE_DELIVERY_SELLER_FAULT",
        )
        refs.append(policy_ev["evidence_ref"])
        late_sellers = list(
            dict.fromkeys(
                i["seller_id"]
                for i in items
                if i.get("seller_id") and _parse_timestamp(i["shipping_limit_date"]) < handed_at
            )
        ) or seller_ids
        return _build_output(
            case_id=ledger.case_id,
            primary_issue="late_delivery_seller",
            case_status="action_required",
            confidence=0.92 if data_conflicts else 0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            shipment_ids=shipment_ids,
            cause_code="SELLER_LATE_HANDOFF_TO_CARRIER",
            responsible_parties=[
                {"party_type": "seller", "party_id": sid} for sid in late_sellers
            ],
            evidence_refs=refs,
            data_conflicts=data_conflicts,
            refund_lines=[
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_COMPENSATION",
                    "amount_brl": freight_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["REFUND_SHIPPING_FREIGHT"],
        )

    policy_ev = await _run_policy_agent(
        ledger,
        "late_delivery",
        "CHECK_LATE_DELIVERY_POLICY",
        "APPLY_LATE_DELIVERY_LOGISTICS_FAULT",
    )
    refs.append(policy_ev["evidence_ref"])
    return _build_output(
        case_id=ledger.case_id,
        primary_issue="late_delivery_logistics",
        case_status="action_required",
        confidence=0.92 if data_conflicts else 0.95,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        shipment_ids=shipment_ids,
        cause_code="CARRIER_DELAY_AFTER_ON_TIME_HANDOFF",
        responsible_parties=[
            {"party_type": "logistics_provider", "party_id": ship_data.get("carrier_id")}
        ],
        evidence_refs=refs,
        data_conflicts=data_conflicts,
        refund_lines=[
            {
                "reason_code": "LATE_DELIVERY_FREIGHT_COMPENSATION",
                "amount_brl": freight_total,
                "entity_id": order_id,
            }
        ],
        resolution_actions=["REFUND_SHIPPING_FREIGHT"],
    )


# --- Public Entrypoint -------------------------------------------------------------------


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Investigate one customer complaint case using domain-scoped specialist agents."""
    case_id = case["case_id"]
    ledger = CaseLedger(case_id=case_id, gateway=gateway, trace=trace)

    referenced_orders = case.get("referenced_order_ids") or []
    if not referenced_orders:
        draft = insufficient_evidence_output(case_id, reason="MISSING_ORDER_REFERENCE")
        ledger.assign("verifier", "VERIFY_OUTPUT")
        trace.emit(
            case_id=case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code="PASS_NO_ORDER_REF",
        )
        return draft

    order_id = str(referenced_orders[0])
    intent = await _classify_complaint_intent(case)

    order_ev = await _run_order_lookup(ledger, order_id)
    order_data = order_ev["data"]
    if order_data.get("found", True) is False:
        draft = insufficient_evidence_output(
            case_id,
            reason="ORDER_NOT_FOUND",
            evidence_refs=[order_ev["evidence_ref"]],
        )
        return _verify_output(ledger, draft)

    order_status = order_data.get("order_status")
    if order_status == "unavailable":
        draft = await _resolve_unavailable_order(ledger, order_id, order_ev)
    elif order_status == "canceled":
        draft = await _resolve_canceled_order(ledger, order_id, order_ev, intent)
    elif intent == "payment":
        payment_draft = await _resolve_payment_complaint(ledger, order_id, order_ev)
        if payment_draft is not None:
            draft = payment_draft
        else:
            draft = await _resolve_delivery_complaint(ledger, order_id, order_ev)
    else:
        draft = await _resolve_delivery_complaint(ledger, order_id, order_ev)

    return _verify_output(ledger, draft)
