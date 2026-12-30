"""AI providers set up by administrators in Configuration > AI models (dbo.AIProviderSettings).

Per provider: on or off in VIRA (overrides router.toml), its API key (encrypted with Fernet, the key derived from VIRA's
web signing key, like plugin keys; never sent to the browser), and options (Bedrock region and access key ID, an
OpenAI-compatible base URL). A key saved here is used instead of the one in .env. Who may use each provider is set in
Roles and permissions (modules ai_anthropic, ai_openai, ai_gemini, ai_bedrock).
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

PROVIDERS = ("anthropic", "openai", "gemini", "bedrock")
OPTION_KEYS = {"openai": ("base_url",), "bedrock": ("region", "access_key_id"), "anthropic": (), "gemini": ()}
_ready = False


def _fernet():
    import web_auth
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"vira-ai-providers|" + web_auth.SIGNING_KEY).digest()))


def _ensure() -> None:
    global _ready
    if _ready:
        return
    import access_module as A
    A._db("""IF OBJECT_ID('dbo.AIProviderSettings', 'U') IS NULL
    CREATE TABLE dbo.AIProviderSettings (
        Provider NVARCHAR(12) NOT NULL PRIMARY KEY,
        Enabled BIT NULL,                          -- NULL: as in router.toml
        SecretEnc NVARCHAR(MAX) NULL,              -- the API key (Bedrock: the secret access key), encrypted
        SecretHint NVARCHAR(8) NULL,               -- its last 4 characters, to tell keys apart
        Options NVARCHAR(MAX) NULL,                -- JSON: region, access_key_id, base_url
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedAt DATETIME NOT NULL CONSTRAINT DF_AIProviderSettings_At DEFAULT GETDATE())""")
    _ready = True


def load() -> dict[str, dict[str, Any]]:
    """{provider: {enabled, secret, hint, options}} with secrets decrypted (server side only)."""
    import access_module as A
    _ensure()
    out = {}
    for r in A._db("SELECT Provider, Enabled, SecretEnc, SecretHint, Options FROM dbo.AIProviderSettings", fetch=True):
        secret = None
        if r["SecretEnc"]:
            try:
                secret = _fernet().decrypt(r["SecretEnc"].encode()).decode()
            except Exception:
                print(f"[AI router] The saved {r['Provider']} key can't be decrypted (was VIRA_WEB_SECRET changed?). Save it again.")
        try:
            options = json.loads(r["Options"] or "{}")
        except ValueError:
            options = {}
        out[r["Provider"]] = {"enabled": None if r["Enabled"] is None else bool(r["Enabled"]), "secret": secret,
                              "hint": r["SecretHint"], "options": options}
    return out


def save(provider: str, actor: str, *, enabled: bool | None = None, secret: str | None = None, clear_secret: bool = False,
         options: dict | None = None) -> None:
    """Change what was given; leave the rest. Recorded in the change history (never the key itself)."""
    import access_module as A
    if provider not in PROVIDERS:
        raise ValueError("unknown provider")
    _ensure()
    current = load().get(provider) or {"enabled": None, "options": {}}
    if not A._db("SELECT 1 AS x FROM dbo.AIProviderSettings WHERE Provider = ?", (provider,), fetch=True):
        A._db("INSERT INTO dbo.AIProviderSettings (Provider, UpdatedBy) VALUES (?, ?)", (provider, actor))
    changes = []
    if enabled is not None:
        A._db("UPDATE dbo.AIProviderSettings SET Enabled = ? WHERE Provider = ?", (bool(enabled), provider))
        changes.append("switched on" if enabled else "switched off")
    if secret:
        A._db("UPDATE dbo.AIProviderSettings SET SecretEnc = ?, SecretHint = ? WHERE Provider = ?",
              (_fernet().encrypt(secret.encode()).decode(), secret[-4:], provider))
        changes.append("key saved")
    elif clear_secret:
        A._db("UPDATE dbo.AIProviderSettings SET SecretEnc = NULL, SecretHint = NULL WHERE Provider = ?", (provider,))
        changes.append("key removed")
    if options is not None:
        merged = {**(current.get("options") or {})}
        for k in OPTION_KEYS[provider]:
            if k in options:
                value = str(options.get(k) or "").strip()[:300]
                if value:
                    merged[k] = value
                else:
                    merged.pop(k, None)
        A._db("UPDATE dbo.AIProviderSettings SET Options = ? WHERE Provider = ?", (json.dumps(merged), provider))
        changes.append("settings changed")
    A._db("UPDATE dbo.AIProviderSettings SET UpdatedBy = ?, UpdatedAt = GETDATE() WHERE Provider = ?", (actor, provider))
    if changes:
        A._audit(actor, "ai.provider", f"{provider}: {', '.join(changes)}")


# ---------------------------------------------------------------- models (dbo.AIModelSettings)
# A row per model an administrator changed: a router.toml model switched on or off (Custom = 0), or a model they added
# (Custom = 1, its settings in Spec as JSON). Models added here join the catalogue next to router.toml's.

EFFORTS = {"anthropic": ("low", "medium", "high", "xhigh", "max"), "openai": ("none", "minimal", "low", "medium", "high", "xhigh"),
           "gemini": ("minimal", "low", "medium", "high"), "bedrock": ()}
_models_ready = False


def _ensure_models() -> None:
    global _models_ready
    if _models_ready:
        return
    import access_module as A
    A._db("""IF OBJECT_ID('dbo.AIModelSettings', 'U') IS NULL
    CREATE TABLE dbo.AIModelSettings (
        Name NVARCHAR(60) NOT NULL PRIMARY KEY,    -- the model's name in VIRA (router.toml's name for its own models)
        Enabled BIT NULL,                          -- NULL: as in router.toml
        Custom BIT NOT NULL CONSTRAINT DF_AIModelSettings_Custom DEFAULT 0,   -- 1: added in Configuration > AI models
        Spec NVARCHAR(MAX) NULL,                   -- JSON for added models: provider, model, levels, prices ...
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedAt DATETIME NOT NULL CONSTRAINT DF_AIModelSettings_At DEFAULT GETDATE())
    IF COL_LENGTH('dbo.AIModelSettings', 'Label') IS NULL
        ALTER TABLE dbo.AIModelSettings ADD Label NVARCHAR(40) NULL, Blurb NVARCHAR(160) NULL;   -- the name and description people see
    IF COL_LENGTH('dbo.AIModelSettings', 'Levels') IS NULL
        ALTER TABLE dbo.AIModelSettings ADD Levels NVARCHAR(100) NULL;   -- the administrator's categories (JSON list); NULL: the default
    IF COL_LENGTH('dbo.AIModelSettings', 'Access') IS NULL
        ALTER TABLE dbo.AIModelSettings ADD Access NVARCHAR(MAX) NULL;   -- who may use it (JSON list of {oid, email, name}); NULL: everyone""")
    _models_ready = True


def load_models() -> dict[str, dict[str, Any]]:
    """{name: {enabled, custom, spec}}."""
    import access_module as A
    _ensure_models()
    out = {}
    from .config import LEVELS
    for r in A._db("SELECT Name, Enabled, Custom, Spec, Label, Blurb, Levels, Access FROM dbo.AIModelSettings", fetch=True):
        try:
            spec = json.loads(r["Spec"]) if r["Spec"] else None
        except ValueError:
            spec = None
        try:
            levels = [lv for lv in LEVELS if lv in json.loads(r["Levels"])] if r["Levels"] else None
        except (ValueError, TypeError):
            levels = None
        try:
            access = [p for p in json.loads(r["Access"]) if isinstance(p, dict) and p.get("oid")] if r["Access"] else None
        except (ValueError, TypeError):
            access = None                                          # unreadable: everyone (as before it was set)
        out[r["Name"]] = {"enabled": None if r["Enabled"] is None else bool(r["Enabled"]), "custom": bool(r["Custom"]), "spec": spec,
                          "label": r["Label"], "blurb": r["Blurb"], "levels": levels or None,
                          "access": access}
    return out


def clean_model(body: dict, builtin_names: set[str], editing: str | None = None) -> dict:
    """Check what an administrator typed for a new (or edited) model; returns router.toml-style settings or raises ValueError."""
    import re
    from .config import CATEGORIES, LEVELS
    name = str(body.get("name") or editing or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,59}", name):
        raise ValueError("Give the model a short name: letters, numbers, dots, dashes (e.g. gpt-mini).")
    if editing is None and name in builtin_names:
        raise ValueError(f"'{name}' is already in the catalogue. Choose another name.")
    provider = str(body.get("provider") or "")
    if provider not in PROVIDERS:
        raise ValueError("Choose the provider.")
    model = str(body.get("model") or "").strip()
    if not model or len(model) > 120 or any(c.isspace() for c in model):
        raise ValueError("Enter the provider's model ID, exactly as the provider writes it (no spaces).")
    levels = [lv for lv in LEVELS if lv in (body.get("levels") or [])]
    if not levels:
        raise ValueError("Choose at least one level the model should answer.")
    good_at = [c for c in CATEGORIES if c in (body.get("good_at") or [])]
    effort = str(body.get("effort") or "").strip() or None
    if effort and effort not in EFFORTS[provider]:
        raise ValueError(f"{provider} effort must be one of: {', '.join(EFFORTS[provider]) or 'none (leave it empty)'}.")

    def number(key, default, low, high, kind=int):
        raw = body.get(key)
        if raw in (None, ""):
            return default
        try:
            value = kind(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key.replace('_', ' ').capitalize()} must be a number.") from None
        if not low <= value <= high:
            raise ValueError(f"{key.replace('_', ' ').capitalize()} must be between {low:,} and {high:,}.")
        return value

    spec = {"name": name, "provider": provider, "model": model, "levels": levels, "good_at": good_at,
            "max_tokens": number("max_tokens", 16000, 256, 200000), "context_window": number("context_window", 128000, 4000, 10000000),
            "description": str(body.get("description") or "").strip()[:300]}
    if effort:
        spec["effort"] = effort
    price_in, price_out = number("price_input", None, 0, 1000, float), number("price_output", None, 0, 1000, float)
    if (price_in is None) != (price_out is None):
        raise ValueError("Enter both prices (input and output), or neither.")
    if price_in is not None:
        spec["prices"] = {"input": price_in, "output": price_out}
    return spec


def save_model(name: str, actor: str, *, enabled: bool | None = None, spec: dict | None = None,
               label: str | None = None, blurb: str | None = None, levels: list[str] | None = None, reset_levels: bool = False,
               access: list[dict] | None = None, access_everyone: bool = False) -> None:
    """Switch a model on or off, add / change a model an administrator added, or set the name and description people
    see for it (an empty value goes back to VIRA's default)."""
    import access_module as A
    _ensure_models()
    row = A._db("SELECT Custom FROM dbo.AIModelSettings WHERE Name = ?", (name,), fetch=True)
    if not row:
        A._db("INSERT INTO dbo.AIModelSettings (Name, Custom, UpdatedBy) VALUES (?, ?, ?)", (name, 1 if spec else 0, actor))
    changes = []
    if spec is not None:
        A._db("UPDATE dbo.AIModelSettings SET Spec = ?, Custom = 1 WHERE Name = ?", (json.dumps(spec), name))
        changes.append("added" if not row else "changed")
    if enabled is not None:
        A._db("UPDATE dbo.AIModelSettings SET Enabled = ? WHERE Name = ?", (bool(enabled), name))
        changes.append("switched on" if enabled else "switched off")
    if label is not None:
        A._db("UPDATE dbo.AIModelSettings SET Label = ? WHERE Name = ?", (label.strip()[:40] or None, name))
        changes.append(f"shown to people as {label.strip()[:40] or 'the default name'}")
    if blurb is not None:
        A._db("UPDATE dbo.AIModelSettings SET Blurb = ? WHERE Name = ?", (blurb.strip()[:160] or None, name))
        changes.append("description for people changed")
    if levels:
        A._db("UPDATE dbo.AIModelSettings SET Levels = ? WHERE Name = ?", (json.dumps(list(levels)), name))
        changes.append(f"categories set to {', '.join(levels)}")
    elif reset_levels:
        A._db("UPDATE dbo.AIModelSettings SET Levels = NULL WHERE Name = ?", (name,))
        changes.append("categories back to the default")
    if access:
        people = [{"oid": p["oid"], "email": p.get("email") or None, "name": p.get("name") or None} for p in access]
        A._db("UPDATE dbo.AIModelSettings SET Access = ? WHERE Name = ?", (json.dumps(people), name))
        changes.append("only for " + ", ".join(p["email"] or p["name"] or p["oid"] for p in people[:10])
                       + (f" and {len(people) - 10} more" if len(people) > 10 else ""))
    elif access_everyone:
        A._db("UPDATE dbo.AIModelSettings SET Access = NULL WHERE Name = ?", (name,))
        changes.append("open to everyone")
    A._db("UPDATE dbo.AIModelSettings SET UpdatedBy = ?, UpdatedAt = GETDATE() WHERE Name = ?", (actor, name))
    if changes:
        A._audit(actor, "ai.model", f"{name}: {', '.join(changes)}")


def delete_model(name: str, actor: str) -> bool:
    """Remove a model an administrator added (router.toml's own models can only be switched off)."""
    import access_module as A
    _ensure_models()
    if not A._db("SELECT 1 AS x FROM dbo.AIModelSettings WHERE Name = ? AND Custom = 1", (name,), fetch=True):
        return False
    A._db("DELETE FROM dbo.AIModelSettings WHERE Name = ?", (name,))
    A._audit(actor, "ai.model", f"{name}: removed")
    return True


# ---------------------------------------------------------------- capabilities (dbo.AICapabilitySettings)
# What people choose in the web chat instead of a provider or a model: one capability per router level. Administrators
# can rename each, change its description, or hide it. Which models serve a capability comes from the models' levels.

CAPABILITIES = {
    "simple":   {"label": "Quick",    "description": "Fast answers to everyday questions"},
    "moderate": {"label": "Balanced", "description": "Writing, summaries and analysis"},
    "complex":  {"label": "Advanced", "description": "Multi-step reasoning and harder problems"},
    "expert":   {"label": "Expert",   "description": "The hardest problems, where quality matters most"},
}
_caps_ready = False


def _ensure_caps() -> None:
    global _caps_ready
    if _caps_ready:
        return
    import access_module as A
    A._db("""IF OBJECT_ID('dbo.AICapabilitySettings', 'U') IS NULL
    CREATE TABLE dbo.AICapabilitySettings (
        Level NVARCHAR(12) NOT NULL PRIMARY KEY,   -- simple | moderate | complex | expert
        Label NVARCHAR(40) NULL,                   -- NULL: the default name (Quick, Balanced, Advanced, Expert)
        Description NVARCHAR(160) NULL,
        Hidden BIT NOT NULL CONSTRAINT DF_AICapabilitySettings_Hidden DEFAULT 0,
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedAt DATETIME NOT NULL CONSTRAINT DF_AICapabilitySettings_At DEFAULT GETDATE())""")
    _caps_ready = True


def load_capabilities() -> dict[str, dict[str, Any]]:
    """{level: {label, description, hidden, custom}} for every level, defaults filled in."""
    out = {lv: {**d, "hidden": False, "default_label": d["label"], "default_description": d["description"]} for lv, d in CAPABILITIES.items()}
    try:
        import access_module as A
        _ensure_caps()
        rows = A._db("SELECT Level, Label, Description, Hidden FROM dbo.AICapabilitySettings", fetch=True)
    except Exception as exc:
        print(f"[AI router] Couldn't read the capability settings: {exc}")
        rows = []
    for r in rows:
        if r["Level"] in out:
            out[r["Level"]].update({"label": r["Label"] or out[r["Level"]]["label"],
                                    "description": r["Description"] or out[r["Level"]]["description"], "hidden": bool(r["Hidden"])})
    return out


def save_capability(level: str, actor: str, *, label: str | None = None, description: str | None = None, hidden: bool | None = None) -> None:
    """Rename a capability, change its description or hide it. An empty label or description goes back to the default."""
    import access_module as A
    if level not in CAPABILITIES:
        raise ValueError("unknown capability")
    _ensure_caps()
    if not A._db("SELECT 1 AS x FROM dbo.AICapabilitySettings WHERE Level = ?", (level,), fetch=True):
        A._db("INSERT INTO dbo.AICapabilitySettings (Level, UpdatedBy) VALUES (?, ?)", (level, actor))
    changes = []
    if label is not None:
        A._db("UPDATE dbo.AICapabilitySettings SET Label = ? WHERE Level = ?", (label.strip()[:40] or None, level))
        changes.append(f"named {label.strip()[:40] or CAPABILITIES[level]['label']}")
    if description is not None:
        A._db("UPDATE dbo.AICapabilitySettings SET Description = ? WHERE Level = ?", (description.strip()[:160] or None, level))
        changes.append("description changed")
    if hidden is not None:
        A._db("UPDATE dbo.AICapabilitySettings SET Hidden = ? WHERE Level = ?", (bool(hidden), level))
        changes.append("hidden from people" if hidden else "shown to people")
    A._db("UPDATE dbo.AICapabilitySettings SET UpdatedBy = ?, UpdatedAt = GETDATE() WHERE Level = ?", (actor, level))
    if changes:
        A._audit(actor, "ai.capability", f"{level}: {', '.join(changes)}")
