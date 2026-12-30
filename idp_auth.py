"""Signing in to the Vira IDP as the person who asked, instead of with one shared IDP_TOKEN.

VIRA makes the pass itself: IDP_JWT_SECRET (the IDP's own JWT_SECRET, with the IDP owner's written agreement)
  Exactly what the IDP's own Microsoft sign-in does after Microsoft (its /api/auth/sso/callback), done by VIRA: VIRA already
  signed the person in with Microsoft, so it looks their email up in Microsoft's directory (mail, else userPrincipalName,
  as the IDP does) and signs a short IDP pass (IDP_JWT_MINUTES, 15 by default) with the same key, claims and algorithm
  (HS256, typ access, iss vira-idp, aud vira-idp-api). Only for the person the request is for; never stored; every pass
  made is written to the access audit. The IDP still decides: it lets in only people on its user list, with the role it
  has for them (never one from the pass). Changing JWT_SECRET on the IDP stops every pass at once, VIRA's included.
  Nobody connects or pastes anything. Nothing changes on the IDP.

Settings (.env or the server's settings)
  IDP_JWT_SECRET_ARN    the AWS Secrets Manager secret holding the IDP's JWT_SECRET (an ARN or name; not secret itself).
                        On the server: the IDP's own secret (omniparse-idp/app for TEST), set by Terraform; the key
                        is never copied anywhere. VIRA reads it with its own AWS role (the ECS task role; the usual AWS
                        sign-in on a laptop) in the background at start-up, keeps it in memory only,
                        and reads it again every 6 hours, or sooner if the IDP refuses a pass (the key was changed).
                        Nothing is written to disk. Until the key is there, VIRA keeps the shared IDP_TOKEN.
  IDP_JWT_SECRET_FIELD  the field in that secret's JSON (default JWT_SECRET, the IDP's own name).
  IDP_JWT_SECRET        the key itself, instead of the ARN (at least 32 characters). Not recommended: it puts the key
                        in a settings file. Neither set: VIRA uses the one shared IDP_TOKEN as before (idp_client.py).
  IDP_JWT_MINUTES       how long each pass VIRA makes lasts (default 15, 5 to 60).
"""
import asyncio
import hashlib
import hmac
import json
import secrets
import threading
import time

import aiohttp

import web_auth

ISSUER, AUDIENCE = "vira-idp", "vira-idp-api"      # the IDP's TOKEN_ISSUER and ACCESS_AUDIENCE (backend/app/security.py)
GRAPH = "https://graph.microsoft.com/v1.0"
_tokens = {}                                         # person (oid) -> (IDP pass, use until)
_emails = {}                                         # person (oid) -> (email from Microsoft's directory, until)
_locks = {}
_aws = {"value": "", "until": 0.0, "retry_at": 0.0, "read_at": 0.0}   # the key from Secrets Manager, in memory only
_aws_lock = threading.Lock()
_fetching = threading.Event()
AWS_REFRESH = 6 * 3600                               # read the secret again after this long (the key may be rotated)
AWS_RETRY = 60                                       # after a failed read, wait this long before trying again


def _secret_id() -> str:
    import idp_client
    return idp_client._setting("IDP_JWT_SECRET_ARN").strip()


def _from_aws() -> str:
    """The IDP's JWT_SECRET from AWS Secrets Manager, kept in memory (never logged, never written)."""
    import idp_client
    sid = _secret_id()
    if not sid:
        return ""
    with _aws_lock:
        now = time.time()
        if _aws["value"] and now < _aws["until"]:
            return _aws["value"]
        if now < _aws["retry_at"]:
            return _aws["value"]
        try:
            import boto3
            region = (sid.split(":")[3] if sid.startswith("arn:") and sid.count(":") >= 6 else
                      idp_client._setting("AWS_REGION") or idp_client._setting("AWS_DEFAULT_REGION") or "eu-west-1")
            raw = boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=sid).get("SecretString") or ""
            field = idp_client._setting("IDP_JWT_SECRET_FIELD").strip() or "JWT_SECRET"
            try:
                data = json.loads(raw)
                value = data.get(field) if isinstance(data, dict) else None
            except ValueError:
                value = raw                                  # a plain-text secret holding only the key
            value = str(value or "").strip()
            if len(value) < 32:
                print(f"[IDP sign-in] The AWS secret has no usable {field} (missing, or under 32 characters).")
                _aws["retry_at"] = now + AWS_RETRY
                return _aws["value"]
            if _aws["value"] and value != _aws["value"]:
                _tokens.clear()                              # passes made with the old key are useless
            _aws.update(value=value, until=now + AWS_REFRESH, retry_at=0.0, read_at=now)
            print("[IDP sign-in] Read the IDP key from AWS Secrets Manager.")
        except Exception as ex:
            code = getattr(ex, "response", {}).get("Error", {}).get("Code") if hasattr(ex, "response") else None
            print(f"[IDP sign-in] Couldn't read the IDP key from AWS Secrets Manager: {code or type(ex).__name__}")
            _aws["retry_at"] = now + AWS_RETRY
        return _aws["value"]


def forget_key() -> None:
    """The IDP refused a pass: read the key again (it may have been changed), at most every 5 minutes."""
    with _aws_lock:
        if _aws["value"] and time.time() - _aws["read_at"] > 300:
            _aws["until"] = 0.0
            _tokens.clear()


