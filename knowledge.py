import aiohttp
import asyncio
import difflib
import json
import os
import re
import urllib.parse
from clients import get_graph_token
from config import AZURE_SEARCH_API_KEY, AZURE_SEARCH_DRILLING_INDEX_NAME, AZURE_SEARCH_INDEX_NAME, AZURE_SEARCH_SEMANTIC_CONFIG, AZURE_SEARCH_SERVICE_ENDPOINT, db_handler
import background
import table_search


def knowledge_index(source: str = None) -> str:
    return AZURE_SEARCH_DRILLING_INDEX_NAME if str(source or "").strip().lower() == "drilling" else AZURE_SEARCH_INDEX_NAME

_SP_GROUP_MAP_FILE = os.getenv("SHAREPOINT_GROUP_MAP_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "sharepoint_group_map.json")

_SP_GROUP_MAP_MAX_AGE = 2 * 3600

_sp_group_map_cache = {"mtime": None, "data": None}

def load_sharepoint_group_map() -> dict:
    import time
    try:
        mtime = os.path.getmtime(_SP_GROUP_MAP_FILE)
        if _sp_group_map_cache["mtime"] != mtime:
            with open(_SP_GROUP_MAP_FILE, encoding="utf-8-sig") as f:
                _sp_group_map_cache.update(mtime=mtime, data=json.load(f))
        data = _sp_group_map_cache["data"] or {}
        if time.time() - float(data.get("generated_at", 0)) > _SP_GROUP_MAP_MAX_AGE:
            print("[Azure Search Security] SharePoint group map is too old; ignoring it")
            return {}
        return data.get("groups") or {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[Azure Search Security] SharePoint group map unreadable: {e}")
        return {}

def sharepoint_login_to_principal(login: str) -> str:
    login = str(login or "").lower()
    m = re.search(r"\|(?:federateddirectoryclaimprovider|tenant)\|([0-9a-f]{8}-[0-9a-f-]{27}(?:_o)?)$", login)
    if m:
        return m.group(1)
    m = re.search(r"\|membership\|([^|]+@[^|]+)$", login)
    return m.group(1) if m else ""

def sharepoint_group_claims(principals: set) -> list:
    claims = []
    for claim, logins in load_sharepoint_group_map().items():
        if any(sharepoint_login_to_principal(login) in principals for login in (logins or []) if login):
            claims.append(claim)
    return claims

async def fetch_user_security_groups(user_email_or_id: str) -> tuple[str, list[str]]:
    if not user_email_or_id:
        return "", []
        
    token = await get_graph_token()
    if not token:
        print("[Azure Search Security] Failed to get Graph API token")
        return "", []
        
    headers = {"Authorization": f"Bearer {token}"}
    user_id = ""
    user_upn = ""
    group_ids = []

    async with aiohttp.ClientSession() as session:
        try:
            encoded_user = urllib.parse.quote(user_email_or_id.strip())
            url_user = f"https://graph.microsoft.com/v1.0/users/{encoded_user}?$select=id,userPrincipalName"
            async with session.get(url_user, headers=headers) as resp:
                if resp.status == 200:
                    u_data = await resp.json()
                    user_id = u_data.get("id", "")
                    user_upn = str(u_data.get("userPrincipalName") or "").lower()
                    
            if not user_id:
                url_filter = f"https://graph.microsoft.com/v1.0/users?$filter=mail eq '{encoded_user}' or userPrincipalName eq '{encoded_user}'&$select=id"
                async with session.get(url_filter, headers=headers) as resp:
                    if resp.status == 200:
                        f_data = await resp.json()
                        users = f_data.get("value", [])
                        if users:
                            user_id = users[0].get("id", "")

            if user_id:
                url_groups = f"https://graph.microsoft.com/v1.0/users/{user_id}/transitiveMemberOf?$select=id&$top=999"
                while url_groups:
                    async with session.get(url_groups, headers=headers) as resp:
                        if resp.status != 200:
                            break
                        g_data = await resp.json()
                        groups = g_data.get("value", [])
                        for g in groups:
                            gid = g.get("id")
                            if gid:
                                group_ids.append(gid)
                        url_groups = g_data.get("@odata.nextLink")

                url_owned = f"https://graph.microsoft.com/v1.0/users/{user_id}/ownedObjects/microsoft.graph.group?$select=id&$top=999"
                owner_claims = []
                while url_owned:
                    async with session.get(url_owned, headers=headers) as resp:
                        if resp.status != 200:
                            print(f"[Azure Search Security] Owned groups lookup failed: HTTP {resp.status}")
                            break
                        o_data = await resp.json()
                        owner_claims += [f"{g['id']}_o" for g in o_data.get("value", []) if g.get("id")]
                        url_owned = o_data.get("@odata.nextLink")
                group_ids.extend(owner_claims)

                group_ids.extend(sharepoint_group_claims({p for p in [*group_ids, user_upn] if p}))

            print(f"[Azure Search Security] User ID: {user_id}, Security Groups Count: {len(group_ids)}")
        except Exception as e:
            print(f"[Azure Search Security Error] {e}")
            
    return user_id, group_ids

_SEARCH_STOPWORDS = {
    "the", "and", "for", "with", "what", "which", "who", "whom", "where", "when", "how", "are", "was",
    "were", "this", "that", "these", "those", "from", "about", "give", "show", "tell", "details",
    "detail", "info", "information", "please", "can", "you", "your", "our", "all", "any", "list", "get"
}

_ROW_NAME_RE = re.compile(r"(?i)\b(company|name|customer|vendor|supplier|client|employee|project|title|item|asset)\b")

def join_chunks(chunks: dict) -> str:
    text, last = "", None
    for n in sorted(chunks):
        part = chunks[n] or ""
        if last is not None and n == last + 1:
            overlap = next((k for k in range(min(len(text), len(part), 600), 19, -1) if text.endswith(part[:k])), 0)
            text += part[overlap:] if overlap else "\n" + part
        else:
            text += ("\n" if text else "") + part
        last = n
    return text


def extract_relevant_passages(content: str, query: str, max_chars: int = 3000, keep_all_if_fits: bool = False) -> str:
    if not content:
        return ""
    terms = []
    for t in re.findall(r"[A-Za-z0-9&_\-\.]+", query.lower()):
        t = t.strip(".-")
        if t and t not in _SEARCH_STOPWORDS and (len(t) >= 3 or any(ch.isdigit() for ch in t)):
            terms.append(t)
    terms = list(dict.fromkeys(terms))

    lines = content.splitlines()
    header = None
    sheet_name = ""
    record = None
    rendered = []
    for i, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        if "\t" not in raw:
            next_raw = lines[i + 1] if i + 1 < len(lines) else ""
            if "\t" in next_raw:
                sheet_name, header, record = line, None, None
                continue
            if header and header[0] == "":
                continue
            text = re.sub(r"\s+", " ", line)
        else:
            if header and header[0] == "" and not raw.startswith("\t"):
                continue
            cells = [c.strip() for c in raw.split("\t")]
            filled = [idx for idx, val in enumerate(cells) if val]
            if not filled:
                continue
            if header is None:
                if len(filled) >= max(2, len(cells) * 0.4):
                    header = cells
                continue
            pairs = []
            for idx, val in enumerate(cells):
                if not val:
                    continue
                col = header[idx] if idx < len(header) else ""
                pairs.append(f"{col}: {val}" if col and not re.fullmatch(r"Column\d+", col) else val)
            continued = ""
            if record and filled[0] > record["first"] and not any(cells[idx] for idx in record["cols"] if idx < len(cells)):
                continued = record["label"]
            else:
                lead = [(idx, cells[idx]) for idx in filled[:8]]
                named = [(idx, val) for idx, val in lead if idx < len(header) and _ROW_NAME_RE.search(header[idx])]
                chosen = named[:2] or [(idx, val) for idx, val in lead if not re.fullmatch(r"[\d.,/-]+", val)][:1] or lead[:1]
                record = {"first": filled[0], "cols": [idx for idx, _ in chosen], "label": "; ".join(
                    f"{header[idx]}: {val}" if idx < len(header) and header[idx] else val for idx, val in chosen)}
            text = (f"[{sheet_name}] " if sheet_name else "") + (f"(same record as {continued}) " if continued else "") + "; ".join(pairs)
            low = (" ".join(cells) + " " + continued).lower()
            score = sum(1 for t in terms if t in low)
            if score:
                score += sum(2 for t in terms if any(ch.isdigit() for ch in t) and t in low)
            rendered.append((score, True, text))
            continue
        low = text.lower()
        score = sum(1 for t in terms if t in low)
        if score:
            score += sum(2 for t in terms if any(ch.isdigit() for ch in t) and t in low)
        rendered.append((score, "\t" in raw, text))

    if keep_all_if_fits:
        unique = list(dict.fromkeys(t for _, _, t in rendered))
        if sum(len(t) + 1 for t in unique) <= max_chars:
            return "\n".join(unique)

    if not any(r[0] for r in rendered):
        return re.sub(r"\s+", " ", content)[:max_chars]

    picked, seen_text, used = set(), set(), 0
    order = sorted(range(len(rendered)), key=lambda n: (-rendered[n][0], n))
    for n in order:
        score, is_row, text = rendered[n]
        if score == 0 or used >= max_chars:
            break
        window = [n] if is_row else [m for m in (n - 1, n, n + 1, n + 2) if 0 <= m < len(rendered) and not rendered[m][1]]
        for m in window:
            t = rendered[m][2]
            if m in picked or t in seen_text:
                continue
            if used + len(t) > max_chars and picked:
                break
            picked.add(m)
            seen_text.add(t)
            used += len(t) + 1
    if keep_all_if_fits:
        for m in range(len(rendered)):
            t = rendered[m][2]
            if m in picked or t in seen_text:
                continue
            if used + len(t) > max_chars:
                if used >= max_chars - 200:
                    break
                continue
            picked.add(m)
            seen_text.add(t)
            used += len(t) + 1
    return "\n".join(rendered[m][2][:max_chars] for m in sorted(picked))

def sharepoint_folder(item_path: str) -> str:
    rel = (item_path or "").split("root:", 1)[-1].strip("/")
    folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
    return folder or "Library root"

def sharepoint_safe_url(url: str) -> str:
    return (url or "").replace(" ", "%20").replace("(", "%28").replace(")", "%29")

_NOT_FOUND_PHRASES = ("no relevant information", "not found", "couldn't find", "could not find", "unable to find",
                      "no information", "do not contain", "does not contain", "don't contain", "doesn't contain",
                      "no matching", "no documents")

WHOLE_FILE_MAX_PARTS = 60

WHOLE_FILE_MAX_CHARS = 120000

def count_sheet_rows(text: str) -> int:
    return len(re.findall(r"(?m)^\[[^\]\n]+\] \S", text or ""))

def infer_cited_sources(reply: str, sources: list) -> set:
    opening = reply.lower()[:300]
    if any(p in opening for p in _NOT_FOUND_PHRASES) and not re.search(r"\d{3,}", reply):
        return set()

    def norm(text):
        return re.sub(r"(?<=\d),(?=\d)", "", (text or "").lower())

    passages = {s["id"]: norm(str(s.get("match_text") or "") + " " + str(s.get("title") or "")) for s in sources}
    body = norm(re.sub(r"\]\([^)]*\)", "]", reply))
    values = {t.strip(".-/") for t in re.findall(r"[a-z0-9][a-z0-9./&_-]*[a-z0-9]", body)}
    values = {t for t in values if len(t) >= 5 and re.search(r"\d", t) and not re.fullmatch(r"(19|20)\d\d", t)}
    words = {w for w in re.findall(r"[a-z][a-z&-]{4,}", body) if w not in _SEARCH_STOPWORDS and w not in _COMMON_ANSWER_WORDS}
    if len(passages) > 2:
        words = {w for w in words if sum(1 for p in passages.values() if w in p) <= max(1, len(passages) // 2)}
    scores = {sid: 3 * sum(1 for t in values if t in p) + sum(1 for w in words if re.search(r"\b" + re.escape(w), p))
              for sid, p in passages.items()}
    best = max(scores.values(), default=0)
    if best < 3:
        return set()
    return {sid for sid, score in scores.items() if score >= max(3, best / 3)}

_COMMON_ANSWER_WORDS = {
    "about", "above", "across", "additional", "after", "again", "along", "also", "available", "based", "below",
    "between", "breakdown", "check", "contains", "current", "currently", "detail", "details", "detailed", "document",
    "documents", "following", "further", "general", "include", "included", "includes", "including", "information",
    "items", "known", "latest", "level", "listed", "local", "major", "might", "other", "overall", "please", "provide",
    "provided", "records", "recorded", "related", "report", "reports", "sharepoint", "should", "since", "specific",
    "status", "summary", "their", "there", "these", "those", "through", "tracked", "under", "updates", "using",
    "various", "where", "which", "while", "would", "files", "active", "project", "projects", "within", "without",
}

def build_sharepoint_sources_text(reply: str, sources: list) -> str:
    cited_ids = set()
    for group in re.findall(r"\[((?:\s*S\d+\s*,?)+)\]", reply):
        cited_ids.update(re.findall(r"S\d+", group))
    if not cited_ids:
        cited_ids = infer_cited_sources(reply, sources)
    for s in sources:
        if s["id"] in cited_ids:
            cited_ids.update(s.get("same_as", []))
    cited = [s for s in sources if s["id"] in cited_ids]
    reply = re.sub(r"\[([^\]]+)\]\(((?:[^()\n]|\([^()\n]*\))*(?:sharepoint\.com|/drives/)(?:[^()\n]|\([^()\n]*\))*)\)", r"\1", reply)
    reply = re.sub(r"https?://\S*sharepoint\.com\S*|/drives/\S+", "", reply)
    heading = re.compile(r"^[ \t>*_#-]*(?:sources?|source files?|relevant files?|references?)[ \t*_]*:[ \t*_]*(.*)$", re.IGNORECASE)
    kept, skipping = [], False
    for line in reply.splitlines():
        m = heading.match(line)
        if m:
            skipping = not m.group(1).strip()
            continue
        if skipping and re.match(r"^\s*(?:[-*•]|\d+\.)\s+", line):
            continue
        skipping = False
        kept.append(line)
    reply = "\n".join(kept).rstrip()
    reply = re.sub(r"[ \t]*\[(?:\s*S\d+\s*,?)+\]", "", reply)
    reply = re.sub(r"[ \t]+([.,;:)])", r"\1", reply).rstrip()
    if not cited:
        return reply
    titles = {s["id"]: s["title"] for s in sources}
    lines = ["", "**Sources:**"]
    for s in cited:
        title = s["title"].replace("[", "(").replace("]", ")")
        same = [titles[i] for i in s.get("same_as", []) if i != s["id"] and i in titles]
        details = [s["location"]]
        if s.get("modified"):
            details.append(f"modified {s['modified']}")
        suffix = " — **latest version**" if s.get("latest") else ""
        suffix += f" (same information as {', '.join(same)})" if same else ""
        copies = s.get("other_copies") or []
        if copies:
            shown = ", ".join(f"[{c['location']}]({sharepoint_safe_url(c['url'])})" for c in copies[:3])
            suffix += f" (also in {len(copies)} other folder{'s' if len(copies) > 1 else ''}: {shown}" + \
                      (f" and {len(copies) - 3} more" if len(copies) > 3 else "") + ")"
        from source_pages import page_text
        where = page_text(s)                         # the page(s) the answer's information is on, when found
        lines.append(f"- [{title}]({sharepoint_safe_url(s['url'])})" + (f" — **{where}**" if where else "")
                     + f" — {', '.join(details)}{suffix}")
    coverage = next((s["coverage_note"] for s in sources if s.get("coverage_note")), "")
    if coverage:
        lines += ["", coverage]
    return reply + "\n" + "\n".join(lines)

_KNOWLEDGE_FILE_TYPES = {
    "pdf": [".pdf"],
    "word": [".doc", ".docx"], "doc": [".doc", ".docx"], "docx": [".doc", ".docx"],
    "excel": [".xls", ".xlsx", ".xlsb", ".xlsm", ".csv"], "xls": [".xls", ".xlsx", ".xlsb", ".xlsm"],
    "xlsx": [".xls", ".xlsx", ".xlsb", ".xlsm"], "spreadsheet": [".xls", ".xlsx", ".xlsb", ".xlsm", ".csv"], "csv": [".csv"],
    "powerpoint": [".ppt", ".pptx"], "ppt": [".ppt", ".pptx"], "pptx": [".ppt", ".pptx"], "presentation": [".ppt", ".pptx"],
    "email": [".msg", ".eml", ""], "msg": [".msg"], "eml": [".eml"],
    "text": [".txt"], "txt": [".txt"],
}

def build_knowledge_user_filters(file_type=None, modified_after=None, modified_before=None, folder=None, author=None) -> tuple[list[str], dict]:
    clauses, applied = [], {}

    def odata_str(value: str) -> str:
        return str(value).replace("'", "''")

    def phrase(value: str) -> str:
        return '"' + re.sub(r'["\\+\-!(){}\[\]^~*?:/&|]', " ", str(value)).strip() + '"'

    if file_type:
        exts = []
        for part in re.split(r"[,/ ]+", str(file_type).lower()):
            part = part.strip().lstrip(".")
            if part:
                exts.extend(_KNOWLEDGE_FILE_TYPES.get(part, [f".{part}"]))
        exts = list(dict.fromkeys(exts))
        if exts:
            parts = []
            if "" in exts:
                parts.append("metadata_spo_item_extension eq null or metadata_spo_item_extension eq ''")
            listed = [e for e in exts if e]
            if listed:
                parts.append(f"search.in(metadata_spo_item_extension, '{odata_str(','.join(listed))}', ',')")
            clauses.append("(" + " or ".join(parts) + ")")
            applied["file_type"] = file_type
    for value, op, key in ((modified_after, "ge", "modified_after"), (modified_before, "le", "modified_before")):
        if value and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value).strip()[:10]):
            day = str(value).strip()[:10]
            stamp = f"{day}T00:00:00Z" if op == "ge" else f"{day}T23:59:59Z"
            clauses.append(f"metadata_spo_item_last_modified {op} {stamp}")
            applied[key] = day
    if folder and phrase(folder) != '""':
        clauses.append(f"search.ismatch('{odata_str(phrase(folder))}', 'metadata_spo_item_path')")
        applied["folder"] = folder
    if author and phrase(author) != '""':
        clauses.append(f"search.ismatch('{odata_str(phrase(author))}', 'metadata_author')")
        applied["author"] = author
    return clauses, applied

def _write_knowledge_audit_row(row: tuple):
    import pyodbc
    with pyodbc.connect(db_handler.conn_str, autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='KnowledgeSearchAudit' AND xtype='U')
            CREATE TABLE KnowledgeSearchAudit (
                AuditId INT IDENTITY(1,1) PRIMARY KEY,
                Timestamp DATETIME2 DEFAULT GETDATE(),
                UserEmail NVARCHAR(320) NULL,
                UserObjectId NVARCHAR(64) NULL,
                Query NVARCHAR(MAX) NULL,                  -- encrypted (chatlog_crypto.py)
                Filters NVARCHAR(1000) NULL,
                Status NVARCHAR(50) NULL,
                ResultCount INT NULL,
                ReturnedFiles NVARCHAR(MAX) NULL,
                IndexName NVARCHAR(200) NULL,
                ResponseTimeMS INT NULL
            )
            """)
            cursor.execute(
                "INSERT INTO KnowledgeSearchAudit (UserEmail, UserObjectId, Query, Filters, Status, ResultCount, ReturnedFiles, IndexName, ResponseTimeMS) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)

async def log_knowledge_search_audit(user_email, user_id, query, filters, result, index_name, elapsed_ms):
    try:
        files = [{"title": s.get("title"), "folder": s.get("location"), "modified": s.get("modified"), "url": s.get("url")}
                 for s in (result.get("_sources_with_urls") or [])]
        import chatlog_crypto                           # the question is stored encrypted (AES-128)
        row = (user_email, user_id, chatlog_crypto.encrypt((query or "")[:2000], "Query", "KnowledgeSearchAudit"), json.dumps(filters or {})[:1000],
               result.get("status"),
               len(files), json.dumps(files), index_name, elapsed_ms)
        await asyncio.to_thread(_write_knowledge_audit_row, row)
    except Exception as e:
        print(f"[Knowledge Audit Warning] Could not write audit row: {e}")

def knowledge_security_filter(user_id: str, group_ids: list) -> str:
    user_principals = ["all"] + ([user_id] if user_id else [])
    group_principals = ["all"] + list(group_ids or [])
    return (
        f"((not UserIds/any() and not GroupIds/any())"
        f" or UserIds/any(u: search.in(u, '{','.join(user_principals)}', ','))"
        f" or GroupIds/any(g: search.in(g, '{','.join(group_principals)}', ',')))"
    )

_sharepoint_site_drives_cache = {}

async def get_sharepoint_site_drives(site: str) -> list:
    import time
    name = str(site or "").strip().strip("/").split("/")[-1]
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,100}", name):
        return []
    cached = _sharepoint_site_drives_cache.get(name.lower())
    if cached and time.time() - cached[0] < 6 * 3600:
        return cached[1]
    token = await get_graph_token()
    if not token:
        return []
    host = os.getenv("SHAREPOINT_HOST", "bqubeglobal.sharepoint.com")
    headers = {"Authorization": f"Bearer {token}"}
    drives = []
    async with aiohttp.ClientSession() as session:
        async with session.get(f"https://graph.microsoft.com/v1.0/sites/{host}:/sites/{name}?$select=id", headers=headers, timeout=20) as resp:
            if resp.status != 200:
                return []
            site_id = (await resp.json()).get("id")
        url = f"https://graph.microsoft.com/v1.0/sites/{site_id}/drives?$select=id&$top=200"
        while url:
            async with session.get(url, headers=headers, timeout=20) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
                drives += [d["id"] for d in data.get("value", []) if d.get("id")]
                url = data.get("@odata.nextLink")
    _sharepoint_site_drives_cache[name.lower()] = (time.time(), drives)
    return drives

async def list_sharepoint_files(user_email: str = None, site: str = None, folder: str = None, file_type: str = None,
                                user_object_id: str = None, public_only: bool = False) -> dict:
    import time
    started = time.time()
    audit_filters = {k: v for k, v in (("site", site), ("folder", folder), ("file_type", file_type)) if v}
    user_id, group_ids = ("", [])
    if user_object_id and not public_only:
        user_id, group_ids = await fetch_user_security_groups(user_object_id)
    if public_only:
        audit_filters["scope"] = "public_only_group_chat"
    elif not user_object_id:
        audit_filters["scope"] = "public_only_unverified_user"

    max_shown, max_chunks = 50, 20000
    result = {"status": "Error", "error": "Azure AI Search is not configured.", "results": []}
    try:
        if not AZURE_SEARCH_SERVICE_ENDPOINT or not AZURE_SEARCH_API_KEY:
            raise ValueError("Azure AI Search is not configured.")
        if not site and not folder:
            raise ValueError("Ask the user which SharePoint site or folder to list.")
        drives = await get_sharepoint_site_drives(site) if site else []
        if site and not drives:
            result = {"status": "NoResults", "total_found": 0, "results": [],
                      "message": f"No SharePoint site named '{site}' was found in the sites VIRA can search."}
            raise LookupError
        clauses, _ = build_knowledge_user_filters(file_type=file_type, folder=folder)
        if drives:
            clauses.append("(" + " or ".join(f"search.ismatch('\"{d}\"', 'metadata_spo_item_path')" for d in drives) + ")")
        odata = " and ".join([knowledge_security_filter(user_id, group_ids)] + clauses)
        endpoint = AZURE_SEARCH_SERVICE_ENDPOINT.rstrip("/")
        url = f"{endpoint}/indexes/{AZURE_SEARCH_INDEX_NAME}/docs/search?api-version=2024-07-01"
        headers = {"Content-Type": "application/json", "api-key": AZURE_SEARCH_API_KEY}
        roots = tuple(f"/drives/{d}/root:" for d in drives)
        folder_key = re.sub(r"[^a-z0-9]+", "", str(folder or "").lower())
        files, skip, complete = {}, 0, False
        async with aiohttp.ClientSession() as session:
            while skip < max_chunks:
                payload = {"search": "*", "filter": odata, "top": 1000, "skip": skip,
                           "select": "title,metadata_spo_item_path,metadata_spo_item_weburi,metadata_spo_item_last_modified"}
                async with session.post(url, headers=headers, json=payload, timeout=60) as resp:
                    if resp.status != 200:
                        raise ValueError(f"Search failed with HTTP {resp.status}: {(await resp.text())[:200]}")
                    docs = (await resp.json()).get("value", [])
                for doc in docs:
                    path = doc.get("metadata_spo_item_path") or ""
                    location = sharepoint_folder(path)
                    if roots and not path.startswith(roots):
                        continue
                    if folder_key and folder_key not in re.sub(r"[^a-z0-9]+", "", location.lower()):
                        continue
                    files.setdefault(doc.get("metadata_spo_item_weburi") or path, doc)
                if len(docs) < 1000:
                    complete = True
                    break
                skip += 1000
        ordered = sorted(files.items(), key=lambda kv: (sharepoint_folder(kv[1].get("metadata_spo_item_path")).lower(), str(kv[1].get("title")).lower()))
        sources = [{"id": f"S{i}", "title": d.get("title") or "SharePoint Document", "location": sharepoint_folder(d.get("metadata_spo_item_path")),
                    "modified": (d.get("metadata_spo_item_last_modified") or "")[:10], "author": "", "url": u,
                    "match_text": d.get("title") or ""} for i, (u, d) in enumerate(ordered[:max_shown], 1)]
        if not sources:
            result = {"status": "NoResults", "total_found": 0, "results": [],
                      "message": "No files were found there that the user has access to. Do not suggest that other files exist; "
                                 "say the file or site owner can grant access if they expect to see files."}
        else:
            result = {
                "status": "Success", "total_found": len(ordered), "shown": len(sources), "complete_list": complete,
                "instructions": "These are the files in that location that the user can open. List every file in 'files' with its "
                                "folder and modified date, and put its source id like [S1] after each one; do not leave any out and "
                                "do not describe their contents. Copy each title and location character for character; never "
                                "reword, reorder or correct them. State the total. If shown is less than total_found, or "
                                "complete_list is false, say the list is partial and suggest narrowing by folder or file type. "
                                "Mention that files with no readable text (for example images or scans) are not listed. "
                                "Do NOT write URLs or a Sources section; links are added automatically.",
                "files": [{k: s[k] for k in ("id", "title", "location", "modified")} for s in sources],
                "_sources_with_urls": sources,
            }
    except LookupError:
        pass
    except Exception as ex:
        print(f"[SharePoint File List Error] {type(ex).__name__}: {ex}")
        result = {"status": "Error", "error": str(ex), "results": []}
    if public_only:
        result["scope_note"] = ("This is a group chat or channel, so only files shared with everyone are listed. "
                                "Tell the user to ask VIRA in a 1:1 chat to see all the files they can access.")
    await log_knowledge_search_audit(user_email, user_id, f"[list files] {site or ''} {folder or ''}".strip(), audit_filters, result,
                                     AZURE_SEARCH_INDEX_NAME, int((time.time() - started) * 1000))
    return result

async def query_azure_search_knowledge(query: str, user_email: str = None, file_type: str = None, modified_after: str = None,
                                       modified_before: str = None, folder: str = None, author: str = None,
                                       user_object_id: str = None, public_only: bool = False, question: str = None,
                                       comprehensive: bool = False, related_queries: list = None, full_file: bool = False,
                                       source: str = None) -> dict:
    import time
    started = time.time()
    audit = {"user_id": None, "filters": {}}
    identity = None if public_only else user_object_id
    for attempt in range(2):                     # a passing failure (network, a busy index) is tried once more before the person hears of it
        result = await _run_knowledge_search(query, identity, audit, file_type, modified_after, modified_before, folder, author,
                                             question=question, comprehensive=comprehensive, related_queries=related_queries,
                                             full_file=full_file, index_name=knowledge_index(source))
        if not (isinstance(result, dict) and result.get("status") in ("Error", "Exception")) or attempt:
            break
        print(f"[Azure Search] The search failed ({result.get('error') or result.get('http_status')}); trying once more")
        await asyncio.sleep(1.5)
    if public_only and isinstance(result, dict):
        result["scope_note"] = ("This is a group chat or channel, so only SharePoint files shared with everyone were searched. "
                                "Tell the user to ask VIRA in a 1:1 chat to search files that only they can access.")
        audit["filters"] = dict(audit["filters"], scope="public_only_group_chat")
    elif not user_object_id and isinstance(result, dict):
        audit["filters"] = dict(audit["filters"], scope="public_only_unverified_user")
    await log_knowledge_search_audit(user_email, audit["user_id"], query, audit["filters"], result,
                                     knowledge_index(source), int((time.time() - started) * 1000))
    return result

async def _run_knowledge_search(query: str, user_object_id: str, audit: dict, file_type=None, modified_after=None,
                                modified_before=None, folder=None, author=None, question=None,
                                comprehensive=False, related_queries=None, full_file=False, index_name=None) -> dict:
    if not AZURE_SEARCH_SERVICE_ENDPOINT or not AZURE_SEARCH_API_KEY:
        print("[Azure Search] Service endpoint or API key not configured.")
        return {
            "status": "NotConfigured",
            "message": "Azure AI Search service endpoint or API key is not configured in environment.",
            "results": []
        }
        
    endpoint = AZURE_SEARCH_SERVICE_ENDPOINT.rstrip('/')
    index_name = index_name or AZURE_SEARCH_INDEX_NAME
    search_url = f"{endpoint}/indexes/{index_name}/docs/search?api-version=2024-07-01"
    
    headers = {
        "Content-Type": "application/json",
        "api-key": AZURE_SEARCH_API_KEY
    }
    
    user_id, group_ids = await fetch_user_security_groups(user_object_id) if user_object_id else ("", [])
    audit["user_id"] = user_id

    filter_expression = knowledge_security_filter(user_id, group_ids)

    user_clauses, applied_filters = build_knowledge_user_filters(file_type, modified_after, modified_before, folder, author)
    audit["filters"] = applied_filters
    security_filter = filter_expression
    if user_clauses:
        filter_expression = security_filter + " and " + " and ".join(user_clauses)

    search_payload = {
        "search": query,
        "searchMode": "any",
        "select": "chunk,title,chunk_id,metadata_spo_item_path,metadata_spo_item_weburi,"
                  "metadata_spo_item_last_modified,metadata_spo_item_extension,metadata_author"
                  + ("" if index_name == "sharepoint-knowledge" else ",parent_id"),
        "top": 10 if index_name == "sharepoint-knowledge" else 50
    }
    if AZURE_SEARCH_SEMANTIC_CONFIG:
        search_payload["queryType"] = "semantic"
        search_payload["semanticConfiguration"] = AZURE_SEARCH_SEMANTIC_CONFIG
        if question and question.strip() and question.strip().lower() != str(query).strip().lower():
            search_payload["semanticQuery"] = question.strip()[:1000]

    if filter_expression:
        search_payload["filter"] = filter_expression
    filters_ignored = False
    full_file = bool(full_file) and index_name != "sharepoint-knowledge"
    wide = bool(comprehensive) and not full_file and index_name != "sharepoint-knowledge"
    if wide:
        audit["filters"] = dict(audit["filters"], comprehensive=True)
    if full_file:
        audit["filters"] = dict(audit["filters"], full_file=True)

    async with aiohttp.ClientSession() as session:
        try:
            print(f"[Azure Search Query] Endpoint: {endpoint} | Index: {index_name} | Query: {len(query or '')} chars")   # never the words
            resp_data = None
            resp_status = None
            err_body = ""
            
            async with session.post(search_url, headers=headers, json=search_payload) as resp:
                resp_status = resp.status
                if resp_status == 200:
                    resp_data = await resp.json()
                else:
                    err_body = await resp.text()

            if resp_status != 200 and "queryType" in search_payload:
                print(f"[Azure Search Warning] Semantic search returned {resp_status}. Retrying with standard keyword search...")
                search_payload.pop("queryType", None)
                search_payload.pop("semanticConfiguration", None)
                search_payload.pop("semanticQuery", None)
                async with session.post(search_url, headers=headers, json=search_payload) as retry_resp:
                    resp_status = retry_resp.status
                    if resp_status == 200:
                        resp_data = await retry_resp.json()
                    else:
                        err_body = await retry_resp.text()

            if resp_status == 400 and user_clauses:
                print(f"[Azure Search Warning] User filters rejected ({err_body[:200]}). Retrying with security filter only...")
                search_payload["filter"] = security_filter
                filters_ignored = True
                async with session.post(search_url, headers=headers, json=search_payload) as retry_resp:
                    resp_status = retry_resp.status
                    if resp_status == 200:
                        resp_data = await retry_resp.json()
                    else:
                        err_body = await retry_resp.text()

            if resp_status == 200 and resp_data is not None:
                docs = resp_data.get("value", [])
                distinct_titles = list(dict.fromkeys(str(d.get("title") or "") for d in docs if d.get("title")))
                if index_name != "sharepoint-knowledge" and len(docs) >= search_payload["top"] and len(distinct_titles) < 4:
                    def title_phrase(t):
                        return '"' + re.sub(r'["\\+\-!(){}\[\]^~*?:/&|]', " ", t).strip().replace("'", "''") + '"'
                    exclusions = " and ".join(f"not search.ismatch('{title_phrase(t)}', 'title')" for t in distinct_titles[:3])
                    more_payload = dict(search_payload, filter=f"({search_payload.get('filter') or 'true'}) and {exclusions}")
                    try:
                        async with session.post(search_url, headers=headers, json=more_payload) as more_resp:
                            if more_resp.status == 200:
                                docs = docs + (await more_resp.json()).get("value", [])
                            else:
                                print(f"[Azure Search Warning] Follow-up search returned {more_resp.status}: {(await more_resp.text())[:200]}")
                    except Exception as more_ex:
                        print(f"[Azure Search Warning] Follow-up search failed: {more_ex}")
                if wide:
                    extra = [str(q).strip() for q in (related_queries or []) if str(q).strip()][:4]
                    async def related_search(q):
                        related = dict(search_payload, search=q, semanticQuery=q)
                        async with session.post(search_url, headers=headers, json=related) as rel_resp:
                            if rel_resp.status == 200:
                                return (await rel_resp.json()).get("value", [])
                            print(f"[Azure Search Warning] Related search returned {rel_resp.status}")
                            return []
                    for found in await asyncio.gather(*(related_search(q) for q in extra), return_exceptions=True):
                        if isinstance(found, list):
                            docs = docs + found
                        else:
                            print(f"[Azure Search Warning] Related search failed: {found}")
                if len(docs) == 0:
                    print("[Azure Search Diagnostic] 0 docs for the query. Counting matches without filter...")
                    diag_payload = {"search": query, "searchMode": "any", "top": 0, "count": True}
                    async with session.post(search_url, headers=headers, json=diag_payload) as diag_resp:
                        if diag_resp.status == 200:
                            diag_data = await diag_resp.json()
                            unfiltered_count = diag_data.get("@odata.count", 0)
                            if unfiltered_count:
                                print(f"[Azure Search Diagnostic] {unfiltered_count} docs match without filter -> hidden by security trimming.")
                            else:
                                print(f"[Azure Search Diagnostic] No docs match this query in the index at all.")
                    no_results = {
                        "status": "NoResults",
                        "total_found": 0,
                        "message": "No SharePoint documents matching this query were found that the user has access to. "
                                   "Reply politely that you could not find this information in the SharePoint files they have access to, "
                                   "and that if they expect such a document to exist they may need permission from the file or site owner. "
                                   "Never confirm, deny or guess whether a restricted document exists, and do not answer from general knowledge.",
                        "results": []
                    }
                    if applied_filters and not filters_ignored:
                        no_results["filters_applied"] = applied_filters
                        no_results["message"] += " Tell the user which filters were applied and suggest widening them."
                    return no_results
                print(f"[Azure Search Success] Retrieved {len(docs)} chunks.")
                
                def page_no(chunk_id):
                    m = re.search(r"_pages_(\d+)$", str(chunk_id or ""))
                    return int(m.group(1)) if m else 0

                files = {}
                for doc in docs:
                    url = doc.get("metadata_spo_item_weburi") or doc.get("metadata_spo_item_path") or doc.get("chunk_id") or ""
                    site = (re.search(r"/sites/([^/]+)/", url) or [None, ""])[1].lower()
                    name_key = site + "|" + re.sub(r"\s+", " ", str(doc.get("title") or url)).strip().lower()
                    item = files.get(name_key)
                    if item is None:
                        if len(files) >= (20 if wide else 10):
                            continue
                        item = files[name_key] = {"copies": {}, "chunks": {}}
                    item["copies"].setdefault(url, doc)
                    if len(item["chunks"]) < 6:
                        item["chunks"].setdefault(page_no(doc.get("chunk_id")), doc.get("chunk") or doc.get("content") or "")

                for item in files.values():
                    copies = sorted(item["copies"].items(), key=lambda kv: kv[1].get("metadata_spo_item_last_modified") or "", reverse=True)
                    item["url"], item["doc"] = copies[0]
                    item["other_copies"] = [{"location": sharepoint_folder(d.get("metadata_spo_item_path")),
                                             "modified": (d.get("metadata_spo_item_last_modified") or "")[:10], "url": u}
                                            for u, d in copies[1:]]

                async def fetch_first_chunk(item):
                    parent = item["doc"].get("parent_id")
                    if not parent or 0 in item["chunks"]:
                        return
                    key = urllib.parse.quote(f"{parent}_pages_0", safe="")
                    try:
                        async with session.get(f"{endpoint}/indexes/{index_name}/docs/{key}?api-version=2024-07-01&$select=chunk",
                                               headers=headers) as r0:
                            if r0.status == 200:
                                item["chunks"][0] = (await r0.json()).get("chunk") or ""
                    except Exception as ex0:
                        print(f"[Azure Search Warning] First chunk lookup failed: {ex0}")

                await asyncio.gather(*(fetch_first_chunk(item) for item in files.values()))

                whole_keys = []

                async def fetch_whole_file(item):
                    parent = str(item["doc"].get("parent_id") or "").replace("'", "''")
                    if not parent:
                        return
                    payload = {"search": "*", "top": WHOLE_FILE_MAX_PARTS, "count": True, "select": "chunk,chunk_id",
                               "filter": f"parent_id eq '{parent}' and {security_filter}"}
                    async with session.post(search_url, headers=headers, json=payload) as whole_resp:
                        if whole_resp.status == 200:
                            body = await whole_resp.json()
                            parts = body.get("value", [])
                            for part in parts:
                                item["chunks"][page_no(part.get("chunk_id"))] = part.get("chunk") or ""
                            item["total_parts"] = body.get("@odata.count", len(parts))
                            item["parts_read"] = len(parts)

                if wide:
                    def is_table(item):
                        return str(item["doc"].get("metadata_spo_item_extension") or "").lower() in (".xlsx", ".xls", ".xlsm", ".xlsb", ".csv")
                    ranked = list(files.items())
                    whole_keys = [k for k, it in ranked if is_table(it)][:3] or [k for k, _ in ranked[:1]]
                elif full_file and files:
                    whole_keys = [next(iter(files))]
                if whole_keys:
                    done = await asyncio.gather(*(fetch_whole_file(files[k]) for k in whole_keys), return_exceptions=True)
                    for failed in done:
                        if isinstance(failed, Exception):
                            print(f"[Azure Search Warning] Whole file read failed: {failed}")

                sources = []
                groups = {}
                search_results = []
                for rank, (file_key, item) in enumerate(files.items()):
                    doc, url = item["doc"], item["url"]
                    title = doc.get("title") or doc.get("chunk_id") or "SharePoint Document"
                    modified = (doc.get("metadata_spo_item_last_modified") or "")[:10]
                    source = {
                        "id": f"S{len(sources) + 1}",
                        "title": title,
                        "location": sharepoint_folder(doc.get("metadata_spo_item_path")),
                        "modified": modified,
                        "author": doc.get("metadata_author") or "",
                        "url": url,
                        "other_copies": item["other_copies"]
                    }
                    sources.append(source)
                    content = join_chunks(item["chunks"])
                    budget = 9000 if rank == 0 else 6000 if rank < 3 else 2500
                    if wide:
                        budget = 25000 if file_key in whole_keys else 3000
                    elif full_file:
                        budget = WHOLE_FILE_MAX_CHARS if file_key in whole_keys else 2500
                    terms = f"{query} {question or ''}"
                    chunked = index_name != "sharepoint-knowledge"
                    snippet = extract_relevant_passages(content, terms, max_chars=budget, keep_all_if_fits=chunked)
                    if chunked and 0 in item["chunks"] and len(snippet) >= budget - 200:
                        head = extract_relevant_passages(item["chunks"][0], terms, max_chars=budget // 3, keep_all_if_fits=True)
                        head = head[:budget // 3]
                        rest = extract_relevant_passages(content, terms, max_chars=budget - len(head))
                        snippet = head + "\n" + "\n".join(line for line in rest.split("\n") if line not in head)
                    rows_shown = count_sheet_rows(snippet)
                    read_whole = (file_key in whole_keys and item.get("parts_read", 0) >= item.get("total_parts", 1)
                                  and len(snippet) < budget - 200)
                    source["coverage"] = ("whole file" if read_whole else
                                          "part of the file: only the passages most relevant to the question")
                    if rows_shown:
                        source["rows_shown"] = rows_shown
                        if read_whole:
                            source["rows_in_file"] = rows_shown
                    key = re.sub(r"[^a-z0-9]+", " ", snippet.lower()).strip()
                    numbers = tuple(sorted(re.findall(r"\d[\d.,/:-]*", snippet)))
                    match = next((g for k, g in groups.items() if key and k and g["_numbers"] == numbers
                                  and difflib.SequenceMatcher(None, k, key).quick_ratio() >= 0.85
                                  and difflib.SequenceMatcher(None, k, key).ratio() >= 0.85), None)
                    if match:
                        match["source_ids"].append(source["id"])
                        continue
                    entry = {
                        "source_ids": [source["id"]],
                        "snippet": snippet,
                        "_numbers": numbers
                    }
                    groups[key] = entry
                    search_results.append(entry)

                def describe(s):
                    text = f"{s['title']} ({s['location']}" + (f", modified {s['modified']}" if s["modified"] else "") + ")"
                    if s.get("other_copies"):
                        text += f" - also saved as {len(s['other_copies'])} other copies of the same file name: " + "; ".join(
                            f"{c['location']} ({c['modified']})" for c in s["other_copies"][:5]) + (" ..." if len(s["other_copies"]) > 5 else "")
                    return text

                sources_by_id = {s["id"]: s for s in sources}
                for entry in search_results:
                    entry.pop("_numbers", None)
                    entry["source_ids"].sort(key=lambda sid: sources_by_id[sid]["modified"] or "0000", reverse=True)
                    members = [sources_by_id[sid] for sid in entry["source_ids"]]
                    for s in members:
                        s["match_text"] = entry["snippet"]
                    entry["files"] = [describe(s) for s in members]
                    if len(members) > 1:
                        entry["note"] = f"The same information was found in {len(members)} files: " + "; ".join(entry["files"])
                        dates = {s["modified"] for s in members if s["modified"]}
                        if len(dates) > 1:
                            latest = members[0]
                            latest["latest"] = True
                            entry["latest_version"] = f"{latest['id']} {latest['title']} ({latest['location']}) is the most recently modified copy ({latest['modified']})"
                        elif dates:
                            entry["latest_version"] = f"All copies were last modified on the same date ({next(iter(dates))})"
                        for sid in entry["source_ids"]:
                            sources_by_id[sid]["same_as"] = entry["source_ids"]

                result = {
                    "status": "Success",
                    "total_found": len(sources),
                    "instructions": "IMPORTANT: every figure taken from a spreadsheet must name the sheet it comes from, written in brackets at "
                                    "the start of each passage line, e.g. '[Open tickets] ... 853' -> 'Open tickets sheet: 853'. If different "
                                    "sheets give different totals or counts, show every one with its sheet name and do not pick one. "
                                    "Each result holds passages (spreadsheet rows as 'Column: value') from the file(s) in source_ids, most relevant first. "
                                    "Write a clear, high-level answer like Microsoft Copilot, formatted for a Microsoft Teams chat: "
                                    "(1) Open with the answer itself in 1-2 sentences, with the single most important fact, figure or status in "
                                    "**bold**. No preamble such as 'Based on the documents' or 'Here is a breakdown'. "
                                    "(2) Then a line '**Key points**' followed by 3-5 bullets; start each bullet with a short **bold label:** and give "
                                    "one fact. Combine information from all relevant results into one coherent answer grouped by theme, never "
                                    "'file A says..., file B says...'; ignore results that are not relevant to the question. "
                                    "(3) Add one more section only when it helps: '**Steps**' as a numbered list for a process or how-to, or "
                                    "'**Details**' for a longer list. To compare items use bullets like 'Item: value vs value'. Use bold labels as "
                                    "section titles: never use # headings or markdown tables, as Teams does not always display them. "
                                    "(4) When it matters, add one line starting '**Note:**' for conflicting values, an older copy, missing "
                                    "information or something on hold. "
                                    "Keep it to about 80-200 words: high level, leaving out minor fields and internal IDs unless asked. "
                                    "For 'list all' / 'which' / 'how many' questions, give the count in the first sentence and include every "
                                    "matching item found in the passages, one line each, under bold group labels. For 'what does this file "
                                    "contain' questions, the first sentence says what the file is for, and the key points cover what it tracks, how "
                                    "it is organised (sheets/columns/sections) and its headline figures (counts, totals, statuses). "
                                    "Use only facts from the passages and quote values exactly (names, numbers, dates, codes); never invent details. "
                                    "Use column names, headings and labels exactly as written in the passages. When a heading is unclear (for "
                                    "example in a pivot table), show it as written; never rename it to a guess, e.g. never call a column 'Owner' "
                                    "unless the file says Owner. Do not add descriptions or explanations of values that the passages do not give. "
                                    "Each source has 'coverage' and, for spreadsheets, 'rows_shown' and sometimes 'rows_in_file'. When the user asks "
                                    "for all rows, a complete table, a full list, totals or a consolidation, and the file's coverage is not 'whole "
                                    "file', say in the first sentence that you can see only part of the file (e.g. 'I can see 4 rows of this file') "
                                    "and that the full data is in the file linked below; never present part of a file as complete, and never give a "
                                    "total for the whole file from part of it. When rows_in_file is given, say 'N of M rows'. "
                                    "Totals or counts you calculate must use only values in the passages; say they are calculated. "
                                    "When the coverage is 'whole file' and the user asks for all items or a full table, list every matching "
                                    "item (one short line each), never only a selection of 'key' items. "
                                    "Cite sources by id like [S1] after each fact. When a result lists several files, state clearly that the "
                                    "same information appears in all of them. When a file is 'also saved as other copies', mention briefly how many "
                                    "copies exist instead of listing them all. When a result has 'latest_version', base the answer on the latest copy "
                                    "and say so. When files disagree, show each value with its file and modified date and say which is newest. "
                                    "If the passages only partly answer the question, give what they contain and say clearly what is missing. "
                                    "If they do not answer it at all, say politely that you could not find it in the SharePoint files the user "
                                    "has access to and that the file or site owner can grant access if they expect such a document; never "
                                    "confirm or guess whether a restricted document exists, and never answer from general knowledge. "
                                    "Do NOT write any URLs or a Sources section; links are added automatically. "
                                    "End with one short italic line suggesting a specific follow-up, like: _You could also ask: \"...\"_",
                    "results": search_results,
                    "sources": [{k: s[k] for k in ("id", "title", "location", "modified", "author", "coverage", "rows_shown", "rows_in_file")
                                 if k in s} for s in sources],
                    "_sources_with_urls": sources
                }
                if wide:
                    result["instructions"] += (" This is a broad question: combine ALL the results into one complete, detailed, de-duplicated "
                                               "list (one line per item with its key details), grouped sensibly, and cite each item. Include "
                                               "every item from every result, do not summarise rows away or stop early. Do not claim the list "
                                               "covers all company files; a coverage note is added automatically.")
                    whole_names = [files[k]["doc"].get("title") or "" for k in whole_keys]
                    sources[0]["coverage_note"] = (f"_Coverage: based on the {len(sources)} most relevant files you can access, "
                                                   f"{len(whole_names)} of them read in full. Other files may hold more; "
                                                   f"ask about a specific site, folder or topic to go deeper._")
                if applied_filters:
                    result["filters_applied"] = {} if filters_ignored else applied_filters
                    if filters_ignored:
                        result["filters_note"] = "The requested filters could not be applied on this index; results are unfiltered by type/date/folder/author. Tell the user."
                return result
            else:
                print(f"[Azure Search Error] Status: {resp_status} | Body: {err_body}")
                return {
                    "status": "Error",
                    "http_status": resp_status,
                    "error_details": err_body,
                    "results": []
                }
        except Exception as e:
            print(f"[Azure Search Exception] {type(e).__name__}: {e}")
            return {
                "status": "Exception",
                "error": f"{type(e).__name__}: {e}",
                "results": []
            }

async def _table_security_filter(user_object_id):
    user_id, group_ids = await fetch_user_security_groups(user_object_id) if user_object_id else ("", [])
    return knowledge_security_filter(user_id, group_ids)

async def _table_audit(user_email, user_object_id, question, filters, files, elapsed_ms):
    sources = [{"title": f.get("title"), "location": "", "modified": (f.get("modified") or "")[:10], "url": f.get("url")} for f in files]
    await log_knowledge_search_audit(user_email, user_object_id, f"[table] {question}", filters,
                                     {"status": "Success", "_sources_with_urls": sources}, AZURE_SEARCH_INDEX_NAME, elapsed_ms)


async def handle_query_sharepoint_knowledge(turn, tool_call):
    tool_result = {}
    search_query = tool_call.get("query")
    if search_query:
        sender = getattr(turn.context.activity, "from_property", None)
        sender_object_id = getattr(sender, "aad_object_id", None) if sender else None
        sp_conv = getattr(turn.context.activity, "conversation", None)
        sp_shared_chat = bool(sp_conv) and (getattr(sp_conv, "is_group", False)
                                            or getattr(sp_conv, "conversation_type", "personal") != "personal")
        tool_result = await query_azure_search_knowledge(
            search_query, turn.current_user_email,
            file_type=tool_call.get("file_type"),
            modified_after=tool_call.get("modified_after"),
            modified_before=tool_call.get("modified_before"),
            folder=tool_call.get("folder"),
            author=tool_call.get("author"),
            question=tool_call.get("question"),
            user_object_id=sender_object_id,
            public_only=sp_shared_chat,
            comprehensive=tool_call.get("comprehensive") is True,
            related_queries=tool_call.get("related_queries"),
            full_file=tool_call.get("full_file") is True,
            source=tool_call.get("source"))
        turn.sharepoint_sources = tool_result.pop("_sources_with_urls", None) or turn.sharepoint_sources
        if tool_result.get("results"):
            turn.knowledge_results = (getattr(turn, "knowledge_results", None) or []) + list(tool_result["results"])
            turn.knowledge_question = tool_call.get("question") or search_query
    else:
        tool_result = {"error": "Missing query parameter"}
    return tool_result

async def handle_query_sharepoint_table(turn, tool_call):
    tool_result = {}
    sender = getattr(turn.context.activity, "from_property", None)
    table_conv = getattr(turn.context.activity, "conversation", None)
    table_user = {"email": turn.current_user_email,
                  "object_id": getattr(sender, "aad_object_id", None) if sender else None,
                  "public_only": bool(table_conv) and (getattr(table_conv, "is_group", False)
                                                       or getattr(table_conv, "conversation_type", "personal") != "personal")}
    table_question = tool_call.get("question") or turn.user_message
    table_keywords = tool_call.get("keywords") or table_question
    table_index = knowledge_index(tool_call.get("source"))
    await background.run(turn.context, lambda chat: table_search.run(chat, table_user, table_question, table_keywords, table_index), "Table search")
    tool_result = {"status": "Started", "message": "The table is being prepared from the files and will appear in this chat in a moment. Do not write any rows yourself."}
    return tool_result

async def handle_list_sharepoint_files(turn, tool_call):
    tool_result = {}
    sender = getattr(turn.context.activity, "from_property", None)
    sp_conv = getattr(turn.context.activity, "conversation", None)
    tool_result = await list_sharepoint_files(
        turn.current_user_email, site=tool_call.get("site"), folder=tool_call.get("folder"),
        file_type=tool_call.get("file_type"),
        user_object_id=getattr(sender, "aad_object_id", None) if sender else None,
        public_only=bool(sp_conv) and (getattr(sp_conv, "is_group", False)
                                       or getattr(sp_conv, "conversation_type", "personal") != "personal"))
    turn.sharepoint_sources = tool_result.pop("_sources_with_urls", None) or turn.sharepoint_sources
    return tool_result
