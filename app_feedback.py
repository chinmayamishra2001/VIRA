"""
Rate the VIRA web app, leave feedback and recommendations.

- Everyone: /feedback (in the web app's menu: "Rate VIRA Web"). A 1-5 star rating, what they like / what should be better,
  feedback in their own words, and a recommendation (with the part of VIRA it is about). They can follow what they sent
  and read the team's reply under "My feedback".
- Administrators only (VIRA_ADMINS, or the "admin" permission): /admin/feedback. Average rating,
  spread, trend, top likes and pain points, every response with filters; set a status (new, reviewing, planned, done,
  closed) and reply. The person is told in Teams and by email when someone replies. Export as CSV.
  Also shows the ratings people give the bot at the end of Teams chats (dbo.UserFeedback), without the transcripts.

Table (created on first use): dbo.AppFeedback.
"""

import asyncio
import csv
import io
import json

from aiohttp import web

import access_module as A
import web_auth

LIKES = ["Fast answers", "Easy to use", "Looks great", "Voice chat", "Documents & flipbooks", "Mail & calendar", "IT tickets", "Translations"]
BETTER = ["Speed", "Wrong or unclear answers", "Hard to find things", "Design", "Errors", "Missing features"]
AREAS = {"general": "VIRA in general", "chat": "Chat and answers", "voice": "Voice chat", "support": "IT support and tickets",
         "mail": "Mail and calendar", "documents": "Documents, presentations and flipbooks", "people": "People and SharePoint",
         "mobile": "Phone and app install", "other": "Something else"}
KINDS = ("feedback", "idea", "problem")
STATUSES = ("new", "reviewing", "planned", "done", "closed")
_ready = False


def _ensure() -> None:
    global _ready
    if _ready:
        return
    A._db("""
IF OBJECT_ID('dbo.AppFeedback') IS NULL
BEGIN
    CREATE TABLE dbo.AppFeedback (
        FeedbackId INT IDENTITY(1,1) PRIMARY KEY,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_AppFeedback_Created DEFAULT GETDATE(),
        UserObjectId NVARCHAR(100) NOT NULL,
        UserName NVARCHAR(200) NULL,
        UserEmail NVARCHAR(200) NULL,
        Rating TINYINT NOT NULL,                      -- 1..5 stars
        Kind NVARCHAR(12) NOT NULL,                   -- feedback | idea | problem
        Area NVARCHAR(30) NOT NULL,                   -- AREAS key
        Tags NVARCHAR(500) NULL,                      -- what they like / what should be better (comma separated)
        Comment NVARCHAR(2000) NULL,                  -- feedback in their own words
        Recommendation NVARCHAR(2000) NULL,           -- what they'd add or change
        Status NVARCHAR(12) NOT NULL CONSTRAINT DF_AppFeedback_Status DEFAULT 'new',
        Reply NVARCHAR(1500) NULL,
        RepliedBy NVARCHAR(200) NULL,
        RepliedDate DATETIME NULL,
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedDate DATETIME NULL);
    CREATE INDEX IX_AppFeedback_Created ON dbo.AppFeedback (CreatedDate DESC);
    CREATE INDEX IX_AppFeedback_User ON dbo.AppFeedback (UserObjectId, CreatedDate DESC);
END""")
    _ready = True


def _db(sql, params=(), fetch=False):
    _ensure()
    return A._db(sql, params, fetch)


def _row(r: dict, full: bool) -> dict:
    out = {"id": r["FeedbackId"], "at": A._iso(r["CreatedDate"]), "rating": r["Rating"], "kind": r["Kind"], "area": r["Area"],
           "areaLabel": AREAS.get(r["Area"], r["Area"]), "tags": [t for t in (r["Tags"] or "").split("|") if t], "comment": r["Comment"] or "",
           "recommendation": r["Recommendation"] or "", "status": r["Status"], "reply": r["Reply"] or "", "repliedBy": r["RepliedBy"],
           "repliedAt": A._iso(r["RepliedDate"])}
    if full:
        out.update(name=r["UserName"], email=r["UserEmail"], updatedBy=r["UpdatedBy"], updatedAt=A._iso(r["UpdatedDate"]))
    return out


def _session(request) -> dict:
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web.HTTPUnauthorized(text=json.dumps({"error": "Please sign in again."}), content_type="application/json")
    user["oid"] = user["oid"].lower()
    return user


async def _reviewer(request) -> dict:
    user = _session(request)
    if not await A.can(user["oid"], "admin"):                     # administrators only; everyone else sees just their own feedback
        raise web.HTTPForbidden(text=json.dumps({"error": "Only VIRA administrators can review app feedback."}), content_type="application/json")
    if request.method != "GET":
        import webchat_module as wc
        if not wc._same_origin(request):
            raise web.HTTPForbidden()
    return user


