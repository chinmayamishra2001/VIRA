import asyncio
import time

from microsoft_agents.activity import Activity, ActivityTypes, ConversationReference, StreamInfo
from microsoft_agents.hosting.core import TurnContext

_adapter = None
_app_id = ""
_started = {}
_tasks = set()
REMEMBER_SECONDS = 3600
STATUS_GAP = 1.1
web_hold = None                       # VIRA web: webchat_module.hold, which keeps "VIRA is working" up while background work runs
STATUS_KEEP_ALIVE = 8.0
DONE_TEXT = "Done."
READY_TEXT = "Here you go:"
WAIT_TEXT = "One moment please..."


def configure(adapter, app_id: str) -> None:
    global _adapter, _app_id
    _adapter, _app_id = adapter, app_id or ""


def _personal(activity) -> bool:
    conversation = getattr(activity, "conversation", None)
    channel = str(getattr(activity, "channel_id", "") or "")
    return getattr(conversation, "conversation_type", "") == "personal" and "msteams" in channel


class Loading:

    def __init__(self, send, activity):
        self._send = send
        self.enabled = _personal(activity)
        self.web = str(getattr(activity, "channel_id", "") or "") == "webchat"    # VIRA Web: the text goes on its typing bubble
        self._lock = asyncio.Lock()
        self._keeper = None
        self._reset()

    def _reset(self):
        self.stream_id = None
        self.sequence = 1
        self.text = ""
        self.live = False
        self._last = 0.0

    async def _pause(self):
        wait = STATUS_GAP - (time.time() - self._last)
        if wait > 0:
            await asyncio.sleep(wait)

    async def _update(self):
        await self._pause()
        info = StreamInfo(stream_type="informative", stream_sequence=self.sequence)
        if self.stream_id:
            info.stream_id = self.stream_id
        activity = Activity(type=ActivityTypes.typing, text=self.text, entities=[info])
        if self.stream_id:
            activity.id = self.stream_id
        response = await self._send(activity)
        self._last = time.time()
        self.sequence += 1
        if not self.stream_id:
            self.stream_id = getattr(response, "id", None)
            if not self.stream_id:
                raise RuntimeError("Teams did not return a stream id")

    async def show(self, text: str) -> bool:
        if self.web and text and not self.enabled:
            try:                             # a typing event with the step: VIRA Web shows it in the working bubble, not as a message
                await self._send(Activity(type=ActivityTypes.typing, text=text))
                return True
            except Exception:
                return False
        if not self.enabled or not text:
            return False
        async with self._lock:
            self.text = text
            try:
                await self._update()
            except Exception as ex:
                print(f"[Loading] Status not shown: {type(ex).__name__}: {ex} {getattr(ex, 'body', '') or ''}")
                self.enabled = False
                self._stop_keeper()
                self._reset()
                return False
            self.live = True
            if self._keeper is None:
                self._keeper = asyncio.get_running_loop().create_task(self._keep_alive())
        return True

    async def _keep_alive(self):
        while True:
            await asyncio.sleep(STATUS_KEEP_ALIVE)
            async with self._lock:
                if not self.live:
                    return
                try:
                    await self._update()
                except Exception as ex:
                    print(f"[Loading] Keep-alive stopped: {type(ex).__name__}: {ex}")
                    self._keeper = None
                    return

    def _stop_keeper(self):
        if self._keeper is not None and self._keeper is not asyncio.current_task():
            self._keeper.cancel()
        self._keeper = None

    async def finish(self, message):
        if isinstance(message, str):
            message = Activity(type=ActivityTypes.message, text=message)
        async with self._lock:
            if not self.live:
                return False, None
            kind = getattr(message, "type", None)
            if kind == ActivityTypes.typing:
                return True, None
            if kind not in (None, ActivityTypes.message):
                return False, None
            stream_id, sequence, last = self.stream_id, self.sequence, self._last
            self._stop_keeper()
            self._reset()
            self._last = last
            await self._pause()
            attachments = list(getattr(message, "attachments", None) or [])
            text = getattr(message, "text", None) or ""
            final = Activity(type=ActivityTypes.message, id=stream_id, text=text or ("" if attachments else DONE_TEXT),
                             attachments=attachments,
                             entities=list(getattr(message, "entities", None) or [])
                             + [StreamInfo(stream_type="final", stream_sequence=sequence, stream_id=stream_id)])
            for name in ("text_format", "suggested_actions", "channel_data", "attachment_layout", "input_hint"):
                if getattr(message, name, None) is not None:
                    setattr(final, name, getattr(message, name))
            try:
                response = await self._send(final)
                self._last = time.time()
                return True, response
            except Exception as ex:
                print(f"[Loading] Final message with content failed: {type(ex).__name__}: {ex}")
            if not attachments:
                return False, None
            try:
                await self._send(Activity(type=ActivityTypes.message, id=stream_id, text=text or READY_TEXT,
                                          entities=[StreamInfo(stream_type="final", stream_sequence=sequence,
                                                               stream_id=stream_id)]))
                if text:
                    message.text = None
            except Exception as ex:
                print(f"[Loading] Ending the status failed: {type(ex).__name__}: {ex}")
            return False, None

    async def close(self):
        if self.live:
            await self.finish(DONE_TEXT)


