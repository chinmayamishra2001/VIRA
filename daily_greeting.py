import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

from microsoft_agents.activity import Activity, ActivityTypes, Attachment, ChannelAccount, ConversationAccount, ConversationParameters, ConversationReference
from microsoft_agents.hosting.core import TurnContext

SESSION_KEY = "daily_greeting_date"
OPT_OUT_KEY = "daily_greeting_opt_out"
CHANNEL_STATE_KEY = "system:daily_greeting_channel"
OPT_OUT_ACTION = "daily_greeting_opt_out"
OPT_IN_ACTION = "daily_greeting_opt_in"
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_SERVICE_URL = "https://smba.trafficmanager.net/teams/"
SEND_DELAY_SECONDS = 0.4

DAY_LINES = (
    "Happy Monday! A fresh week and a fresh start.",
    "Happy Tuesday! Let's keep the momentum going.",
    "Happy Wednesday! We're halfway through the week.",
    "Happy Thursday! The weekend is almost in sight.",
    "Happy Friday! Let's sort out any IT issues before the weekend.",
    "Happy Saturday! Thank you to everyone working the weekend shift.",
    "Happy Sunday! Working today? VIRA is on duty with you.",
)

HELP_LINES = (
    "- 🎫 Raise or track a support ticket\r"
    "- 🔑 Request access to a Power App\r"
    "- 💻 View your assets and pending approvals\r"
    "- 📄 Find IT guides and documents on SharePoint"
)

_deps = {}


def configure(**helpers) -> None:
    for name, value in helpers.items():
        _deps.setdefault(name, value)


def _env(name: str, default: str = "") -> str:
    return str(os.getenv(name, default) or default).strip()


def enabled() -> bool:
    return _env("DAILY_GREETING_ENABLED", "false").lower() in ("1", "true", "yes", "on")


def modes() -> set:
    return {m.strip().lower() for m in _env("DAILY_GREETING_MODE", "channel,personal").split(",") if m.strip()}


def greeting_days() -> set:
    raw = _env("DAILY_GREETING_DAYS", "all").lower()
    if raw in ("all", "*", "daily"):
        return set(range(7))
    return {DAY_NAMES.index(d.strip()[:3]) for d in raw.split(",") if d.strip()[:3] in DAY_NAMES}


def skip_dates() -> set:
    return {d.strip() for d in _env("DAILY_GREETING_SKIP_DATES").split(",") if d.strip()}


def only_to() -> set:
    return {e.strip().lower() for e in _env("DAILY_GREETING_ONLY_TO").split(",") if e.strip()}


def local_now() -> datetime:
    offset = float(_env("DAILY_GREETING_UTC_OFFSET", "1"))
    return datetime.now(timezone(timedelta(hours=offset)))


def _send_time() -> tuple:
    hour, _, minute = _env("DAILY_GREETING_TIME", "08:00").partition(":")
    return int(hour), int(minute or 0)


def is_greeting_day(now: datetime) -> bool:
    return now.weekday() in greeting_days() and now.strftime("%Y-%m-%d") not in skip_dates()


def portal_url() -> str:
    url = _env("DAILY_GREETING_PORTAL_URL")
    if url:
        return url
    domain = _env("FRESHSERVICE_DOMAIN")
    return f"https://{domain}/support/home" if domain else ""


def _salutation(now: datetime) -> str:
    if now.hour < 12:
        return "Good morning"
    if now.hour < 17:
        return "Good afternoon"
    return "Good evening"


def _card(body: list, actions: list) -> dict:
    return {"type": "AdaptiveCard", "version": "1.3", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": body, "actions": actions}


def _intro(title: str, now: datetime, text: str) -> list:
    return [
        {"type": "TextBlock", "text": title, "size": "Large", "weight": "Bolder", "wrap": True},
        {"type": "TextBlock", "text": DAY_LINES[now.weekday()], "isSubtle": True, "spacing": "None", "wrap": True},
        {"type": "TextBlock", "text": text, "wrap": True},
        {"type": "TextBlock", "text": HELP_LINES, "wrap": True, "spacing": "Small"},
    ]


def _im_back(title: str, text: str) -> dict:
    return {"type": "Action.Submit", "title": title, "data": {"msteams": {"type": "imBack", "value": text}}}


def button_text(value_payload) -> str:
    # Teams posts an imBack button as a normal text message; other clients (e.g. Agents Playground) send only its data.
    msteams = value_payload.get("msteams") if isinstance(value_payload, dict) else None
    if isinstance(msteams, dict) and msteams.get("type") == "imBack":
        return str(msteams.get("value") or "")
    return ""


def personal_card(first_name: str, now: datetime) -> dict:
    body = _intro(f"☀️ {_salutation(now)}, {first_name}!", now,
                  "VIRA is online and ready to help with your IT support today. "
                  "Just type what you need, or tap a button below.")
    body.append({"type": "TextBlock", "text": "Don't want these daily greetings? Tap **Stop daily greetings**.",
                 "size": "Small", "isSubtle": True, "wrap": True, "spacing": "Medium"})
    return _card(body, [
        _im_back("🎫 My open tickets", "Show my open tickets"),
        _im_back("➕ Raise a ticket", "I want to raise a support ticket"),
        _im_back("🔑 Power Apps access", "I need access to a Power App"),
        {"type": "Action.Submit", "title": "Stop daily greetings", "data": {"action": OPT_OUT_ACTION}},
    ])


def channel_card(now: datetime) -> dict:
    app_id = _env("MICROSOFT_APP_ID")
    body = _intro(f"☀️ {_salutation(now)}, everyone!", now,
                  "VIRA, your IT support assistant, is online and ready to help today. "
                  "Open a chat with VIRA and tell it what you need:")
    actions = []
    if app_id:
        actions.append({"type": "Action.OpenUrl", "title": "💬 Chat with VIRA",
                        "url": f"https://teams.microsoft.com/l/chat/0/0?users=28:{app_id}"})
    if portal_url():
        actions.append({"type": "Action.OpenUrl", "title": "🌐 IT Support Portal", "url": portal_url()})
    return _card(body, actions)


def _card_activity(card: dict) -> Activity:
    return Activity(type=ActivityTypes.message,
                    attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)])


