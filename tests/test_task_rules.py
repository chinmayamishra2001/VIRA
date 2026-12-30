"""VIRA Tasks, phase 1: the approval table, delegation, status changes, dates and escalation stages (task_rules), and
reading the management chain (task_hierarchy) with a fake directory. No network, database or AI."""
import asyncio
from datetime import date, datetime

import pytest

import task_rules as R


def P(oid, enabled=True, protected=False, guest=False):
    return {"oid": oid, "email": f"{oid}@example.com", "name": oid.title(), "enabled": enabled, "guest": guest,
            "protected": protected}


TUNDE = P("tunde")
# Tunde's chain: lead (level 1) -> hod (2) -> gm (3) -> md (4) -> chair (5)
CHAIN = [P("lead"), P("hod"), P("gm"), P("md"), P("chair")]


# ---------------------------------------------------------------- the nine rows, in order

def test_row1_self():
    r = R.route("tunde", TUNDE, "ok", CHAIN)
    assert (r.outcome, r.row, r.notify) == (R.DIRECT, 1, ())


def test_row1_wins_even_without_a_chain():
    assert R.route("tunde", TUNDE, "ok", None).row == 1


def test_row2_protected_executive():
    r = R.route("amaka", P("ceo", protected=True), "ok", [])
    assert (r.outcome, r.row) == (R.REFUSE, 2)


def test_row2_before_lookup_failure():
    assert R.route("amaka", P("ceo", protected=True), "ok", None).row == 2


@pytest.mark.parametrize("receiver,status,reason", [(None, "not_found", "not_found"), (P("x", enabled=False), "ok", "disabled"),
                                                    (P("x", guest=True), "ok", "guest")])
def test_row3_not_usable(receiver, status, reason):
    r = R.route("amaka", receiver, status, CHAIN)
    assert (r.outcome, r.row, r.reason) == (R.REFUSE, 3, reason)


def test_row4_directory_failure_creates_nothing():
    assert (R.route("amaka", TUNDE, "ok", None).outcome, R.route("amaka", TUNDE, "ok", None).row) == (R.REFUSE, 4)
    assert R.route("amaka", None, "error", None).row == 4
    assert R.route("amaka", None, "error", None).reason == "lookup_failed"


def test_row4_is_not_row7():
    """A failed lookup is never treated as 'no manager'."""
    assert R.route("amaka", TUNDE, "ok", None).row == 4
    assert R.route("amaka", TUNDE, "ok", []).row == 7


def test_row5_direct_manager():
    r = R.route("lead", TUNDE, "ok", CHAIN)
    assert (r.outcome, r.row, r.notify) == (R.DIRECT, 5, ("receiver",))


@pytest.mark.parametrize("level", [2, 5])
def test_row6_senior_in_chain(level):
    r = R.route(CHAIN[level - 1]["oid"], TUNDE, "ok", CHAIN)
    assert (r.outcome, r.row) == (R.DIRECT, 6)
    assert r.notify == ("receiver", "direct_manager_info") and r.info_manager["oid"] == "lead"


def test_row6_protected_direct_manager_not_told():
    chain = [P("coo", protected=True), P("ceo2")]
    r = R.route("ceo2", TUNDE, "ok", chain)
    assert r.row == 6 and r.info_manager is None and r.notify == ("receiver",)


def test_row7_no_manager_admin_approves():
    r = R.route("amaka", TUNDE, "ok", [])
    assert (r.outcome, r.row, r.approver_kind, r.notify) == (R.APPROVAL, 7, "admin", ("admins",))


def test_row8_protected_direct_manager_receiver_accepts():
    r = R.route("amaka", TUNDE, "ok", [P("coo", protected=True), P("chair")])
    assert (r.outcome, r.row, r.approver_kind) == (R.APPROVAL, 8, "receiver")


