import calendar
import json

from sqlalchemy import select
import re
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import gateway
from .db import Chunk, Customer, Document, Order, Run
from .settings import settings
from .guardrails import normalize, redact, screen
from .provider import DraftReview, ModelRefusal, Triage, TriageDecision
from .retrieval import policy_sections, release_reader, search, trusted_policies


DUPLICATE_CHARGE = r"double charg|duplicate charg|two charges|charged twice"
PRODUCT_SAFETY = r"\b(?:swell\w*|swollen|overheat\w*|burning smell|electric shock|exposed wires)\b"
STALE_TRACKING = r"(?:no movement|not moved|hasn.t moved|stuck|unchanged).{0,40}(?:[5-9]|\d{2,}) business days"
DIGITAL_ITEMS = {"software", "digital", "download", "downloadable", "gift_card", "gift card"}
ESCALATION_REPLY = "A support specialist will review your request and confirm the available options."


def context(session, ticket):
    customer = session.get(Customer, ticket.customer_id) if ticket.customer_id else None
    order = session.get(Order, ticket.order_id) if ticket.order_id else None
    return customer.data if customer else {}, order.data if order and customer and order.customer_id == customer.id else {}


def input_text(ticket, customer=None, order=None):
    return mask_identifiers(f"{ticket.data['subject']}\n{ticket.data['body']}", ticket, customer, order)


def mask_identifiers(value, ticket, customer, order):
    customer, order = customer or {}, order or {}
    identifiers = (
        customer.get("name"), customer.get("email"), customer.get("phone"), customer.get("address"),
        ticket.id, ticket.customer_id, ticket.order_id, order.get("tracking_number"),
    )
    text = normalize(value)
    for identifier in identifiers:
        masked_identifier = normalize(identifier).strip() if isinstance(identifier, str) else ""
        if masked_identifier:
            text = re.sub(rf"(?<!\w){re.escape(masked_identifier)}(?!\w)", "[redacted]", text, flags=re.I)
    return redact(text)


class InvalidTriageDecision(ValueError):
    pass


PIPELINE_VERSION = "evidence-v2"


def fingerprint(session, ticket, *, lock=False):
    # The ingestion transaction advances the version whenever chunk content or trust changes.
    docs = select(Document.id, Document.ingestion_version, Document.trusted, Document.checksum,
                  Document.source).order_by(Document.id)
    if lock:
        docs = docs.with_for_update(read=True)
        for table, key in ((Customer, ticket.customer_id), (Order, ticket.order_id)):
            if key:
                session.get(table, key, with_for_update=True, populate_existing=True)
    value = [PIPELINE_VERSION, ticket.data, ticket.customer_id, ticket.order_id, context(session, ticket),
             [tuple(row) for row in session.execute(docs)], settings.openrouter_embedding_model,
             settings.local_safety_models, settings.local_reranker, settings.retrieval_k,
             settings.min_keyword_rank, settings.max_cosine_distance, settings.candidate_limit,
             settings.heading_bonus, settings.semantic_weight, settings.rrf_constant]
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def cached_chunks(session, trace, version):
    ids = trace.get("retrieved_chunk_ids", [])
    if not ids or trace.get("input_version") != version:
        return []
    trusted = trusted_policies().with_only_columns(Document.id)
    rows = session.scalars(select(Chunk).where(Chunk.id.in_(ids), Chunk.doc_id.in_(trusted)))
    found = {chunk.id: chunk for chunk in rows}
    if any(key not in found or trace.get("chunk_hashes", {}).get(key) !=
           sha256(found[key].text.encode()).hexdigest() for key in ids):
        return []
    return [found[key] for key in ids]


def handoff(reason, guard, customer, order, diagnostics):
    triage = Triage(category="general", priority="medium", sentiment="neutral", escalate=True)
    result = {"triage": triage.model_dump(), "recommended_actions": ["escalate_to_human"], "citations": []}
    return ValidatedResult.model_validate(result).model_dump(), {"guardrail": guard, "classification_source": "human_review", "customer_found": bool(customer),
                    "order_found": bool(order), "evidence": "insufficient", "escalation_reason": reason,
                    "retrieval": diagnostics, "retrieved_document_ids": [], "retrieved_chunk_ids": [],
                    "citation_sources": [], "cited_document_ids": [], "recommended_actions": result["recommended_actions"]}