def _secret() -> str:
    import idp_client
    secret = idp_client._setting("IDP_JWT_SECRET").strip()
    if secret and len(secret) < 32:
        print("[IDP sign-in] IDP_JWT_SECRET is too short to be the IDP's key; ignored.")
        secret = ""
    return secret or _from_aws()


def prefetch() -> None:
    """Start reading the key from AWS in the background (at start-up, and when it isn't loaded yet); never blocks."""
    if _secret_id() and not _aws["value"] and time.time() >= _aws["retry_at"] and not _fetching.is_set():
        _fetching.set()

        def run():
            try:
                _from_aws()
            finally:
                _fetching.clear()
        threading.Thread(target=run, name="idp-key", daemon=True).start()


def jwt_mode() -> bool:
    """Each person signs in as themselves once VIRA has the key: from settings, or read from AWS (until then, the
    shared IDP_TOKEN). Never waits for AWS."""
    import idp_client
    if len(idp_client._setting("IDP_JWT_SECRET").strip()) >= 32:
        return True
    if not _secret_id():
        return False
    if not _aws["value"]:
        prefetch()
    return bool(_aws["value"])


def per_person() -> bool:
    """Each person uses the IDP as themselves (else: VIRA's one shared IDP_TOKEN)."""
    return jwt_mode()


def _minutes() -> int:
    import idp_client
    try:
        return max(5, min(int(idp_client._setting("IDP_JWT_MINUTES") or 15), 60))
    except ValueError:
        return 15


async def _email(oid: str) -> str:
    """The person's email as Microsoft's directory has it (as the IDP's own sign-in reads it). Raises idp_client.IdpError."""
    import clients
    import idp_client
    saved = _emails.get(oid)
    if saved and saved[1] > time.time():
        return saved[0]
    token = await clients.get_graph_token()
    if not token:
        raise idp_client.IdpError("VIRA couldn't reach Microsoft to sign you in to the IDP. Please try again in a moment.", 503)
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=web_auth._tls()), timeout=aiohttp.ClientTimeout(total=15)) as http:
            async with http.get(f"{GRAPH}/users/{oid}",
                                params={"$select": "mail,userPrincipalName,accountEnabled"},
                                headers={"Authorization": f"Bearer {token}"}) as resp:
                status, data = resp.status, await resp.json(content_type=None)
    except Exception as ex:
        print(f"[IDP sign-in] Microsoft's directory couldn't be read: {type(ex).__name__}: {ex}")
        raise idp_client.IdpError("VIRA couldn't reach Microsoft to sign you in to the IDP. Please try again in a moment.", 503)
    if status != 200 or not isinstance(data, dict):
        print(f"[IDP sign-in] Microsoft's directory answered HTTP {status} for a person")
        raise idp_client.IdpError("VIRA couldn't find your work account to sign you in to the IDP.", 403)
    if data.get("accountEnabled") is False:
        raise idp_client.IdpError("Your work account is disabled.", 403)
    email = str(data.get("mail") or data.get("userPrincipalName") or "").strip().lower()
    if "@" not in email:
        raise idp_client.IdpError("Your work account has no email address, so the IDP can't know you.", 403)
    _emails[oid] = (email, time.time() + 3600)
    return email


async def _made(oid: str) -> str:
    """A short IDP pass for this person, signed as the IDP signs its own (backend/app/security.py create_access_token)."""
    import jwt
    email = await _email(oid)
    now = int(time.time())
    minutes = _minutes()
    key = hmac.new(_secret().encode("utf-8"), b"vira-idp:access", hashlib.sha256).digest()    # the IDP's purpose_key
    issued = jwt.encode({"typ": "access", "iss": ISSUER, "aud": AUDIENCE, "sub": f"vira:{oid}", "email": email,
                         "iat": now, "exp": now + minutes * 60, "jti": secrets.token_urlsafe(12), "via": "vira"},
                        key, algorithm="HS256")
    _tokens[oid] = (issued, now + minutes * 60 - 60)                  # a minute early, so a call never starts on a dying pass
    print(f"[IDP sign-in] Made an IDP pass for {email} ({minutes} min)")
    try:
        import access_module
        await asyncio.to_thread(access_module._audit, email, "idp.pass", f"VIRA signed {email} in to the IDP for {minutes} minutes")
    except Exception as ex:
        print(f"[IDP sign-in] Couldn't write the audit entry: {type(ex).__name__}: {ex}")
    return issued


async def token(oid: str) -> str:
    """This person's IDP pass, made when needed. Raises idp_client.IdpError."""
    import idp_client
    oid = (oid or "").lower()
    if not oid:
        raise idp_client.IdpError("VIRA can't sign you in to the IDP: it doesn't know who you are.", 401)
    saved = _tokens.get(oid)
    if saved and saved[1] > time.time():
        return saved[0]
    async with _locks.setdefault(oid, asyncio.Lock()):
        saved = _tokens.get(oid)
        if saved and saved[1] > time.time():
            return saved[0]
        if not await asyncio.to_thread(_secret):             # the first read from AWS happens here, off the event loop
            raise idp_client.IdpError("VIRA couldn't load its IDP sign-in key. Please tell your VIRA administrator.", 503)
        return await _made(oid)


