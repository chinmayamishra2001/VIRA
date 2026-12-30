"""Employee Reimbursement: the rules, as pure functions (no database, network, settings or VIRA imports).

- STATUSES and act():   every status change, who may make it and what it needs;
- route():              who takes the manager step (the next usable manager up, otherwise HR);
- amount(), day(), currency_code(): values typed by people or read from a receipt, or None/Invalid;
- receipt_warnings():   sums that don't add up (shown to people, never corrected);
- missing():            what a receipt still needs before the claim can be submitted.

A claim: draft -> manager -> hr -> finance -> payment -> completed. An approver can reject it at any of the three
steps (with a reason); its owner can correct a rejected claim and send it again, take a waiting claim back to draft
(withdraw) or cancel it until Finance has approved it.
"""
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

DRAFT, MANAGER, HR, FINANCE, PAYMENT, COMPLETED, REJECTED, CANCELLED = (
    "draft", "manager", "hr", "finance", "payment", "completed", "rejected", "cancelled")
STATUSES = (DRAFT, MANAGER, HR, FINANCE, PAYMENT, COMPLETED, REJECTED, CANCELLED)
STAGES = (MANAGER, HR, FINANCE)                       # the approval steps, in order
EDITABLE = (DRAFT, REJECTED)                          # the owner can change the receipts
NEXT = {MANAGER: HR, HR: FINANCE, FINANCE: PAYMENT}
REACH = {DRAFT: 0, MANAGER: 1, HR: 2, FINANCE: 3, PAYMENT: 4, COMPLETED: 5}      # how far a claim has got
MAX_REASON, MAX_TITLE, MAX_NOTES, MAX_TEXT, MAX_REFERENCE, MAX_ITEMS = 1000, 150, 2000, 200, 100, 100
MAX_AMOUNT = Decimal("9999999999.99")
TOLERANCE = Decimal("0.02")
PAYMENT_METHODS = ("Bank transfer", "Payroll", "Cash", "Cheque", "Other")


class Invalid(ValueError):
    """A value that can't be saved; the message is safe to show."""


# ---------------------------------------------------------------- values

def amount(value, name: str = "amount"):
    """Decimal with two places, or None when empty. Raises Invalid for anything that isn't a plain, sensible amount."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise Invalid(f"The {name} isn't a number.")
    text = str(value).strip().replace(" ", "").replace(",", "")
    if not re.fullmatch(r"-?\d{1,14}(\.\d{1,6})?", text):
        raise Invalid(f"The {name} isn't a number.")
    try:
        number = Decimal(text).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise Invalid(f"The {name} isn't a number.")
    if number < 0:
        raise Invalid(f"The {name} can't be negative.")
    if number > MAX_AMOUNT:
        raise Invalid(f"The {name} is too large.")
    return number


def day(value, name: str = "date", today: date | None = None):
    """A date from YYYY-MM-DD, or None when empty. A date in the future is refused when today is given."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        value = value.date()
    if not isinstance(value, date):
        text = str(value).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise Invalid(f"The {name} must be a date (YYYY-MM-DD).")
        try:
            value = date.fromisoformat(text)
        except ValueError:
            raise Invalid(f"The {name} isn't a real date.")
    if value.year < 2000:
        raise Invalid(f"The {name} is too long ago.")
    if today and value > today:
        raise Invalid(f"The {name} is in the future.")
    return value


def currency_code(value):
    """A three-letter code in capitals, or None when empty."""
    text = str(value or "").strip().upper()
    if not text:
        return None
    if not re.fullmatch(r"[A-Z]{3}", text):
        raise Invalid("The currency must be a three-letter code, such as NGN or USD.")
    return text


def text(value, name: str, most: int = MAX_TEXT, required: bool = False):
    """One line of text, or None when empty."""
    value = " ".join(str(value or "").split())
    if not value:
        if required:
            raise Invalid(f"The {name} is missing.")
        return None
    if len(value) > most:
        raise Invalid(f"The {name} is longer than {most} characters.")
    return value


def long_text(value, name: str, most: int, required: bool = False):
    value = str(value or "").strip()
    if not value:
        if required:
            raise Invalid(f"The {name} is missing.")
        return None
    if len(value) > most:
        raise Invalid(f"The {name} is longer than {most} characters.")
    return value


# ---------------------------------------------------------------- receipts