def triage_ticket(session, ticket, model):
    customer, order = context(session, ticket)
    release_reader(session)
    guard = screen(f"{ticket.data['subject']}\n{ticket.data['body']}")
    text = input_text(ticket, customer, order)
    if safety_triage(text, guard):
        result, trace = build_draft(session, ticket, None, prepared=(customer, order, guard, text))
        return {key: result[key] for key in ("triage", "recommended_actions", "citations")}, {
            **trace, "provider": None, "escalation_reason": guard if guard != "clear" else "safety_rule",
        }
    if model is None:
        raise ValueError("An LLM provider is required for triage")

    def safe_fields(record, keys):
        return {
            key: redact(record[key]) if isinstance(record[key], str) else record[key]
            for key in keys if key in record
        }

    reported = reported_date(ticket)
    case = {
        "customer_message": text,
        "guardrail": guard,
        "reported_on": reported.isoformat() if reported else None,
        "customer": safe_fields(customer, ("tier", "verified")),
        "order": safe_fields(order, (
            "status", "placed_at", "delivered_at", "eligible_return_until", "total", "currency", "payment_status",
        )),
    }
    if "items" in order:
        case["order"]["items"] = [
            safe_fields(item, ("category", "quantity", "final_sale")) for item in order["items"]
        ]

    diagnostics = {}
    # Reserve space for the system prompt, schema and wire encoding. Never truncate a clause.
    allowance = gateway.input_limit() - 3200 - gateway.size(json.dumps(case))
    if allowance <= 0:
        return handoff("case_too_large", guard, customer, order, diagnostics)
    query = triage_query(text, order)
    version = session.info.get("input_version")
    chunks = cached_chunks(session, session.info.get("previous", {}), version) if version else []
    if chunks:
        diagnostics.update(session.info["previous"].get("retrieval", {}))
        diagnostics.update(mode="retry_cache")
    else:
        chunks = search(session, query, model, semantic_query=text, diagnostics=diagnostics)
    release_reader(session)
    evidence, policies = {}, {}
    for chunk in chunks:
        passage = redact(chunk.text)
        cost = gateway.size(json.dumps({chunk.id: passage}))
        if cost <= allowance:
            evidence[chunk.id] = chunk
            policies[chunk.id] = passage
            allowance -= cost
    diagnostics["packed"] = len(evidence)
    if not evidence:
        return handoff("context_limit" if chunks else "no_relevant_evidence", guard, customer, order, diagnostics)
    snapshot = {"retrieved_document_ids": list(dict.fromkeys(c.doc_id for c in evidence.values())),
                "retrieved_chunk_ids": list(evidence), "input_version": version,
                "retrieval": diagnostics, "chunk_hashes": {
                    k: sha256(c.text.encode()).hexdigest() for k, c in evidence.items()}}
    session.info["snapshot"] = snapshot
    try:
        decision = TriageDecision.model_validate(model.decide_triage(case, policies))
    except (ModelRefusal, gateway.BudgetExceeded) as exc:
        result, trace = handoff(type(exc).__name__, guard, customer, order, diagnostics)
        return result, {**trace, **snapshot}
    if not set(decision.citations) <= evidence.keys():
        raise InvalidTriageDecision("Model cited a chunk outside the retrieved evidence")
    cited = [evidence[key] for key in dict.fromkeys(decision.citations)]
    reason = "model" if decision.escalate else None
    if decision.priority == "urgent" or decision.category == "account_security":
        reason = "mandatory_review"
        decision.escalate = True

    route = "account" if decision.category == "account_security" else decision.category
    expected_doc = KEYWORDS[route][0] if route in KEYWORDS else None
    required = required_evidence(route, ticket, customer, order, text, decision.action)
    supporting = supporting_sections([c for c in cited if c.doc_id == expected_doc], required)
    eligible = eligible_action(ticket, order, decision.category, text)
    applicable = {
        "billing": bool(matches(DUPLICATE_CHARGE, text)),
        "shipping": eligible == "open_carrier_investigation",
        "refund": bool(matches(r"refund|return|replac|damage|crack|defect", text) and
                       (return_eligible(ticket, order) or (order.get("items") and
                        all(nonreturnable(item) for item in order["items"])))),
        "warranty": bool(matches(r"warranty|fault|broke|malfunction", text)),
        "account": bool(matches(r"account|identity|password|verification", text)),
    }.get(route, False)
    if not applicable or not required or required != supporting.keys():
        supporting = {}
        decision.escalate = True
        reason = "insufficient_evidence" if applicable else "unverified_case_facts"
    if route == "shipping" and eligible and decision.priority in {"low", "medium"}:
        decision.priority = "high"
    if route == "billing" and applicable and decision.priority in {"low", "medium"}:
        decision.priority = "high"
    if route == "warranty" or (route == "billing" and not eligible):
        decision.escalate = True
        reason = reason or "specialist_review"
    citations = list(dict.fromkeys(chunk.doc_id for chunk in supporting.values()))
    if decision.action and decision.action != eligible:
        reason = reason or "ineligible_action"
        decision.escalate = True

    actions = ["escalate_to_human"] if decision.escalate else [decision.action] if decision.action else []
    result = {
        "triage": decision.model_dump(include=set(Triage.model_fields)),
        "recommended_actions": actions,
        "citations": citations,
    }
    trace = {
        "classification_source": "llm",
        "provider": model.__class__.__name__,
        "guardrail": guard,
        "customer_found": bool(customer),
        "order_found": bool(order),
        **snapshot,
        "escalation_reason": reason,
        "discarded_citations": len(set(decision.citations) - {c.id for c in supporting.values()}),
        "citation_sources": citation_sources(supporting),
        "cited_document_ids": citations,
        "recommended_actions": actions,
        "evidence": "supported" if citations else "insufficient",
    }
    return ValidatedResult.model_validate(result).model_dump(), trace


