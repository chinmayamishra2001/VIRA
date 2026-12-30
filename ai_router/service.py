"""The AI router as a VIRA integration: one shared router, usage counters and a log of every routed answer.

llm.call_gemini_chat sends every request here (unless LLM_ROUTER=off). Each answer is logged to dbo.AIRouterCalls
(feature, level, model, provider, tokens, estimated cost, failovers, time) - never the text of the conversation.
Administrators see readiness, usage and a routing preview in Configuration > AI models (ai_router_admin.py).
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from dataclasses import replace

from .config import ConfigError, ProviderSettings, load_settings
from .providers import build_providers
from .router import AllAttemptsFailed, NoModelAvailable, Outcome, Router

# The provider a person chose in the web chat (anthropic | openai | gemini | bedrock), for the turn being answered.
# app.py sets it when a web message arrives; every AI call made while answering that message uses it. Teams and
# everything else leave it unset (Auto: the router decides).
preferred_provider: contextvars.ContextVar[str | None] = contextvars.ContextVar("vira_preferred_provider", default=None)
PROVIDER_LABELS = {"anthropic": "Claude", "openai": "OpenAI", "gemini": "Gemini", "bedrock": "Bedrock"}
# The providers the person being answered may use (Roles and permissions: modules ai_<provider>); None = no limit.
# app.py sets it at the start of every turn, web and Teams alike.
allowed_providers: contextvars.ContextVar[frozenset | None] = contextvars.ContextVar("vira_allowed_providers", default=None)
MODULE_FOR = {p: f"ai_{p}" for p in PROVIDER_LABELS}
# The capability a person chose in the web chat (simple | moderate | complex | expert, shown to them as Quick, Balanced,
# Advanced, Expert or the names an administrator gave them), for the turn being answered. None = Auto.
preferred_level: contextvars.ContextVar[str | None] = contextvars.ContextVar("vira_preferred_level", default=None)
LEVEL_ORDER = ("simple", "moderate", "complex", "expert")
# The model a person chose in the web chat, as the private ID the browser was given (never the model's real name).
preferred_model: contextvars.ContextVar[str | None] = contextvars.ContextVar("vira_preferred_model", default=None)
# The person an AI answer is for ({oid, name, email}), logged with each call for Configuration > AI models > Users.
# Set when a web page reads the sign-in (web_auth.session) and at the start of every Teams / web chat turn; None for
# VIRA's own background work (reminders, memory, sync ...).
request_user: contextvars.ContextVar[dict | None] = contextvars.ContextVar("vira_request_user", default=None)
# The person's token allowance is used up (AI models > Allowances): every answer in this turn comes from the cheapest model
# that can still do the job, whatever they chose. They aren't told; AI models > Activity shows these as decided by "allowance".
economy: contextvars.ContextVar[bool] = contextvars.ContextVar("vira_economy", default=False)


# Who may use each model (AI models > Models > Access): model name -> {"oids", "emails"}. A model not listed: everyone.
ACCESS: dict[str, dict[str, set]] = {}


def blocked_for(who: Mapping[str, Any] | None) -> set[str]:
    """The models limited to other people. Nobody known (VIRA's own background work): no limit."""
    if not who or not ACCESS:
        return set()
    oid, email = str(who.get("oid") or "").lower(), str(who.get("email") or "").lower()
    if not (oid or email):
        return set()
    return {name for name, rule in ACCESS.items()
            if not ((oid and oid in rule["oids"]) or (email and email in rule["emails"]))}


def _cheapest(router, min_level: str | None, max_level: str | None, allowed, blocked: set[str] | None = None) -> list[str]:
    """Models that can answer this request, cheapest first (unpriced models last)."""
    s, rank = router.settings, LEVEL_ORDER.index
    found = []
    for spec in s.models:
        if not (s.is_on(spec) and router.usable(spec)[0]) or (allowed is not None and spec.provider not in allowed) \
                or (blocked and spec.name in blocked):
            continue
        if min_level in LEVEL_ORDER and rank(top_level(spec)) < rank(min_level):
            continue                                               # too weak for this feature (e.g. the chat's tool instructions)
        if max_level in LEVEL_ORDER and rank(min(spec.levels, key=rank)) > rank(max_level):
            continue
        found.append((spec.blended_price, rank(min(spec.levels, key=rank)), spec.name))
    return [name for *_, name in sorted(found)]


def set_user(oid, name=None, email=None) -> None:
    """Who the AI answers in this request or turn (kept only when there is an id)."""
    if oid:
        name, email = str(name or "").strip()[:200], str(email or "").strip().lower()[:256]
        request_user.set({"oid": str(oid).lower()[:100], "name": name or None, "email": email or None})

# ---------------------------------------------------------------- the names people see
# People choose models by a name that doesn't reveal the provider or the model (Spark, Compass, Orion ...). Administrators
# can change each name and description in Configuration > AI models; these are the defaults, by the model's top capability.
NAME_POOL = {                                                      # (name, description) per capability, in the order given out
    "simple":   [("Spark", "The fastest replies"), ("Breeze", "Light and quick"), ("Dash", "Snappy, short answers"),
                 ("Pulse", "Quick facts and rewording"), ("Zip", "Instant simple tasks"), ("Glide", "Smooth, quick help"),
                 ("Flick", "Short answers in a flash"), ("Hop", "Fast translations and small edits")],
    "moderate": [("Compass", "A steady all-rounder for everyday work"), ("Harbor", "Clear, reliable writing and summaries"),
                 ("Beacon", "Quick and capable for daily tasks"), ("Atlas", "Broad knowledge, balanced answers"),
                 ("Meridian", "Even-handed analysis and drafting"), ("Summit", "Polished writing and explanations"),
                 ("Anchor", "Consistent, careful everyday answers"), ("Bridge", "Turns notes into good drafts")],
    "complex":  [("Orion", "Strong multi-step reasoning"), ("Vector", "Precise with numbers and logic"),
                 ("Prism", "Looks at a problem from several angles"), ("Helix", "Good with code and structured problems"),
                 ("Nexus", "Connects details across long documents"), ("Quantum", "Deep analysis of tricky questions"),
                 ("Vertex", "Sharp planning and trade-offs"), ("Cipher", "Careful with detailed technical work")],
    "expert":   [("Sage", "The deepest reasoning for the hardest questions"), ("Oracle", "Top quality when it matters most"),
                 ("Titan", "Handles large, complex tasks"), ("Apex", "The most capable for demanding analysis"),
                 ("Zenith", "Thorough, expert-level answers"), ("Paragon", "Rigorous, detailed problem solving"),
                 ("Keystone", "Expert depth for big decisions"), ("Polaris", "Long, careful thinking on hard problems")],
}
PUBLIC: dict[str, dict[str, str]] = {}                             # model name -> {label, blurb, default_label, default_blurb, token}


def top_level(spec) -> str:
    return max(spec.levels, key=LEVEL_ORDER.index)


def _token(name: str) -> str:
    """The private ID a browser gets for a model: it can't be turned back into the model's name."""
    import hashlib, hmac
    try:
        import web_auth
        key = web_auth.SIGNING_KEY
    except Exception:
        key = b"vira"
    return hmac.new(key, b"vira-model|" + name.encode(), hashlib.sha256).hexdigest()[:14]


def _name_models(models: tuple, saved: Mapping[str, Mapping[str, Any]]) -> None:
    """Give every model its public name: the administrator's, or a default no other model uses."""
    PUBLIC.clear()
    taken = {str(row.get("label")).strip().lower() for row in saved.values() if row.get("label")}
    used = {lv: 0 for lv in LEVEL_ORDER}
    for spec in models:
        lv = max(DEFAULT_LEVELS.get(spec.name) or spec.levels, key=LEVEL_ORDER.index)   # names don't change with the categories
        default = None
        while default is None or default.lower() in taken:
            pool, i = NAME_POOL[lv], used[lv]
            default, blurb = pool[i % len(pool)]
            if i >= len(pool):
                default = f"{default} {i // len(pool) + 1}"
            used[lv] += 1
        taken.add(default.lower())
        row = saved.get(spec.name) or {}
        PUBLIC[spec.name] = {"label": (row.get("label") or default), "blurb": (row.get("blurb") or blurb),
                             "default_label": default, "default_blurb": blurb, "token": _token(spec.name)}

_router: Router | None = None
_error: str | None = None                                        # why the router couldn't start (shown to admins)
_ready = False


def enabled() -> bool:
    return os.getenv("LLM_ROUTER", "on").strip().lower() not in ("0", "off", "false", "no")


def get_router() -> Router | None:
    """The shared router, created on first use. None when it is turned off or its settings are invalid."""
    global _router, _error
    if not enabled():
        return None
    if _router is None and _error is None:
        try:
            _router = _build()
        except ConfigError as exc:
            _error = str(exc)
            print(f"[AI router] Not started: {exc}")
    return _router


def _build() -> Router:
    """router.toml, plus what administrators set up in Configuration > AI models (on/off, keys, options)."""
    settings = load_settings()
    try:
        from . import store
        saved = store.load()
    except Exception as exc:                                       # no database: router.toml and .env only
        print(f"[AI router] Couldn't read the saved provider settings: {exc}")
        saved = {}
    providers = dict(settings.providers)
    for name, cfg in saved.items():
        if name in providers and cfg.get("enabled") is not None:
            providers[name] = ProviderSettings(name, cfg["enabled"], providers[name].options)
    settings = replace(settings, providers=providers, models=_apply_models(settings.models))
    router = Router(settings, build_providers(settings))
    for name, cfg in saved.items():
        if name in router.providers:
            router.providers[name].configure(cfg.get("secret"), cfg.get("options"))
    return router


BUILTIN: set[str] = set()                                         # names of router.toml's models (they can't be removed)
DEFAULT_LEVELS: dict[str, tuple[str, ...]] = {}                   # each model's categories before an administrator changed them
CUSTOM: set[str] = set()                                          # names of the models administrators added


def _apply_models(models: tuple) -> tuple:
    """router.toml's models with administrators' on/off choices, then the models they added."""
    from .config import _read_model
    BUILTIN.clear()
    BUILTIN.update(spec.name for spec in models)
    CUSTOM.clear()
    DEFAULT_LEVELS.clear()
    DEFAULT_LEVELS.update((spec.name, spec.levels) for spec in models)
    try:
        from . import store
        saved = store.load_models()
    except Exception as exc:
        print(f"[AI router] Couldn't read the saved model settings: {exc}")
        ACCESS.clear()
        _name_models(models, {})
        return models
    ACCESS.clear()
    ACCESS.update((name, {"oids": {str(p["oid"]).lower() for p in row["access"]},
                          "emails": {str(p["email"]).lower() for p in row["access"] if p.get("email")}, "people": row["access"]})
                  for name, row in saved.items() if row.get("access"))
    out = [replace(spec, enabled=saved[spec.name]["enabled"]) if spec.name in saved and saved[spec.name]["enabled"] is not None else spec
           for spec in models]
    for name, row in saved.items():
        if not row["custom"] or name in BUILTIN or not row["spec"]:
            continue
        try:
            spec = _read_model({**row["spec"], "name": name}, "Configuration > AI models")
        except ConfigError as exc:
            print(f"[AI router] Skipped the added model {name}: {exc}")
            continue
        out.append(replace(spec, enabled=row["enabled"] is not False))
        DEFAULT_LEVELS[name] = spec.levels
        CUSTOM.add(name)
    out = [replace(spec, levels=tuple(saved[spec.name]["levels"])) if (saved.get(spec.name) or {}).get("levels") else spec for spec in out]
    _name_models(tuple(out), saved)
    return tuple(out)


def reload() -> None:
    """After an administrator changes a provider: rebuild the router (stats and the log are kept)."""
    global _router, _error
    _router, _error = None, None
    get_router()


async def allowed_for(oid: str | None) -> frozenset | None:
    """The providers this person may use, from Roles and permissions. None when unknown (no limit)."""
    if not oid:
        return None
    try:
        import access_module as A
        restricted = await asyncio.to_thread(A._restricted)
        granted = await A.permissions(oid)
    except Exception as exc:
        print(f"[AI router] Couldn't work out which providers {oid} may use: {exc}")
        return None
    return frozenset(p for p, module in MODULE_FOR.items() if not restricted.get(module, False) or module in granted)


class Stats:
    """What the router has done since VIRA started (the same figures the MCP server's usage_stats gave)."""

    def __init__(self) -> None:
        self.started = datetime.now(timezone.utc)
        self.by_model: dict[str, dict[str, Any]] = {}
        self.by_provider: Counter[str] = Counter()
        self.by_level: Counter[str] = Counter()
        self.by_purpose: Counter[str] = Counter()
        self.failovers = 0
        self.failures = 0

    def record(self, outcome: Outcome, purpose: str) -> None:
        spec, completion = outcome.spec, outcome.completion
        row = self.by_model.setdefault(spec.name, {"provider": spec.provider, "calls": 0, "input_tokens": 0,
                                                   "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
                                                   "estimated_cost_usd": 0.0})
        row["calls"] += 1
        row["input_tokens"] += completion.input_tokens
        row["cache_read_tokens"] += completion.cache_read_tokens
        row["cache_write_tokens"] += completion.cache_write_tokens
        row["output_tokens"] += completion.output_tokens
        # cache reads cost a tenth of normal input, cache writes a quarter more (Claude API prompt caching)
        billed_input = completion.input_tokens + round(0.1 * completion.cache_read_tokens + 1.25 * completion.cache_write_tokens)
        cost = spec.cost(billed_input, completion.output_tokens)
        row["estimated_cost_usd"] = None if cost is None or row["estimated_cost_usd"] is None else round(row["estimated_cost_usd"] + cost, 6)
        self.by_provider[spec.provider] += 1
        self.by_level[outcome.decision.level] += 1
        self.by_purpose[purpose] += 1
        self.failovers += bool(outcome.failed_attempts)

    def snapshot(self) -> dict[str, Any]:
        router = _router
        classifier_usage = (getattr(router.classifier, "usage", None) or {}) if router else {}
        costs = [row["estimated_cost_usd"] for row in [*self.by_model.values(), *classifier_usage.values()]]
        known = [cost for cost in costs if cost is not None]
        return {"since": self.started.isoformat(timespec="seconds"), "answers_by_model": self.by_model,
                "answers_by_provider": dict(self.by_provider), "prompts_by_level": dict(self.by_level),
                "answers_by_feature": dict(self.by_purpose), "answers_after_failover": self.failovers,
                "requests_that_failed": self.failures, "classifier": classifier_usage,
                "estimated_total_cost_usd": round(sum(known), 6),
                "cost_note": None if len(known) == len(costs) else "Some models have no prices in router.toml and are not counted."}


stats = Stats()


# ---------------------------------------------------------------- the log (dbo.AIRouterCalls)

def _ensure() -> None:
    global _ready
    if _ready:
        return
    import access_module as A
    A._db("""IF OBJECT_ID('dbo.AIRouterCalls', 'U') IS NULL
    BEGIN
    CREATE TABLE dbo.AIRouterCalls (
        CallId BIGINT IDENTITY(1,1) PRIMARY KEY,
        At DATETIME NOT NULL CONSTRAINT DF_AIRouterCalls_At DEFAULT GETDATE(),
        Feature NVARCHAR(60) NULL,               -- the VIRA module that asked (chat, mail_calendar, external_module ...)
        Level NVARCHAR(12) NULL, Category NVARCHAR(12) NULL, DecidedBy NVARCHAR(12) NULL,
        Model NVARCHAR(60) NULL, Provider NVARCHAR(12) NULL, ModelId NVARCHAR(120) NULL,
        InputTokens INT NULL, OutputTokens INT NULL, CostUsd DECIMAL(12,6) NULL,
        Failovers INT NOT NULL CONSTRAINT DF_AIRouterCalls_Failovers DEFAULT 0,
        Finish NVARCHAR(12) NULL, Ms INT NULL, Error NVARCHAR(600) NULL);
    CREATE INDEX IX_AIRouterCalls_At ON dbo.AIRouterCalls (At DESC);
    END
    IF COL_LENGTH('dbo.AIRouterCalls', 'RequestedProvider') IS NULL
        ALTER TABLE dbo.AIRouterCalls ADD RequestedProvider NVARCHAR(12) NULL;   -- what the person picked in the web chat
    IF COL_LENGTH('dbo.AIRouterCalls', 'RequestedLevel') IS NULL
        ALTER TABLE dbo.AIRouterCalls ADD RequestedLevel NVARCHAR(12) NULL;      -- the capability the person chose (Quick ...)
    IF COL_LENGTH('dbo.AIRouterCalls', 'RequestedModel') IS NULL
        ALTER TABLE dbo.AIRouterCalls ADD RequestedModel NVARCHAR(60) NULL;      -- the model the person chose (its real name)
    IF COL_LENGTH('dbo.AIRouterCalls', 'UserOid') IS NULL
        ALTER TABLE dbo.AIRouterCalls ADD UserOid NVARCHAR(100) NULL, UserName NVARCHAR(200) NULL, UserEmail NVARCHAR(256) NULL;
                                                                                  -- who it answered (None: VIRA's background work)""")
    A._db("""IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_AIRouterCalls_User' AND object_id = OBJECT_ID('dbo.AIRouterCalls'))
        CREATE INDEX IX_AIRouterCalls_User ON dbo.AIRouterCalls (UserOid, At) INCLUDE (CostUsd, InputTokens, OutputTokens, Model)""")
    _ready = True


def _log(row: Mapping[str, Any]) -> None:
    try:
        import access_module as A
        _ensure()
        who = row.get("user") or {}
        A._db("""INSERT INTO dbo.AIRouterCalls (Feature, Level, Category, DecidedBy, Model, Provider, ModelId, InputTokens,
                 OutputTokens, CostUsd, Failovers, Finish, Ms, Error, RequestedProvider, RequestedLevel, RequestedModel,
                 UserOid, UserName, UserEmail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
              (row.get("feature"), row.get("level"), row.get("category"), row.get("decided_by"), row.get("model"),
               row.get("provider"), row.get("model_id"), row.get("input_tokens"), row.get("output_tokens"), row.get("cost"),
               row.get("failovers", 0), row.get("finish"), row.get("ms"), (row.get("error") or None) and str(row["error"])[:600],
               row.get("requested_provider"), row.get("requested_level"), row.get("requested_model"),
               who.get("oid"), who.get("name"), who.get("email")))
    except Exception as exc:                                       # logging never breaks an answer
        print(f"[AI router] Couldn't log the call: {exc}")


# ---------------------------------------------------------------- what VIRA calls

async def complete(messages: Sequence[Mapping[str, Any]], *, purpose: str = "general", json_mode: bool = False,
                   min_level: str | None = None, max_level: str | None = None, max_tokens: int | None = None,
                   provider: str | None = None) -> tuple[str, dict]:
    """Route and answer. Returns (text, details). Raises LookupError when routing can't be used (VIRA then falls back).

    provider: answer with this provider's best model (default: the one chosen in the web chat for this turn, if any).
    If that provider isn't set up or all its models fail, the router decides across every provider instead (Auto).
    """
    router = get_router()
    if router is None:
        raise LookupError(_error or "the AI router is turned off")
    allowed = allowed_providers.get()
    wanted = provider or preferred_provider.get()
    if wanted not in PROVIDER_LABELS or (allowed is not None and wanted not in allowed):
        wanted = None                                              # not a provider this person may use: Auto
    allowed = set(allowed) if allowed is not None else None
    who = request_user.get()                                       # (read here: the log is written on another thread)
    blocked = blocked_for(who)                                     # models limited to other people: never used for this one
    picked = asked = None                                          # the model the person chose, if it can answer this request
    cheap = _cheapest(router, min_level, max_level, allowed, blocked) if economy.get() else []
    token = preferred_model.get()
    if token and cheap:
        asked = next((n for n, pub in PUBLIC.items() if pub["token"] == token), None)
    elif token:
        name = asked = next((n for n, pub in PUBLIC.items() if pub["token"] == token), None)
        spec = router.settings.model_by_name(name) if name else None
        rank = LEVEL_ORDER.index
        if spec is not None and router.settings.is_on(spec) and router.usable(spec)[0] \
                and (allowed is None or spec.provider in allowed) and spec.name not in blocked \
                and not (min_level in LEVEL_ORDER and rank(top_level(spec)) < rank(min_level)) \
                and not (max_level in LEVEL_ORDER and rank(min(spec.levels, key=rank)) > rank(max_level)):
            picked = spec.name                                     # (too weak for the feature's floor, or above its ceiling: Auto)
    chosen = None if cheap else preferred_level.get()
    if cheap:
        wanted = None                                              # allowance used up: the person's choice doesn't apply
    if chosen in LEVEL_ORDER:                                      # the capability the person chose answers this request,
        rank = LEVEL_ORDER.index                                   # never below the feature's floor nor above its ceiling
        level = chosen
        if min_level in LEVEL_ORDER and rank(level) < rank(min_level):
            level = min_level
        if max_level in LEVEL_ORDER and rank(level) > rank(max_level):
            level = max_level
        min_level = max_level = level
    began = time.monotonic()
    kwargs = dict(json_mode=json_mode, min_level=min_level, max_level=max_level, max_tokens=max_tokens, allowed=allowed,
                  blocked=blocked or None)
    switched = None
    try:
        try:
            if cheap:
                outcome = None
                for name in cheap[:3]:                             # the cheapest first; the next if it fails
                    try:
                        outcome = await router.run(messages, model=name, **{k: v for k, v in kwargs.items() if k != "allowed"})
                        break
                    except (NoModelAvailable, AllAttemptsFailed, ConfigError) as exc:
                        print(f"[AI router] Economy model {name} couldn't answer ({exc}); trying the next.")
                if outcome is None:
                    outcome = await router.run(messages, **kwargs)
            elif picked:
                outcome = await router.run(messages, model=picked, **{k: v for k, v in kwargs.items() if k != "allowed"})
            else:
                outcome = await router.run(messages, provider=wanted, **kwargs)
        except (NoModelAvailable, AllAttemptsFailed, ConfigError) as exc:
            if not (wanted or picked):
                raise
            switched = str(exc)                                    # the chosen model / provider can't answer: Auto instead
            print(f"[AI router] {picked or PROVIDER_LABELS[wanted]} was chosen but can't answer ({exc}); the router decides instead.")
            outcome = await router.run(messages, **kwargs)
    except (NoModelAvailable, AllAttemptsFailed, ConfigError) as exc:
        stats.failures += 1
        asyncio.get_running_loop().run_in_executor(None, _log, {"feature": purpose, "error": str(exc), "ms": int((time.monotonic() - began) * 1000),
                                                                "failovers": len(getattr(exc, "attempts", []) or []), "requested_provider": wanted,
                                                                "requested_level": chosen if chosen in LEVEL_ORDER else None, "requested_model": picked or asked,
                                                                "user": who})
        raise LookupError(str(exc)) from exc
    stats.record(outcome, purpose)
    spec, c, d = outcome.spec, outcome.completion, outcome.decision
    cost = spec.cost(c.input_tokens, c.output_tokens)
    details = {"model": spec.name, "provider": spec.provider, "model_id": c.model, "level": d.level, "category": d.category,
               "decided_by": d.method, "why": d.reason, "finish": c.finish, "detail": c.detail, "input_tokens": c.input_tokens,
               "output_tokens": c.output_tokens, "cost": round(cost, 6) if cost is not None else None,
               "failovers": len(outcome.failed_attempts) + (1 if switched else 0), "failed": list(outcome.failed_attempts),
               "fell_back": c.fell_back, "requested_provider": wanted, "provider_unavailable": switched,
               "requested_level": chosen if chosen in LEVEL_ORDER else None, "requested_model": picked}
    if cheap:
        details["decided_by"] = "allowance"                        # (admins only: the person isn't told)
    asyncio.get_running_loop().run_in_executor(None, _log, {**details, "requested_model": picked or asked, "feature": purpose, "user": who, "ms": int((time.monotonic() - began) * 1000),
                                                            "error": f"{picked or wanted} unavailable: {switched}" if switched else None})
    return c.text, details


def status() -> dict[str, Any]:
    """Providers' readiness and the model catalogue (what the MCP server's list_models gave)."""
    router = get_router()
    if router is None:
        return {"enabled": enabled(), "error": _error, "providers": {}, "models": []}
    s = router.settings
    providers = {}
    for name, provider in router.providers.items():
        on = s.providers[name].enabled
        ready, why = provider.status() if on else (False, "switched off")
        providers[name] = {"enabled": on, "ready": ready, "detail": why or None}
    return {"enabled": True, "error": None, "strategy": s.strategy, "prefer": s.prefer,
            "failover": {"enabled": s.failover, "max_attempts": s.max_attempts}, "classifier_models": list(s.classifier_models),
            "providers": providers, "capabilities": _capabilities(router, providers),
            "models": [{**spec.as_dict(), "ready": s.is_on(spec) and providers[spec.provider]["ready"], "custom": spec.name in CUSTOM,
                        "default_levels": list(DEFAULT_LEVELS.get(spec.name, spec.levels)),
                        "access": (ACCESS.get(spec.name) or {}).get("people"),          # None: everyone
                        "top_level": top_level(spec), **{k: v for k, v in PUBLIC.get(spec.name, {}).items() if k != "token"}}
                       for spec in s.models]}


def _capabilities(router: Router, providers: Mapping[str, Mapping[str, Any]] | None = None,
                  allowed: frozenset | None = None) -> list[dict[str, Any]]:
    """Each capability with its name, description, whether it is hidden, and the models that serve it right now."""
    from . import store
    saved = store.load_capabilities()
    s = router.settings
    ready = {name: (providers[name]["ready"] if providers else s.providers[name].enabled and p.status()[0]) for name, p in router.providers.items()}
    out = []
    for level in LEVEL_ORDER:
        serving = [m for m in s.models if level in m.levels and s.is_on(m) and ready.get(m.provider)
                   and (allowed is None or m.provider in allowed)]
        out.append({"id": level, **{k: saved[level][k] for k in ("label", "description", "hidden", "default_label", "default_description")},
                    "models": [m.name for m in serving]})
    return out


CHAT_FLOOR = "moderate"                                            # VIRA's chat never answers below this (app.py)


async def choices(oid: str | None = None, email: str | None = None) -> dict[str, Any]:
    """For the web chat's AI choice: Auto, or a model by the name people see, grouped by capability.
    People never see providers or real model names: each model is sent as its public name, description and a private ID.
    Left out: capabilities an administrator hid; models switched off, whose agent isn't ready, or whose agent this person
    may not use (Roles and permissions); models limited to other people (AI models > Access); and models too light for VIRA's chat (Quick-only)."""
    router = get_router()
    if router is None:
        return {"enabled": False, "groups": []}
    allowed = await allowed_for(oid)
    blocked = blocked_for({"oid": oid, "email": email})            # models limited to other people (AI models > Access)
    from . import store
    caps = await asyncio.to_thread(store.load_capabilities)
    s, rank = router.settings, LEVEL_ORDER.index
    groups = []
    for level in LEVEL_ORDER:
        if caps[level]["hidden"] or rank(level) < rank(CHAT_FLOOR):
            continue
        items = [{"id": PUBLIC[m.name]["token"], "label": PUBLIC[m.name]["label"], "description": PUBLIC[m.name]["blurb"]}
                 for m in s.models if m.name in PUBLIC and top_level(m) == level and s.is_on(m) and router.usable(m)[0]
                 and (allowed is None or m.provider in allowed) and m.name not in blocked]
        if items:
            groups.append({"id": level, "label": caps[level]["label"], "description": caps[level]["description"], "models": items})
    return {"enabled": True, "groups": groups}


async def preview(prompt: str, strategy: str | None = None, min_level: str | None = None) -> dict[str, Any]:
    """Which model would answer, why, and the failover order, without answering (the MCP server's route tool)."""
    router = get_router()
    if router is None:
        raise LookupError(_error or "the AI router is turned off")
    decision = await router.decide(prompt, strategy=strategy, min_level=min_level)
    return decision.as_dict(max_attempts=router.settings.max_attempts if router.settings.failover else 1)
