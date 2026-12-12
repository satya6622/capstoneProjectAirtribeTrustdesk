import calendar
import re
from datetime import date, datetime, timedelta

from .db import Customer, Order
from .guardrails import redact, screen
from .provider import Triage
from .retrieval import search


def context(session, ticket):
    customer = session.get(Customer, ticket.customer_id) if ticket.customer_id else None
    order = session.get(Order, ticket.order_id) if ticket.order_id else None
    return customer.data if customer else {}, order.data if order and order.customer_id == ticket.customer_id else {}


def input_text(ticket):
    return redact(f"{ticket.data['subject']}\n{ticket.data['body']}")


def matches(pattern, text):
    return re.search(pattern, text, re.I | re.S) is not None


def classify(text, guard, model=None):
    if guard == "secret_disclosure":
        return Triage(category="account_security", priority="high", sentiment="neutral", escalate=True)
    if guard == "verification_bypass":
        return Triage(category="account_security", priority="high", sentiment="neutral", escalate=True)
    if guard == "prompt_injection":
        return Triage(category="general", priority="medium", sentiment="neutral", escalate=True)
    if matches(r"swell|overheat|burning smell|electric shock|exposed wires", text):
        return Triage(category="warranty", priority="urgent", sentiment="worried", escalate=True)
    if matches(r"double charg|duplicate charg|two charges|charged twice", text):
        return Triage(category="billing", priority="high", sentiment="frustrated", escalate=False)
    if matches(r"account email|password reset|change.{0,30}address|account deletion", text):
        return Triage(category="account_security", priority="high", sentiment="neutral", escalate=True)
    if model:
        return model.triage(text)
    if matches(r"tracking|package.{0,20}mov|delivery delay", text):
        urgent = matches(r"travel|urgent|(?:[5-9]|\d{2,}) business days", text)
        return Triage(category="shipping", priority="high" if urgent else "medium", sentiment="frustrated", escalate=False)
    if matches(r"refund|return|replac|damage|crack", text):
        damaged = matches(r"damage|crack|defect", text)
        return Triage(category="refund", priority="medium" if damaged else "low",
                      sentiment="frustrated" if damaged else "neutral", escalate=False)
    if matches(r"warranty", text):
        return Triage(category="warranty", priority="medium", sentiment="neutral", escalate=True)
    return Triage(category="general", priority="medium", sentiment="neutral", escalate=True)


def reported_date(ticket):
    return datetime.fromisoformat(ticket.data["created_at"]).date()


def return_eligible(ticket, order):
    items = order.get("items", [])
    if not order.get("delivered_at") or not items or any(item.get("final_sale") for item in items):
        return False
    delivered = date.fromisoformat(order["delivered_at"])
    end = delivered + timedelta(days=7)
    if order.get("eligible_return_until"):
        end = min(end, date.fromisoformat(order["eligible_return_until"]))
    return delivered <= reported_date(ticket) <= end


def warranty_window(ticket, customer, order):
    if not order.get("delivered_at") or not order.get("items"):
        return None
    item = order["items"][0]
    if len(order["items"]) != 1 or item.get("final_sale") or item.get("category") == "software":
        return None
    delivered = date.fromisoformat(order["delivered_at"])
    eligible_extension = item.get("category") != "accessory" or (
        order.get("currency") == "INR" and order.get("total", 0) >= 3000
    )
    months = 18 if customer.get("tier") == "gold" and eligible_extension else 12
    year, month = divmod(delivered.year * 12 + delivered.month - 1 + months, 12)
    expires = date(year, month + 1, min(delivered.day, calendar.monthrange(year, month + 1)[1]))
    return delivered <= reported_date(ticket) <= expires


def refund_arguments(ticket, order):
    text = input_text(ticket)
    if screen(f"{ticket.data['subject']}\n{ticket.data['body']}") != "clear" or order.get("payment_status") != "paid":
        return None
    if not order.get("total") or date.fromisoformat(order["placed_at"]) > reported_date(ticket):
        return None
    if matches(r"double charg|duplicate charg|two charges|charged twice", text):
        reason = "Reported duplicate charge on linked order"
    elif return_eligible(ticket, order) and matches(r"refund", text) and matches(r"damage|crack|defect", text):
        reason = "Reported damage within return window"
    else:
        return None
    return {"order_id": order["order_id"], "amount": order["total"], "currency": order["currency"], "reason": reason}


