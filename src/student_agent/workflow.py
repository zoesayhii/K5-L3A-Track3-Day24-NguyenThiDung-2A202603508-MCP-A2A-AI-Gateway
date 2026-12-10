"""L3A multi-agent workflow: coordinator, specialist agents and a verifier.

Every fact used for a conclusion comes from the MCP Evidence Gateway. The customer message is
only used to decide which specialists to ask (intent routing); it is never trusted as data.

Actors and the tools each one may call:

- coordinator   : no tool; reads the complaint, assigns tasks, merges handoffs into the output
- order-agent   : get_order, get_order_items
- payment-agent : get_payments
- shipment-agent: get_shipment
- refund-agent  : get_refunds
- policy-agent  : get_policy
- verifier      : no tool; checks invariants and downgrades the conclusion if one fails
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

# --------------------------------------------------------------------------- constants

CONF_HIGH = 0.95  # rule applied on complete, consistent evidence
CONF_CONFLICT = 0.85  # conclusion depends on resolving a source conflict
CONF_INSUFFICIENT = 0.3  # order missing at the source: we cannot conclude anything
CONF_DEGRADED = 0.2  # a specialist could not get its evidence (gateway failure)
MONEY_EPS = 0.005

PAYMENT_INTENT = re.compile(r"charg|payment|amount|paid .*more|double", re.IGNORECASE)
DELIVERY_INTENT = re.compile(
    r"late|promised date|never received|arrived|package|deliver", re.IGNORECASE
)

ISSUE_POLICY_TOPIC = {
    "canceled_order_paid": "refund",
    "unavailable_order_paid": "refund",
    "late_delivery_seller": "late_delivery",
    "late_delivery_logistics": "late_delivery",
    "unsupported_claim_delivery": "late_delivery",
    "valid_split_payment": "payments",
    "payment_mismatch": "payments",
    "duplicate_charge": "payments",
    "unsupported_claim_payment": "payments",
    "refund_pending": "refund_sla",
    "refund_failed": "refund_sla",
}
# The policy key that must exist for the rule we apply (policy-agent checks it).
ISSUE_POLICY_KEY = {
    "canceled_order_paid": "canceled_or_unavailable_after_payment",
    "unavailable_order_paid": "canceled_or_unavailable_after_payment",
    "late_delivery_seller": "responsibility",
    "late_delivery_logistics": "responsibility",
    "unsupported_claim_delivery": "definition",
    "valid_split_payment": "split_payment",
    "payment_mismatch": "overcharge",
    "duplicate_charge": "duplicate_capture",
    "unsupported_claim_payment": "split_payment",
    "refund_pending": "pending_within_sla",
    "refund_failed": "failed_refund",
}


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


def _day(value: str | None) -> date | None:
    parsed = _ts(value)
    return parsed.date() if parsed else None


def _money(value: float) -> float:
    return round(value + 0.0, 2)


# --------------------------------------------------------------------------- case context


@dataclass
class Finding:
    """What the specialists established; the coordinator turns it into an output."""

    issue: str  # one of the 11 primary issues
    status: str
    confidence: float
    causes: list[str]
    parties: list[dict[str, Any]] = field(default_factory=list)
    refund_lines: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    cited: list[str] = field(default_factory=list)  # evidence refs supporting the finding
    entities: dict[str, list[str]] = field(default_factory=dict)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    policy_issue: str | None = None  # key in ISSUE_POLICY_TOPIC


class CaseContext:
    """Per-case message envelope: trace helpers and the evidence each agent consumed."""

    def __init__(self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter):
        self.case = case
        self.cid: str = case["case_id"]
        self.gateway = gateway
        self.trace = trace
        self.consumed: set[str] = set()  # refs received from the gateway in THIS case
        self.failed_tools: list[str] = []

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code,
                        evidence_refs=refs or None)

    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any] | None:
        """Call one tool for ``agent``; None when the gateway gave up (agent then degrades)."""
        outcome = await self.gateway.try_call(tool, case_id=self.cid, **args)
        if not outcome.ok or outcome.evidence is None:
            self.failed_tools.append(tool)
            self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                            target="coordinator",
                            decision_code=f"TOOL_FAILED_{str(outcome.error_kind).upper()}",
                            tool_name=tool)
            return None
        evidence = outcome.evidence
        ref = evidence["evidence_ref"]
        self.consumed.add(ref)
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref])
        return evidence


# --------------------------------------------------------------------------- specialists


async def order_agent(ctx: CaseContext, order_id: str) -> tuple[dict | None, dict | None]:
    ctx.assign("order-agent", "LOOKUP_ORDER")
    # The order is the root of every conclusion: if it cannot be read, let the CLI fallback
    # handle the case (GatewayError) rather than guessing.
    order = await ctx.gateway.call("get_order", case_id=ctx.cid, order_id=order_id)
    ctx.consumed.add(order["evidence_ref"])
    ctx.trace.emit(case_id=ctx.cid, event_type="tool_result_consumed", actor="order-agent",
                   tool_name="get_order", evidence_refs=[order["evidence_ref"]])
    if order["data"].get("found", True) is False:
        ctx.handoff("order-agent", "ORDER_NOT_FOUND", [order["evidence_ref"]])
        return order, None
    items = await ctx.fetch("order-agent", "get_order_items", order_id=order_id)
    ctx.handoff("order-agent", f"ORDER_{str(order['data'].get('order_status')).upper()}",
                [order["evidence_ref"]] + ([items["evidence_ref"]] if items else []))
    return order, items


async def payment_agent(ctx: CaseContext, order_id: str, items: dict | None) -> dict[str, Any]:
    """Classify the captures against items price + freight."""
    ctx.assign("payment-agent", "CHECK_PAYMENTS")
    pay = await ctx.fetch("payment-agent", "get_payments", order_id=order_id)
    if pay is None:
        return {"ok": False}
    captures = [p for p in pay["data"].get("payments", []) if p.get("status") == "captured"]
    captured = _money(sum(p["payment_value"] for p in captures))
    result: dict[str, Any] = {"ok": True, "evidence": pay, "captures": captures,
                              "captured": captured}

    # Duplicate: two or more captures with the same authorization AND the same amount.
    groups = Counter((p["authorization_id"], _money(p["payment_value"])) for p in captures)
    duplicates = []
    for (auth, amount), count in groups.items():
        if count > 1:
            same = [p for p in captures
                    if p["authorization_id"] == auth and _money(p["payment_value"]) == amount]
            same.sort(key=lambda p: (p.get("captured_at") or "", p.get("payment_sequential", 0)))
            duplicates.extend(same[1:])  # the first capture is legitimate
    result["duplicates"] = duplicates

    if items is not None and items["data"].get("items"):
        expected = _money(sum(i["price"] + i["freight_value"] for i in items["data"]["items"]))
        result["expected"] = expected
        if duplicates:
            code = "DUPLICATE_CAPTURE"
        elif captured > expected + MONEY_EPS:
            code = "OVERCHARGE"
        elif abs(captured - expected) <= MONEY_EPS:
            code = "SPLIT_PAYMENT_VALID" if len(captures) > 1 else "SINGLE_CAPTURE_MATCHES"
        else:
            code = "UNDERCHARGE"
    else:
        code = "DUPLICATE_CAPTURE" if duplicates else "NO_ITEM_TOTAL"
    result["code"] = code
    ctx.handoff("payment-agent", code, [pay["evidence_ref"]])
    return result


async def shipment_agent(
    ctx: CaseContext, order: dict, items: dict | None, order_id: str
) -> dict[str, Any]:
    """Delivered late or not (calendar day), and who caused the delay (datetime)."""
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    ship = await ctx.fetch("shipment-agent", "get_shipment", order_id=order_id)
    if ship is None:
        return {"ok": False}
    sdata, odata = ship["data"], order["data"]
    result: dict[str, Any] = {"ok": True, "evidence": ship, "conflicts": []}
    if sdata.get("found", True) is False:
        result["code"] = "SHIPMENT_NOT_FOUND"
        ctx.handoff("shipment-agent", "SHIPMENT_NOT_FOUND", [ship["evidence_ref"]])
        return result

    # Source conflicts between the order record and carrier tracking.
    pairs = (
        ("delivered_at", "order_delivered_customer_date", "delivered_at", _day),
        ("estimated_delivery_date", "order_estimated_delivery_date", "estimated_delivery_date",
         _day),
        ("handed_to_carrier_at", "order_delivered_carrier_date", "handed_to_carrier_at", _ts),
    )
    for name, order_key, ship_key, parse in pairs:
        a, b = odata.get(order_key), sdata.get(ship_key)
        if a and b and parse(a) != parse(b):
            result["conflicts"].append(name)

    delivered = _day(sdata.get("delivered_at") or odata.get("order_delivered_customer_date"))
    estimated = _day(sdata.get("estimated_delivery_date")
                     or odata.get("order_estimated_delivery_date"))
    result["delivered"] = delivered
    if delivered is None or estimated is None:
        result["code"] = "NOT_DELIVERED"
    elif delivered > estimated:
        result["days_late"] = (delivered - estimated).days
        handed = _ts(sdata.get("handed_to_carrier_at"))
        limits = [_ts(i["shipping_limit_date"]) for i in (items or {}).get("data", {})
                  .get("items", []) if i.get("shipping_limit_date")]
        limit = max(limits) if limits else _ts(sdata.get("shipping_limit_date"))
        if handed is None or limit is None:
            result["code"] = "LATE_CAUSE_UNKNOWN"
        else:
            result["code"] = "LATE_SELLER_HANDOFF" if handed > limit else "LATE_IN_TRANSIT"
    else:
        result["code"] = "DELIVERED_ON_TIME"
    if result["conflicts"]:
        ctx.handoff("shipment-agent", "SOURCE_CONFLICT_" + "_".join(
            c.upper() for c in result["conflicts"]), [ship["evidence_ref"]])
    ctx.handoff("shipment-agent", result["code"], [ship["evidence_ref"]])
    return result


async def refund_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    ref = await ctx.fetch("refund-agent", "get_refunds", order_id=order_id)
    if ref is None:
        return {"ok": False}
    refunds = ref["data"].get("refunds", []) if ref["data"].get("found", True) else []
    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") == "pending"]
    code = "REFUND_FAILED" if failed else "REFUND_PENDING" if pending else (
        "REFUND_PRESENT" if refunds else "NO_REFUND")
    ctx.handoff("refund-agent", code, [ref["evidence_ref"]])
    return {"ok": True, "evidence": ref, "failed": failed, "pending": pending, "code": code}


async def policy_agent(ctx: CaseContext, topic: str, rule_key: str | None) -> dict | None:
    ctx.assign("policy-agent", f"POLICY_{topic.upper()}")
    pol = await ctx.fetch("policy-agent", "get_policy", topic=topic)
    if pol is None:
        return None
    if rule_key and rule_key not in pol["data"]:
        ctx.handoff("policy-agent", f"POLICY_RULE_MISSING_{rule_key.upper()}"[:80],
                    [pol["evidence_ref"]])
        return None
    ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided", actor="policy-agent",
                   decision_code=f"APPLY_{(rule_key or topic).upper()}"[:80],
                   evidence_refs=[pol["evidence_ref"]])
    ctx.handoff("policy-agent", "POLICY_FOUND", [pol["evidence_ref"]])
    return pol


# --------------------------------------------------------------------------- coordinator


def _degraded(reason: str, cited: list[str], order_id: str | None) -> Finding:
    return Finding(
        issue="insufficient_evidence", status="needs_investigation", confidence=CONF_DEGRADED,
        causes=[reason], parties=[{"party_type": "unknown", "party_id": None}],
        actions=["ESCALATE_TO_MANUAL_REVIEW"], cited=cited,
        entities={"order_ids": [order_id] if order_id else []},
    )


def _item_entities(items: dict | None) -> dict[str, list[str]]:
    rows = (items or {}).get("data", {}).get("items", []) if items else []
    return {
        "item_ids": list(dict.fromkeys(i["item_id"] for i in rows)),
        "seller_ids": list(dict.fromkeys(i["seller_id"] for i in rows if i.get("seller_id"))),
    }


async def _solve_canceled(ctx, order, items, order_id) -> Finding:
    """Order canceled / unavailable: refund state decides between 4 issues."""
    status = order["data"].get("order_status")
    refund = await refund_agent(ctx, order_id)
    if not refund["ok"]:
        return _degraded("REFUND_SOURCE_UNAVAILABLE", [order["evidence_ref"]], order_id)
    oref, rref = order["evidence_ref"], refund["evidence"]["evidence_ref"]

    if refund["failed"]:
        lines = [{"reason_code": "REISSUE_FAILED_REFUND", "amount_brl": _money(r["amount"]),
                  "entity_id": r["refund_id"]} for r in refund["failed"]]
        return Finding(
            issue="refund_failed", status="action_required", confidence=CONF_HIGH,
            causes=["REFUND_FAILED_AT_PAYMENT_PROVIDER"],
            parties=[{"party_type": "payment_provider", "party_id": None}],
            refund_lines=lines, actions=["REISSUE_REFUND"], cited=[oref, rref],
            entities={"order_ids": [order_id], "payment_references": list(dict.fromkeys(
                r["payment_reference"] for r in refund["failed"] if r.get("payment_reference")))},
            policy_issue="refund_failed",
        )
    if refund["pending"]:
        received = _ts(ctx.case.get("received_at"))
        within = all(received is None or (_ts(r.get("expected_by")) or received) >= received
                     for r in refund["pending"])
        if within:
            return Finding(
                issue="refund_pending", status="no_action", confidence=CONF_HIGH,
                causes=["REFUND_WITHIN_SLA"], parties=[],
                actions=["INFORM_CUSTOMER_REFUND_ETA"], cited=[oref, rref],
                entities={"order_ids": [order_id], "payment_references": list(dict.fromkeys(
                    r["payment_reference"] for r in refund["pending"]
                    if r.get("payment_reference")))},
                policy_issue="refund_pending",
            )
        # Pending past its SLA date is not covered by a policy rule: escalate.
        finding = _degraded("REFUND_PENDING_PAST_SLA", [oref, rref], order_id)
        finding.confidence = 0.4
        return finding

    # No refund at all: canceled / unavailable after payment -> refund the captured amount.
    pay = await payment_agent(ctx, order_id, items)
    if not pay["ok"]:
        return _degraded("PAYMENT_SOURCE_UNAVAILABLE", [oref], order_id)
    if pay["captured"] <= MONEY_EPS:
        return Finding(
            issue="unsupported_claim", status="no_action", confidence=0.7,
            causes=["NO_CAPTURED_PAYMENT"], parties=[], actions=["INFORM_CUSTOMER_NO_CHARGE"],
            cited=[oref, pay["evidence"]["evidence_ref"]],
            entities={"order_ids": [order_id]}, policy_issue="canceled_order_paid",
        )
    unavailable = status == "unavailable"
    issue = "unavailable_order_paid" if unavailable else "canceled_order_paid"
    cited = [oref, pay["evidence"]["evidence_ref"]]
    entities: dict[str, list[str]] = {
        "order_ids": [order_id],
        "payment_references": [p["payment_reference"] for p in pay["captures"]],
    }
    parties = [{"party_type": "platform", "party_id": None}]
    if unavailable:
        if items is not None:
            cited.append(items["evidence_ref"])  # items: [] is itself evidence
            entities.update(_item_entities(items))
        sellers = entities.get("seller_ids") or [None]
        parties = [{"party_type": "seller", "party_id": s} for s in sellers]
    return Finding(
        issue=issue, status="action_required", confidence=CONF_HIGH,
        causes=["ITEM_UNAVAILABLE_AFTER_PAYMENT" if unavailable
                else "ORDER_CANCELED_AFTER_PAYMENT"],
        parties=parties,
        refund_lines=[{"reason_code": "FULL_REFUND_CAPTURED_AMOUNT",
                       "amount_brl": pay["captured"], "entity_id": order_id}],
        actions=["REFUND_FULL_CAPTURED_AMOUNT"], cited=cited, entities=entities,
        policy_issue=issue,
    )


def _payment_finding(order, items, pay, order_id) -> Finding:
    oref = order["evidence_ref"]
    cited = [oref, pay["evidence"]["evidence_ref"]] + ([items["evidence_ref"]] if items else [])
    refs = [p["payment_reference"] for p in pay["captures"]]
    base = {"order_ids": [order_id], "payment_references": refs, **_item_entities(items)}
    code = pay["code"]
    if code == "DUPLICATE_CAPTURE":
        lines = [{"reason_code": "DUPLICATE_CAPTURE_REFUND",
                  "amount_brl": _money(p["payment_value"]), "entity_id": p["payment_reference"]}
                 for p in pay["duplicates"]]
        return Finding(
            issue="duplicate_charge", status="action_required", confidence=CONF_HIGH,
            causes=["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"],
            parties=[{"party_type": "payment_provider", "party_id": None}],
            refund_lines=lines, actions=["REFUND_DUPLICATE_CAPTURE"], cited=cited,
            entities=base, policy_issue="duplicate_charge")
    if code == "OVERCHARGE":
        diff = _money(pay["captured"] - pay["expected"])
        return Finding(
            issue="payment_mismatch", status="action_required", confidence=CONF_HIGH,
            causes=["CAPTURED_ABOVE_ORDER_TOTAL"],
            parties=[{"party_type": "payment_provider", "party_id": None}],
            refund_lines=[{"reason_code": "OVERCHARGE_DIFFERENCE", "amount_brl": diff,
                           "entity_id": order_id}],
            actions=["REFUND_OVERCHARGE_DIFFERENCE"], cited=cited, entities=base,
            policy_issue="payment_mismatch")
    if code == "SPLIT_PAYMENT_VALID":
        return Finding(
            issue="valid_split_payment", status="no_action", confidence=CONF_HIGH,
            causes=["CAPTURES_SUM_TO_ORDER_TOTAL"], parties=[],
            actions=["EXPLAIN_SPLIT_PAYMENT"], cited=cited, entities=base,
            policy_issue="valid_split_payment")
    if code == "SINGLE_CAPTURE_MATCHES":
        return Finding(
            issue="unsupported_claim", status="no_action", confidence=0.85,
            causes=["PAYMENT_MATCHES_ORDER_TOTAL"], parties=[],
            actions=["INFORM_CUSTOMER_WITH_EVIDENCE"], cited=cited, entities=base,
            policy_issue="unsupported_claim_payment")
    finding = _degraded(f"PAYMENT_{code}", cited, order_id)
    finding.confidence = 0.4
    return finding


def _shipment_finding(order, items, ship, order_id, data_sources_ref: str | None) -> Finding:
    oref, sref = order["evidence_ref"], ship["evidence"]["evidence_ref"]
    sdata = ship["evidence"]["data"]
    code = ship["code"]
    cited = [oref, sref]
    entities: dict[str, list[str]] = {"order_ids": [order_id]}
    if sdata.get("shipment_id"):
        entities["shipment_ids"] = [sdata["shipment_id"]]
    conflicts = [{"field": name, "sources": ["order", "shipment"], "selected_source": "shipment",
                  "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"}
                 for name in ship["conflicts"]]
    if conflicts and data_sources_ref:
        cited.append(data_sources_ref)
    confidence = CONF_CONFLICT if conflicts else CONF_HIGH

    if code in ("LATE_SELLER_HANDOFF", "LATE_IN_TRANSIT"):
        cited.append(items["evidence_ref"])
        entities.update(_item_entities(items))
        freight = _money(sum(i["freight_value"] for i in items["data"]["items"]))
        seller = code == "LATE_SELLER_HANDOFF"
        parties = ([{"party_type": "seller", "party_id": s} for s in entities["seller_ids"]]
                   if seller else
                   [{"party_type": "logistics_provider", "party_id": sdata.get("carrier_id")}])
        return Finding(
            issue="late_delivery_seller" if seller else "late_delivery_logistics",
            status="action_required", confidence=confidence,
            causes=["SELLER_LATE_HANDOFF_TO_CARRIER" if seller else "CARRIER_TRANSIT_DELAY"],
            parties=parties,
            refund_lines=[{"reason_code": "LATE_DELIVERY_FREIGHT_REFUND", "amount_brl": freight,
                           "entity_id": order_id}],
            actions=["REFUND_FREIGHT"], cited=cited, entities=entities, conflicts=conflicts,
            policy_issue="late_delivery_seller" if seller else "late_delivery_logistics")
    if code == "DELIVERED_ON_TIME":
        return Finding(
            issue="unsupported_claim", status="no_action", confidence=confidence,
            causes=["DELIVERED_BY_ESTIMATED_DATE"], parties=[],
            actions=["INFORM_CUSTOMER_WITH_EVIDENCE"], cited=cited, entities=entities,
            conflicts=conflicts, policy_issue="unsupported_claim_delivery")
    finding = _degraded(f"SHIPMENT_{code}", cited, order_id)
    finding.conflicts = conflicts
    finding.confidence = 0.4
    return finding


async def _solve_delivered(ctx, order, items, order_id) -> Finding:
    message = ctx.case.get("customer_message", "")
    wants_payment = bool(PAYMENT_INTENT.search(message))
    wants_delivery = bool(DELIVERY_INTENT.search(message))
    if not wants_payment and not wants_delivery:
        wants_payment = wants_delivery = True  # unclear complaint: ask both specialists

    if items is None:
        return _degraded("ITEM_SOURCE_UNAVAILABLE", [order["evidence_ref"]], order_id)

    payment_finding = delivery_finding = None
    if wants_payment:
        pay = await payment_agent(ctx, order_id, items)
        if not pay["ok"]:
            return _degraded("PAYMENT_SOURCE_UNAVAILABLE", [order["evidence_ref"]], order_id)
        payment_finding = _payment_finding(order, items, pay, order_id)
    if wants_delivery:
        ship = await shipment_agent(ctx, order, items, order_id)
        if not ship["ok"]:
            return _degraded("SHIPMENT_SOURCE_UNAVAILABLE", [order["evidence_ref"]],
                             order_id)
        ds_ref = None
        if ship.get("conflicts"):
            pol = await policy_agent(ctx, "data_sources", "delivery_date")
            if pol is None:
                return _degraded("DATA_SOURCE_POLICY_UNAVAILABLE",
                                 [order["evidence_ref"], ship["evidence"]["evidence_ref"]],
                                 order_id)
            ds_ref = pol["evidence_ref"]
        delivery_finding = _shipment_finding(order, items, ship, order_id, ds_ref)

    # Both asked: the one that found an actionable issue wins.
    candidates = [f for f in (payment_finding, delivery_finding) if f is not None]
    for finding in candidates:
        if finding.status == "action_required":
            return finding
    return candidates[0]


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    ctx = CaseContext(case, gateway, trace)
    order_ids = case.get("referenced_order_ids") or []
    if not order_ids:
        ctx.handoff("coordinator", "NO_ORDER_REFERENCED")
        finding = _degraded("NO_ORDER_REFERENCED", [], None)
        finding.confidence = CONF_INSUFFICIENT
        return verify_and_finalize(ctx, finding)
    order_id = order_ids[0]

    order, items = await order_agent(ctx, order_id)
    if order["data"].get("found", True) is False:
        # Evidence of absence: the order does not exist at the source.
        finding = Finding(
            issue="insufficient_evidence", status="needs_investigation",
            confidence=CONF_INSUFFICIENT, causes=["ORDER_NOT_FOUND"],
            parties=[{"party_type": "unknown", "party_id": None}],
            actions=["REQUEST_ORDER_DETAILS_FROM_CUSTOMER", "ESCALATE_TO_MANUAL_REVIEW"],
            cited=[order["evidence_ref"]], entities={},
        )
        return verify_and_finalize(ctx, finding)

    status = order["data"].get("order_status")
    if status in ("canceled", "unavailable"):
        finding = await _solve_canceled(ctx, order, items, order_id)
    else:
        finding = await _solve_delivered(ctx, order, items, order_id)

    # Policy agent confirms the business rule that the finding applies.
    if finding.policy_issue:
        topic = ISSUE_POLICY_TOPIC[finding.policy_issue]
        pol = await policy_agent(ctx, topic, ISSUE_POLICY_KEY[finding.policy_issue])
        if pol is None:
            finding = _degraded("POLICY_UNAVAILABLE", finding.cited, order_id)
        else:
            if finding.issue == "refund_pending":
                days = pol["data"].get("processing_days")
                if isinstance(days, int):
                    ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided",
                                   actor="policy-agent", decision_code="SLA_PROCESSING_DAYS",
                                   evidence_refs=[pol["evidence_ref"]],
                                   attributes={"processing_days": days})
            finding.cited.append(pol["evidence_ref"])
    return verify_and_finalize(ctx, finding)


# --------------------------------------------------------------------------- verifier


def _build_output(cid: str, finding: Finding) -> dict[str, Any]:
    entities = {key: list(dict.fromkeys(finding.entities.get(key, [])))
                for key in ("order_ids", "item_ids", "seller_ids", "payment_references",
                            "shipment_ids")}
    lines = [dict(line, amount_brl=_money(line["amount_brl"])) for line in finding.refund_lines]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": cid,
        "assessment": {"primary_issue": finding.issue, "case_status": finding.status,
                       "confidence": round(finding.confidence, 2)},
        "affected_entities": entities,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": code, "rank": rank}
                              for rank, code in enumerate(finding.causes[:5], start=1)],
            "responsible_parties": finding.parties[:5],
        },
        "evidence_refs": list(dict.fromkeys(finding.cited))[:30],
        "data_conflicts": finding.conflicts[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _money(sum(line["amount_brl"] for line in lines)),
            "refund_lines": lines,
        },
        "resolution_actions": list(dict.fromkeys(finding.actions))[:8],
    }


def verify_and_finalize(ctx: CaseContext, finding: Finding) -> dict[str, Any]:
    """Cross-check the draft; any broken invariant downgrades the conclusion."""
    ctx.assign("verifier", "VERIFY_DRAFT")
    problems: list[str] = []
    if any(ref not in ctx.consumed for ref in finding.cited):
        problems.append("REF_NOT_FROM_THIS_CASE")
    if not finding.cited:
        problems.append("NO_EVIDENCE")
    if any(line["amount_brl"] < 0 for line in finding.refund_lines):
        problems.append("NEGATIVE_REFUND")
    total = _money(sum(line["amount_brl"] for line in finding.refund_lines))
    if finding.status == "no_action" and total > 0:
        problems.append("REFUND_ON_NO_ACTION")
    if finding.status == "action_required" and (not finding.actions or total <= 0):
        problems.append("ACTION_WITHOUT_REMEDY")
    if finding.issue == "insufficient_evidence" and (total > 0 or finding.confidence > 0.5):
        problems.append("INSUFFICIENT_WITH_CLAIM")
    order_ids = finding.entities.get("order_ids", [])
    if order_ids and order_ids != (ctx.case.get("referenced_order_ids") or [])[:1]:
        problems.append("ENTITY_OUT_OF_SCOPE")
    for party in finding.parties:
        if party["party_type"] == "seller" and party["party_id"] is not None and \
                party["party_id"] not in finding.entities.get("seller_ids", []):
            problems.append("SELLER_NOT_IN_ENTITIES")
    if not 0 <= finding.confidence <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")

    if problems:
        # Downgrade, never "repair" the numbers: keep only refs really received in this case.
        kept = [ref for ref in finding.cited if ref in ctx.consumed]
        downgraded = _degraded("VERIFIER_" + problems[0], kept,
                               (ctx.case.get("referenced_order_ids") or [None])[0])
        downgraded.conflicts = finding.conflicts
        finding = downgraded
        decision = "DOWNGRADED_" + problems[0]
    else:
        decision = "PASS"

    output = _build_output(ctx.cid, finding)
    ctx.trace.emit(case_id=ctx.cid, event_type="verification_completed", actor="verifier",
                   decision_code=decision[:80], evidence_refs=output["evidence_refs"] or None,
                   attributes={"primary_issue": finding.issue,
                               "refund_brl": output["financial_resolution"][
                                   "recommended_refund_brl"],
                               "failed_tools": len(ctx.failed_tools)})
    ctx.handoff("verifier", decision[:80])
    return output

