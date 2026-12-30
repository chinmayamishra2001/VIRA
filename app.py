import aiohttp
import asyncio
import json
import os
import re
import background
import daily_greeting
import feedback
import flipbook_module
import access_module
import ld_module
import summary_module
import org_module
import license_provisioning
import powerapps_access
import lost_stolen
import password_reminder
import chart_module
import dashboard_module
import data_questions
import doc_module
import excel_module
import translate_module
import knowledge_memory
import ppt_module
import ppt_wizard
import ppt_edit
import user_memory
import web_memory
import chat_session
import chat_files
import compress_module
import file_unlock
import pr_check_app
import doc_summary_module
import compare_module
import validation_module
import idp_module
import automations
import task_module                      # VIRA Tasks: nothing at all unless VIRA_TASKS=on
import recurring_incidents
import service_drill
import service_performance
import sharepoint_files
import table_search
import vira_data
from microsoft_agents.activity import Activity, ActivityTypes, Attachment, CardAction, ChannelAccount, SuggestedActions
from microsoft_agents.hosting.core import AgentAuthConfiguration, TurnContext, TurnState
from start_server import start_server
from accounts import ACCOUNT_FORM_FIELDS, _EMAIL_RE, build_account_creation_form, get_freshservice_locations, resolve_form_location, usage_location_for
from approvals import send_approvals_list_card
from bot import AGENT_APP, app_id, app_password, tenant_id
from clients import freshservice_request, get_graph_token, resolve_name_to_email
from config import API_KEY, DOMAIN, FRESHSERVICE_WORKSPACE_ID, GEMINI_API_KEY, bot_storage
from employees import fetch_employee_details, get_current_user_email, send_employee_details_card, is_verified_email
from knowledge import _table_audit, _table_security_filter, build_sharepoint_sources_text, knowledge_index, list_sharepoint_files, query_azure_search_knowledge
from llm import call_gemini_chat, extract_tool_call, unescape_tool_json, strip_xml_tool_markup, thinking_for
from locations import canonical_building, get_country_for_location, map_official_to_dropdown_office, match_location, resolve_office_from_building
from mail_calendar import _email_body_cache, get_user_timezone, normalize_timezone, send_calendar_conflict_card, send_calendar_event_card, send_calendar_events_list_card, send_emails_list_card, send_mail_approvals_list_card, send_meeting_mom_card
from notifications import save_active_session, send_proactive_notification


# ---------------------------------------------------------------- suggested replies (interactive questions)
# VIRA ends a question with "[SUGGEST: a | b | c]" (prompts.py, CLARIFY FIRST AND GUIDE THE USER). The line is taken out
# of the text and its options become buttons the user taps instead of typing: Teams suggested actions in 1:1 chats, and
# chips under the message in the VIRA web app. Teams group chats don't show suggested actions, so none are sent there.
_SUGGEST_RE = re.compile(r"\[\s*SUGGEST\s*:\s*([^\]]*)\]", re.IGNORECASE)
_PRIVATE_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s-]{7,}\d")


def split_suggestions(text: str):
    """(text without any [SUGGEST: ...] line, up to 4 short distinct options from the last one)."""
    if not text:
        return text, []
    found = _SUGGEST_RE.findall(text)
    if not found:
        return text, []
    text = re.sub(r"\n{3,}", "\n\n", _SUGGEST_RE.sub("", text)).strip()
    options, seen = [], set()
    for raw in found[-1].split("|"):
        option = " ".join(raw.strip().strip("\"'*").split())[:60]
        if option and option.lower() not in seen and not _PRIVATE_RE.search(option):
            seen.add(option.lower()); options.append(option)
    return text, options[:4]


def suggested_actions(activity, options: list):
    if len(options) < 2:
        return None
    conversation = getattr(activity, "conversation", None)
    if activity.channel_id != "webchat" and conversation is not None and (
            getattr(conversation, "is_group", False) or (getattr(conversation, "conversation_type", None) or "personal") != "personal"):
        return None
    user = getattr(activity, "from_property", None)
    return SuggestedActions(to=[user.id] if user and user.id else [],
                            actions=[CardAction(type="imBack", title=o, value=o) for o in options])
from prompts import SYSTEM_PROMPT
import app_pages
import plugins_module
import tickets
from tickets import format_ticket_display_id, get_agent_name, get_requester_email, send_assets_list_card, send_ticket_card, send_tickets_list_card
from turn import Turn
from accounts import handle_account_form_button, handle_show_account_creation_form
from approvals import is_my_approval_request, send_approval_source_card
from approvals import handle_approval_button,handle_get_ticket_approvals, handle_list_pending_approvals, handle_update_ticket_approval
from employees import handle_get_employee_details, handle_search_users
from knowledge import handle_list_sharepoint_files, handle_query_sharepoint_knowledge, handle_query_sharepoint_table
from mail_calendar import handle_create_calendar_event, handle_delete_calendar_event, handle_generate_inbox_brief, handle_generate_meeting_mom, handle_get_automatic_replies, handle_list_calendar_events, handle_list_emails, handle_list_mail_approvals, handle_query_meeting_transcript, handle_reply_to_email, handle_send_email, handle_update_automatic_replies, handle_update_calendar_event
from team_tools import handle_recurring_incidents, handle_show_ld_calculator, handle_team_service_performance
from tickets import handle_ask_asset_request_type, handle_asset_request_type_button, handle_create_ticket, handle_get_ticket, handle_list_assets, handle_list_tickets, handle_reply_to_ticket, handle_update_ticket


SEARCH_TOOLS = {"query_sharepoint_knowledge", "query_sharepoint_table", "list_sharepoint_files"}
# VIRA's own search failing is not something for the IT service desk: say so plainly and offer what still works.
SEARCH_FAILED = ("The search couldn't run just now (VIRA already tried twice). Tell the user plainly, in one or two sentences, that VIRA couldn't "
                 "search the company's SharePoint files at the moment and to try again in a minute. If they asked about a file in a library they "
                 "connected, add that they can say \"Show my files\" to open it from there. Don't blame a connection, don't guess a cause, and "
                 "don't offer to raise a support ticket about this.")


def web_search_refused(activity, tool_name):
    """On VIRA web the company-wide search tools are refused (sharepoint_files.company_search), even if the AI asks for them."""
    if tool_name in SEARCH_TOOLS and not sharepoint_files.company_search(activity):
        return {"status": "Unavailable", "message": sharepoint_files.WEB_ONLY_CONNECTED,
                "instruction": "Tell the user this in your own words. Don't answer the question from general knowledge."}
    return None


def denied_search(result) -> bool:
    """A refusal (no access, not configured) is said as it is, not as a failure."""
    return "not configured" in str(result.get("error") or "") or "access" in str(result.get("error") or "").lower()


