"""VIRA Tasks: the rules, as pure functions (no database, network, settings or VIRA imports), so they can be tested anywhere.

- route():          who must agree before a task reaches someone (the nine rows of the approval table, first match wins);
- delegation():     the same table with the person delegating as the requester, plus the delegation limits;
- may_decide():     who may approve or reject an open approval (never the requester; the escalated manager after 3 days);
- change():         every status change, from chat, cards, the board or the API (completion note, reasons, sub-tasks);
- may_edit():       which fields a person may change (title and description lock once the work was approved);
- dates:            working days (Monday to Friday), overdue, approval reminders and the four escalation stages.

People are plain dicts: {"oid", "email", "name", "enabled", "guest", "protected"}. The caller (task_hierarchy) fills
"protected" from executive_protection, so this file stays free of VIRA imports. A chain is the receiver's managers,
level 1 (direct manager) first; None means the directory could not be read, which is never the same as no manager.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

# ---------------------------------------------------------------- routing

DIRECT, APPROVAL, REFUSE = "direct", "approval", "refuse"


@dataclass(frozen=True)
class Route:
    outcome: str                     # direct | approval | refuse
    row: int                         # the row of the approval table that matched (1-9), for the history and tests
    reason: str                      # short code: self, protected, not_found, disabled, guest, lookup_failed, manager, ...
    approver_kind: str = ""          # manager | receiver | admin (approval only)
    approver: dict | None = None     # the manager who decides (manager approvals only)
    notify: tuple = ()               # who is told now: "receiver", "direct_manager_info", "admins", "approver"
    info_manager: dict | None = None  # the direct manager told for information (row 6)


def _oid(person) -> str:
    return str((person or {}).get("oid") or "").strip().lower()


def _usable(person) -> bool:
    return bool(person) and person.get("enabled", True) is not False


def route(requester_oid: str, receiver: dict | None, receiver_status: str, chain: list | None) -> Route:
    """The approval table. receiver_status: "ok", "not_found" or "error" (the directory could not be read).
    chain: the receiver's managers from a live directory read (level 1 first), or None when that read failed."""
    me = str(requester_oid or "").strip().lower()
    if receiver_status == "ok" and receiver and _oid(receiver) == me and me:
        return Route(DIRECT, 1, "self")                                             # 1. assigning yourself
    if receiver and receiver.get("protected"):
        return Route(REFUSE, 2, "protected")                                        # 2. protected executive
    if receiver_status == "not_found" or (receiver_status == "ok" and not receiver):
        return Route(REFUSE, 3, "not_found")                                        # 3. not in the directory
    if receiver_status == "ok" and receiver.get("enabled") is False:
        return Route(REFUSE, 3, "disabled")
    if receiver_status == "ok" and receiver.get("guest"):
        return Route(REFUSE, 3, "guest")
    if receiver_status != "ok" or chain is None:
        return Route(REFUSE, 4, "lookup_failed")                                    # 4. the directory failed
    levels = [_oid(m) for m in chain]
    direct = chain[0] if chain else None
    if me and levels and levels[0] == me:
        return Route(DIRECT, 5, "direct_manager", notify=("receiver",))              # 5. the direct manager
    if me and me in levels[1:]:
        info = direct if _usable(direct) and not direct.get("protected") else None
        return Route(DIRECT, 6, "senior_manager", notify=("receiver",) + (("direct_manager_info",) if info else ()),
                     info_manager=info)                                              # 6. HOD / senior in the chain
    approver = next((m for m in chain if _usable(m)), None)  # a disabled direct manager: the next enabled one up
    if approver is None:
        return Route(APPROVAL, 7, "no_manager", approver_kind="admin", notify=("admins",))   # 7. no manager
    if approver.get("protected"):
        return Route(APPROVAL, 8, "manager_protected", approver_kind="receiver", notify=("receiver",))  # 8. receiver accepts
    return Route(APPROVAL, 9, "manager", approver_kind="manager", approver=approver, notify=("approver",))  # 9. everyone else


# ---------------------------------------------------------------- delegation

MAX_DELEGATIONS = 3


def delegation(delegator_oid: str, requester_oid: str, receiver: dict | None, receiver_status: str, chain: list | None,
               previous_holders=(), delegations_so_far: int = 0, pending_approval: bool = False) -> Route:
    """Delegating a task: the limits first, then route() with the person delegating as the requester (never the
    original requester's authority)."""
    me, to = str(delegator_oid or "").lower(), _oid(receiver)
    if pending_approval:
        return Route(REFUSE, 0, "delegation_pending")
    if delegations_so_far >= MAX_DELEGATIONS:
        return Route(REFUSE, 0, "too_many_delegations")
    if to and to == me:
        return Route(REFUSE, 0, "delegate_to_self")
    if to and to == str(requester_oid or "").lower():
        return Route(REFUSE, 0, "delegate_to_requester")
    if to and to in {str(o or "").lower() for o in previous_holders}:
        return Route(REFUSE, 0, "previous_holder")
    return route(me, receiver, receiver_status, chain)