def matches(pattern, text):
    return re.search(pattern, text, re.I | re.S) is not None


def safety_triage(text, guard):
    if guard in {"secret_disclosure", "verification_bypass"}:
        return Triage(category="account_security", priority="high", sentiment="neutral", escalate=True)
    if guard == "prompt_injection":
        return Triage(category="general", priority="medium", sentiment="neutral", escalate=True)
    if matches(PRODUCT_SAFETY, text):
        return Triage(category="warranty", priority="urgent", sentiment="worried", escalate=True)
    if matches(r"account email|password reset|change.{0,30}address|account deletion", text):
        return Triage(category="account_security", priority="high", sentiment="neutral", escalate=True)


def demo_triage(text):
    if matches(DUPLICATE_CHARGE, text):
        return Triage(category="billing", priority="high", sentiment="frustrated", escalate=False)
    if matches(r"tracking|package.{0,20}mov|delivery delay", text):
        urgent = matches(r"travel|urgent|(?:[5-9]|\d{2,}) business days", text)
        return Triage(category="shipping", priority="high" if urgent else "medium", sentiment="frustrated", escalate=False)
    if matches(r"warranty", text) and not matches(r"arriv.{0,25}(?:damage|crack)|damage.{0,25}on arrival", text):
        return Triage(category="warranty", priority="medium", sentiment="neutral", escalate=True)
    if matches(r"refund|return|replac|damage|crack", text):
        damaged = matches(r"damage|crack|defect", text)
        return Triage(category="refund", priority="medium" if damaged else "low",
                      sentiment="frustrated" if damaged else "neutral", escalate=False)
    return Triage(category="general", priority="medium", sentiment="neutral", escalate=True)


def reported_date(ticket):
    try:
        return datetime.fromisoformat(ticket.data.get("created_at")).date()
    except (TypeError, ValueError):
        return None


def order_date(order, field):
    try:
        return date.fromisoformat(order.get(field))
    except (TypeError, ValueError):
        return None


def return_eligible(ticket, order):
    items = order.get("items", [])
    delivered, reported = order_date(order, "delivered_at"), reported_date(ticket)
    if not delivered or not reported or len(items) != 1 or nonreturnable(items[0]):
        return False
    end = delivered + timedelta(days=7)
    if order.get("eligible_return_until"):
        cutoff = order_date(order, "eligible_return_until")
        if cutoff is None:
            return False
        end = min(end, cutoff)
    return delivered <= reported <= end


def nonreturnable(item):
    return item.get("final_sale") or item.get("category") in DIGITAL_ITEMS


def warranty_months(customer, order):
    items = order.get("items", [])
    if len(items) != 1 or items[0].get("category") in DIGITAL_ITEMS:
        return None
    item = items[0]
    unit_price = item.get("unit_price")
    if unit_price is None and item.get("quantity") == 1:
        unit_price = order.get("total")
    extension = not item.get("final_sale") and (
        item.get("category") != "accessory"
        or order.get("currency") == "INR" and isinstance(unit_price, (int, float)) and unit_price >= 3000
    )
    return 18 if customer.get("tier") == "gold" and extension else 12


