"""Administrators give automations to people, Microsoft Entra groups and departments; and the emails about it.

An assignment (dbo.AutomationAssignments) is one automation (a template or one of the administrator's own) for a list of
targets: people, groups (members of nested groups too) and departments (the department on people's Microsoft 365 profile).
Each person reached gets their own copy (a row in dbo.Automations with AssignmentId) that runs on their own mailbox,
calendar and OneDrive. They can turn it off or on, not change or delete it.

- Kept in step: sync_all() runs every SYNC_SECONDS from the automations runner. Newcomers to a group or department get the
  copy; people who left (or whose account was disabled) lose it, history included.
- Emails go to people when they get an assigned automation, and when an administrator pauses or resumes one of theirs.
  Sent like VIRA's access emails (access_mail): from VIRA_MAIL_FROM when set, otherwise from the administrator, with
  replies to the administrator. Never raises: the change is made even when an email can't be sent.
- Steps that reach other people (reply, send, forward) are always drafts in assigned copies: nobody's mailbox sends
  email on its own because of someone else's decision.

Routes (administrators): GET /api/admin/automations/assignments, POST /api/admin/automations/assignments
{template | automation, name?, targets: [{type, key, name}], on}, DELETE /api/admin/automations/assignments/{id},
POST /api/admin/automations/assignments/{id}/sync
"""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import os
import re
from urllib.parse import quote

from aiohttp import web

import access_module as A
import automations as AU
import web_auth

SYNC_SECONDS = int(os.getenv("AUTOMATIONS_ASSIGN_SYNC_MINUTES", "180")) * 60
MAX_PEOPLE = 2000                                 # one assignment reaches at most this many people
GUID = re.compile(r"^[0-9a-fA-F-]{36}$")
_ready = False


def _ensure() -> None:
    global _ready
    if _ready:
        return
    AU._ensure()
    A._db("""IF OBJECT_ID('dbo.AutomationAssignments', 'U') IS NULL
    BEGIN
    CREATE TABLE dbo.AutomationAssignments (
        Id INT IDENTITY(1,1) PRIMARY KEY,
        Name NVARCHAR(120) NOT NULL,
        Spec NVARCHAR(MAX) NOT NULL,
        StartOn BIT NOT NULL CONSTRAINT DF_AutoAssign_On DEFAULT 1,      -- the copies start turned on
        Targets NVARCHAR(MAX) NOT NULL,                                  -- [{type: user|group|department, key, name}]
        CreatedBy NVARCHAR(256) NOT NULL, CreatedByName NVARCHAR(200) NULL,
        CreatedAt DATETIME NOT NULL CONSTRAINT DF_AutoAssign_Created DEFAULT GETDATE(),
        LastSyncAt DATETIME NULL, LastSyncNote NVARCHAR(300) NULL,
        Members INT NOT NULL CONSTRAINT DF_AutoAssign_Members DEFAULT 0);
    END""")
    _ready = True


# ---------------------------------------------------------------- emails

def _e(value) -> str:
    return html.escape(str(value or ""), quote=True)


def _mail_html(title: str, lines: list, button: bool = True) -> str:
    link = f"{web_auth.public_url()}/app?open=automations"
    body = "".join(f"<p style='margin:0 0 12px'>{line}</p>" for line in lines)
    cta = (f"<p style='margin:18px 0 0'><a href='{_e(link)}' style='background:#5b5bd6;color:#fff;padding:10px 16px;border-radius:10px;"
           f"text-decoration:none;font-weight:600'>Open my automations</a></p>") if button else ""
    return (f"<div style='font-family:Segoe UI,Arial,sans-serif;font-size:15px;color:#14122a;max-width:560px'>"
            f"<h2 style='font-size:19px;margin:0 0 14px'>{_e(title)}</h2>{body}{cta}"
            f"<p style='color:#888;font-size:12px;margin-top:22px'>VIRA Automations</p></div>")


async def email(to: str, subject: str, body_html: str, admin_email: str) -> str:
    """Send one email about automations. Returns 'sent' or why not; never raises."""
    import access_mail
    sender = access_mail.MAIL_FROM or (admin_email or "").strip()
    if not to or "@" not in to:
        return "not sent: no email address"
    if not sender:
        return "not sent: no sender (set VIRA_MAIL_FROM)"
    try:
        await access_mail._send(sender, to, admin_email or sender, subject, body_html)
        return "sent"
    except Exception as ex:
        print(f"[Automations] Couldn't email {to}: {type(ex).__name__}: {ex}")
        return f"failed: {ex}"[:200]