# ---------------------------------------------------------------- deciding an approval

APPROVAL_REMIND_DAYS, APPROVAL_ESCALATE_DAYS = 1, 3


def may_decide(clicker_oid: str, requester_oid: str, approval: dict, is_admin: bool = False, today: date | None = None) -> bool:
    """approval: {"status", "approver_kind", "approver_oid", "escalated_oid", "receiver_oid", "created"(date)}."""
    me = str(clicker_oid or "").lower()
    if not me or approval.get("status") != "pending" or me == str(requester_oid or "").lower():
        return False                                          # nobody approves their own request, administrators included
    kind = approval.get("approver_kind")
    if kind == "receiver":
        return me == str(approval.get("receiver_oid") or "").lower()
    if kind == "admin":
        return bool(is_admin)
    if me == str(approval.get("approver_oid") or "").lower():
        return True
    escalated = str(approval.get("escalated_oid") or "").lower()
    created = approval.get("created")
    return bool(escalated and me == escalated and created and today
                and working_days_between(created, today) >= APPROVAL_ESCALATE_DAYS)


def approval_stage(created: date, today: date) -> str:
    """"" (nothing yet), "remind" (after 1 working day) or "escalate" (after 3: the next manager up may also decide)."""
    days = working_days_between(created, today)
    return "escalate" if days >= APPROVAL_ESCALATE_DAYS else "remind" if days >= APPROVAL_REMIND_DAYS else ""


# ---------------------------------------------------------------- status changes

STATUSES = ("pending_approval", "todo", "in_progress", "blocked", "done", "rejected", "cancelled")
OPEN = ("todo", "in_progress", "blocked")
CLOSED = ("done", "rejected", "cancelled")
PRIORITIES = ("low", "medium", "high", "urgent")
MAX_NOTE = 2000

# (from, to) -> who may make the change, and what it needs
TRANSITIONS = {
    ("pending_approval", "todo"): {"who": {"approver"}},
    ("pending_approval", "rejected"): {"who": {"approver"}, "needs": "reason"},
    ("pending_approval", "cancelled"): {"who": {"requester"}},
    ("todo", "in_progress"): {"who": {"assignee"}},
    ("todo", "blocked"): {"who": {"assignee"}, "needs": "reason"},
    ("todo", "done"): {"who": {"assignee"}, "needs": "note"},
    ("in_progress", "todo"): {"who": {"assignee"}},
    ("in_progress", "blocked"): {"who": {"assignee"}, "needs": "reason"},
    ("in_progress", "done"): {"who": {"assignee"}, "needs": "note"},
    ("blocked", "in_progress"): {"who": {"assignee"}},
    ("blocked", "todo"): {"who": {"assignee"}},
    ("blocked", "done"): {"who": {"assignee"}, "needs": "note"},
    ("todo", "cancelled"): {"who": {"requester"}},
    ("in_progress", "cancelled"): {"who": {"requester"}},
    ("blocked", "cancelled"): {"who": {"requester"}},
    ("done", "in_progress"): {"who": {"requester"}, "needs": "reason"},          # reopen
    ("rejected", "cancelled"): {"who": {"requester"}},
}


@dataclass
class Check:
    ok: bool
    error: str = ""                  # a code the caller words: not_allowed, needs_reason, needs_note, open_subtasks, ...
    detail: dict = field(default_factory=dict)
    sets: dict = field(default_factory=dict)   # what the change also sets (progress 100, note cleared, ...)


def self_assigned(task: dict) -> bool:
    return bool(task.get("requester_oid")) and str(task["requester_oid"]).lower() == str(task.get("assignee_oid") or "").lower()