async def new_count(oid: str):
    """For the web app's menu: how many new responses are waiting (None when this person can't review feedback)."""
    if not await A.can(oid, "admin"):
        return None
    return (await asyncio.to_thread(lambda: _db("SELECT COUNT(*) AS n FROM dbo.AppFeedback WHERE Status = 'new'", fetch=True)))[0]["n"]


async def last_rated(oid: str):
    rows = await asyncio.to_thread(lambda: _db("SELECT MAX(CreatedDate) AS d FROM dbo.AppFeedback WHERE UserObjectId = ?", (oid.lower(),), fetch=True))
    return A._iso(rows[0]["d"]) if rows else None


# ---------------------------------------------------------------- pages

async def feedback_page(request):
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    if await A.can(_session(request)["oid"], "admin"):              # administrators don't rate VIRA: they review everyone's ratings
        raise web.HTTPFound("/admin/feedback" + (f"?{request.query_string}" if request.query_string else ""))
    return web.Response(text=A._template("feedback.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


async def admin_page(request):
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    user = _session(request)
    if not await A.check(user["oid"], "feedback", "web page", "/admin/feedback", user.get("name")):
        return A.forbidden_response("feedback")
    return web.Response(text=A._template("feedbackadmin.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- everyone

async def api_options(request):
    user = _session(request)
    mine = await asyncio.to_thread(lambda: _db("SELECT TOP 50 * FROM dbo.AppFeedback WHERE UserObjectId = ? ORDER BY FeedbackId DESC",
                                               (user["oid"],), fetch=True))
    return web.json_response({"likes": LIKES, "better": BETTER, "areas": [{"key": k, "label": v} for k, v in AREAS.items()],
                              "mine": [_row(r, False) for r in mine], "name": user.get("name")})


async def api_submit(request):
    import webchat_module as wc
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user = _session(request)
    if await A.can(user["oid"], "admin"):
        return web.json_response({"error": "Administrators review ratings in App feedback; they don't rate VIRA themselves."}, status=403)
    body = await request.json()
    try:
        rating = int(body.get("rating"))
    except (TypeError, ValueError):
        rating = 0
    if not 1 <= rating <= 5:
        return web.json_response({"error": "Choose a rating from 1 to 5 stars."}, status=400)
    kind = body.get("kind") if body.get("kind") in KINDS else "feedback"
    area = body.get("area") if body.get("area") in AREAS else "general"
    tags = [t for t in (body.get("tags") or []) if t in LIKES or t in BETTER][:12]
    comment = str(body.get("comment") or "").strip()[:2000]
    recommendation = str(body.get("recommendation") or "").strip()[:2000]
    if rating <= 2 and not comment and not recommendation and not tags:
        return web.json_response({"error": "Sorry it wasn't great. Tell us what went wrong so we can fix it."}, status=400)

    def save():
        recent = _db("SELECT COUNT(*) AS n FROM dbo.AppFeedback WHERE UserObjectId = ? AND CreatedDate > DATEADD(day, -1, GETDATE())",
                     (user["oid"],), fetch=True)[0]["n"]
        if recent >= 10:
            return None
        _db("""INSERT INTO dbo.AppFeedback (UserObjectId, UserName, UserEmail, Rating, Kind, Area, Tags, Comment, Recommendation)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user["oid"], user.get("name"), user.get("email"), rating, kind, area, "|".join(tags), comment or None, recommendation or None))
        return _db("SELECT MAX(FeedbackId) AS id FROM dbo.AppFeedback WHERE UserObjectId = ?", (user["oid"],), fetch=True)[0]["id"]
    fid = await asyncio.to_thread(save)
    if not fid:
        return web.json_response({"error": "Thanks! You've sent a lot today. Please try again tomorrow."}, status=429)
    print(f"[Feedback] {rating}/5 {kind} from {user.get('email')}")
    import feedback_mail                                          # a copy of what they sent, with a reference number
    row = (await asyncio.to_thread(_db, "SELECT * FROM dbo.AppFeedback WHERE FeedbackId = ?", (fid,), True))[0]
    emailed = await feedback_mail.send(row, "received")
    return web.json_response({"id": fid, "email": emailed})


# ---------------------------------------------------------------- reviewers

async def api_list(request):
    await _reviewer(request)

    def load():
        rows = _db("SELECT TOP 1000 * FROM dbo.AppFeedback ORDER BY FeedbackId DESC", fetch=True)
        weeks = _db("""SELECT DATEDIFF(week, CreatedDate, GETDATE()) AS w, AVG(CAST(Rating AS FLOAT)) AS avg, COUNT(*) AS n
                       FROM dbo.AppFeedback WHERE CreatedDate > DATEADD(week, -12, GETDATE()) GROUP BY DATEDIFF(week, CreatedDate, GETDATE())""", fetch=True)
        teams = []
        try:
            import chatlog_crypto                       # comments are stored encrypted (AES-128)
            teams = [chatlog_crypto.decrypt_row(r, "UserFeedback") for r in
                     A._db("""SELECT TOP 300 Id, Email, Rating, Comments, Timestamp FROM UserFeedback ORDER BY Id DESC""", fetch=True)]
        except Exception as ex:
            print(f"[Feedback] Teams ratings not available: {ex}")
        return rows, weeks, teams
    rows, weeks, teams = await asyncio.to_thread(load)
    import feedback_mail
    mails = await asyncio.to_thread(feedback_mail.emails_for, [r["FeedbackId"] for r in rows])
    return web.json_response({
        "items": [{**_row(r, True), "emails": mails[r["FeedbackId"]]} for r in rows], "statuses": STATUSES, "areas": AREAS, "likes": LIKES, "better": BETTER,
        "weeks": [{"ago": w["w"], "avg": round(w["avg"], 2), "n": w["n"]} for w in weeks],
        "teams": [{"id": t["Id"], "email": t["Email"], "rating": t["Rating"], "comment": t["Comments"] or "", "at": A._iso(t["Timestamp"])} for t in teams]})


async def api_update(request):
    user = await _reviewer(request)
    fid = int(request.match_info["id"])
    body = await request.json()
    status = body.get("status")
    reply = body.get("reply")
    if status is not None and status not in STATUSES:
        raise web.HTTPBadRequest()
    reply = None if reply is None else str(reply).strip()[:1500]

    def run():
        rows = _db("SELECT * FROM dbo.AppFeedback WHERE FeedbackId = ?", (fid,), fetch=True)
        if not rows:
            return None
        r = rows[0]
        old = r["Status"]
        new_status = status or ("reviewing" if reply and r["Status"] == "new" else r["Status"])
        replied = reply is not None and reply != (r["Reply"] or "")
        _db(f"""UPDATE dbo.AppFeedback SET Status = ?, UpdatedBy = ?, UpdatedDate = GETDATE()
                {", Reply = ?, RepliedBy = ?, RepliedDate = GETDATE()" if replied else ""} WHERE FeedbackId = ?""",
            (new_status, user.get("email"), *((reply or None, user.get("name") or user.get("email")) if replied else ()), fid))
        r.update(Status=new_status, Reply=reply if replied else r["Reply"])
        return r, replied, old
    done = await asyncio.to_thread(run)
    if not done:
        raise web.HTTPNotFound()
    r, replied, old = done
    import feedback_mail
    emailed = None
    if replied and reply:                                          # a reply (with the status at that moment)
        who = user.get("name") or "The VIRA team"
        if r["UserEmail"]:
            A._notify(r["UserEmail"], f"💬 {who} replied to your VIRA feedback: {reply}\n\nSee it in Rate VIRA Web → My feedback: {web_auth.public_url()}/feedback#mine")
        emailed = await feedback_mail.send(r, "reply", user, reply=reply, old_status=old)
    elif r["Status"] != old:                                       # any other action: the status changed
        if r["UserEmail"]:
            A._notify(r["UserEmail"], f"📌 Your VIRA feedback #{fid} is now: {feedback_mail.STATUS_TEXT.get(r['Status'], r['Status'])}.\n\n"
                                      f"See it in Rate VIRA Web → My feedback: {web_auth.public_url()}/feedback#mine")
        emailed = await feedback_mail.send(r, "status", user, old_status=old)
    return web.json_response({"ok": True, "status": r["Status"], "email": emailed})


async def api_csv(request):
    await _reviewer(request)
    rows = await asyncio.to_thread(lambda: _db("SELECT * FROM dbo.AppFeedback ORDER BY FeedbackId DESC", fetch=True))
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Id", "Date", "Name", "Email", "Rating", "Type", "About", "Tags", "Feedback", "Recommendation", "Status", "Reply", "Replied by"])
    def cell(v):                                   # text people typed must never run as an Excel formula
        v = "" if v is None else str(v)
        return "'" + v if v[:1] in ("=", "+", "-", "@", chr(9), chr(13)) else v
    for r in rows:
        w.writerow([cell(x) for x in [r["FeedbackId"], r["CreatedDate"].strftime("%Y-%m-%d %H:%M"), r["UserName"], r["UserEmail"], r["Rating"], r["Kind"],
                    AREAS.get(r["Area"], r["Area"]), (r["Tags"] or "").replace("|", ", "), r["Comment"], r["Recommendation"], r["Status"], r["Reply"], r["RepliedBy"]]])
    return web.Response(body=("﻿" + out.getvalue()).encode("utf-8"), content_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="vira-feedback.csv"', "Cache-Control": "no-store"})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/feedback", feedback_page)
    app.router.add_get("/admin/feedback", admin_page)
    app.router.add_get("/api/web/feedback", api_options)
    app.router.add_post("/api/web/feedback", api_submit)
    app.router.add_get("/api/admin/feedback", api_list)
    app.router.add_put(r"/api/admin/feedback/{id:\d+}", api_update)
    app.router.add_get("/api/admin/feedback.csv", api_csv)
