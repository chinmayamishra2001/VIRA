from microsoft_agents.activity import Activity, ActivityTypes, Attachment

_deps = {}


def configure(**helpers) -> None:
    for name, value in helpers.items():
        _deps.setdefault(name, value)


SUBMIT_ACTION = "submit_bot_feedback"
RATINGS = ("1", "2", "3", "4", "5")
LOW_RATINGS = ("1", "2", "3")
OLD_RATINGS = ("Very Helpful", "Helpful", "Somewhat Helpful", "Not Helpful")
OLD_LOW_RATINGS = ("Somewhat Helpful", "Not Helpful")


def is_valid_rating(rating: str) -> bool:
    return rating in RATINGS or rating in OLD_RATINGS


def needs_comment(rating: str) -> bool:
    return rating in LOW_RATINGS or rating in OLD_LOW_RATINGS


def rating_text(rating: str) -> str:
    return f"{rating}/5" if rating in RATINGS else rating


def _card(body: list, actions: list = None) -> dict:
    card = {"type": "AdaptiveCard", "version": "1.3", "body": body, "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"}
    if actions:
        card["actions"] = actions
    return card


def rating_card(is_edit: bool = False, previous_comments: str = "") -> dict:
    columns = [{"type": "Column", "width": "auto", "items": [{"type": "ActionSet", "actions": [{
        "type": "Action.Submit", "title": rating,
        "data": {"action": SUBMIT_ACTION, "feedback_rating": rating, "is_edit": is_edit, "previous_comments": previous_comments},
    }]}]} for rating in RATINGS]
    return _card([
        {"type": "TextBlock", "text": "How helpful was this? (1 = not helpful, 5 = very helpful)", "wrap": True, "size": "Small", "isSubtle": True},
        {"type": "ColumnSet", "spacing": "Small", "columns": columns},
    ])


def comment_card(rating: str, is_edit: bool = False, previous_comments: str = "") -> dict:
    return _card([
        {"type": "TextBlock", "text": f"You rated this {rating_text(rating)}. What went wrong?", "wrap": True},
        {"type": "Input.Text", "id": "feedback_comments", "placeholder": "Tell us what we can improve", "isMultiline": True,
         "isRequired": True, "errorMessage": "Please tell us what went wrong", "value": previous_comments},
    ], [{"type": "Action.Submit", "title": "Submit", "style": "positive",
         "data": {"action": SUBMIT_ACTION, "feedback_rating": rating, "is_edit": is_edit}}])


def thanks_body(rating: str, comments: str = "") -> list:
    body = [{"type": "TextBlock", "text": f"Thanks for your feedback. You rated this {rating_text(rating)}.", "wrap": True}]
    if comments:
        body.append({"type": "TextBlock", "text": comments, "wrap": True, "size": "Small", "isSubtle": True, "spacing": "None"})
    return body


async def handle_action(context, state, value_payload: dict) -> bool:
    get_current_user_email = _deps["get_user_email"]
    bot_storage = _deps["storage"]
    if value_payload.get("action") == "submit_bot_feedback":
        rating = str(value_payload.get("feedback_rating") or "")
        comments = str(value_payload.get("feedback_comments") or "").strip()
        is_edit = bool(value_payload.get("is_edit", False))
        if not is_valid_rating(rating):
            await context.send_activity("Please choose a rating from 1 to 5.")
            return True

        if needs_comment(rating) and not comments:
            warning_card = comment_card(rating, is_edit, str(value_payload.get("previous_comments") or ""))

            activity = Activity(
                id=context.activity.reply_to_id or context.activity.id,
                type=ActivityTypes.message,
                attachments=[
                    Attachment(
                        content_type="application/vnd.microsoft.card.adaptive",
                        content=warning_card
                    )
                ]
            )
            try:
                await context.update_activity(activity)
            except Exception:
                await context.send_activity("⚠️ Could you please tell us why, so we can improve?")
            return True

        user_email = await get_current_user_email(context, [])
        conv_id = None
        conv_transcript = None
        try:
            user_sess = bot_storage.get_session(user_email) or {} if user_email else {}
            conv_id = user_sess.get("current_conversation_id")
            
            history = state.get_value("ConversationState.history") or []
            formatted_turns = []
            for turn in history:
                if isinstance(turn, dict):
                    role = turn.get("role") or ("user" if turn.get("role") == "user" else "assistant")
                    text_val = turn.get("content") or turn.get("text") or ""
                    if role.lower() == "user":
                        formatted_turns.append(f"User: {text_val}")
                    else:
                        formatted_turns.append(f"VIRA: {text_val}")
                elif isinstance(turn, str):
                    formatted_turns.append(turn)
            
            if formatted_turns:
                conv_transcript = "\n\n".join(formatted_turns)
        except Exception as e_hist:
            print(f"[Feedback History Extract Warning] {e_hist}")

        try:
            if is_edit and hasattr(bot_storage, "update_feedback"):
                bot_storage.update_feedback(user_email or "anonymous", rating, comments, conv_id, conv_transcript)
            elif hasattr(bot_storage, "save_feedback"):
                bot_storage.save_feedback(user_email or "anonymous", rating, comments, conv_id, conv_transcript)
            print(f"[Feedback Saved/Updated] User: {user_email}, Rating: {rating}, Comments: {comments}, ConvID: {conv_id}")
        except Exception as f_ex:
            print(f"[Feedback Save Error] {f_ex}")
            
        body_elements = thanks_body(rating, comments)

        thank_you_card = {
            "type": "AdaptiveCard",
            "version": "1.3",
            "body": body_elements,
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
        }
        activity = Activity(
            id=context.activity.reply_to_id or context.activity.id,
            type=ActivityTypes.message,
            attachments=[
                Attachment(
                    content_type="application/vnd.microsoft.card.adaptive",
                    content=thank_you_card
                )
            ]
        )
        try:
            await context.update_activity(activity)
        except Exception:
            await context.send_activity("Thank you for your feedback! 💖")
        return True

    elif value_payload.get("action") in ("edit_bot_feedback", "delete_bot_feedback"):
        await context.send_activity("Editing or deleting feedback is no longer available. Thank you for your feedback!")
        return True

    return False


async def send_rating_card_if_due(context, user_email: str, conversation_completed: bool) -> None:
    bot_storage = _deps["storage"]
    try:
        if user_email:
            user_sess = bot_storage.get_session(user_email) or {}
            already_sent = user_sess.get("feedback_sent", False)
            
            if conversation_completed and not already_sent:
                feedback_card = rating_card()

                card_attachment = Attachment(
                    content_type="application/vnd.microsoft.card.adaptive",
                    content=feedback_card
                )
                await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))
                
                user_sess["feedback_sent"] = True
                bot_storage.save_session(user_email, user_sess)
    except Exception as feedback_trig_ex:
        print(f"[Feedback Trigger Exception] {feedback_trig_ex}")