def receipt_warnings(r: dict) -> list:
    """What doesn't add up on a receipt: r has subtotal, tax, total (Decimal or None) and items [{"amount"}]."""
    out = []
    sub, tax, total = r.get("subtotal"), r.get("tax"), r.get("total")
    if sub is not None and tax is not None and total is not None and abs(sub + tax - total) > TOLERANCE:
        out.append(f"Subtotal {sub} plus tax {tax} is {sub + tax}, not the total {total}.")
    if tax is not None and total is not None and tax > total:
        out.append("The tax is larger than the total.")
    amounts = [i.get("amount") for i in r.get("items") or []]
    if amounts and all(a is not None for a in amounts):
        added = sum(amounts, Decimal(0))
        targets = [t for t in (sub, total) if t is not None]
        if targets and all(abs(added - t) > TOLERANCE for t in targets):
            out.append(f"The items add up to {added}, which matches neither the subtotal nor the total.")
    return out


def missing(r: dict) -> list:
    """What a receipt still needs: field names in plain words."""
    out = [name for key, name in (("merchant", "merchant"), ("date", "date"), ("currency", "currency"), ("total", "total"),
                                  ("category", "category")) if r.get(key) in (None, "")]
    if r.get("total") is not None and r["total"] <= 0 and "total" not in out:
        out.append("total")
    return out


# ---------------------------------------------------------------- who takes the manager step

def route(owner_oid: str, chain):
    """chain: the owner's managers, direct manager first; None when the directory couldn't be read.
    ("error", None, 0) | ("manager", person, skipped) | ("hr", None, skipped). A manager who is disabled, a guest,
    protected by the executive protection policy or the owner is passed over."""
    if chain is None:
        return "error", None, 0
    me, skipped = str(owner_oid or "").lower(), 0
    for m in chain:
        oid = str((m or {}).get("oid") or "").lower()
        if oid and oid != me and m.get("enabled", True) is not False and not m.get("guest") and not m.get("protected"):
            return MANAGER, m, skipped
        skipped += 1
    return HR, None, skipped


# ---------------------------------------------------------------- status changes

ACTIONS = ("submit", "approve", "reject", "pay", "withdraw", "cancel")


def act(status: str, action: str, actor: dict, claim: dict, approved_by=(), separate: bool = True) -> tuple:
    """(new status, "") when allowed, else (None, error code). For submit the new status is MANAGER; the caller
    uses route() to choose between the manager and HR.
    actor: {"oid", "hr": bool, "finance": bool}; claim: {"owner_oid", "manager_oid"};
    approved_by: object ids that approved an earlier step of this round."""
    me = str(actor.get("oid") or "").lower()
    owner = str(claim.get("owner_oid") or "").lower()
    if not me:
        return None, "not_allowed"
    if action in ("submit", "withdraw", "cancel"):
        if me != owner:
            return None, "not_allowed"
        allowed = {"submit": EDITABLE, "withdraw": STAGES, "cancel": EDITABLE + STAGES}[action]
        if status not in allowed:
            return None, "wrong_status"
        return {"submit": MANAGER, "withdraw": DRAFT, "cancel": CANCELLED}[action], ""
    if action == "pay":
        if status != PAYMENT:
            return None, "wrong_status"
        if me == owner:
            return None, "own_claim"
        return (COMPLETED, "") if actor.get("finance") else (None, "not_allowed")
    if action in ("approve", "reject"):
        if status not in STAGES:
            return None, "wrong_status"
        if me == owner:
            return None, "own_claim"
        if not holds_stage(status, actor, claim):
            return None, "not_allowed"
        if separate and me in {str(o or "").lower() for o in approved_by}:
            return None, "same_approver"
        return (NEXT[status] if action == "approve" else REJECTED), ""
    return None, "unknown_action"


def holds_stage(stage: str, actor: dict, claim: dict) -> bool:
    """Whether this person is who the step belongs to."""
    if stage == MANAGER:
        manager = str(claim.get("manager_oid") or "").lower()
        return bool(manager) and manager == str(actor.get("oid") or "").lower()
    return bool(actor.get("hr")) if stage == HR else bool(actor.get("finance")) if stage in (FINANCE, PAYMENT) else False


def can_see(claim: dict, actor: dict, decided_before: bool = False) -> bool:
    """The one visibility rule. claim: {"owner_oid", "manager_oid", "status", "reached"}. A draft is only its owner's;
    otherwise the manager it went to, HR and Finance once it reached them, and anyone who decided on it."""
    me = str(actor.get("oid") or "").lower()
    if not me:
        return False
    if me == str(claim.get("owner_oid") or "").lower():
        return True
    if claim.get("status") == DRAFT:
        return False
    if me == str(claim.get("manager_oid") or "").lower() or decided_before:
        return True
    reached = int(claim.get("reached") or 0)
    return bool((actor.get("hr") and reached >= REACH[HR]) or (actor.get("finance") and reached >= REACH[FINANCE]))