TOOL_HANDLERS = {
    "list_tickets": handle_list_tickets,
    "list_assets": handle_list_assets,
    "get_ticket": handle_get_ticket,
    "create_ticket": handle_create_ticket,
    "update_ticket": handle_update_ticket,
    "get_ticket_approvals": handle_get_ticket_approvals,
    "list_pending_approvals": handle_list_pending_approvals,
    "list_mail_approvals": handle_list_mail_approvals,
    "generate_meeting_mom": handle_generate_meeting_mom,
    "generate_inbox_brief": handle_generate_inbox_brief,
    "get_automatic_replies": handle_get_automatic_replies,
    "update_automatic_replies": handle_update_automatic_replies,
    "query_meeting_transcript": handle_query_meeting_transcript,
    "update_ticket_approval": handle_update_ticket_approval,
    "get_employee_details": handle_get_employee_details,
    "reply_to_ticket": handle_reply_to_ticket,
    "list_emails": handle_list_emails,
    "reply_to_email": handle_reply_to_email,
    "send_email": handle_send_email,
    "list_calendar_events": handle_list_calendar_events,
    "create_calendar_event": handle_create_calendar_event,
    "update_calendar_event": handle_update_calendar_event,
    "delete_calendar_event": handle_delete_calendar_event,
    "search_users": handle_search_users,
    "show_account_creation_form": handle_show_account_creation_form,
    "show_powerapp_access_form": powerapps_access.handle_show_access_form,
    "ask_asset_request_type": handle_ask_asset_request_type,
    "query_sharepoint_knowledge": handle_query_sharepoint_knowledge,
    "query_sharepoint_table": handle_query_sharepoint_table,
    "ask_chat_file": chat_files.handle_tool,
    "check_pr_projections": pr_check_app.handle_check,
    "schedule_pr_check": pr_check_app.handle_schedule,
    "explain_pr_flag": pr_check_app.handle_explain,
    "team_service_performance": handle_team_service_performance,
    "recurring_incidents": handle_recurring_incidents,
    "show_ld_calculator": handle_show_ld_calculator,
    "list_sharepoint_files": handle_list_sharepoint_files,
    "start_flipbook": flipbook_module.handle_start_flipbook,
    "plugin_action": plugins_module.handle_plugin_action,   # an action of a plugin's connector
    "manage_plugins": plugins_module.handle_manage_plugins, # list / install / remove plugins from chat
    "open_page": app_pages.handle_open_page,               # the menu's pages and settings, from chat
    "change_setting": app_pages.handle_change_setting,
    "create_automation": automations.handle_create_automation,   # VIRA Automations: a review card, nothing runs until Turn on
    "recall_past_chats": web_memory.handle_recall_past_chats,    # this user's earlier web chats (web_memory.py)
}
TOOL_HANDLERS.update(task_module.tool_handlers())        # VIRA Tasks: the five task tools, only when VIRA_TASKS=on

# Tools that act on the user's own mailbox, calendar or approvals: they need a verified identity.
IDENTITY_TOOLS = {
    "list_emails", "reply_to_email", "send_email", "generate_inbox_brief", "list_mail_approvals",
    "get_automatic_replies", "update_automatic_replies", "list_calendar_events", "create_calendar_event",
    "update_calendar_event", "delete_calendar_event", "generate_meeting_mom", "query_meeting_transcript",
    "list_pending_approvals", "get_ticket_approvals", "update_ticket_approval", "create_automation",
}
IDENTITY_TOOLS |= task_module.identity_tools()           # VIRA Tasks (empty when off)


def get_daily_welcome_message(first_name: str) -> str:
    import datetime
    messages = [
        f"Hi {first_name}! 👋 Have a great day ahead!",
        f"Good morning, {first_name}! ☀️ Have a wonderful day!",
        f"Hello {first_name}! 🌟 Wishing you a great day!",
        f"Hi {first_name}! 😊 Hope you have a productive day!",
        f"Good day, {first_name}! ✨ Make it a great one!",
        f"Hi {first_name}! 🌈 Wishing you a fantastic day ahead!",
        f"Hello {first_name}! 🙌 Have a wonderful day!"
    ]
    day_of_week = datetime.datetime.now().weekday()
    return messages[day_of_week % len(messages)]

async def _welcome(context: TurnContext, state: TurnState):
    conv = getattr(context.activity, "conversation", None)
    if conv:
        is_group = getattr(conv, "is_group", False)
        conv_type = getattr(conv, "conversation_type", "personal")
        if is_group or conv_type != "personal":
            return

    try:
        installer_email = await get_current_user_email(context, [])
        if installer_email:
            save_active_session(installer_email, context)
    except Exception as e:
        print(f"[Welcome] Could not save the new chat for daily greetings: {e}")

    for member in context.activity.members_added:
        if member.id != context.activity.recipient.id:
            username = member.name or "there"
            first_name = username.split()[0] if username else "there"
            
            import datetime
            device_now = context.activity.local_timestamp
            now_dt = device_now if device_now else datetime.datetime.now()
            today_str = now_dt.strftime("%Y-%m-%d")
            
            last_welcome = state.get_value("ConversationState.last_welcome_date")
            if last_welcome == today_str:
                continue

            email = None
            try:
                email = member.additional_properties.get("email") or member.additional_properties.get("userPrincipalName") or getattr(member, "user_principal_name", None)
            except Exception:
                pass
                
            if email:
                email = email.lower().strip()
                user_sess = bot_storage.get_session(email) or {}
                if user_sess.get("last_welcome_date") == today_str:
                    state.set_value("ConversationState.last_welcome_date", today_str)
                    continue
                user_sess["last_welcome_date"] = today_str
                bot_storage.save_session(email, user_sess)
                
            await context.send_activity(
                get_daily_welcome_message(first_name)
            )
            state.set_value("ConversationState.last_welcome_date", today_str)

AGENT_APP.conversation_update("membersAdded")(_welcome)

async def _help(context: TurnContext, _: TurnState):
    text = HELP_TEXT if sharepoint_files.company_search(context.activity) else HELP_TEXT_WEB
    await context.send_activity(Activity(type=ActivityTypes.message, text=text, suggested_actions=suggested_actions(
        context.activity, ["Show my recent tickets", "What's on my calendar today?", "Give me my inbox brief", "My Approval"])))