def _first_name(session: dict) -> str:
    name = str(((session.get("reference") or {}).get("user") or {}).get("name") or "").split()
    return name[0] if name else "there"


def _service_url(sessions: dict) -> str:
    configured = _env("DAILY_GREETING_SERVICE_URL")
    if configured:
        return configured
    for session in (sessions or {}).values():
        url = isinstance(session, dict) and (session.get("reference") or {}).get("service_url")
        if url:
            return url
    return DEFAULT_SERVICE_URL


async def _post_to_channel(channel_id: str, service_url: str, card: dict) -> None:
    adapter, app_id, tenant_id = _deps["adapter"], _env("MICROSOFT_APP_ID"), _env("MICROSOFT_APP_TENANT_ID") or None
    agent = ChannelAccount(id=f"28:{app_id}", name="VIRA")
    message = _card_activity(card)
    try:
        # Sending to the channel's own conversation id starts a new post in that channel.
        reference = ConversationReference(
            channel_id="msteams", service_url=service_url, agent=agent,
            conversation=ConversationAccount(id=channel_id, is_group=True, conversation_type="channel", tenant_id=tenant_id))
        continuation = TurnContext.apply_conversation_reference(Activity(type=ActivityTypes.message), reference)

        async def callback(turn_context: TurnContext):
            await turn_context.send_activity(message)

        await adapter.continue_conversation(agent_app_id=app_id, continuation_activity=continuation, callback=callback)
    except Exception as first_error:
        print(f"[Daily Greeting] Channel post via conversation id failed ({first_error}); trying create_conversation")
        params = ConversationParameters(is_group=True, agent=agent, activity=message, tenant_id=tenant_id,
                                        channel_data={"channel": {"id": channel_id}, "tenant": {"id": tenant_id}})

        async def no_op(_turn_context: TurnContext):
            return None

        await adapter.create_conversation(app_id, "msteams", service_url, "https://api.botframework.com",
                                          params, no_op)


async def _send_channel(now: datetime, today: str, sessions: dict) -> str:
    channel_id = _env("DAILY_GREETING_CHANNEL_ID")
    if not channel_id:
        return "skipped (DAILY_GREETING_CHANNEL_ID is not set)"
    storage = _deps["storage"]
    state = await asyncio.to_thread(storage.get_session, CHANNEL_STATE_KEY) or {}
    if state.get(SESSION_KEY) == today:
        return "already posted today"
    try:
        await _post_to_channel(channel_id, _service_url(sessions), channel_card(now))
    except Exception as e:
        print(f"[Daily Greeting] Channel post failed: {type(e).__name__}: {e}")
        return "failed"
    state[SESSION_KEY] = today
    await asyncio.to_thread(storage.save_session, CHANNEL_STATE_KEY, state)
    return "posted"


async def _send_personal(now: datetime, today: str, sessions: dict) -> dict:
    storage, send = _deps["storage"], _deps["send_notification"]
    sent = skipped = failed = 0
    test_users = only_to()
    for email, session in list((sessions or {}).items()):
        if test_users and email.lower() not in test_users:
            continue
        reference = isinstance(session, dict) and session.get("reference")
        if not reference or (reference.get("conversation") or {}).get("is_group"):
            continue
        if session.get(OPT_OUT_KEY) or today in (session.get(SESSION_KEY), session.get("last_welcome_date")):
            skipped += 1
            continue
        try:
            ok = await send(email, None, personal_card(_first_name(session), now))
        except Exception as e:
            print(f"[Daily Greeting] Send failed for {email}: {type(e).__name__}: {e}")
            ok = False
        if ok:
            sent += 1
            fresh = await asyncio.to_thread(storage.get_session, email) or session
            fresh[SESSION_KEY] = today
            fresh["last_welcome_date"] = today  # stops app.py's first-message greeting from greeting again
            await asyncio.to_thread(storage.save_session, email, fresh)
        else:
            failed += 1
        await asyncio.sleep(SEND_DELAY_SECONDS)
    return {"sent": sent, "skipped": skipped, "failed": failed}


