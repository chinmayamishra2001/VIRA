import aiohttp
import base64
import json
import os
from config import API_KEY, DOMAIN, logger


async def get_graph_token() -> str:
    tenant_id = os.getenv("MICROSOFT_APP_TENANT_ID") or "common"
    client_id = os.getenv("MICROSOFT_APP_ID")
    client_secret = os.getenv("MICROSOFT_APP_PASSWORD")
    if not client_id or not client_secret:
        print("[Graph API] Missing Microsoft credentials (ID or secret).")
        return None
        
    url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    payload = {
        "client_id": client_id,
        "scope": "https://graph.microsoft.com/.default",
        "client_secret": client_secret,
        "grant_type": "client_credentials"
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    try:
        from net_tls import tls_context   # see net_tls.py (company network certificate)
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context())) as session:
            async with session.post(url, data=payload, headers=headers, timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("access_token")
                else:
                    err_txt = await resp.text()
                    print(f"[Graph API Token Error] Status: {resp.status}, Details: {err_txt}")
    except Exception as e:
        print(f"[Graph API Token Exception] {str(e)}")
    return None

async def freshservice_request(method: str, path: str, json_data: dict = None) -> dict:
    import time
    if not API_KEY or not DOMAIN:
        logger.error("Fresh Service API key or domain is not configured in .env")
        return {"error": "Fresh Service API key or domain is not configured in .env"}
        
    auth_str = f"{API_KEY}:X"
    encoded_auth = base64.b64encode(auth_str.encode()).decode()
    headers = {
        "Authorization": f"Basic {encoded_auth}",
        "Content-Type": "application/json"
    }
    url = f"https://{DOMAIN}/api/v2/{path}"
    print(f"[Freshservice Request] {method} {url} | payload={json.dumps(json_data)}")
    
    start_time = time.time()
    api_path = path.split('?')[0]
    api_endpoint = f"Freshservice: {method} {api_path}"
    
    try:
        async with aiohttp.ClientSession() as session:
            async with session.request(method, url, json=json_data, headers=headers, timeout=30) as resp:
                latency = int((time.time() - start_time) * 1000)
                print(f"[Freshservice Response] Status: {resp.status}")
                
                if resp.status in [200, 201]:
                    res_json = await resp.json()
                    print(f"[Freshservice Response] Data: {json.dumps(res_json)}")
                    logger.info(
                        f"Freshservice API call succeeded: {api_endpoint}", 
                        extra={"api_endpoint": api_endpoint, "response_time_ms": latency, "status": "Success"}
                    )
                    return res_json
                elif resp.status == 204:
                    logger.info(
                        f"Freshservice API call succeeded: {api_endpoint}", 
                        extra={"api_endpoint": api_endpoint, "response_time_ms": latency, "status": "Success"}
                    )
                    return {"status": "Success", "message": f"Successfully completed {method} action."}
                else:
                    text = await resp.text()
                    print(f"[Freshservice Response] Error details: {text}")
                    logger.error(
                        f"Freshservice API call failed with HTTP {resp.status}: {api_endpoint} | {text[:2000]}",
                        extra={"api_endpoint": api_endpoint, "response_time_ms": latency, "status": f"HTTP {resp.status}"}
                    )
                    return {"error": f"HTTP {resp.status}", "details": text}
    except Exception as e:
        latency = int((time.time() - start_time) * 1000)
        print(f"[Freshservice Request Exception] {str(e)}")
        logger.error(
            f"Freshservice API call exception: {api_endpoint} | Error: {str(e)}", 
            exc_info=True,
            extra={"api_endpoint": api_endpoint, "response_time_ms": latency, "status": "Exception"}
        )
        return {"error": f"Exception connecting to Fresh Service: {str(e)}"}

async def find_people_by_name(query: str, limit: int = 10) -> list:
    """Every active directory user whose name or email starts with `query`, with details that tell them apart.
    Returns None if the lookup itself failed (as opposed to [] for no match)."""
    if not query:
        return []
    token = await get_graph_token()
    if not token:
        return None
    import re as _re
    import urllib.parse
    select = "&$select=displayName,mail,userPrincipalName,jobTitle,department,officeLocation,accountEnabled"
    q = query.replace("'", "''").strip()
    # 1) Name or email that starts with the text, e.g. "adesina.olajide" or "Abdullahi Abdulazeez".
    flt = urllib.parse.quote(f"startswith(displayName,'{q}') or startswith(mail,'{q}') or startswith(userPrincipalName,'{q}')")
    urls = [f"https://graph.microsoft.com/v1.0/users?$filter={flt}&$top={limit}{select}"]
    # 2) Every word of the name, in any order, middle names allowed: "Adesina Olajide" also finds
    #    "Adesina Taiwo Olajide" and "Olajide Adesina".
    words = [w for w in _re.split(r"[\s.]+", query) if _re.fullmatch(r"[\w'-]{2,}", w)]
    if len(words) >= 2:
        search = urllib.parse.quote(" AND ".join(f'"displayName:{w}"' for w in words))
        urls.append(f"https://graph.microsoft.com/v1.0/users?$search={search}&$count=true&$top={limit}{select}")
    headers = {"Authorization": f"Bearer {token}", "ConsistencyLevel": "eventual"}
    users = []
    try:
        async with aiohttp.ClientSession() as session:
            for url in urls:
                async with session.get(url, headers=headers, timeout=10) as resp:
                    if resp.status != 200:
                        print(f"[find_people_by_name] Graph returned {resp.status}: {await resp.text()}")
                        return None
                    users += (await resp.json()).get("value", [])
    except Exception as e:
        print(f"[find_people_by_name Exception] {e}")
        return None
    people, seen = [], set()
    for u in users:
        email = (u.get("mail") or u.get("userPrincipalName") or "").strip()
        if not email or u.get("accountEnabled") is False or email.lower() in seen:
            continue
        seen.add(email.lower())
        people.append({"name": u.get("displayName") or "", "email": email, "job_title": u.get("jobTitle") or "",
                       "department": u.get("department") or "", "office": u.get("officeLocation") or ""})
    # An exact email address or email prefix ("adesina.olajide") names one person: no need to ask.
    exact = [p for p in people if p["email"].lower() == q.lower() or p["email"].lower().split("@")[0] == q.lower()]
    return exact if len(exact) == 1 else people


async def resolve_name_to_email(query: str) -> str:
    if not query:
        return None
    token = await get_graph_token()
    if not token:
        return None
    try:
        import urllib.parse
        escaped_query = query.replace("'", "''").strip()
        encoded_filter = urllib.parse.quote(f"startswith(displayName,'{escaped_query}') or startswith(mail,'{escaped_query}') or startswith(userPrincipalName,'{escaped_query}')")
        url = f"https://graph.microsoft.com/v1.0/users?$filter={encoded_filter}&$select=displayName,mail,userPrincipalName&$top=1"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=10) as resp:
                if resp.status == 200:
                    res_data = await resp.json()
                    users = res_data.get("value", [])
                    if users:
                        return users[0].get("mail") or users[0].get("userPrincipalName")
    except Exception as e:
        print(f"[resolve_name_to_email Exception] {str(e)}")
    return None