HELP_TEXT = (
    "I'm **VIRA**, your assistant. Just tell me what you need in your own words; if anything is unclear I'll ask.\n\n"
    "**Enterprise Knowledge Search**: company documents and policies with their sources (*\"what is the leave policy?\"*), "
    "SharePoint sites and files, tables from Excel files on SharePoint, your own SharePoint files (*\"show my files\"*, "
    "*\"show my Finance documents\"*) and questions about a spreadsheet or document (*\"total spend by site?\"*).\n\n"
    "**Intelligent Document Processing**: summarise a document, extract details (equipment, part numbers, dates) from "
    "manuals and records, compare documents.\n\n"
    "**Business Document Services**: presentations, Word or PDF documents, Excel workbooks and charts (also from your "
    "tickets: *\"chart of my tickets by status\"*), dashboards from your data (*\"create a dashboard from this file\"*), translations into any language (Chinese too), org charts, flipbooks, LD calculations.\n\n"
    "**Teams & Email Self-service**: inbox brief, recent emails, send or reply to an email, today's meetings, schedule a "
    "meeting, meeting minutes and actions, out of office, My Approval (*\"My Approval\"*).\n\n"
    "**IT Services & Asset Management**: raise a ticket (*\"my laptop won't charge\"*), check a ticket (*\"status of ticket "
    "#12345\"*), my tickets, my assets, Freshservice approvals, access requests, lost or stolen devices, new email "
    "accounts, Power Apps access, team performance, recurring incidents.\n\n"
    "**People Search & Automation**: find a colleague, my details.\n\n"
    "**Pages and settings**: ask for any page or setting, e.g. *\"open My Approval\"*, *\"I want to rate VIRA\"*, "
    "*\"switch to dark mode\"*, *\"change the language to French\"*, *\"collapse the menu\"*.")

# VIRA web without the company-wide index (sharepoint_files.company_search): SharePoint only through the connected libraries
HELP_TEXT_WEB = HELP_TEXT.replace(
    "company documents and policies with their sources (*\"what is the leave policy?\"*), "
    "SharePoint sites and files, tables from Excel files on SharePoint, your own SharePoint files (*\"show my files\"*, "
    "*\"show my Finance documents\"*) and questions about a spreadsheet or document (*\"total spend by site?\"*).",
    "your SharePoint files, from the libraries you connected on the **Connectors** page (*\"show my files\"*, "
    "*\"show my Finance documents\"*), and questions about a spreadsheet or document (*\"total spend by site?\"*). "
    "Searching all of the company's documents is in VIRA for Microsoft Teams.")
assert HELP_TEXT_WEB != HELP_TEXT, "HELP_TEXT changed: update HELP_TEXT_WEB"
WEB_SHAREPOINT_RULE = (
    "\n\nVIRA WEB AND SHAREPOINT (overrides the SHAREPOINT KNOWLEDGE RULE, the project rule and tools 27 and 29): this chat is VIRA "
    "web. Here SharePoint is used only through the libraries the user connected on the Connectors page. The company-wide document "
    "search is not available here: never call query_sharepoint_knowledge, query_sharepoint_table or list_sharepoint_files. When "
    "a question needs the company's documents, policies, registers, projects or SharePoint files, never answer from general "
    "knowledge and never guess: say that on VIRA web you only use the SharePoint libraries they connected, that they can connect "
    "the library that has it on the Connectors page and then ask (for example \"show my files\"), or ask VIRA in Microsoft "
    "Teams, which searches the company's documents.")

AGENT_APP.message("/help")(_help)

TOOL_STATUS = {
    "open_page": "Opening the page...",
    "manage_plugins": "Checking your plugins...",
    "plugin_action": "Working with the plugin...",
    "change_setting": "Changing the setting...",
    "create_automation": "Setting up your automation...",
    "recall_past_chats": "Looking through your earlier chats...",
    "query_sharepoint_knowledge": "Searching your SharePoint files...",
    "list_sharepoint_files": "Looking through your SharePoint files...",
    "query_sharepoint_table": "Searching your spreadsheets...",
    "ask_chat_file": "Reading your file...",
    "check_pr_projections": "Checking the PR projections...",
    "schedule_pr_check": "Scheduling the PR check...",
    "explain_pr_flag": "Looking up why it was flagged...",
    "generate_meeting_mom": "Preparing the meeting minutes...",
    "query_meeting_transcript": "Reading the meeting transcript...",
    "generate_inbox_brief": "Preparing your inbox brief...",
    "list_emails": "Checking your mailbox...",
    "send_email": "Sending your email...",
    "reply_to_email": "Sending your reply...",
    "list_calendar_events": "Checking your calendar...",
    "create_calendar_event": "Scheduling your meeting...",
    "update_calendar_event": "Updating your meeting...",
    "delete_calendar_event": "Cancelling your meeting...",
    "list_tickets": "Checking your tickets...",
    "get_ticket": "Checking the ticket...",
    "create_ticket": "Raising your ticket...",
    "update_ticket": "Updating the ticket...",
    "reply_to_ticket": "Updating the ticket...",
    "list_pending_approvals": "Checking your approvals...",
    "get_ticket_approvals": "Checking the approvals...",
    "update_ticket_approval": "Updating the approval...",
    "get_employee_details": "Searching the directory...",
    "search_users": "Searching the directory...",
    "list_assets": "Checking your devices...",
    "team_service_performance": "Preparing the team report...",
    "recurring_incidents": "Checking recurring incidents...",
}
TOOL_STATUS.update(task_module.tool_status())            # VIRA Tasks (empty when off)
STATUS_AFTER_SECONDS = 3.0


async def send_typing_periodically(context: TurnContext, stop_event: asyncio.Event):
    loading = background.attach(context)
    started = asyncio.get_running_loop().time()
    while not stop_event.is_set():
        if loading.live:
            return
        if loading.enabled and asyncio.get_running_loop().time() - started >= STATUS_AFTER_SECONDS:
            if await loading.show(background.WAIT_TEXT):
                return
        try:
            await context.send_activity(Activity(type=ActivityTypes.typing))
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=STATUS_AFTER_SECONDS if loading.enabled else 4.0)
        except asyncio.TimeoutError:
            pass

@AGENT_APP.activity("invoke")
async def on_invoke(context: TurnContext, state: TurnState):
    file_unlock.watch(context)
    if await flipbook_module.handle_flipbook_invoke(context):
        return
    if not await ld_module.handle_ld_invoke(context, get_current_user_email, bot_storage._get_connection):
        if not await ppt_module.handle_ppt_invoke(context, bot_storage._get_connection):
            if not await doc_module.handle_doc_invoke(context, bot_storage._get_connection):
                await table_search.handle_invoke(context)

HISTORY_MESSAGES = chat_session.KEEP_MESSAGES        # the last 30 exchanges of this chat go to the AI word for word;
                                                    # older ones live on in its running summary (chat_session.py)


@AGENT_APP.activity("message")
async def on_message(context: TurnContext, state: TurnState):
    file_unlock.watch(context)                       # files made from a password-protected file get its password
    turn = Turn(context, state)
    sent = user_memory.capture(context)              # what VIRA sends this turn: module replies go into the history too
    try:
        await _on_message(turn, state)
    finally:
        await _remember_module_turn(turn, state, sent)


async def _remember_module_turn(turn, state, sent):
    """A turn a module answered without the AI (presentations, approvals, tables...): into this chat's history, so the
    AI knows about it later in the chat, and into the person's memory."""
    if getattr(turn, "memory_noted", False) or not sent:
        return
    text = (getattr(turn.context.activity, "text", None) or "").strip()
    if not text:
        return
    reply = "\n".join(sent)[:1500]
    try:
        history = state.get_value("ConversationState.history") or []
        history = await chat_session.record(turn.context.activity, history + [{"role": "user", "content": text},
                                                                             {"role": "assistant", "content": reply}])
        state.set_value("ConversationState.history", history)
    except Exception as ex:
        print(f"[History] Couldn't add the module reply: {type(ex).__name__}: {ex}")
    try:
        email = await user_memory.verified_email(turn.context, get_current_user_email)
        if email:
            await user_memory.note(turn.context.activity, email, text, reply)
            web_memory.after_turn(turn.context.activity, email)
    except Exception as ex:
        print(f"[Memory] Couldn't note the module reply: {type(ex).__name__}: {ex}")


