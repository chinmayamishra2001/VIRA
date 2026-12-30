import background
import ld_module
import recurring_incidents
import service_performance


async def handle_team_service_performance(turn, tool_call):
    tool_result = {}
    sp_conv = getattr(turn.context.activity, "conversation", None)
    if bool(sp_conv) and (getattr(sp_conv, "is_group", False) or getattr(sp_conv, "conversation_type", "personal") != "personal"):
        tool_result = {"error": "Team performance shows the team's tickets, so it is only available in a 1:1 chat with VIRA. Ask the user to ask in a personal chat."}
    else:
        sp_user, sp_view, sp_team, sp_days = turn.current_user_email, tool_call.get("view") or "all", tool_call.get("team"), tool_call.get("days")
        try:
            _, sp_refused = await service_performance.team_access(sp_user, sp_team)
        except Exception as sp_err:
            print(f"[Service Performance] Access check failed: {sp_err}")
            sp_refused = "I couldn't reach Freshservice just now. Please try again in a few minutes."
        if sp_refused:
            tool_result = {"error": sp_refused, "instruction": "Tell the user exactly this. Do not say that a report is being prepared."}
        else:
            await background.run(turn.context, lambda chat: service_performance.run(chat, sp_user, sp_view, sp_team, sp_days), "Service performance")
            tool_result = {"status": "Started", "message": "The team performance report is being prepared from Freshservice and will appear in this chat in a minute or two (large teams take longer). Do not write any figures yourself."}
    return tool_result

async def handle_recurring_incidents(turn, tool_call):
    tool_result = {}
    ri_conv = getattr(turn.context.activity, "conversation", None)
    if bool(ri_conv) and (getattr(ri_conv, "is_group", False) or getattr(ri_conv, "conversation_type", "personal") != "personal"):
        tool_result = {"error": "Recurring incident analysis shows the team's tickets, so it is only available in a 1:1 chat with VIRA. Ask the user to ask in a personal chat."}
    else:
        ri_user, ri_team, ri_days = turn.current_user_email, tool_call.get("team"), tool_call.get("days")
        try:
            _, ri_refused = await service_performance.team_access(ri_user, ri_team, "Recurring incident analysis")
        except Exception as ri_err:
            print(f"[Recurring Incidents] Access check failed: {ri_err}")
            ri_refused = "I couldn't reach Freshservice just now. Please try again in a few minutes."
        if ri_refused:
            tool_result = {"error": ri_refused, "instruction": "Tell the user exactly this. Do not say that an analysis is being prepared."}
        else:
            await background.run(turn.context, lambda chat: recurring_incidents.run(chat, ri_user, ri_team, ri_days), "Recurring incidents")
            tool_result = {"status": "Started", "message": "The recurring incident analysis is being prepared from Freshservice and will appear in this chat in a minute. Do not write any figures yourself."}
    return tool_result

async def handle_show_ld_calculator(turn, tool_call):
    tool_result = {}
    turn.cards_to_send.append(("custom_adaptive_card", ld_module.build_ld_form()))
    tool_result = {"status": "Success", "message": "Displayed the LD form. Tell the user they can fill it in or upload the PO PDF in this chat."}
    return tool_result
