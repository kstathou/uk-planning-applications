import re
from datetime import date, datetime


def day(value):
    if not value or value.lower() in ("not available", "n/a", "-"):
        return None
    for pattern in ("%a %d %b %Y", "%d %b %Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            pass
    return date.fromisoformat(value.split("T")[0])


def postcode(address):
    match = re.search(
        r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})\b", (address or "").upper()
    )
    return " ".join(match.groups()) if match else None


def status(raw):
    return {
        "registered": "validated",
        "validated": "validated",
        "received": "received",
        "pending consideration": "under_consideration",
        "under consideration": "under_consideration",
        "decided": "decided",
        "withdrawn": "withdrawn",
        "invalid": "invalid",
        "closed": "closed",
    }.get((raw or "").casefold(), "unknown")


def decision(raw):
    if not raw or raw.casefold() == "not available":
        return None
    return {
        "permit": "approved",
        "granted": "approved",
        "permission granted": "approved",
        "approved": "approved",
        "refuse": "refused",
        "refused": "refused",
        "granted subject to conditions": "approved_with_conditions",
        "prior approval required": "prior_approval_required",
        "prior approval not required": "prior_approval_not_required",
    }.get(raw.casefold(), "unknown")


def category(raw):
    for prefix, kind in [
        ("non-material amendment", "non_material_amendment"),
        ("full planning", "full"),
        ("householder", "householder"),
        ("listed building", "listed_building"),
        ("outline", "outline"),
        ("approval of details", "discharge_conditions"),
    ]:
        if (raw or "").casefold().startswith(prefix):
            return kind
    return "unknown"