def test_row9_colleague_needs_direct_manager():
    r = R.route("amaka", TUNDE, "ok", CHAIN)
    assert (r.outcome, r.row, r.approver_kind, r.approver["oid"]) == (R.APPROVAL, 9, "manager", "lead")


def test_hod_of_another_department_needs_approval():
    """A senior person outside the receiver's own chain is not 'HOD or senior manager' for this rule."""
    r = R.route("finance_hod", TUNDE, "ok", CHAIN)
    assert (r.outcome, r.row) == (R.APPROVAL, 9)


def test_disabled_direct_manager_next_enabled_approves():
    chain = [P("lead", enabled=False), P("hod"), P("gm")]
    r = R.route("amaka", TUNDE, "ok", chain)
    assert r.row == 9 and r.approver["oid"] == "hod"


def test_all_managers_disabled_admin_approves():
    assert R.route("amaka", TUNDE, "ok", [P("lead", enabled=False)]).row == 7


def test_disabled_then_protected_receiver_accepts():
    assert R.route("amaka", TUNDE, "ok", [P("lead", enabled=False), P("coo", protected=True)]).row == 8


def test_object_ids_compared_in_lower_case():
    assert R.route("LEAD", TUNDE, "ok", [P("lead")]).row == 5
    assert R.route("Tunde", P("TUNDE"), "ok", CHAIN).row == 1


# ---------------------------------------------------------------- delegation

def test_delegate_to_own_team_is_immediate():
    # Tunde delegates to Bayo, who reports to Tunde
    r = R.delegation("tunde", "hod", P("bayo"), "ok", [P("tunde"), P("lead")])
    assert (r.outcome, r.row) == (R.DIRECT, 5)


def test_delegate_to_another_team_needs_their_manager():
    r = R.delegation("tunde", "hod", P("ngozi"), "ok", [P("ops_lead"), P("ops_hod")])
    assert (r.outcome, r.row, r.approver["oid"]) == (R.APPROVAL, 9, "ops_lead")


def test_delegation_never_borrows_the_requesters_authority():
    # the HOD asked Tunde; Tunde passing it to a peer in the HOD's department still needs the peer's manager
    r = R.delegation("tunde", "hod", P("peer"), "ok", [P("lead"), P("hod")])
    assert r.outcome == R.APPROVAL


@pytest.mark.parametrize("kwargs,code", [
    ({"receiver": P("tunde")}, "delegate_to_self"),
    ({"receiver": P("hod")}, "delegate_to_requester"),
    ({"receiver": P("ada"), "previous_holders": ["ADA"]}, "previous_holder"),
    ({"receiver": P("ada"), "delegations_so_far": 3}, "too_many_delegations"),
    ({"receiver": P("ada"), "pending_approval": True}, "delegation_pending"),
])
def test_delegation_limits(kwargs, code):
    args = {"receiver_status": "ok", "chain": [P("lead")], **kwargs}
    r = R.delegation("tunde", "hod", **args)
    assert (r.outcome, r.reason) == (R.REFUSE, code)


def test_third_delegation_still_allowed():
    assert R.delegation("tunde", "hod", P("ada"), "ok", [P("tunde")], delegations_so_far=2).outcome == R.DIRECT


# ---------------------------------------------------------------- deciding approvals

APPROVAL = {"status": "pending", "approver_kind": "manager", "approver_oid": "lead", "escalated_oid": "hod",
            "receiver_oid": "tunde", "created": date(2026, 12, 21)}          # a Monday


def test_only_the_approver_decides():
    assert R.may_decide("lead", "amaka", APPROVAL)
    assert not R.may_decide("stranger", "amaka", APPROVAL)
    assert not R.may_decide("tunde", "amaka", APPROVAL)


def test_requester_never_approves_own_request():
    assert not R.may_decide("lead", "lead", APPROVAL)
    assert not R.may_decide("admin1", "admin1", {**APPROVAL, "approver_kind": "admin"}, is_admin=True)