async def email_paused(row: dict, admin: dict, reason: str, paused: bool) -> str:
    who = _e(admin.get("name") or admin.get("email") or "An administrator")
    name = _e(row["Name"])
    if paused:
        lines = [f"Hello {_e((row.get('OwnerName') or '').split(' ')[0] or 'there')},",
                 f"{who} paused your automation <b>“{name}”</b>. It won't run until an administrator resumes it.",
                 f"Reason: {_e(reason)}" if reason else "No reason was given.",
                 "If you have questions, reply to this email."]
        subject = f"Your automation “{row['Name']}” was paused"
    else:
        lines = [f"Hello {_e((row.get('OwnerName') or '').split(' ')[0] or 'there')},",
                 f"{who} resumed your automation <b>“{name}”</b>. It runs again from now."]
        subject = f"Your automation “{row['Name']}” runs again"
    status = await email(row["OwnerEmail"], subject, _mail_html(subject, lines), admin.get("email") or "")
    await asyncio.to_thread(A._audit, admin.get("email") or "admin", "automation.emailed" if status == "sent" else "automation.email_failed",
                            f"{row['Name']} (#{row['Id']}) -> {row['OwnerEmail']}: {'paused' if paused else 'resumed'}" + ("" if status == "sent" else f" ({status})"))
    return status


async def _email_assigned(person: dict, assignment: dict, spec: dict, on: bool) -> None:
    steps = AU.describe(spec)
    lines = [f"Hello {_e((person.get('name') or '').split(' ')[0] or 'there')},",
             f"{_e(assignment.get('CreatedByName') or assignment['CreatedBy'])} set up the automation <b>“{_e(assignment['Name'])}”</b> for you in VIRA.",
             f"<b>When:</b> {_e(steps['when'])}" + (f"<br><b>AI step:</b> {_e(steps['ai'])}" if steps.get("ai") else "")
             + "".join(f"<br><b>Then:</b> {_e(d)}" for d in steps["do"]),
             "It works with your own mailbox, calendar and OneDrive. Anything it writes to other people is saved as a draft for you to check."
             if any(a["type"] in AU.OUTWARD for a in spec["actions"]) else "It works with your own mailbox, calendar and OneDrive.",
             "It's turned on." if on else "It's off until you turn it on.",
             "You can turn it off at any time under Automations in VIRA."]
    await email(person["email"], f"New automation for you: {assignment['Name']}", _mail_html("A new automation for you", lines),
                assignment["CreatedBy"])


# ---------------------------------------------------------------- who an assignment reaches

def _clean_targets(targets) -> list:
    out, seen = [], set()
    for t in targets if isinstance(targets, list) else []:
        kind = str((t or {}).get("type") or "")
        key = re.sub(r"\s+", " ", str((t or {}).get("key") or "")).strip()[:100]
        if kind not in ("user", "group", "department") or not key or (kind != "department" and not GUID.match(key)):
            continue
        if (kind, key.lower()) in seen:
            continue
        seen.add((kind, key.lower()))
        out.append({"type": kind, "key": key, "name": re.sub(r"\s+", " ", str(t.get("name") or key)).strip()[:150]})
    return out[:50]


SELECT = "$select=id,displayName,mail,userPrincipalName,accountEnabled"


async def members(targets: list) -> dict:
    """oid -> {oid, email, name}: the enabled people the targets reach right now. Raises when the directory can't be read
    (so a failed lookup never removes anyone's automation)."""
    people = {}

    def add(u):
        email = (u.get("mail") or u.get("userPrincipalName") or "").lower()
        if u.get("id") and "@" in email and u.get("accountEnabled") is not False and "#ext#" not in email:
            people[u["id"].lower()] = {"oid": u["id"].lower(), "email": email, "name": u.get("displayName")}
    for t in targets:
        if t["type"] == "user":
            add(await A._graph(f"/users/{t['key']}?{SELECT}"))
        elif t["type"] == "group":
            for u in await A._all(f"/groups/{t['key']}/transitiveMembers/microsoft.graph.user?{SELECT}&$top=999"):
                add(u)
        else:
            flt = quote(f"department eq '{A._odata(t['key'])}'")
            for u in await A._all(f"/users?$filter={flt}&{SELECT}&$top=999"):
                add(u)
        if len(people) > MAX_PEOPLE:
            raise ValueError(f"That reaches more than {MAX_PEOPLE} people. Choose smaller groups or departments.")
    return people


# ---------------------------------------------------------------- assignments

