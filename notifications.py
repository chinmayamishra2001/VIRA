import os
from microsoft_agents.activity import Activity, ActivityTypes, Attachment, ChannelAccount, ConversationAccount, ConversationReference
from microsoft_agents.hosting.core import TurnContext
from bot import AGENT_APP
from config import bot_storage


def save_active_session(email: str, context: TurnContext):
    if not email:
        return
    email = email.lower().strip()
    from_property = getattr(context.activity, "from_property", None)
    recipient = getattr(context.activity, "recipient", None)
    conversation = getattr(context.activity, "conversation", None)
    
    ref_dict = {
        "activity_id": context.activity.id,
        "channel_id": context.activity.channel_id,
        "user": {
            "id": getattr(from_property, "id", None),
            "name": getattr(from_property, "name", None),
            "aad_object_id": getattr(from_property, "aad_object_id", None),
            "role": getattr(from_property, "role", None)
        },
        "agent": {
            "id": getattr(recipient, "id", None),
            "name": getattr(recipient, "name", None),
            "aad_object_id": getattr(recipient, "aad_object_id", None),
            "role": getattr(recipient, "role", None)
        },
        "conversation": {
            "id": getattr(conversation, "id", None),
            "name": getattr(conversation, "name", None),
            "is_group": getattr(conversation, "is_group", False)
        },
        "locale": context.activity.locale,
        "service_url": context.activity.service_url
    }
    
    user_data = bot_storage.get_session(email) or {}
    user_data["reference"] = ref_dict
    if "last_checked_ticket" not in user_data:
        user_data["last_checked_ticket"] = ""
    if "last_checked_email" not in user_data:
        user_data["last_checked_email"] = ""
    if "last_checked_event" not in user_data:
        user_data["last_checked_event"] = ""
    if "notified_events" not in user_data:
        user_data["notified_events"] = []
        
    try:
        bot_storage.save_session(email, user_data)
    except Exception as e:
        print(f"[Notifications] Failed to save active session to database: {e}")

async def send_proactive_notification(email: str, message_text: str, card_payload: dict = None):
    email = email.lower().strip()
    user_data = bot_storage.get_session(email)
    if not user_data or "reference" not in user_data:
        return False
        
    ref_dict = user_data["reference"]
    
    user_acc = ChannelAccount(
        id=ref_dict["user"]["id"],
        name=ref_dict["user"]["name"],
        aad_object_id=ref_dict["user"]["aad_object_id"],
        role=ref_dict["user"]["role"]
    )
    agent_acc = ChannelAccount(
        id=ref_dict["agent"]["id"],
        name=ref_dict["agent"]["name"],
        aad_object_id=ref_dict["agent"]["aad_object_id"],
        role=ref_dict["agent"]["role"]
    )
    conv_acc = ConversationAccount(
        id=ref_dict["conversation"]["id"],
        name=ref_dict["conversation"]["name"],
        is_group=ref_dict["conversation"]["is_group"]
    )
    
    reference = ConversationReference(
        activity_id=ref_dict["activity_id"],
        channel_id=ref_dict.get("channel_id", "msteams"),
        user=user_acc,
        agent=agent_acc,
        conversation=conv_acc,
        locale=ref_dict["locale"],
        service_url=ref_dict["service_url"]
    )
    
    if card_payload:
        card_attachment = Attachment(
            content_type="application/vnd.microsoft.card.adaptive",
            content=card_payload
        )
        continuation_activity = Activity(
            type=ActivityTypes.message,
            attachments=[card_attachment]
        )
    else:
        continuation_activity = Activity(type=ActivityTypes.message, text=message_text)
        
    TurnContext.apply_conversation_reference(continuation_activity, reference)
    
    app_id = os.getenv("MICROSOFT_APP_ID") or ""
    
    send_errors = []

    async def callback(turn_context: TurnContext):
        # Caught here: the adapter would otherwise pass the error to on_turn_error, and the send would look successful.
        try:
            await turn_context.send_activity(continuation_activity)
        except Exception as send_error:
            send_errors.append(send_error)

    try:
        await AGENT_APP.adapter.continue_conversation(
            agent_app_id=app_id,
            continuation_activity=continuation_activity,
            callback=callback
        )
        if send_errors:
            print(f"[Proactive Notification Error] Failed for {email}: {send_errors[0]}")
            return False
        return True
    except Exception as e:
        print(f"[Proactive Notification Error] Failed for {email}: {e}")
        return False

async def notification_poller_task():
    print("[Notifications] Background notification poller task is disabled.")
    return