async def run_once(now: datetime = None) -> dict:
    now = now or local_now()
    today = now.strftime("%Y-%m-%d")
    if not is_greeting_day(now):
        print(f"[Daily Greeting] {today} ({DAY_NAMES[now.weekday()]}) is not a greeting day; nothing sent")
        return {"date": today, "skipped_day": True}
    sessions = await asyncio.to_thread(_deps["storage"].get_all_sessions)
    result = {"date": today}
    if "channel" in modes():
        result["channel"] = await _send_channel(now, today, sessions)
    if "personal" in modes():
        result["personal"] = await _send_personal(now, today, sessions)
    print(f"[Daily Greeting] {result}")
    return result


async def daily_loop() -> None:
    if not enabled():
        print("[Daily Greeting] Daily greetings are off (set DAILY_GREETING_ENABLED=true in .env to turn them on)")
        return
    hour, minute = _send_time()
    catchup = timedelta(hours=float(_env("DAILY_GREETING_CATCHUP_HOURS", "4")))
    print(f"[Daily Greeting] On at {hour:02d}:{minute:02d} (UTC offset {_env('DAILY_GREETING_UTC_OFFSET', '1')}), "
          f"modes={sorted(modes())}, days={[DAY_NAMES[d] for d in sorted(greeting_days())]}"
          + (f", TEST MODE: only {sorted(only_to())}" if only_to() else ""))
    while True:
        now = local_now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now < target + catchup:
            try:
                await run_once(now)
            except Exception as e:
                print(f"[Daily Greeting] Run failed: {type(e).__name__}: {e}")
            target += timedelta(days=1)
        elif now >= target:
            target += timedelta(days=1)
        wait = max((target - local_now()).total_seconds(), 1)
        print(f"[Daily Greeting] Next greeting run in {wait / 3600:.1f} hours")
        # Short naps against the wall clock: one long sleep stops counting while the machine is asleep.
        while local_now() < target:
            await asyncio.sleep(min(60, max((target - local_now()).total_seconds(), 1)))


async def handle_action(context: TurnContext, value_payload: dict) -> bool:
    action = value_payload.get("action")
    if action not in (OPT_OUT_ACTION, OPT_IN_ACTION):
        return False
    email = await _deps["get_user_email"](context, [])
    if not email:
        await context.send_activity("Sorry, I couldn't identify your account to change your daily greeting setting.")
        return True
    storage = _deps["storage"]
    session = await asyncio.to_thread(storage.get_session, email) or {}
    session[OPT_OUT_KEY] = action == OPT_OUT_ACTION
    await asyncio.to_thread(storage.save_session, email, session)
    if action == OPT_OUT_ACTION:
        card = _card([{"type": "TextBlock", "wrap": True,
                       "text": "Done. You won't get daily greetings any more. I'm still here whenever you need IT help."}],
                      [{"type": "Action.Submit", "title": "Turn daily greetings back on", "data": {"action": OPT_IN_ACTION}}])
        await context.send_activity(_card_activity(card))
    else:
        await context.send_activity("Daily greetings are back on. See you tomorrow morning! ☀️")
    return True


async def send_test(emails: list) -> None:
    sessions = await asyncio.to_thread(_deps["storage"].get_all_sessions)
    now = local_now()
    for email in emails:
        session = (sessions or {}).get(email.lower().strip()) or {}
        if not session.get("reference"):
            print(f"[Daily Greeting Test] No saved Teams chat for {email}. Send VIRA any message in Teams first, then retry.")
            continue
        ok = await _deps["send_notification"](email, None, personal_card(_first_name(session), now))
        print(f"[Daily Greeting Test] {'Sent to' if ok else 'FAILED for'} {email}")


if __name__ == "__main__" and "--test" in sys.argv:
    from config import bot_storage
    from notifications import send_proactive_notification
    configure(send_notification=send_proactive_notification, storage=bot_storage)
    targets = [a for a in sys.argv[1:] if "@" in a] or sorted(only_to())
    if not targets:
        print("Usage: python daily_greeting.py --test [email ...]  (defaults to DAILY_GREETING_ONLY_TO)")
    else:
        asyncio.run(send_test(targets))

if __name__ == "__main__" and "--preview" in sys.argv:
    preview_now = local_now().replace(hour=8)
    print("=== Personal chat card ===")
    print(json.dumps(personal_card("Ada", preview_now), indent=2, ensure_ascii=False))
    print("\n=== Channel card ===")
    print(json.dumps(channel_card(preview_now), indent=2, ensure_ascii=False))