def test_admin_and_receiver_approvals():
    assert R.may_decide("admin1", "amaka", {**APPROVAL, "approver_kind": "admin"}, is_admin=True)
    assert not R.may_decide("admin1", "amaka", {**APPROVAL, "approver_kind": "admin"}, is_admin=False)
    assert R.may_decide("tunde", "amaka", {**APPROVAL, "approver_kind": "receiver"})


def test_next_manager_up_after_three_working_days():
    assert not R.may_decide("hod", "amaka", APPROVAL, today=date(2026, 12, 23))     # Wed: 2 working days
    assert R.may_decide("hod", "amaka", APPROVAL, today=date(2026, 12, 24))         # Thu: 3 working days


def test_decided_approval_cannot_be_decided_again():
    assert not R.may_decide("lead", "amaka", {**APPROVAL, "status": "approved"})


def test_approval_reminder_stages_skip_weekends():
    fri = date(2026, 12, 25)
    assert R.approval_stage(fri, date(2026, 12, 27)) == ""          # Sunday: no working day yet
    assert R.approval_stage(fri, date(2026, 12, 28)) == "remind"    # Monday
    assert R.approval_stage(fri, date(2026, 12, 30)) == "escalate"  # Wednesday


# ---------------------------------------------------------------- status changes

TASK = {"status": "in_progress", "requester_oid": "amaka", "assignee_oid": "tunde", "due": date(2026, 12, 24)}


def test_done_needs_completion_note():
    assert R.change(TASK, {"assignee"}, "done").error == "needs_note"
    ok = R.change(TASK, {"assignee"}, "done", note="Vendor list sent to Finance")
    assert ok.ok and ok.sets == {"progress": 100, "completion_note": "Vendor list sent to Finance"}


def test_self_assigned_needs_no_note():
    mine = {**TASK, "requester_oid": "tunde"}
    assert R.change(mine, {"assignee", "requester"}, "done").ok


def test_open_subtasks_block_done():
    c = R.change(TASK, {"assignee"}, "done", note="ok", open_subtasks=["VT-7"])
    assert c.error == "open_subtasks" and c.detail["open"] == ["VT-7"]


def test_note_length_capped():
    assert R.change(TASK, {"assignee"}, "done", note="x" * 2001).error == "note_too_long"


def test_who_may_move_what():
    assert R.change(TASK, {"requester"}, "done", note="x").error == "not_allowed"      # only the assignee finishes
    assert R.change(TASK, {"watcher"}, "blocked", reason="x").error == "not_allowed"
    assert R.change(TASK, {"assignee"}, "blocked").error == "needs_reason"
    assert R.change(TASK, {"requester"}, "cancelled").ok
    assert R.change({**TASK, "status": "pending_approval"}, {"approver"}, "rejected").error == "needs_reason"
    assert R.change({**TASK, "status": "pending_approval"}, {"approver"}, "todo").ok


def test_reopen_needs_reason_and_new_due_when_past():
    done = {**TASK, "status": "done"}
    assert R.change(done, {"requester"}, "in_progress").error == "needs_reason"
    assert R.change(done, {"requester"}, "in_progress", reason="Missing Q4", today=date(2026, 12, 28)).error == "needs_new_due"
    c = R.change(done, {"requester"}, "in_progress", reason="Missing Q4", new_due=date(2026, 12, 30), today=date(2026, 12, 28))
    assert c.ok and c.sets["completion_note"] is None and c.sets["due"] == date(2026, 12, 30)


def test_title_locks_after_approval():
    assert R.may_edit({**TASK, "status": "pending_approval"}, {"requester"}, "title")
    assert not R.may_edit(TASK, {"requester"}, "title")
    assert R.may_edit(TASK, {"requester"}, "due") and R.may_edit(TASK, {"requester"}, "priority")
    assert not R.may_edit(TASK, {"assignee"}, "due") and R.may_edit(TASK, {"assignee"}, "progress")
    assert R.may_edit({**TASK, "requester_oid": "tunde"}, {"assignee", "requester"}, "title")    # your own task