def attach(target) -> Loading:
    existing = getattr(target, "loading", None)
    if isinstance(existing, Loading):
        return existing
    raw = target.send_activity
    loading = Loading(raw, target.activity)

    async def send_activity(message, *args, **kwargs):
        if loading.live and not args and not kwargs:
            delivered, response = await loading.finish(message)
            if delivered:
                return response
        return await raw(message, *args, **kwargs)

    target.send_activity = send_activity
    target.loading = loading
    return loading


async def status(target, text: str) -> None:
    loading = getattr(target, "loading", None)
    if isinstance(loading, Loading) and await loading.show(text):
        return
    await target.send_activity(text)


class _ChatSender:

    def __init__(self, activity):
        self.activity = activity
        self._reference = ConversationReference(
            activity_id=activity.id, channel_id=activity.channel_id or "msteams", user=activity.from_property,
            agent=activity.recipient, conversation=activity.conversation, locale=activity.locale,
            service_url=activity.service_url)
        attach(self)

    async def send_activity(self, message):
        if isinstance(message, str):
            message = Activity(type=ActivityTypes.message, text=message)
        try:                                  # files made from a password-protected file (file_unlock.py)
            import file_unlock
            await file_unlock.outgoing([message])
        except Exception as ex:
            print(f"[Background] Couldn't check the outgoing message: {type(ex).__name__}: {ex}")
        if any(getattr(e, "type", "") == "streaminfo" for e in (getattr(message, "entities", None) or [])):
            message.reply_to_id = self.activity.id
        continuation = Activity(type=ActivityTypes.message)
        TurnContext.apply_conversation_reference(continuation, self._reference)
        result, failed = [], []

        async def callback(turn_context):
            try:
                result.append(await turn_context.send_activity(message))
            except Exception as ex:
                failed.append(ex)

        await _adapter.continue_conversation(agent_app_id=_app_id, continuation_activity=continuation, callback=callback)
        if failed:
            raise failed[0]
        return result[0] if result else None

    async def update_activity(self, message):
        """Change a message VIRA already sent (e.g. a progress card); a new message if the channel can't."""
        if not getattr(message, "id", None):
            return await self.send_activity(message)
        continuation = Activity(type=ActivityTypes.message)
        TurnContext.apply_conversation_reference(continuation, self._reference)
        failed = []

        async def callback(turn_context):
            try:
                await turn_context.update_activity(message)
            except Exception as ex:
                failed.append(ex)

        await _adapter.continue_conversation(agent_app_id=_app_id, continuation_activity=continuation, callback=callback)
        if failed:
            raise failed[0]


def is_duplicate(activity) -> bool:
    now = time.time()
    for key in [k for k, t in _started.items() if now - t > REMEMBER_SECONDS]:
        _started.pop(key, None)
    key = f"{getattr(getattr(activity, 'conversation', None), 'id', '')}|{getattr(activity, 'id', '')}"
    if not getattr(activity, "id", None):
        return False
    if key in _started:
        return True
    _started[key] = now
    return False


async def run(context, work, label: str, status_text: str = None) -> None:
    if is_duplicate(context.activity):
        print(f"[Background] {label}: Teams sent message {context.activity.id} again; already processing it, ignored.")
        return
    if _adapter is None:
        await work(context)
        return
    sender = _ChatSender(context.activity)
    release = None
    if str(getattr(context.activity, "channel_id", "") or "") == "webchat" and web_hold:
        try:                                  # taken now, inside the turn, so the page never sees the turn end first
            release = web_hold(context.activity.conversation.id)
        except Exception as ex:
            print(f"[Background] Couldn't hold the working bubble: {type(ex).__name__}: {ex}")

    async def runner():
        started = time.time()
        try:
            if status_text:
                await sender.loading.show(status_text)
            await work(sender)
            await sender.loading.close()
            print(f"[Background] {label} finished in {time.time() - started:.0f}s")
        except Exception as ex:
            print(f"[Background] {label} failed: {type(ex).__name__}: {ex}")
            try:
                await sender.send_activity("Sorry, something went wrong while I was working on that. Please try again.")
            except Exception as send_ex:
                print(f"[Background] Could not tell the user: {type(send_ex).__name__}: {send_ex}")
        finally:
            if release:
                release()

    task = asyncio.get_running_loop().create_task(runner())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