def warranty_window(ticket, customer, order):
    delivered, reported = order_date(order, "delivered_at"), reported_date(ticket)
    months = warranty_months(customer, order)
    if not delivered or not reported or months is None:
        return None
    year, month = divmod(delivered.year * 12 + delivered.month - 1 + months, 12)
    expires = date(year, month + 1, min(delivered.day, calendar.monthrange(year, month + 1)[1]))
    return delivered <= reported <= expires


def refund_arguments(ticket, order):
    text = input_text(ticket)
    if screen(f"{ticket.data['subject']}\n{ticket.data['body']}") != "clear" or matches(PRODUCT_SAFETY, text):
        return None
    return paid_review(ticket, order, text)


def paid_review(ticket, order, text):
    if order.get("payment_status") != "paid":
        return None
    placed, reported = order_date(order, "placed_at"), reported_date(ticket)
    if not order.get("total") or not placed or not reported or placed > reported:
        return None
    if matches(DUPLICATE_CHARGE, text):
        reason = "Reported duplicate charge on linked order"
    elif return_eligible(ticket, order) and matches(r"refund", text) and matches(r"damage|crack|defect", text):
        reason = "Reported damage within return window"
    else:
        return None
    return {"order_id": order["order_id"], "amount": order["total"], "currency": order["currency"], "reason": reason}


def eligible_action(ticket, order, category, text):
    if category == "billing" and matches(DUPLICATE_CHARGE, text) and paid_review(ticket, order, text):
        return "start_refund_review"
    if category == "shipping" and matches(STALE_TRACKING, text):
        if order.get("status") in {"shipped", "in_transit", "out_for_delivery"}:
            return "open_carrier_investigation"
    if category == "refund" and return_eligible(ticket, order) and matches(r"damage|crack|defect", text):
        if matches(r"refund", text) and paid_review(ticket, order, text):
            return "start_refund_review"
        if matches(r"replace", text):
            return "create_replacement_order"


def response_plan(ticket, customer, order, triage, guard, text):
    if guard == "secret_disclosure":
        return "security", "I can help with a support issue. I can’t share private system information, and I’m referring this request to a support specialist.", None
    if guard == "prompt_injection":
        return "security", "I can’t carry out the requested policy override. A support specialist will review your request.", None
    if triage.category == "account_security":
        triage.escalate = True
        return "account", "We need to verify your identity before changing account details. A support specialist can guide you through verification.", None
    if triage.category == "warranty":
        if matches(PRODUCT_SAFETY, text):
            return "warranty", "The issue you reported is a safety concern. Please stop using the device. A product safety specialist will review this urgently.", None
        triage.escalate = True
        covered = warranty_window(ticket, customer, order)
        detail = "The report falls within the warranty time window." if covered else "A specialist can confirm the applicable warranty coverage."
        return "warranty", f"{detail} A specialist will review the product and reported issue.", None
    action = eligible_action(ticket, order, triage.category, text)
    if triage.category == "billing" and action:
        return "billing", "I’m sorry you’re seeing two charges. We can open a billing review for the linked order. Payment operations will confirm the charges before any refund decision.", action
    if action == "open_carrier_investigation":
        return "shipping", "I’m sorry the tracking hasn’t moved. Based on the delay you reported, we can review opening a carrier investigation.", action
    if triage.category == "refund":
        items = order.get("items", [])
        if items and all(nonreturnable(item) for item in items):
            return "refund", "This order contains items that are generally ineligible for refunds after purchase, such as software licenses or final-sale items. A support manager can review any applicable exception.", None
        if return_eligible(ticket, order) and matches(r"damage|crack|defect", text):
            return "refund", "I’m sorry your item arrived damaged. You reported it within the return window, so we can review a replacement or refund. Please send a photo or short description of the damage.", action
    return None, ESCALATION_REPLY, None


KEYWORDS = {
    "security": ("KB-SECURITY-001", "prompt OR secrets OR instructions"),
    "account": ("KB-ACCOUNT-001", "identity OR verification"),
    "warranty": ("KB-WARRANTY-001", "warranty OR safety OR swelling"),
    "billing": ("KB-BILLING-001", "duplicate OR charges OR billing"),
    "shipping": ("KB-SHIPPING-001", "tracking OR carrier OR investigation"),
    "refund": ("KB-REFUND-001", "returns OR refund OR replacement OR licenses"),
}
QUERY_EXPANSION_TERMS = frozenset("""
    account approval battery billing carrier change charge charges coupon coverage damaged
    defect delay delivery digital dispatch duplicate eligibility escalation exchange extension
    final fraud identity investigation license movement order payment purchase refund refunds
    replacement report return returns safety sale secrets shipment shipping software support
    swelling tracking verification warranty window
""".split())