# ---------------------------------------------------------------- dates and escalation

def test_working_days():
    fri, mon = date(2026, 12, 25), date(2026, 12, 28)
    assert R.add_working_days(fri, 1) == mon and R.previous_working_day(mon) == fri
    assert R.working_days_between(fri, mon) == 1 and R.working_days_between(mon, fri) == 0
    assert R.is_overdue(date(2026, 12, 23), "todo", date(2026, 12, 24))
    assert not R.is_overdue(date(2026, 12, 23), "done", date(2026, 12, 24))
    assert R.days_overdue(date(2026, 12, 20), date(2026, 12, 24)) == 4


def test_stage_times_for_a_thursday_due_date():
    t = R.stage_times(date(2026, 12, 24))                            # Thursday
    assert t[1] == datetime(2026, 12, 23, 8) and t[2] == datetime(2026, 12, 24, 15)
    assert t[3] == datetime(2026, 12, 25, 8) and t[4] == datetime(2026, 12, 29, 8)


@pytest.mark.parametrize("now,stage", [(datetime(2026, 12, 22, 17), 0), (datetime(2026, 12, 23, 8), 1),
                                       (datetime(2026, 12, 24, 14, 59), 1), (datetime(2026, 12, 24, 15), 2),
                                       (datetime(2026, 12, 25, 8), 3), (datetime(2026, 12, 29, 8), 4),
                                       (datetime(2027, 1, 20, 8), 4)])
def test_escalation_stage_by_time(now, stage):
    assert R.escalation_stage(date(2026, 12, 24), "in_progress", now) == stage


def test_after_downtime_only_the_latest_stage():
    # created (or the server back) on Monday 28th for a task due Thursday 24th: straight to stage 3, not 1-2-3
    assert R.escalation_stage(date(2026, 12, 24), "todo", datetime(2026, 12, 28, 9)) == 3


def test_weekend_due_date_stage2_on_friday():
    t = R.stage_times(date(2026, 12, 26))                            # Saturday
    assert t[1] == datetime(2026, 12, 25, 8) and t[2] == datetime(2026, 12, 25, 15)
    assert t[3] == datetime(2026, 12, 28, 8)


def test_finished_or_pending_tasks_do_not_escalate():
    for status in ("done", "cancelled", "rejected", "pending_approval"):
        assert R.escalation_stage(date(2026, 12, 24), status, datetime(2026, 12, 29, 9)) == 0


def test_new_due_date_restarts_the_stages():
    old = R.escalation_key(128, 3, date(2026, 12, 24), "Lead")
    new = R.escalation_key(128, 3, date(2027, 1, 8), "lead")
    assert old == "VT-128:esc3:2026-12-24:lead" and old != new
    assert R.escalation_stage(date(2027, 1, 8), "in_progress", datetime(2026, 12, 29, 9)) == 0


def test_stage_recipients():
    assert R.STAGE_TO[1] == ("assignee",) and "direct_manager" in R.STAGE_TO[3] and "next_manager" in R.STAGE_TO[4]


def test_stale_in_progress():
    assert R.is_stale("in_progress", date(2026, 12, 17), date(2026, 12, 24))
    assert not R.is_stale("in_progress", date(2026, 12, 21), date(2026, 12, 24))
    assert not R.is_stale("todo", date(2026, 12, 1), date(2026, 12, 24))


def test_parse_due():
    assert R.parse_due("2026-12-31") == date(2026, 12, 31) and R.parse_due("Friday") is None and R.parse_due(None) is None


# ---------------------------------------------------------------- reading the chain (fake directory)