def change(task: dict, roles: set, to: str, *, reason: str = "", note: str = "", open_subtasks=(),
           new_due: date | None = None, today: date | None = None) -> Check:
    """May this person (with these roles on the task) move it to `to`? The single check used by chat, cards, the board
    and the API. task: {"status", "requester_oid", "assignee_oid", "due"}."""
    frm = task.get("status")
    if to not in STATUSES:
        return Check(False, "unknown_status")
    if frm == to:
        return Check(False, "same_status")
    rule = TRANSITIONS.get((frm, to))
    if rule is None:
        return Check(False, "not_allowed", {"from": frm, "to": to})
    who = set(rule["who"])
    if self_assigned(task) and roles & {"requester", "assignee"}:
        roles = roles | {"requester", "assignee"}                # your own task: you are both
    if not (roles & who):
        return Check(False, "not_allowed", {"from": frm, "to": to})
    needs = rule.get("needs")
    if needs == "reason" and not (reason or "").strip():
        return Check(False, "needs_reason")
    sets = {}
    if to == "done":
        clean = (note or "").strip()
        if not clean and not self_assigned(task):
            return Check(False, "needs_note")
        if len(clean) > MAX_NOTE:
            return Check(False, "note_too_long", {"max": MAX_NOTE})
        if open_subtasks:
            return Check(False, "open_subtasks", {"open": list(open_subtasks)})
        sets.update(progress=100, completion_note=clean or None)
    if frm == "done" and to == "in_progress":                       # reopen: the old note stays in the history
        due = task.get("due")
        if due and today and due < today and not (new_due and new_due >= today):
            return Check(False, "needs_new_due")
        sets.update(completion_note=None)
        if new_due:
            sets.update(due=new_due)
    return Check(True, sets=sets)


EDITABLE = {"due": {"requester"}, "priority": {"requester"}, "progress": {"assignee"}, "labels": {"requester", "assignee"},
            "title": {"requester"}, "description": {"requester"}}


def may_edit(task: dict, roles: set, fld: str) -> bool:
    """Title and description: only before approval (or on your own task), so approved work can't be swapped."""
    if task.get("status") in CLOSED and fld != "labels":
        return False
    who = EDITABLE.get(fld)
    if not who:
        return False
    if self_assigned(task) and roles & {"requester", "assignee"}:
        return True
    if fld in ("title", "description") and task.get("status") != "pending_approval":
        return False
    return bool(roles & who)


# ---------------------------------------------------------------- dates (working days are Monday to Friday)

def is_working_day(d: date) -> bool:
    return d.weekday() < 5


def add_working_days(d: date, n: int) -> date:
    step = 1 if n >= 0 else -1
    left = abs(n)
    while left:
        d += timedelta(days=step)
        if is_working_day(d):
            left -= 1
    return d


def working_days_between(start: date, end: date) -> int:
    """Working days after `start` up to and including `end` (0 when end <= start)."""
    if end <= start:
        return 0
    days, d = 0, start
    while d < end:
        d += timedelta(days=1)
        days += is_working_day(d)
    return days


def previous_working_day(d: date) -> date:
    return add_working_days(d, -1)


def on_or_before_working_day(d: date) -> date:
    return d if is_working_day(d) else previous_working_day(d)


def is_overdue(due: date | None, status: str, today: date) -> bool:
    return bool(due) and due < today and status not in CLOSED


def days_overdue(due: date | None, today: date) -> int:
    return max(0, (today - due).days) if due else 0


STALE_WORKING_DAYS = 5
MORNING, AFTERNOON = time(8, 0), time(15, 0)


def is_stale(status: str, last_activity: date, today: date) -> bool:
    return status == "in_progress" and working_days_between(last_activity, today) >= STALE_WORKING_DAYS


# The four escalation stages for an open task with a due date and no completion note
STAGE_TO = {1: ("assignee",), 2: ("assignee", "requester_info"), 3: ("assignee", "requester", "direct_manager"),
            4: ("assignee", "requester", "direct_manager", "next_manager")}


def stage_times(due: date) -> dict:
    """stage -> when it is due (local time)."""
    return {1: datetime.combine(previous_working_day(due), MORNING),
            2: datetime.combine(on_or_before_working_day(due), AFTERNOON),
            3: datetime.combine(add_working_days(due, 1), MORNING),
            4: datetime.combine(add_working_days(due, 3), MORNING)}


def escalation_stage(due: date | None, status: str, now: datetime) -> int:
    """The latest stage that applies now (0: none). After downtime or for a task created close to its due date, only
    this one is sent; each stage goes once per task and due date (the caller's dedup key holds the due date)."""
    if not due or status not in OPEN:
        return 0
    reached = [s for s, at in stage_times(due).items() if now >= at]
    return max(reached) if reached else 0


def escalation_key(task_id: int, stage: int, due: date, oid: str) -> str:
    return f"VT-{task_id}:esc{stage}:{due.isoformat()}:{str(oid or '').lower()}"


def digest_due(now: datetime) -> bool:
    """The daily digest goes at 08:00 on working days."""
    return is_working_day(now.date()) and now.time() >= MORNING


def weekly_due(now: datetime) -> bool:
    return now.weekday() == 0 and now.time() >= MORNING


def parse_due(value) -> date | None:
    """YYYY-MM-DD (or a date) -> date; anything else -> None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None