async def _allowance_stops(context) -> bool:
    """Token allowances (token_allowance.py), for Teams and the web chat:
    - a person whose Internal tokens are used up still gets answers, from the cheapest model that can do the job
      (ai_router.service.economy; they aren't told). Only someone an administrator blocked gets the message instead;
    - "Request more tokens" on that form sends the request to the administrators;
    - Approve / Decline on an administrator's Teams message decides it.
    True when this turn was handled here. If the allowance can't be read, nobody is stopped."""
    from microsoft_agents.activity import Activity, ActivityTypes
    from ai_router.service import economy
    economy.set(False)
    activity = context.activity
    who = getattr(activity, "from_property", None)
    oid = getattr(who, "aad_object_id", None)
    value = activity.value if isinstance(activity.value, dict) else {}
    if not oid or value.get("action") == getattr(feedback, "SUBMIT_ACTION", object()):
        return False
    import token_allowance as TA
    name = getattr(who, "name", None)
    email = _emp_email(oid)
    if not email and value.get("action") in (TA.DECIDE_ACTION, TA.SEND_ACTION):   # only needed for requests
        try:
            email = await get_current_user_email(context, [])
        except Exception:
            email = None
    user = {"oid": oid, "name": name, "email": email}
    try:
        if value.get("action") == TA.DECIDE_ACTION:
            if not await access_module.can(oid.lower(), "admin"):
                await context.send_activity("Only VIRA administrators can decide token requests.")
                return True
            r = await asyncio.to_thread(TA.get_request, value.get("id") or 0)
            if not r:
                await context.send_activity("That request no longer exists.")
                return True
            done = await asyncio.to_thread(TA.decide, [r["id"]], value.get("decision") == "approve", "topup", None, None,
                                           email or name or "admin")
            if not done:
                r = await asyncio.to_thread(TA.get_request, r["id"])
                await context.send_activity(f"Already {r['status']} by {r['by'] or 'another administrator'}.")
                return True
            TA.notify_person(done[0])
            d = done[0]
            await context.send_activity(f"{'Approved' if d['status'] == 'approved' else 'Declined'}: {d['name'] or d['email']} "
                                        f"{'gets ' + TA.fmt(d['granted']) + ' more tokens until the next refresh' if d['status'] == 'approved' else 'has been told'}.")
            return True
        if value.get("action") == TA.SEND_ACTION:
            scope = value.get("scope") if value.get("scope") in TA.SCOPES else "internal"
            amount = str(value.get("other") or "").replace(",", "").strip() if value.get("tokens") == "other" else value.get("tokens")
            try:
                r, new = await asyncio.to_thread(TA.create_request, scope, user, amount, value.get("reason"),
                                                 "webchat" if activity.channel_id == "webchat" else "msteams")
            except ValueError as exc:
                await context.send_activity(str(exc))
                return True
            state = await asyncio.to_thread(TA.status, scope, user)
            if new:
                TA.notify_admins(r, state)
            await context.send_activity(f"Thanks, your request for {TA.fmt(r['tokens'])} more tokens has been sent to your VIRA "
                                        "administrators. You'll get a message when it's decided.")
            return True
        state = await asyncio.to_thread(TA.status, "internal", user)
        if not TA.used_up(state):
            return False
        if not state["blocked"]:
            economy.set(True)                                    # used up: keep answering with the cheapest model, silently
            return False
        card = await asyncio.to_thread(TA.limit_card, "internal", state, name)
    except Exception as exc:
        print(f"[Allowance] Couldn't check the Internal allowance: {exc}")
        return False
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[{
        "contentType": "application/vnd.microsoft.card.adaptive", "content": card}], channel_data={"viraAllowance": True}))
    return True


def _emp_email(oid):
    import employees
    return employees._user_email_cache.get(oid)