def _directory(managers: dict, users: dict | None = None, fail: set = frozenset()):
    """managers: oid -> manager oid; users: oid -> extra fields; fail: oids whose manager read returns HTTP 500."""
    users = users or {}

    async def get(path):
        oid = path.split("/users/")[1].split("/")[0].split("?")[0].lower()
        if path.split("?")[0].endswith("/manager"):
            if oid in fail:
                return 500, None
            m = managers.get(oid)
            if not m:
                return 404, None
            return 200, {"id": m.upper(), "displayName": m.title(), "mail": f"{m}@example.com",
                         "accountEnabled": users.get(m, {}).get("enabled", True)}
        return (200, {"id": oid, "displayName": oid, "mail": f"{oid}@example.com"}) if oid in users else (404, None)
    return get


@pytest.fixture
def H(monkeypatch):
    import task_hierarchy
    task_hierarchy.forget()
    yield task_hierarchy, monkeypatch
    task_hierarchy.forget()


def test_chain_complete_and_lower_case(H):
    h, mp = H
    mp.setattr(h, "_get", _directory({"tunde": "lead", "lead": "hod", "hod": "gm"}))
    chain = asyncio.run(h.chain("TUNDE"))
    assert [m["oid"] for m in chain] == ["lead", "hod", "gm"]


def test_chain_failure_is_never_partial(H):
    h, mp = H
    mp.setattr(h, "_get", _directory({"tunde": "lead", "lead": "hod", "hod": "gm"}, fail={"hod"}))
    assert asyncio.run(h.chain("tunde")) is None


def test_no_manager_is_an_empty_list(H):
    h, mp = H
    mp.setattr(h, "_get", _directory({}))
    assert asyncio.run(h.chain("tunde")) == []


def test_loop_in_chain_stops_safely(H):
    h, mp = H
    mp.setattr(h, "_get", _directory({"tunde": "lead", "lead": "hod", "hod": "lead"}))
    assert [m["oid"] for m in asyncio.run(h.chain("tunde"))] == ["lead", "hod"]


def test_chain_at_most_ten_levels(H):
    h, mp = H
    mp.setattr(h, "_get", _directory({f"u{i}": f"u{i + 1}" for i in range(30)}))
    assert len(asyncio.run(h.chain("u0"))) == 10


def test_disabled_manager_is_reported(H):
    h, mp = H
    mp.setattr(h, "_get", _directory({"tunde": "lead", "lead": "hod"}, users={"lead": {"enabled": False}}))
    chain = asyncio.run(h.chain("tunde"))
    assert chain[0]["enabled"] is False
    assert R.route("amaka", TUNDE, "ok", chain).approver["oid"] == "hod"


def test_only_successful_reads_are_cached(H):
    h, mp = H
    calls = []
    good = _directory({"tunde": "lead"})

    async def flaky(path):
        calls.append(path)
        return (500, None) if len(calls) == 1 else await good(path)
    mp.setattr(h, "_get", flaky)
    assert asyncio.run(h.chain("tunde")) is None                    # failure: not cached
    assert [m["oid"] for m in asyncio.run(h.chain("tunde"))] == ["lead"]
    n = len(calls)
    asyncio.run(h.chain("tunde"))
    assert len(calls) == n                                          # success: cached


def test_user_lookup_outcomes(H):
    h, mp = H
    mp.setattr(h, "_get", _directory({}, users={"tunde": {}}))
    assert asyncio.run(h.user("tunde"))[0] == "ok"
    assert asyncio.run(h.user("nobody"))[0] == "not_found"

    async def down(path):
        return 0, None
    mp.setattr(h, "_get", down)
    assert asyncio.run(h.user("tunde")) == ("error", None)


def test_guest_and_protected_flags():
    import task_hierarchy as h
    g = h.person({"id": "X", "userPrincipalName": "ext_user#EXT#@tenant.onmicrosoft.com", "userType": "Guest"})
    assert g["guest"] and g["oid"] == "x"
    from executive_protection import PROTECTED
    exec_email = sorted(PROTECTED)[0]
    assert h.person({"id": "c", "mail": exec_email})["protected"]