def _row(r: dict) -> dict:
    return {"id": r["Id"], "name": r["Name"], "on": bool(r["StartOn"]), "targets": json.loads(r["Targets"] or "[]"),
            "by": r["CreatedByName"] or r["CreatedBy"], "created": r["CreatedAt"].isoformat(timespec="minutes"),
            "synced": r["LastSyncAt"].isoformat(timespec="minutes") if r.get("LastSyncAt") else None, "note": r.get("LastSyncNote"),
            "members": r["Members"], "steps": AU.describe(json.loads(r["Spec"]))}


def list_assignments() -> list:
    _ensure()
    rows = A._db("SELECT * FROM dbo.AutomationAssignments ORDER BY Id DESC", fetch=True)
    counts = {r["AssignmentId"]: (r["n"], r["on_n"]) for r in A._db(
        "SELECT AssignmentId, COUNT(*) AS n, SUM(CASE WHEN Enabled = 1 THEN 1 ELSE 0 END) AS on_n FROM dbo.Automations "
        "WHERE AssignmentId IS NOT NULL GROUP BY AssignmentId", fetch=True)}
    return [{**_row(r), "members": counts.get(r["Id"], (0, 0))[0], "running": counts.get(r["Id"], (0, 0))[1] or 0} for r in rows]


def _assigned_spec(spec: dict) -> dict:
    spec = AU.clean_spec(spec)
    for a in spec["actions"]:
        if a["type"] in AU.OUTWARD:
            a["mode"] = "draft"                       # never sends from someone's mailbox on its own
    return spec


async def assign(admin: dict, name: str, spec: dict, targets, on: bool) -> dict:
    _ensure()
    targets = _clean_targets(targets)
    if not targets:
        raise ValueError("Choose at least one person, group or department.")
    spec = _assigned_spec(spec)
    name = AU._text(name, 120) or "Automation"
    found = await members(targets)                    # check it reaches people before saving anything
    if not found:
        raise ValueError("Those groups or departments have no one with a mailbox in them.")
    rows = await asyncio.to_thread(A._db, """INSERT INTO dbo.AutomationAssignments (Name, Spec, StartOn, Targets, CreatedBy, CreatedByName)
        OUTPUT inserted.Id VALUES (?, ?, ?, ?, ?, ?)""", (name, json.dumps(spec), 1 if on else 0, json.dumps(targets),
                                                         (admin.get("email") or "admin").lower(), admin.get("name")), True)
    aid = rows[0]["Id"]
    await asyncio.to_thread(A._audit, admin.get("email") or "admin", "automation.assign",
                            f"{name} (assignment #{aid}) to " + ", ".join(f"{t['name']} ({t['type']})" for t in targets))
    result = await sync(aid, found)
    return {"id": aid, **result}


def _get(aid: int) -> dict | None:
    rows = A._db("SELECT * FROM dbo.AutomationAssignments WHERE Id = ?", (aid,), fetch=True)
    return rows[0] if rows else None


def _add_copy(assignment: dict, spec: dict, person: dict) -> None:
    on = bool(assignment["StartOn"])
    A._db("""INSERT INTO dbo.Automations (OwnerOid, OwnerEmail, OwnerName, Name, Spec, Enabled, Draft, NextRunAt, LastSeen, AssignmentId, AssignedBy)
             VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)""",
          (person["oid"], person["email"], person.get("name"), assignment["Name"], json.dumps(spec), 1 if on else 0,
           AU._first_run(spec) if on else None, dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           assignment["Id"], assignment.get("CreatedByName") or assignment["CreatedBy"]))


def _remove_copies(ids: list) -> None:
    for i in range(0, len(ids), 200):
        part = ids[i:i + 200]
        marks = ",".join("?" * len(part))
        A._db(f"DELETE FROM dbo.AutomationRuns WHERE AutomationId IN ({marks})", tuple(part))
        A._db(f"DELETE FROM dbo.Automations WHERE Id IN ({marks})", tuple(part))