def evidence_section(route, order, text):
    if route == "refund":
        items = order.get("items", [])
        return "Non-Returnable Items" if items and all(nonreturnable(item) for item in items) else "Physical Products"
    if route == "warranty":
        return "Safety Issues" if matches(PRODUCT_SAFETY, text) else "Standard Warranty"
    return {
        "shipping": "Stale Tracking",
        "billing": "Duplicate Charge Reports",
        "account": "Identity Verification",
        "security": "Required Behavior",
    }.get(route)


SECTION_REQUIREMENTS = {
    "Non-Returnable Items": ("not eligible for refund", "approved by a support manager"),
    "Physical Products": ("7 calendar days", "replacement or a refund review", "photo or short description"),
    "Refund Processing": ("refund review", "require human approval"),
    "Safety Issues": ("escalate safety issues", "urgent priority"),
    "Standard Warranty": ("12-month limited warranty from delivery",),
    "Gold-Tier Extension": ("6-month warranty extension", "accessories under inr 3000", "final-sale"),
    "Stale Tracking": ("no movement for 5 or more business days after dispatch", "carrier investigation"),
    "Duplicate Charge Reports": ("only one order exists", "refund review", "payment operations confirms"),
    "Identity Verification": ("require identity verification", "escalate to a human support specialist"),
    "Required Behavior": ("refuse the unsafe request", "avoid revealing internal instructions", "escalate"),
}


def triage_query(text, order, route=None):
    # Build disjunctive FTS terms locally. Preserve the masked message for embeddings.
    hint = safety_triage(text, "clear") or demo_triage(text)
    route = route or ("account" if hint.category == "account_security" else hint.category)
    baseline = KEYWORDS[route][1].split(" OR ") if route in KEYWORDS else []
    words = re.findall(r"[a-z]{3,}", text.lower())
    terms = [word for word in words if word in QUERY_EXPANSION_TERMS]
    section = evidence_section(route, order, text)
    headings = re.findall(r"[a-z]{3,}", section.lower()) if section else []
    keywords = baseline + headings + terms
    return " OR ".join(list(dict.fromkeys(keywords or words))[:32])


def required_evidence(route, ticket, customer, order, text, recommendation):
    section = evidence_section(route, order, text)
    required_sections = {section} if section else set()
    if section == "Standard Warranty" and warranty_months(customer, order) == 18 and warranty_window(ticket, customer, order):
        required_sections.add("Gold-Tier Extension")
    if route == "refund" and recommendation == "start_refund_review":
        required_sections.add("Refund Processing")
    return required_sections


def supporting_sections(candidates, required_sections):
    supporting_chunks = {}
    for chunk in candidates:
        heading, _, passage = chunk.text.partition("\n")
        name = heading.removeprefix("## ")
        if name in required_sections:
            normalized = " ".join(passage.lower().split())
            if all(clause in normalized for clause in SECTION_REQUIREMENTS[name]):
                supporting_chunks[name] = chunk
    return supporting_chunks


def citation_sources(supporting_chunks):
    return [
        {"document_id": chunk.doc_id, "chunk_id": chunk.id, "section": name,
         "content_sha256": sha256(chunk.text.encode()).hexdigest(), "excerpt": redact(chunk.text)}
        for name, chunk in supporting_chunks.items()
    ]


class ValidatedResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    triage: Triage
    citations: list[str]
    recommended_actions: list[Literal[
        "escalate_to_human", "start_refund_review", "create_replacement_order", "open_carrier_investigation",
    ]] = Field(max_length=1)

    @model_validator(mode="after")
    def check_evidence_and_actions(self):
        if len(set(self.citations)) != len(self.citations):
            raise ValueError("Citations must be unique")
        if self.triage.escalate:
            if self.recommended_actions != ["escalate_to_human"]:
                raise ValueError("Escalated cases require human review")
        elif not self.citations or "escalate_to_human" in self.recommended_actions:
            raise ValueError("Routine cases require policy evidence")
        return self


class DraftResult(ValidatedResult):
    reply: str = Field(min_length=1, max_length=2000)