async def _on_message(turn, state):
    _cd = turn.context.activity.channel_data if isinstance(turn.context.activity.channel_data, dict) else {}
    if turn.context.activity.channel_id == "webchat" and _cd.get("webBranch") is True:
        await chat_session.follow_branch(state, turn.context.activity)   # edited messages: VIRA remembers the versions shown
    try:                                                 # the AI the person picked in the web chat, for every AI call in this turn
        from ai_router.service import preferred_provider, preferred_level, preferred_model, allowed_providers, allowed_for   # (always set: nothing carries over)
        _web = turn.context.activity.channel_id == "webchat"
        preferred_provider.set(str(_cd["webProvider"]) if _web and _cd.get("webProvider") else None)
        preferred_level.set(str(_cd["webCapability"]) if _web and _cd.get("webCapability") else None)   # (older pages)
        preferred_model.set(str(_cd["webModel"]) if _web and _cd.get("webModel") else None)   # the model the person chose (private ID)
        # the AI providers this person may use (Roles and permissions > AI models), web and Teams alike
        allowed_providers.set(await allowed_for(getattr(getattr(turn.context.activity, "from_property", None), "aad_object_id", None)))
        _who = getattr(turn.context.activity, "from_property", None)    # whose AI use this is (AI models > Users)
        if getattr(_who, "aad_object_id", None):
            from ai_router.service import set_user
            import employees as _emp
            set_user(_who.aad_object_id, getattr(_who, "name", None), _emp._user_email_cache.get(_who.aad_object_id))
    except Exception as exc:
        print(f"[AI router] Couldn't apply the chosen provider: {exc}")
    if await _allowance_stops(turn.context):             # AI models > Allowances: this person's Internal tokens are used up
        return
    if await file_unlock.submit(turn.context):           # the lock card: wrong password, cancelled (file_unlock.py);
        return                                           # when all are open, the original message carries on below
    if await file_unlock.hold(turn.context):             # password-protected files: ask for the password first
        return
    summary_module.remember_uploads(turn.context.activity)
    chat_files.remember(turn.context.activity)          # kept for CHAT_FILES_HOURS: "use the uploaded Excel" later still works
    chat_files.carry_request(turn.context.activity)     # VIRA asked for this file: go on with the request that was waiting
    summary_module.apply_choice(turn.context.activity)     # "What should VIRA do with it?" answers: the files go back on
    emailing = chat_files.wants_email(turn.context.activity)   # "email this deck to Ibraheem": kept above, sent by send_email
    if emailing:                                         # the modules that read files don't see them for this message
        files_held = turn.context.activity.attachments
        turn.context.activity.attachments = [x for x in files_held or [] if x not in ppt_module._attachments(turn.context.activity)]
    if await ppt_wizard.handle(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return                                       # presentation set-up answers (logo, look, style, slides, content)
    if await ppt_edit.handle(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return                                       # "edit slides" and edited slide text sent back
    if await user_memory.handle(turn.context, get_current_user_email):
        return                                       # "what do you remember about me", "forget ...", "turn memory off"
    if await chat_session.handle(turn.context, state):
        turn.memory_noted = True
        return                                       # "new chat", "start over": a new chat that starts with a hand-over
    if await ppt_module.handle_pending(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if await table_search.handle_activity(turn.context):
        return
    if await task_module.handle_task_activity(turn):      # "create a task for ...", "assign Tunde to ...": before the file makers
        return
    # "compress this" (files attached or sent earlier): the File compressor; "email it" is compressed by send_email itself
    if not emailing and await compress_module.handle_compress_activity(turn.context):
        return
    # "extract details" from an attached O&M manual or logbook: the Vira IDP, through VIRA's IDP MCP server
    if await idp_module.handle_idp_activity(turn.context, get_current_user_email):
        return
    # a PR projection export with "check / validate this": the PR rule book, before validation and spreadsheet questions take it
    if await pr_check_app.handle_pr_activity(turn.context, get_current_user_email):
        return
    # VIRA web only; before the modules that also take files: "validate" / "proofread" in the request is specific
    if await validation_module.handle_validation_activity(turn.context, GEMINI_API_KEY):
        return
    # before the modules that also take files: "dashboard" in the request is specific
    if await dashboard_module.handle_dashboard_activity(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if await data_questions.handle_files(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return                                       # "show my files", "open the budget file": their connected SharePoint libraries
    # before flipbook_module: "compare these and make a flipbook of the report" is a comparison
    if await compare_module.handle_compare_activity(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if await flipbook_module.handle_flipbook_activity(turn.context, get_current_user_email):
        return
    if await org_module.handle_org_activity(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if await translate_module.handle_translate_activity(turn.context, get_current_user_email, bot_storage._get_connection,
                                                        GEMINI_API_KEY):
        return
    if await excel_module.handle_excel_activity(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if await chart_module.handle_chart_activity(turn.context, GEMINI_API_KEY):
        return
    if await doc_module.handle_doc_activity(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if await ppt_module.handle_ppt_activity(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if await data_questions.handle_question(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return                                       # questions about a spreadsheet: worked out from its rows
    if await doc_summary_module.handle_doc_activity(turn.context, GEMINI_API_KEY):   # file + message: summary / questions
        return
    if await summary_module.handle_summary_activity(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if await ld_module.handle_ld_activity(turn.context, get_current_user_email, bot_storage._get_connection, GEMINI_API_KEY):
        return
    if emailing:
        turn.context.activity.attachments = files_held

    if await service_drill.handle_action(turn.context, get_current_user_email, bot_storage._get_connection):
        return

    turn.value_payload = getattr(turn.context.activity, "value", None)
    if await handle_asset_request_type_button(turn):
        return

    if await handle_account_form_button(turn):
        return

    if await powerapps_access.handle_access_form_button(turn):
        return

    if await automations.handle_card_action(turn):            # Turn on / Cancel on an automation's review card
        return

    if await task_module.handle_card_action(turn):            # VIRA Tasks: Approve / Reject, Cancel task, Reopen, pick a person
        return

    if isinstance(turn.value_payload, dict) and await feedback.handle_action(turn.context, state, turn.value_payload):
        return

    if isinstance(turn.value_payload, dict) and await daily_greeting.handle_action(turn.context, turn.value_payload):
        return

    if await handle_approval_button(turn):
        return
            
    turn.user_message = turn.context.activity.text or daily_greeting.button_text(turn.value_payload)
    if not turn.user_message:
        return

    if is_my_approval_request(turn.user_message):   # "My Approval": ask Outlook or Freshservice first
        await send_approval_source_card(turn.context)
        return

    history = state.get_value("ConversationState.history")
    if history is None:
        history = []
    if await chat_session.check_limit(turn.context, history):
        turn.memory_noted = True
        return                                       # the chat is at its limit: VIRA offered to continue in a new chat

    turn.current_user_email = await get_current_user_email(turn.context, history)
    from bot import PLAYGROUND_MODE as _playground
    # An address only typed in the chat is not proof of who the user is: mailbox and approval tools need a verified one.
    turn.mailbox_ok = bool(turn.current_user_email) and (is_verified_email(turn.context, turn.current_user_email) or _playground)
    if turn.current_user_email:
        if turn.context.activity.channel_id != "webchat" and turn.mailbox_ok:  # proactive notifications keep going to Teams
            save_active_session(turn.current_user_email, turn.context)
        user_sess = bot_storage.get_session(turn.current_user_email) or {}
        
        import time, uuid
        now_ts = time.time()
        conv_id = user_sess.get("current_conversation_id")
        feedback_sent = user_sess.get("feedback_sent", False)
        last_activity_time = user_sess.get("last_activity_time")
        
        inactivity_expired = False
        if last_activity_time is not None:
            try:
                if (now_ts - float(last_activity_time)) > 1800:
                    inactivity_expired = True
            except Exception:
                pass
                
        if not conv_id or feedback_sent or inactivity_expired:
            conv_id = f"conv_{int(now_ts)}_{uuid.uuid4().hex[:6]}"
            user_sess["current_conversation_id"] = conv_id
            user_sess["feedback_sent"] = False
            user_sess["interaction_count"] = 0
            
        user_sess["last_activity_time"] = now_ts
        user_sess["interaction_count"] = user_sess.get("interaction_count", 0) + 1
        bot_storage.save_session(turn.current_user_email, user_sess)
        
        conv = getattr(turn.context.activity, "conversation", None)
        is_personal = True
        if conv:
            is_group = getattr(conv, "is_group", False)
            conv_type = getattr(conv, "conversation_type", "personal")
            if is_group or conv_type != "personal":
                is_personal = False

        if is_personal:
            import datetime
            device_now = turn.context.activity.local_timestamp
            now_dt = device_now if device_now else datetime.datetime.now()
            today_str = now_dt.strftime("%Y-%m-%d")
            
            last_welcome = state.get_value("ConversationState.last_welcome_date")
            if last_welcome != today_str:
                user_sess = bot_storage.get_session(turn.current_user_email) or {}
                if user_sess.get("last_welcome_date") != today_str:
                    from_property = getattr(turn.context.activity, "from_property", None)
                    username = getattr(from_property, "name", "there") if from_property else "there"
                    first_name = username.split()[0] if username else "there"
                    
                    await turn.context.send_activity(
                        get_daily_welcome_message(first_name)
                    )
                    
                    user_sess["last_welcome_date"] = today_str
                    bot_storage.save_session(turn.current_user_email, user_sess)
                    
                state.set_value("ConversationState.last_welcome_date", today_str)
                
                cleaned_msg = str(turn.user_message).strip().lower().rstrip("!.,")
                if cleaned_msg in ["hi", "hello", "hey", "hola", "greetings", "good morning", "good afternoon", "good evening"]:
                    return

    meaningful_action_completed = False
    from ai_router.providers.base import CACHE_POINT
    system_content = SYSTEM_PROMPT.replace("\nCONVERSATION COMPLETION INSTRUCTION:", app_pages.PROMPT + plugins_module.PROMPT + automations.PROMPT + task_module.prompt()
                                            + "\nCONVERSATION COMPLETION INSTRUCTION:", 1)
    system_content += CACHE_POINT        # prompt caching: the instructions above are the same for everyone, every turn
    # the plugins this person has (installed, or switched on by an administrator)
    system_content += await plugins_module.prompt_block(getattr(getattr(turn.context.activity, "from_property", None), "aad_object_id", None),
                                                        getattr(turn.context.activity, "channel_id", None))
    try:                                     # the access types administrators configured (/admin/access-requests)
        import platform_access
        _access = await asyncio.to_thread(platform_access.types, True)
        system_content += ("\n\nPLATFORM ACCESS TYPES (for the ACCESS REQUEST RULE; use these names exactly): "
                           + "; ".join(f"{t['name']} (also called: {t['keywords']})" if t["keywords"] else t["name"] for t in _access) + ".")
    except Exception as ex:
        print(f"[Access requests] Couldn't add the access types to the prompt: {ex}")
    if not sharepoint_files.company_search(turn.context.activity):
        system_content += WEB_SHAREPOINT_RULE
    if turn.current_user_email:
        system_content += f"\n\nCURRENT USER CONTEXT: The corporate email address of the current user interacting with you is '{turn.current_user_email}'. Do NOT ask them for their email address under any circumstances when performing tasks for them (like listing their tickets, viewing their assets, checking their emails, or creating their tickets). Always automatically use this email '{turn.current_user_email}' for all tools that require an email address unless the user explicitly requests tickets, assets, or profiles on behalf of someone else (another employee)."
        
        user_sess = bot_storage.get_session(turn.current_user_email) or {}
        saved_office = user_sess.get("office")
        saved_building = user_sess.get("building")
        if saved_office:
            system_content += f"\n\nUSER OFFICE LOCATION CONTEXT: The user's saved office location is '{saved_office}'."
            if saved_building:
                system_content += f"\nUSER BUILDING CONTEXT: The user's saved building is '{saved_building}'."
    system_content += CACHE_POINT            # ...and up to here they stay the same for this person; what follows changes each turn
    if turn.current_user_email:
        if turn.mailbox_ok:                          # what VIRA remembers from earlier chats (verified users, 1:1 only)
            system_content += await user_memory.prompt_block(turn.context.activity, turn.current_user_email)
    system_content += await chat_session.prompt_block(turn.context.activity)   # earlier in this long chat, or the chat before
    system_content += await chat_files.prompt_block(turn.context.activity)     # files sent in this chat (ask_chat_file)

    import datetime
    device_now = turn.context.activity.local_timestamp
    if device_now:
        local_time_str = device_now.strftime('%Y-%m-%dT%H:%M:%S')
        offset_str = device_now.strftime('%z')
        formatted_offset = f"{offset_str[:3]}:{offset_str[3:]}" if len(offset_str) >= 5 else offset_str
        system_content += f"\n\nCURRENT DATE & TIME: {local_time_str} (User's Device Local Time, offset {formatted_offset}). You MUST use this to calculate start_time and end_time parameters for calendar events when the user specifies relative dates/times (e.g. 'tomorrow', 'today', 'Wednesday', 'next Monday', '3 PM', etc.)."
    else:
        now_local = datetime.datetime.now()
        system_content += f"\n\nCURRENT DATE & TIME: {now_local.strftime('%Y-%m-%dT%H:%M:%S')} (Server Time). You MUST use this to calculate start_time and end_time parameters."
        
    # VIRA web app: the user chose a language, so VIRA always answers in it, whatever language they type in
    channel_data = turn.context.activity.channel_data if isinstance(turn.context.activity.channel_data, dict) else {}
    reply_language = channel_data.get("webLanguage") if turn.context.activity.channel_id == "webchat" else None
    if reply_language and reply_language != "en":
        from i18n_module import LANGUAGE_NAMES
        language_name = LANGUAGE_NAMES.get(reply_language)
        if language_name:
            system_content += (f"\n\nREPLY LANGUAGE: The user has chosen {language_name}. ALWAYS write your replies to the user in "
                               f"{language_name}, even when they write in English or another language. Tool calls stay exactly as "
                               "specified (English tool names and JSON fields); keep names, email addresses, ticket numbers, IDs, "
                               "file names and URLs unchanged.")
        else:
            reply_language = None
    reply_to = channel_data.get("webReplyTo") if turn.context.activity.channel_id == "webchat" else None
    if isinstance(reply_to, dict) and reply_to.get("text"):
        who = "your (VIRA's) earlier message" if reply_to.get("from") == "VIRA" else "their own earlier message"
        system_content += (f"\n\nREPLYING TO A MESSAGE: The user's new message is a reply to {who}, quoted below. Read their message "
                           "in the light of it (for example 'yes', 'create it anyway', 'notify the agent' or 'change the date' refer to "
                           "what the quoted message says or asks), even if other things were said since.\n<<<QUOTED\n"
                           f"{str(reply_to['text'])[:1500]}\nQUOTED>>>")
        if reply_to.get("part"):                         # the user selected only some of the words of that message
            system_content += ("\nThe user highlighted ONLY this part of the quoted message, and their new message is about "
                               "that part (for example 'explain this', 'shorter', 'is this right?' refer to it):\n<<<HIGHLIGHTED\n"
                               f"{str(reply_to['part'])[:1000]}\nHIGHLIGHTED>>>")
    if turn.context.activity.channel_id == "webchat" and channel_data.get("webVoice"):
        system_content += ("\n\nVOICE CONVERSATION: The user is talking to you out loud and will HEAR your reply (text to speech), "
                           "like a phone call. Reply in 1 to 3 short, natural spoken sentences. No Markdown, bullet lists, tables, "
                           "emoji or URLs. Say numbers and dates the way a person would. If you need details, ask ONE short "
                           "follow-up question. When a tool shows a card or list on screen, give the one or two most important "
                           "facts and say the rest is on the screen. Spoken text can contain recognition mistakes: interpret "
                           "the most likely meaning, and confirm names, numbers and anything that sends, books or changes "
                           "something before doing it.")

    classification = "General Inquiry"
    api_messages = [{"role": "system", "content": system_content}]
    for msg in chat_session.fit(history):           # older long replies shortened to fit (CHAT_HISTORY_CHARS)
        api_messages.append(msg)
    api_messages.append({"role": "user", "content": turn.user_message})

    background.attach(turn.context)
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(send_typing_periodically(turn.context, stop_typing))

    try:
        turn.thinking = thinking_for(turn.user_message)     # "high" for analysis, plans, troubleshooting, long questions
        bot_reply = await call_gemini_chat(api_messages, thinking=turn.thinking, min_level="moderate", purpose="chat")   # tool instructions: a capable model

        # Enough steps to raise a full session's tickets in one message, plus a few for lookups and questions.
        max_iterations = 6 + tickets.SESSION_TICKET_LIMIT
        turn.cards_to_send = []
        turn.ui_done = False
        turn.other_tools = False
        turn.create_ticket_count = 0
        turn.tickets_created_this_turn = 0
        turn.failed_beneficiary = None
        turn.card_ticket_data = None
        turn.card_tickets_list = None
        turn.card_assets_list = None
        turn.card_employee_data = None
        turn.card_approvals_list = None
        turn.card_title = ""
        turn.card_color = "Default"
        turn.sharepoint_sources = None
        turn.knowledge_results = None
        turn.knowledge_question = None
        turn.shown_data = []
        for _ in range(max_iterations):
            json_str, parsed_call = extract_tool_call(bot_reply)
            if not parsed_call:
                break
            try:
                tool_call = parsed_call
                tool_name = tool_call.get("tool")
                turn.other_tools = turn.other_tools or tool_name not in app_pages.UI_TOOLS
                classification = tool_name
                tool_result = {}
                handler = TOOL_HANDLERS.get(tool_name)
                denied = await access_module.tool_allowed(turn, tool_name)      # roles and permissions (logged)
                denied = denied or web_search_refused(turn.context.activity, tool_name)
                if not denied and tool_name in IDENTITY_TOOLS and not getattr(turn, "mailbox_ok", False):
                    denied = {"error": "I couldn't confirm your Microsoft 365 account, so I can't open a mailbox, calendar or "
                                       "approvals for you. Please sign in again (or reopen VIRA in Teams) and try again. "
                                       "Do not ask the user to type an email address: a typed address can't be used for this."}
                if denied:
                    tool_result = denied
                elif handler:
                    await turn.context.loading.show(TOOL_STATUS.get(tool_name, background.WAIT_TEXT))
                    tool_result = await handler(turn, tool_call)
                else:
                    tool_result = {"error": f"Unknown tool '{tool_name}'"}
                    
            except Exception as je:
                print(f"[Tool] {tool_name} failed: {type(je).__name__}: {je}")
                tool_result = {"error": f"Failed to execute tool: {str(je)}"}
            if tool_name in SEARCH_TOOLS and isinstance(tool_result, dict) and (tool_result.get("status") in ("Error", "Exception") or "error" in tool_result) \
                    and not denied_search(tool_result):
                tool_result["instruction"] = SEARCH_FAILED

            if tool_name in ["create_ticket", "update_ticket_approval", "create_calendar_event", "update_automatic_replies", "send_email", "reply_to_email", "reply_to_ticket", "update_ticket"]:
                if isinstance(tool_result, dict) and "error" not in tool_result \
                        and tool_result.get("status") not in ("MultipleMatches", "ChooseRecipient"):   # still waiting for the person to pick
                    meaningful_action_completed = True

            # Raise many tickets in batches: show each finished batch right away, then carry on with the next.
            if (tool_name == "create_ticket" and isinstance(tool_result, dict) and "ticket" in tool_result
                    and turn.tickets_created_this_turn % tickets.TICKET_BATCH_SIZE == 0):
                for card_item in [c for c in turn.cards_to_send if c[0] == "ticket"]:
                    _, t_data, t_title, t_color = card_item
                    await send_ticket_card(turn.context, t_data, t_title, t_color)
                turn.cards_to_send = [c for c in turn.cards_to_send if c[0] != "ticket"]
            shown = vira_data.shown_data(tool_name, tool_result)       # kept with the answer for "chart / Excel of that"
            if shown:
                turn.shown_data.append(shown)

            api_messages.append({"role": "assistant", "content": json_str})
            api_messages.append({"role": "user", "content": f"Tool result: {json.dumps(tool_result)}"})
            
            bot_reply = await call_gemini_chat(api_messages, thinking=turn.thinking, min_level="moderate", purpose="chat")   # tool instructions: a capable model

        llm_conversation_complete = False
        if bot_reply and "[CONVERSATION_COMPLETE: TRUE]" in bot_reply:
            llm_conversation_complete = True
            bot_reply = bot_reply.replace("[CONVERSATION_COMPLETE: TRUE]", "").strip()
        elif bot_reply and "[CONVERSATION_COMPLETE: FALSE]" in bot_reply:
            llm_conversation_complete = False
            bot_reply = bot_reply.replace("[CONVERSATION_COMPLETE: FALSE]", "").strip()

        is_conversation_completed = meaningful_action_completed or llm_conversation_complete
        bot_reply, suggestions = split_suggestions(bot_reply)

        def clean_bot_reply(text):
            if not text:
                return text
            text = strip_xml_tool_markup(unescape_tool_json(text))   # tool-call markup some models write as text
            text = re.sub(r"```(?:json)?\s*\{.*?\}\s*```", "", text, flags=re.DOTALL)
            while True:
                start = text.find('{')
                end = text.rfind('}')
                if start != -1 and end != -1 and end > start:
                    candidate = text[start:end+1]
                    if '"tool"' in candidate:
                        text = text[:start] + text[end+1:]
                    else:
                        break
                else:
                    break
            text = re.sub(r"\n{3,}", "\n\n", text)
            return text.strip()

        bot_reply = clean_bot_reply(bot_reply)
        if bot_reply or turn.shown_data:
            knowledge_memory.remember(turn.context.activity, turn.knowledge_question or turn.user_message, bot_reply or "",
                                      turn.knowledge_results, turn.shown_data)
        if bot_reply and turn.sharepoint_sources:
            import source_pages
            await source_pages.add_pages(bot_reply, turn.sharepoint_sources)     # page numbers next to each cited document
            bot_reply = build_sharepoint_sources_text(bot_reply, turn.sharepoint_sources)
        if not bot_reply:
            if turn.cards_to_send:
                bot_reply = "Here is the information you requested:"
            elif turn.card_employee_data:
                bot_reply = "Here are the employee details:"
            elif turn.card_ticket_data:
                bot_reply = "Here are the ticket details:"
            elif turn.card_tickets_list:
                bot_reply = "Here are your tickets:"
            elif turn.card_assets_list:
                bot_reply = "Here are your assets:"
            elif turn.card_approvals_list:
                bot_reply = "Here are the ticket approvals:"
            else:
                bot_reply = "Request processed successfully."

        has_cards = bool(turn.cards_to_send) or bool(turn.card_ticket_data) or (turn.card_tickets_list is not None) or (turn.card_assets_list is not None) or (turn.card_employee_data is not None) or (turn.card_approvals_list is not None)
        is_question = "?" in bot_reply or "confirm" in bot_reply.lower() or "update" in bot_reply.lower() or "choose" in bot_reply.lower()
        text_sent = not has_cards or is_question
        if turn.ui_done and not turn.other_tools and not has_cards and not suggestions:
            pass                                     # a page opened or a setting changed: its own message already said so
        elif text_sent:
            tap = suggested_actions(turn.context.activity, suggestions)      # the leading question's answers, as buttons
            if reply_language and reply_language != "en":   # already written in the user's language: the web app keeps it
                await turn.context.send_activity(Activity(type=ActivityTypes.message, text=bot_reply, suggested_actions=tap,
                                                          channel_data={"viraLocalized": True}))
            elif tap:
                await turn.context.send_activity(Activity(type=ActivityTypes.message, text=bot_reply, suggested_actions=tap))
            else:
                await turn.context.send_activity(bot_reply)

        if turn.cards_to_send:
            for card_item in turn.cards_to_send:
                c_type = card_item[0]
                if c_type == "ticket":
                    _, t_data, t_title, t_color = card_item
                    await send_ticket_card(turn.context, t_data, t_title, t_color)
                elif c_type == "tickets_list":
                    _, t_list = card_item
                    await send_tickets_list_card(turn.context, t_list)
                elif c_type == "assets_list":
                    _, a_list = card_item
                    await send_assets_list_card(turn.context, a_list)
                elif c_type == "employee":
                    _, emp_data = card_item
                    await send_employee_details_card(turn.context, emp_data)
                elif c_type == "approvals_list":
                    _, app_list = card_item
                    await send_approvals_list_card(turn.context, app_list, turn.current_user_email)
                elif c_type == "emails_list":
                    e_list, options = card_item[1], (card_item[2] if len(card_item) > 2 else {})
                    # VIRA's short "what needs attention" line goes in the card (its text isn't sent separately with a card)
                    await send_emails_list_card(turn.context, e_list, title=options.get("title"),
                                                summary=None if text_sent else bot_reply)
                elif c_type == "mail_approvals":
                    _, e_list = card_item
                    await send_emails_list_card(turn.context, e_list, approval=True)
                elif c_type == "mail_approvals_list":
                    _, list_data = card_item
                    await send_mail_approvals_list_card(turn.context, list_data)
                elif c_type == "calendar_event":
                    _, ev_data, t_title, t_color = card_item
                    await send_calendar_event_card(turn.context, ev_data, t_title, t_color)
                elif c_type == "calendar_events_list":
                    _, ev_list = card_item
                    await send_calendar_events_list_card(turn.context, ev_list)
                elif c_type == "calendar_conflict":
                    _, conf_data = card_item
                    await send_calendar_conflict_card(turn.context, conf_data)
                elif c_type == "meeting_mom":
                    _, mom_data = card_item
                    await send_meeting_mom_card(turn.context, mom_data)
                elif c_type == "custom_adaptive_card":
                    _, card_payload = card_item
                    card_attachment = Attachment(
                        content_type="application/vnd.microsoft.card.adaptive",
                        content=card_payload
                    )
                    await turn.context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))
        else:
            if turn.card_ticket_data:
                await send_ticket_card(turn.context, turn.card_ticket_data, turn.card_title, turn.card_color)
            elif turn.card_tickets_list is not None:
                await send_tickets_list_card(turn.context, turn.card_tickets_list)
            elif turn.card_assets_list is not None:
                await send_assets_list_card(turn.context, turn.card_assets_list)
            elif turn.card_employee_data is not None:
                await send_employee_details_card(turn.context, turn.card_employee_data)
            elif turn.card_approvals_list is not None:
                await send_approvals_list_card(turn.context, turn.card_approvals_list, turn.current_user_email)
    finally:
        stop_typing.set()
        await typing_task
        await turn.context.loading.close()
    history.append({"role": "user", "content": turn.user_message})
    history.append({"role": "assistant", "content": bot_reply})
    history = await chat_session.record(turn.context.activity, history)   # counts it; older messages go to the chat's summary

    state.set_value("ConversationState.history", history)
    turn.memory_noted = True
    chat_files.note_reply(turn.context.activity, turn.user_message, bot_reply)   # VIRA asked for a file: its request waits for it
    if turn.mailbox_ok:
        await user_memory.note(turn.context.activity, turn.current_user_email, turn.user_message, bot_reply)
        web_memory.after_turn(turn.context.activity, turn.current_user_email)   # for recall_past_chats (web chats)
    
    try:
        if hasattr(bot_storage, "log_chat_message"):
            bot_storage.log_chat_message(turn.current_user_email, turn.user_message, bot_reply, classification=classification)
    except Exception as log_ex:
        print(f"[Chat Log Error] Failed to log chat message: {log_ex}")

    await feedback.send_rating_card_if_due(turn.context, turn.current_user_email, is_conversation_completed)
    await chat_session.after_turn(turn.context)     # once, when the chat is getting long

table_search.configure(get_graph_token=get_graph_token, security_filter=_table_security_filter,
                       log_audit=_table_audit, gemini_key=GEMINI_API_KEY)

service_performance.configure(api_key=API_KEY, domain=DOMAIN, workspace_id=FRESHSERVICE_WORKSPACE_ID,
                              display_id=format_ticket_display_id, agent_name=get_agent_name)

lost_stolen.configure(freshservice_request=freshservice_request, workspace_id=FRESHSERVICE_WORKSPACE_ID)

password_reminder.configure(get_graph_token=get_graph_token, send_notification=send_proactive_notification,
                            storage=bot_storage)

feedback.configure(get_user_email=get_current_user_email, storage=bot_storage)

daily_greeting.configure(send_notification=send_proactive_notification, storage=bot_storage,
                         adapter=AGENT_APP.adapter, get_user_email=get_current_user_email)

license_provisioning.configure(freshservice_request=freshservice_request, get_graph_token=get_graph_token,
                               send_proactive_notification=send_proactive_notification, usage_location_for=usage_location_for)

powerapps_access.configure(freshservice_request=freshservice_request)

if __name__ == "__main__":
    import run_log
    print(f"[VIRA] Log file: {run_log.start()}")
    try:
        app_id = os.getenv("MICROSOFT_APP_ID")
        app_password = os.getenv("MICROSOFT_APP_PASSWORD")
        tenant_id = os.getenv("MICROSOFT_APP_TENANT_ID")
        from bot import PLAYGROUND_MODE
        if PLAYGROUND_MODE:
            auth_config = AgentAuthConfiguration(anonymous_allowed=True)
            print("PLAYGROUND=true: starting with Anonymous Authentication for Agents Playground. Teams cannot use this.")
        elif app_id and app_password:
            auth_config = AgentAuthConfiguration(
                anonymous_allowed=False,
                client_id=app_id,
                client_secret=app_password,
                tenant_id=tenant_id
            )
            print("Starting server with Microsoft Bot Authentication enabled.")
        else:
            auth_config = AgentAuthConfiguration(anonymous_allowed=True)
            print("Starting server with Anonymous Authentication (Local testing) enabled.")
        start_server(AGENT_APP, auth_config)
    except Exception as error:
        raise error