async def sync(aid: int, found: dict | None = None, notify: bool = True) -> dict:
    """Give the copy to everyone the assignment reaches now, and take it from people it no longer reaches."""
    assignment = await asyncio.to_thread(_get, aid)
    if not assignment:
        return {"added": 0, "removed": 0, "members": 0}
    if found is None:
        try:
            found = await members(json.loads(assignment["Targets"]))
        except Exception as ex:                      # the directory couldn't be read: change nothing
            await asyncio.to_thread(A._db, "UPDATE dbo.AutomationAssignments SET LastSyncNote = ? WHERE Id = ?",
                                    (f"Couldn't read the directory: {ex}"[:300], aid))
            raise
    spec = json.loads(assignment["Spec"])
    have = {r["OwnerOid"]: r["Id"] for r in await asyncio.to_thread(
        A._db, "SELECT Id, OwnerOid FROM dbo.Automations WHERE AssignmentId = ?", (aid,), True)}
    new = [p for oid, p in found.items() if oid not in have]
    gone = [i for oid, i in have.items() if oid not in found]
    for person in new:
        await asyncio.to_thread(_add_copy, assignment, spec, person)
    if gone:
        await asyncio.to_thread(_remove_copies, gone)
    await asyncio.to_thread(A._db, "UPDATE dbo.AutomationAssignments SET LastSyncAt = GETDATE(), LastSyncNote = NULL, Members = ? WHERE Id = ?",
                            (len(found), aid))
    if new or gone:
        await asyncio.to_thread(A._audit, assignment["CreatedBy"], "automation.assign_sync",
                                f"{assignment['Name']} (assignment #{aid}): {len(new)} added, {len(gone)} removed")
    if notify and new:
        gate = asyncio.Semaphore(5)

        async def one(p):
            async with gate:
                await _email_assigned(p, assignment, spec, bool(assignment["StartOn"]))
        await asyncio.gather(*(one(p) for p in new))
    return {"added": len(new), "removed": len(gone), "members": len(found)}


async def sync_all() -> None:
    _ensure()
    for r in await asyncio.to_thread(A._db, "SELECT Id FROM dbo.AutomationAssignments", (), True):
        try:
            await sync(r["Id"])
        except Exception as ex:
            print(f"[Automations] Keeping assignment #{r['Id']} in step failed: {type(ex).__name__}: {ex}")


def remove(aid: int, by: str) -> int:
    _ensure()
    assignment = _get(aid)
    if not assignment:
        return -1
    ids = [r["Id"] for r in A._db("SELECT Id FROM dbo.Automations WHERE AssignmentId = ?", (aid,), fetch=True)]
    _remove_copies(ids)
    A._db("DELETE FROM dbo.AutomationAssignments WHERE Id = ?", (aid,))
    A._audit(by, "automation.unassign", f"{assignment['Name']} (assignment #{aid}): removed from {len(ids)} people")
    return len(ids)


# ---------------------------------------------------------------- routes (administrators)

def _err(text, status=400):
    return web.json_response({"error": text}, status=status)


async def api_list(request):
    await A._require_admin(request)
    return web.json_response({"items": await asyncio.to_thread(list_assignments)})


async def api_assign(request):
    import webchat_module
    admin = await A._require_admin(request)
    if not webchat_module._same_origin(request):
        return _err("Refused.", 403)
    body = await request.json()
    if body.get("template"):
        t = AU.TEMPLATES.get(str(body["template"]))
        if not t:
            return _err("Unknown template.")
        name, spec = t[0], t[3]
    else:
        try:
            row = await asyncio.to_thread(AU.get, int(body.get("automation") or 0), (admin.get("oid") or "").lower())
        except (TypeError, ValueError):
            row = None
        if not row:
            return _err("Choose a template or one of your automations.")
        name, spec = row["Name"], json.loads(row["Spec"])
    try:
        out = await assign(admin, body.get("name") or name, spec, body.get("targets"), bool(body.get("on", True)))
    except ValueError as ex:
        return _err(str(ex))
    except Exception as ex:
        print(f"[Automations] Assigning failed: {type(ex).__name__}: {ex}")
        return _err("VIRA couldn't read the directory just now. Please try again.", 502)
    return web.json_response(out)


async def api_sync(request):
    await A._require_admin(request)
    try:
        return web.json_response(await sync(int(request.match_info["id"])))
    except Exception as ex:
        print(f"[Automations] Sync failed: {type(ex).__name__}: {ex}")
        return _err("VIRA couldn't read the directory just now. Please try again.", 502)


async def api_remove(request):
    admin = await A._require_admin(request)
    n = await asyncio.to_thread(remove, int(request.match_info["id"]), admin.get("email") or "admin")
    return web.json_response({"removed": n}) if n >= 0 else _err("Not found.", 404)


def add_routes(app: web.Application) -> None:
    app.router.add_get("/api/admin/automations/assignments", api_list)
    app.router.add_post("/api/admin/automations/assignments", api_assign)
    app.router.add_post(r"/api/admin/automations/assignments/{id:\d+}/sync", api_sync)
    app.router.add_delete(r"/api/admin/automations/assignments/{id:\d+}", api_remove)
