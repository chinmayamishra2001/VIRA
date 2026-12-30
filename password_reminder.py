import asyncio
import os
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import aiohttp

CHANGE_URL = "https://myaccount.microsoft.com"
NEVER = 2147483647
DEFAULT_WINDOW = 7
SESSION_KEY = "password_reminder_date"
_deps = {}
_domains = {"at": 0, "value": {}}


def configure(**helpers) -> None:
    for name, value in helpers.items():
        _deps.setdefault(name, value)


def enabled() -> bool:
    return str(os.getenv("PASSWORD_REMINDER_ENABLED", "false")).strip().lower() in ("1", "true", "yes", "on")


async def _graph(path: str):
    token = await _deps["get_graph_token"]()
    if not token:
        raise RuntimeError("no Graph token")
    async with aiohttp.ClientSession() as s:
        async with s.get(f"https://graph.microsoft.com/v1.0/{path}", headers={"Authorization": f"Bearer {token}"},
                         timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status == 404:
                return None
            if r.status != 200:
                raise RuntimeError(f"Graph HTTP {r.status} for {path.split('?')[0]}")
            return await r.json()


async def domain_policies() -> dict:
    if time.time() - _domains["at"] < 12 * 3600 and _domains["value"]:
        return _domains["value"]
    data = await _graph("domains?$select=id,passwordValidityPeriodInDays,passwordNotificationWindowInDays") or {}
    value = {}
    for d in data.get("value") or []:
        days = d.get("passwordValidityPeriodInDays")
        value[d["id"].lower()] = (days if days and days < NEVER else None, d.get("passwordNotificationWindowInDays") or DEFAULT_WINDOW)
    _domains.update(at=time.time(), value=value)
    return value


def expiry(user: dict, policies: dict, now: datetime) -> dict:
    if not user:
        return {"status": "unknown"}
    if "disablepasswordexpiration" in str(user.get("passwordPolicies") or "").lower():
        return {"status": "never"}
    if user.get("onPremisesSyncEnabled"):
        return {"status": "on_premises"}
    domain = str(user.get("userPrincipalName") or "").split("@")[-1].lower()
    validity, window = policies.get(domain, (None, DEFAULT_WINDOW))
    if not validity:
        return {"status": "never"}
    changed = user.get("lastPasswordChangeDateTime")
    if not changed:
        return {"status": "unknown"}
    expires = datetime.fromisoformat(changed.replace("Z", "+00:00")) + timedelta(days=validity)
    days_left = (expires - now).total_seconds() / 86400
    return {"status": "expired" if days_left <= 0 else "expires", "expires_on": expires.strftime("%d %b %Y"),
            "days_left": max(0, int(days_left)), "window": window, "validity": validity}


async def user_expiry(email: str) -> dict:
    user = await _graph(f"users/{urllib.parse.quote(email)}?$select=userPrincipalName,accountEnabled,passwordPolicies,"
                        "lastPasswordChangeDateTime,onPremisesSyncEnabled")
    return expiry(user, await domain_policies(), datetime.now(timezone.utc))


async def check_my_password(email: str) -> dict:
    if not email:
        return {"error": "Could not identify your corporate email address."}
    try:
        info = await user_expiry(email)
    except Exception as e:
        print(f"[Password Reminder] Lookup failed for {email}: {e}")
        return {"error": "I couldn't read your password details from Microsoft just now. Please try again later."}
    messages = {
        "never": "Your Microsoft 365 password is set to never expire.",
        "on_premises": "Your password is managed by the company's on-premises directory, so I can't see its expiry. Please contact ICT.",
        "unknown": "I couldn't find when your password was last changed.",
        "expired": f"Your Microsoft 365 password expired on {info.get('expires_on')}. Change it at {CHANGE_URL} (Password > Change password).",
        "expires": f"Your Microsoft 365 password expires on {info.get('expires_on')}, in {info.get('days_left')} days. "
                   f"You can change it any time at {CHANGE_URL} (Password > Change password).",
    }
    return {"status": "Success", "password": info["status"], **{k: v for k, v in info.items() if k != "status"},
            "message": messages[info["status"]],
            "note": "VIRA cannot change or reset passwords; only Microsoft's own page can."}


def reminder_text(info: dict) -> str:
    days = info["days_left"]
    when = "today" if days == 0 else ("tomorrow" if days == 1 else f"in {days} days")
    return (f"🔐 Your Microsoft 365 (System/Outlook) password expires {when}, on {info['expires_on']}.\n\n"
            f"Please change it at {CHANGE_URL} → Password → Change password. Afterwards, sign in again with the new "
            f"password in Outlook and Teams on your phone.\n\nVIRA will never ask you for your password.")


async def run_once() -> dict:
    storage = _deps["storage"]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sessions = await asyncio.to_thread(storage.get_all_sessions)
    sent = checked = 0
    for email, session in (sessions or {}).items():
        if not isinstance(session, dict) or "reference" not in session or session.get(SESSION_KEY) == today:
            continue
        checked += 1
        try:
            info = await user_expiry(email)
        except Exception as e:
            print(f"[Password Reminder] Lookup failed for {email}: {e}")
            continue
        if info["status"] != "expires" or info["days_left"] > info["window"]:
            continue
        if await _deps["send_notification"](email, reminder_text(info)):
            sent += 1
            fresh = storage.get_session(email) or session
            fresh[SESSION_KEY] = today
            storage.save_session(email, fresh)
        await asyncio.sleep(0.5)
    print(f"[Password Reminder] {today}: checked {checked} users, sent {sent} reminders")
    return {"checked": checked, "sent": sent}


def _next_run(now: datetime) -> datetime:
    hour = int(os.getenv("PASSWORD_REMINDER_HOUR_UTC", "7"))
    run = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return run if run > now else run + timedelta(days=1)


async def daily_loop() -> None:
    if not enabled():
        print("[Password Reminder] Daily reminders are off (set PASSWORD_REMINDER_ENABLED=true in .env to turn them on)")
        return
    while True:
        now = datetime.now(timezone.utc)
        wait = (_next_run(now) - now).total_seconds()
        print(f"[Password Reminder] Next reminder run in {wait / 3600:.1f} hours")
        await asyncio.sleep(wait)
        try:
            await run_once()
        except Exception as e:
            print(f"[Password Reminder] Run failed: {type(e).__name__}: {e}")
