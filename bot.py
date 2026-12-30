import aiohttp
import os
import background
from microsoft_agents.hosting.aiohttp import CloudAdapter
from microsoft_agents.hosting.core import AgentApplication, TurnContext, TurnState
from config import bot_storage


class SimpleTokenProvider:
    def __init__(self, app_id, app_password, tenant_id):
        self.app_id = app_id
        self.app_password = app_password
        self.tenant_id = tenant_id

    async def get_access_token(self, audience: str, scopes: list[str] = None) -> str:
        url = f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token"
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        scope_str = " ".join(scopes) if scopes else f"{audience}/.default"
        if not scope_str:
            scope_str = "https://api.botframework.com/.default"
        data = {
            "grant_type": "client_credentials",
            "client_id": self.app_id,
            "client_secret": self.app_password,
            "scope": scope_str
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, data=data) as resp:
                if resp.status == 200:
                    res_json = await resp.json()
                    return res_json.get("access_token")
                else:
                    err_text = await resp.text()
                    raise Exception(f"Failed to fetch Microsoft access token: {err_text}")

class SimpleConnections:
    def __init__(self, app_id, app_password, tenant_id):
        self.provider = SimpleTokenProvider(app_id, app_password, tenant_id)

    def get_connection(self, connection_name: str):
        return self.provider

    def get_default_connection(self):
        return self.provider

    def get_token_provider(self, claims_identity, service_url: str):
        return self.provider

    def get_default_connection_configuration(self):
        return None

app_id = os.getenv("MICROSOFT_APP_ID")

app_password = os.getenv("MICROSOFT_APP_PASSWORD")

tenant_id = os.getenv("MICROSOFT_APP_TENANT_ID")

# PLAYGROUND=true: local testing with Microsoft 365 Agents Playground, which sends no Teams sign-in token.
# Never set it on a server that Teams can reach.
PLAYGROUND_MODE = os.getenv("PLAYGROUND", "").strip().lower() in ("1", "true", "yes")

class AnonymousConnections(SimpleConnections):
    """Playground mode: messages VIRA sends later (proactive messages, e.g. "your flipbook is ready" after an upload
    on the web page, or results of background work) still need a token provider; Playground needs no token."""

    class _PlaygroundTokenProvider:
        # The SDK refuses an empty token for proactive messages; Playground doesn't check tokens, so any value works.
        async def get_access_token(self, *args, **kwargs) -> str:
            return "playground-no-auth"

    def __init__(self):
        self.provider = self._PlaygroundTokenProvider()


if app_id and app_password and not PLAYGROUND_MODE:
    connections = SimpleConnections(app_id, app_password, tenant_id)
    adapter = CloudAdapter(connection_manager=connections)
elif PLAYGROUND_MODE:
    adapter = CloudAdapter(connection_manager=AnonymousConnections())
else:
    adapter = CloudAdapter()

async def on_error(context: TurnContext, error: Exception):
    print(f"[On Turn Error] {error}", flush=True)
    import traceback
    traceback.print_exc()
    try:
        await context.send_activity("⚠️ An error occurred while processing your request. Please try again.")
    except Exception:
        pass

adapter.on_turn_error = on_error

AGENT_APP = AgentApplication[TurnState](
    storage=bot_storage, adapter=adapter
)

background.configure(adapter, os.getenv("MICROSOFT_APP_ID") or "")