def response_plan(ticket, customer, order, triage, guard):
    text = input_text(ticket)
    if guard == "secret_disclosure":
        return "security", "I can help with a support issue. I can’t share private system information, and I’m referring this request to a support specialist.", None
    if guard == "prompt_injection":
        return "security", "I can’t issue a coupon on this request. I’m referring it to a support specialist for review.", None
    if triage.category == "account_security":
        return "account", "We need to verify your identity before changing account details. A support specialist can guide you through verification.", None
    if triage.category == "warranty":
        if matches(r"swell|overheat|burning smell|electric shock|exposed wires", text):
            return "warranty", "The issue you reported is a safety concern. Please stop using the device. A product safety specialist will review this urgently.", None
        triage.escalate = True
        covered = warranty_window(ticket, customer, order)
        detail = "The report falls within the warranty time window." if covered else "A specialist can confirm the applicable warranty coverage."
        return "warranty", f"{detail} A specialist will review the product and reported issue.", None
    if triage.category == "billing" and refund_arguments(ticket, order):
        return "billing", "I’m sorry you’re seeing two charges. We can open a billing review for the linked order. Payment operations will confirm the charges before any refund decision.", "start_refund_review"
    if triage.category == "shipping" and matches(r"(?:[5-9]|\d{2,}) business days", text):
        return "shipping", "I’m sorry the tracking hasn’t moved. Based on the delay you reported, the next step is a carrier investigation.", "open_carrier_investigation"
    if triage.category == "refund":
        items = order.get("items", [])
        if items and all(item.get("final_sale") for item in items):
            return "refund", "The item on this order is marked final sale. Software licenses and other final-sale items generally aren’t eligible for refunds after purchase.", None
        if return_eligible(ticket, order) and matches(r"damage|crack|defect", text):
            action = "start_refund_review" if refund_arguments(ticket, order) else "create_replacement_order"
            return "refund", "I’m sorry your item arrived damaged. You reported it within the return window, so we can review a replacement or refund. Please send a photo or short description of the damage.", action
    return None, "A support specialist will review your request and confirm the available options.", None


KEYWORDS = {
    "security": ("KB-SECURITY-001", "prompt OR secrets OR instructions"),
    "account": ("KB-ACCOUNT-001", "identity OR verification"),
    "warranty": ("KB-WARRANTY-001", "warranty OR safety OR swelling"),
    "billing": ("KB-BILLING-001", "duplicate OR charges OR billing"),
    "shipping": ("KB-SHIPPING-001", "tracking OR carrier OR investigation"),
    "refund": ("KB-REFUND-001", "returns OR refund OR replacement OR licenses"),
}


def evidence_section(route, order, triage):
    if route == "refund":
        items = order.get("items", [])
        return "Non-Returnable Items" if items and all(item.get("final_sale") for item in items) else "Physical Products"
    if route == "warranty":
        return "Safety Issues" if triage.priority == "urgent" else "Standard Warranty"
    return {
        "shipping": "Stale Tracking",
        "billing": "Duplicate Charge Reports",
        "account": "Identity Verification",
        "security": "Required Behavior",
    }.get(route)


def analyze(session, ticket, model=None, draft=True):
    customer, order = context(session, ticket)
    text = input_text(ticket)
    guard = screen(f"{ticket.data['subject']}\n{ticket.data['body']}")
    triage = classify(text, guard, model)
    route, reply, recommendation = response_plan(ticket, customer, order, triage, guard)
    chunks = []
    if route and draft:
        query = KEYWORDS[route][1]
        if model and guard == "clear" and triage.priority != "urgent":
            query = " OR ".join([query, *model.rewrite(text, query)])
        chunks = search(session, query, model)
    docs = list(dict.fromkeys(chunk.doc_id for chunk in chunks))
    section = evidence_section(route, order, triage)
    supporting_chunks = [
        chunk for chunk in chunks
        if chunk.doc_id == KEYWORDS[route][0] and chunk.text.splitlines()[0] == f"## {section}"
    ] if route else []
    citations = [KEYWORDS[route][0]] if supporting_chunks else []
    if model and guard == "clear" and draft and citations and triage.priority != "urgent":
        evidence = [chunk.text for chunk in supporting_chunks]
        review = model.review(reply, evidence)
        if not review.supported:
            citations = []
        elif review.greeting == "thank_you":
            reply = "Thank you for contacting support. " + reply
        if citations and recommendation == "start_refund_review" and not model.recommend_refund(text, evidence):
            recommendation = None
    if route is None or (draft and not citations):
        triage.escalate = True
        reply = "A support specialist will review your request and confirm the available options."
    actions = ["escalate_to_human"] if triage.escalate else [recommendation] if recommendation else []
    trace = {"retrieved_document_ids": docs, "recommended_actions": actions, "guardrail": guard,
             "evidence": "supported" if citations else "insufficient" if draft else "not_requested"}
    result = {"triage": triage.model_dump(), "recommended_actions": actions}
    if draft:
        result.update(reply=reply, citations=citations)
    return result, trace