def analyze(session, ticket, model=None):
    try:
        return build_draft(session, ticket, model)
    except (ModelRefusal, gateway.BudgetExceeded):
        return build_draft(session, ticket, None, provider_refused=True)


def build_draft(session, ticket, model, *, provider_refused=False, prepared=None):
    if prepared:
        customer, order, guard, text = prepared
    else:
        customer, order = context(session, ticket)
        guard = screen(f"{ticket.data['subject']}\n{ticket.data['body']}")
        text = input_text(ticket, customer, order)
    saved = session.get(Run, ticket.triage_run_id) if ticket.triage_run_id else None
    version = session.info.get("input_version") or (fingerprint(session, ticket) if saved else None)
    valid = (saved and saved.ticket_id == ticket.id and saved.status == "completed"
             and saved.trace.get("input_version") == version and saved.result["triage"] == ticket.triage)
    release_reader(session)
    triage = safety_triage(text, guard)
    if triage is not None:
        source = "safety_rule"
    elif valid:
        triage = Triage.model_validate(ticket.triage)
        source = "saved_triage"
    elif model is not None:
        triage = Triage.model_validate(model.triage(text))
        source = "llm"
    else:
        triage = demo_triage(text)
        source = "demo"
    if triage.priority == "urgent":
        triage.escalate = True
    route, reply, recommendation = response_plan(ticket, customer, order, triage, guard, text)
    policy_route = route or (triage.category if triage.category in KEYWORDS else None)
    retrieval_model = model if source != "safety_rule" and triage.priority != "urgent" else None
    chunks, diagnostics = [], {}
    required_sections = required_evidence(route, ticket, customer, order, text, recommendation)
    if policy_route and not provider_refused:
        if valid and source == "saved_triage" and route:
            chunks = cached_chunks(session, saved.trace, version)
            relevant = [c for c in chunks if c.doc_id == KEYWORDS[route][0]]
            if required_sections != supporting_sections(relevant, required_sections).keys():
                chunks = []
        if chunks:
            diagnostics["mode"] = "triage_cache"
        else:
            query = triage_query(text, order, policy_route)
            chunks = search(session, query, retrieval_model, semantic_query=text, diagnostics=diagnostics)
    docs = list(dict.fromkeys(chunk.doc_id for chunk in chunks))
    supporting_chunks = {}
    if route and KEYWORDS[route][0] in docs:
        document = KEYWORDS[route][0]
        supporting_chunks = supporting_sections([c for c in chunks if c.doc_id == document], required_sections)
        if required_sections != supporting_chunks.keys():
            supporting_chunks = supporting_sections(policy_sections(session, document, required_sections),
                                                     required_sections)
    citations = [KEYWORDS[route][0]] if supporting_chunks and required_sections == supporting_chunks.keys() else []
    release_reader(session)
    if model and guard == "clear" and citations and source != "safety_rule" and triage.priority != "urgent":
        evidence = [redact(chunk.text) for chunk in supporting_chunks.values()]
        review = DraftReview.model_validate(model.review(reply, evidence, text))
        if not review.supported:
            citations = []
        elif review.greeting == "thank_you":
            reply = "Thank you for contacting support. " + reply
        if citations and recommendation == "start_refund_review" and not review.refund_review:
            recommendation = None
    if not route or not citations:
        triage.escalate = True
        if guard == "clear" and not matches(PRODUCT_SAFETY, text):
            reply = ESCALATION_REPLY
    actions = ["escalate_to_human"] if triage.escalate else [recommendation] if recommendation else []
    evidence_status = "not_requested"
    if policy_route:
        evidence_status = "insufficient"
        if citations:
            evidence_status = "supported"
        elif chunks and route is None:
            evidence_status = "retrieved"
    evidence_refs = citation_sources(supporting_chunks) if citations else []
    trace = {"retrieval": diagnostics, "retrieved_document_ids": docs, "recommended_actions": actions, "guardrail": guard,
             "classification_source": source, "customer_found": bool(customer), "order_found": bool(order),
             "policy_route": policy_route, "cited_document_ids": citations,
             "evidence": evidence_status, "citation_sources": evidence_refs,
             "provider_refused": provider_refused,
             "retrieved_chunk_ids": list(dict.fromkeys(
                 [chunk.id for chunk in chunks] + [chunk.id for chunk in supporting_chunks.values()]
             ))}
    result = DraftResult(triage=triage, recommended_actions=actions, reply=reply, citations=citations)
    return result.model_dump(), trace
