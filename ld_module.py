import asyncio
import base64
import hashlib
import io
import json
import os
import re
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, InvalidOperation
from urllib.parse import urlparse
from xml.sax.saxutils import escape

import aiohttp
from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background

ENGINE_VERSION = "1.2"
MAX_PDF_BYTES = 14 * 1024 * 1024
FILE_DOWNLOAD_INFO = "application/vnd.microsoft.teams.file.download.info"
FILE_CONSENT_CARD = "application/vnd.microsoft.teams.card.file.consent"
FILE_INFO_CARD = "application/vnd.microsoft.teams.card.file.info"
SUBMIT_ACTION = "submit_ld_form"
LD_TEXT_RE = re.compile(r"\b(ld|l\.d\.|liquidated|damages|penalt(y|ies)|purchase\s+order|po)\b", re.I)   # same words as doc_summary_module.LD_RE
RECALCULATE_ACTION = "ld_recalculate"
VIEW_ACTION = "ld_view_calculation"
AUDIT_ACTION = "ld_audit"
EXPORT_ACTION = "ld_export_excel"
LD_ACTIONS = (SUBMIT_ACTION, RECALCULATE_ACTION, VIEW_ACTION, AUDIT_ACTION, EXPORT_ACTION)
MAX_HISTORY_SHOWN = 10
MAX_EVENTS_SHOWN = 20
FIELD_LABELS = {
    "po_number": "PO number", "vendor_name": "Vendor", "currency": "Currency", "total_po_value": "PO value",
    "invoice_value": "Invoice value", "invoice_no": "Invoice number", "ld_rate_percent": "LD rate (% per week)",
    "max_ld_percent": "Maximum LD (%)", "readiness_period_days": "Readiness period (days)",
    "readiness_start_date": "Readiness start date", "material_received_date": "Material received date",
    "force_majeure_days": "Force majeure days", "week_basis": "Week basis",
}
WEEK_BASES = {
    "part": "Each week or part thereof (part weeks count as full weeks)",
    "completed": "Completed weeks only (part weeks are not charged)",
    "exact": "Exact weeks (days / 7)",
}
WEEK_ROUNDING = {"part": ROUND_CEILING, "completed": ROUND_FLOOR}

EXTRACTION_PROMPT = """Read this Purchase Order and return one JSON object with exactly these keys.
Use only what this document states. If a value is not stated, return null: never assume, calculate or use typical values.

po_number, vendor_name, currency (ISO code), total_po_value (number), invoice_value (number, only if the document is an invoice
or states one), invoice_no, ld_rate_percent_per_week (number, 1 means 1% per week), max_ld_percent (number, 5 means 5%),
readiness_period_days (number; 1 week = 7 days; if there are several lots use the longest), readiness_start_date (YYYY-MM-DD,
only if the date the period counts from is written in the document), readiness_start_event (the event the period counts from,
in the document's words), po_acknowledged_date (YYYY-MM-DD, only from the supplier's acceptance block), material_received_date
(YYYY-MM-DD), force_majeure_days (number, only if days are stated), week_basis ("part" if the LD clause charges for each week or
part thereof or any part of a week, "completed" if it charges only completed or full weeks, "exact" if the LD clause is found and
says neither, null if there is no LD clause), ld_clause (the LD clause quoted word for word), ld_clause_page (page number), delivery_clause (the
delivery period wording quoted word for word), notes (lots, amendments or anything that may affect the LD, otherwise null)."""

_tables_ready = False



def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calculate_ld(inputs: dict) -> dict:
    po_value = Decimal(inputs["total_po_value"])
    invoice_value = Decimal(inputs["invoice_value"]) if inputs.get("invoice_value") else None
    base = invoice_value if invoice_value and invoice_value > 0 else po_value
    rate = Decimal(inputs["ld_rate_percent"]) / 100
    cap = Decimal(inputs["max_ld_percent"]) / 100
    start = date.fromisoformat(inputs["readiness_start_date"])
    received = date.fromisoformat(inputs["material_received_date"])
    period = int(inputs["readiness_period_days"])
    force_majeure = int(inputs["force_majeure_days"])
    currency = inputs["currency"]

    expected = start + timedelta(days=period)
    dates_gross_days = (received - expected).days
    override = inputs.get("gross_delay_override_days")
    is_overridden = override not in (None, "")
    gross_days = int(override) if is_overridden else dates_gross_days
    net_days = max(0, gross_days - force_majeure)
    weeks = Decimal(net_days) / 7
    basis = inputs.get("week_basis") or "exact"
    charged_weeks = weeks.to_integral_value(rounding=WEEK_ROUNDING[basis]) if basis in WEEK_ROUNDING else weeks

    weekly_ld = base * rate
    uncapped = weekly_ld * charged_weeks
    max_ld = base * cap
    is_capped = uncapped > max_ld
    total_ld = _money(min(uncapped, max_ld))
    net_payable = _money(base) - total_ld

    def amount(value):
        return f"{currency} {_money(value):,.2f}"

    steps = [
        f"Expected readiness = {start:%d-%b-%Y} + {period} days = {expected:%d-%b-%Y}",
        f"Gross delay = {received:%d-%b-%Y} - {expected:%d-%b-%Y} = {dates_gross_days} days"
        + (f", replaced by the {gross_days} days entered by the user" if is_overridden else ""),
        f"Net delay = {gross_days} - {force_majeure} force majeure days = {net_days} days",
        f"Weeks = {net_days} days / 7 = {weeks:.4f}; weeks charged = {charged_weeks:.4f}. Week basis: {WEEK_BASES[basis]}",
        f"Weekly LD = {amount(base)} x {rate * 100:.2f}% = {amount(weekly_ld)}",
        f"Maximum LD = {amount(base)} x {cap * 100:.2f}% = {amount(max_ld)}",
        f"LD = {amount(weekly_ld)} x {charged_weeks:.4f} weeks = {amount(uncapped)}"
        + (f", limited to the maximum {amount(max_ld)}" if is_capped else ""),
        f"Net payable = {amount(base)} - {amount(total_ld)} = {amount(net_payable)}",
    ]
    return {
        "base_value": str(_money(base)), "base_is_invoice": base == invoice_value,
        "expected_readiness_date": expected.isoformat(), "gross_delay_days": gross_days, "net_delay_days": net_days,
        "gross_delay_from_dates_days": dates_gross_days, "gross_delay_overridden": is_overridden,
        "weeks_charged": str(charged_weeks.quantize(Decimal("0.0001"))), "week_basis": basis, "weekly_ld": str(_money(weekly_ld)),
        "max_ld": str(_money(max_ld)), "is_capped": is_capped, "total_ld": str(total_ld), "net_payable": str(net_payable),
        "steps": steps, "engine_version": ENGINE_VERSION,
    }


def validate_form(values: dict, today: date = None) -> tuple:
    today = today or date.today()
    errors, inputs = [], {}

    def text(key, label, required=True):
        value = str(values.get(key) or "").strip()
        if required and not value:
            errors.append(f"{label} is required")
        inputs[key] = value

    def number(key, label, required=True, low=None, high=None, whole=False):
        raw = str(values.get(key) or "").replace(",", "").strip()
        if not raw:
            inputs[key] = ""
            if required:
                errors.append(f"{label} is required")
            return
        try:
            parsed = Decimal(raw)
            if not parsed.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            errors.append(f"{label} must be a number")
            return
        if (low is not None and parsed < low) or (high is not None and parsed > high) or (whole and parsed != parsed.to_integral_value()):
            errors.append(f"{label} is out of range")
            return
        inputs[key] = str(parsed)

    def day(key, label):
        raw = str(values.get(key) or "").strip()
        try:
            inputs[key] = date.fromisoformat(raw).isoformat()
        except ValueError:
            errors.append(f"{label} is required" if not raw else f"{label} is not a valid date")

    text("po_number", "PO number")
    text("vendor_name", "Vendor")
    text("currency", "Currency")
    inputs["currency"] = inputs["currency"].upper()
    text("invoice_no", "Invoice number", required=False)
    number("total_po_value", "PO value", low=Decimal("0.01"))
    number("invoice_value", "Invoice value", required=False, low=Decimal("0.01"))
    number("ld_rate_percent", "LD rate", low=Decimal("0.0001"), high=100)
    number("max_ld_percent", "Maximum LD", low=Decimal("0.0001"), high=100)
    number("readiness_period_days", "Readiness period", low=0, high=36500, whole=True)
    number("force_majeure_days", "Force majeure days", low=0, high=36500, whole=True)
    number("gross_delay_override", "Gross delay override (days)", required=False, low=0, high=36500, whole=True)
    inputs["gross_delay_override_days"] = str(int(Decimal(inputs["gross_delay_override"]))) if inputs.get("gross_delay_override") else ""
    day("readiness_start_date", "Readiness start date")
    day("material_received_date", "Material received date")
    inputs["week_basis"] = str(values.get("week_basis") or "").strip()
    if inputs["week_basis"] not in WEEK_BASES:
        errors.append("Week basis is required")
    if inputs.get("material_received_date") and inputs["material_received_date"] > today.isoformat():
        errors.append("Material received date cannot be in the future")
    return inputs, errors



def _ensure_tables(connect) -> None:
    global _tables_ready
    if _tables_ready:
        return
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LDDocuments' AND xtype='U')
            CREATE TABLE LDDocuments (
                DocumentId INT IDENTITY(1,1) PRIMARY KEY,
                UploadedAt DATETIME2 DEFAULT GETDATE(),
                UserEmail NVARCHAR(320) NULL,
                UserObjectId NVARCHAR(64) NULL,
                FileName NVARCHAR(400) NULL,
                ContentType NVARCHAR(100) NULL,
                SizeBytes BIGINT NULL,
                Sha256 CHAR(64) NULL,
                Content VARBINARY(MAX) NULL,
                ExtractedJson NVARCHAR(MAX) NULL
            )""")
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LDCalculationAudit' AND xtype='U')
            CREATE TABLE LDCalculationAudit (
                AuditId INT IDENTITY(1,1) PRIMARY KEY,
                Timestamp DATETIME2 DEFAULT GETDATE(),
                EventType NVARCHAR(40) NOT NULL,
                UserEmail NVARCHAR(320) NULL,
                UserObjectId NVARCHAR(64) NULL,
                UserName NVARCHAR(200) NULL,
                ConversationId NVARCHAR(400) NULL,
                DocumentId INT NULL,
                PONumber NVARCHAR(200) NULL,
                VendorName NVARCHAR(400) NULL,
                Currency NVARCHAR(10) NULL,
                BaseValue DECIMAL(18,2) NULL,
                TotalLD DECIMAL(18,2) NULL,
                NetPayable DECIMAL(18,2) NULL,
                NetDelayDays INT NULL,
                InputsJson NVARCHAR(MAX) NULL,
                ResultJson NVARCHAR(MAX) NULL,
                EngineVersion NVARCHAR(20) NULL,
                Notes NVARCHAR(1000) NULL
            )""")
    _tables_ready = True


def _save_document(connect, user: dict, file_name: str, content: bytes) -> int:
    _ensure_tables(connect)
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            INSERT INTO LDDocuments (UserEmail, UserObjectId, FileName, ContentType, SizeBytes, Sha256, Content)
            OUTPUT INSERTED.DocumentId VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (user["email"], user["object_id"], file_name[:400], "application/pdf", len(content),
                  hashlib.sha256(content).hexdigest(), content))
            return int(cursor.fetchone()[0])


def _save_extraction(connect, document_id: int, extracted: dict) -> None:
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE LDDocuments SET ExtractedJson = ? WHERE DocumentId = ?", (json.dumps(extracted), document_id))


def _document_info(connect, document_id: int, object_id: str):
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            SELECT FileName, UploadedAt, SizeBytes, Sha256, ExtractedJson FROM LDDocuments
            WHERE DocumentId = ? AND UserObjectId = ?""", (document_id, object_id))
            row = cursor.fetchone()
    if not row:
        return None
    try:
        extracted = json.loads(row[4]) if row[4] else {}
    except ValueError:
        extracted = {}
    return {"file_name": row[0] or "", "uploaded_at": row[1], "size_bytes": row[2], "sha256": row[3], "extracted": extracted}


def _load_calculation(connect, audit_id: int, object_id: str):
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            SELECT AuditId, Timestamp, DocumentId, PONumber, InputsJson, ResultJson FROM LDCalculationAudit
            WHERE AuditId = ? AND UserObjectId = ? AND EventType = 'LD_CALCULATED'""", (audit_id, object_id))
            row = cursor.fetchone()
    if not row:
        return None
    return {"audit_id": row[0], "at": row[1], "document_id": row[2], "po_number": row[3],
            "inputs": json.loads(row[4]), "result": json.loads(row[5])}


def _calculation_history(connect, po_number: str, object_id: str) -> list:
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            SELECT AuditId, Timestamp, Currency, TotalLD FROM LDCalculationAudit
            WHERE EventType = 'LD_CALCULATED' AND UserObjectId = ? AND PONumber = ? ORDER BY AuditId""", (object_id, po_number))
            rows = cursor.fetchall()
    return [{"audit_id": row[0], "version": n, "at": row[1], "currency": row[2], "total_ld": row[3]} for n, row in enumerate(rows, 1)]


def _audit_events(connect, po_number: str, document_id, object_id: str) -> list:
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            SELECT Timestamp, EventType, UserName, Currency, TotalLD FROM LDCalculationAudit
            WHERE UserObjectId = ? AND (PONumber = ? OR DocumentId = ?) ORDER BY AuditId""", (object_id, po_number, document_id or -1))
            return [{"at": row[0], "event": row[1], "by": row[2], "currency": row[3], "total_ld": row[4]} for row in cursor.fetchall()]


def _write_audit(connect, event: str, user: dict, document_id=None, inputs=None, result=None, notes=None) -> int:
    _ensure_tables(connect)
    inputs, result = inputs or {}, result or {}
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            INSERT INTO LDCalculationAudit (EventType, UserEmail, UserObjectId, UserName, ConversationId, DocumentId, PONumber,
                VendorName, Currency, BaseValue, TotalLD, NetPayable, NetDelayDays, InputsJson, ResultJson, EngineVersion, Notes)
            OUTPUT INSERTED.AuditId
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (event, user["email"], user["object_id"], user["name"], user["conversation_id"], document_id,
                  inputs.get("po_number"), inputs.get("vendor_name"), inputs.get("currency"), result.get("base_value"),
                  result.get("total_ld"), result.get("net_payable"), result.get("net_delay_days"),
                  json.dumps(inputs) if inputs else None, json.dumps(result) if result else None, ENGINE_VERSION,
                  (notes or "")[:1000] or None))
            return int(cursor.fetchone()[0])



def _pdf_attachment(activity):
    for att in activity.attachments or []:
        if getattr(att, "content_type", "") == FILE_DOWNLOAD_INFO:
            return att
    return None


# Besides SharePoint (Teams), VIRA's own web chat serves uploaded files and receives saved files at addresses it
# registers here (see webchat_module.py).
TRUSTED_FILE_URL_PREFIXES = []


def trusted_file_url(url: str) -> bool:
    parsed = urlparse(url or "")
    if parsed.scheme == "https" and (parsed.hostname or "").lower().endswith(".sharepoint.com"):
        return True
    return any((url or "").startswith(prefix) for prefix in TRUSTED_FILE_URL_PREFIXES)


async def _download(attachment, max_bytes: int = MAX_PDF_BYTES) -> tuple:
    content = attachment.content if isinstance(attachment.content, dict) else {}
    url, name = content.get("downloadUrl") or "", getattr(attachment, "name", None) or "document.pdf"
    if not trusted_file_url(url):
        raise ValueError("Unexpected file location")
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=60) as resp:
            if resp.status != 200:
                raise ValueError(f"Download failed with HTTP {resp.status}")
            return name, await _read_body(resp, max_bytes)


async def _read_body(resp, max_bytes: int = MAX_PDF_BYTES) -> bytes:
    data = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        data += chunk
        if len(data) > max_bytes:
            return bytes(data)
    if resp.content_length is not None and len(data) != resp.content_length:
        raise ValueError(f"Incomplete download: {len(data)} of {resp.content_length} bytes")
    return bytes(data)


class DocumentRejected(ValueError):
    pass


async def extract_po_terms(pdf_bytes: bytes, api_key: str = None) -> dict:
    """The PO's terms (EXTRACTION_PROMPT) read by VIRA's AI (Claude, claude_ai.py). api_key is no longer used. A file Claude
    refuses to take (for example a damaged or protected PDF) raises DocumentRejected."""
    import claude_ai
    try:
        raw = await claude_ai.ask([{"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(pdf_bytes).decode()}},
                                   {"text": EXTRACTION_PROMPT}], json_out=True)
    except ValueError as ex:
        if re.search(r"HTTP 4(?!29)\d\d", str(ex)):                # the request itself was refused: the file, not a busy service
            raise DocumentRejected(str(ex)) from ex
        raise ValueError(f"Document reading failed: {ex}") from ex
    try:
        extracted = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    except ValueError as ex:
        raise ValueError("Document reading failed: the reply wasn't JSON") from ex
    if not isinstance(extracted, dict):
        raise ValueError("Unexpected extraction result")
    return extracted




def build_ld_form(values: dict = None, extracted: dict = None, document_id: int = None, file_name: str = "", error: str = "",
                  recalculated_from: int = None) -> dict:
    values, extracted = values or {}, extracted or {}

    def field(fid, label, placeholder="", required=True, kind="text"):
        item = {"type": "Input.Date" if kind == "date" else "Input.Text", "id": fid, "label": label, "isRequired": required,
                "errorMessage": f"{label} is required", "value": str(values.get(fid) or "")}
        if kind != "date":
            item["placeholder"] = placeholder
        return item

    body = [{"type": "TextBlock", "text": "LD Calculation", "weight": "Bolder", "size": "Medium", "color": "Accent"}]
    missing_note = "Check the values and fill in everything that is blank. Nothing is assumed."
    body.append({"type": "TextBlock", "wrap": True, "text": (f"Read from **{file_name}**. " if file_name else "") + missing_note})
    if error:
        body.append({"type": "TextBlock", "wrap": True, "color": "Attention", "weight": "Bolder", "text": error})
    if extracted.get("week_basis") in WEEK_BASES:
        body.append({"type": "TextBlock", "wrap": True, "color": "Warning",
                     "text": f"Week basis read from the LD clause: {WEEK_BASES[extracted['week_basis']]}. Check it against the LD clause below."})
    elif extracted:
        body.append({"type": "TextBlock", "wrap": True, "color": "Warning",
                     "text": "The document does not say how part weeks are charged. Choose the week basis from the LD clause."})
    for label, key in (("LD clause", "ld_clause"), ("Delivery clause", "delivery_clause"), ("Readiness counts from", "readiness_start_event"),
                       ("Supplier acceptance date", "po_acknowledged_date"), ("Note from the document", "notes")):
        if extracted.get(key):
            page = f" (page {extracted['ld_clause_page']})" if key == "ld_clause" and extracted.get("ld_clause_page") else ""
            body.append({"type": "TextBlock", "wrap": True, "isSubtle": True, "size": "Small", "text": f"{label}{page}: {str(extracted[key])[:600]}"})
    body += [
        field("po_number", "PO number"), field("vendor_name", "Vendor"), field("currency", "Currency", "e.g. USD"),
        field("total_po_value", "PO value", "e.g. 150000"),
        field("invoice_value", "Invoice value (used instead of the PO value when entered)", required=False),
        field("invoice_no", "Invoice number", required=False),
        field("ld_rate_percent", "LD rate (% per week)", "e.g. 1"), field("max_ld_percent", "Maximum LD (%)", "e.g. 5"),
        {"type": "Input.ChoiceSet", "id": "week_basis", "label": "Week basis (from the LD clause)", "style": "compact",
         "isRequired": True, "errorMessage": "Week basis is required", "placeholder": "Choose the week basis",
         "value": values.get("week_basis") if values.get("week_basis") in WEEK_BASES else "",
         "choices": [{"title": title, "value": key} for key, title in WEEK_BASES.items()]},
        field("readiness_period_days", "Readiness period (days)", "e.g. 60"),
        field("readiness_start_date", "Readiness start date", kind="date"),
        field("material_received_date", "Material received date", kind="date"),
        field("force_majeure_days", "Force majeure days (enter 0 if none)", "e.g. 0"),
        field("gross_delay_override", "Gross delay override in days (leave blank to use the dates)", "e.g. 14", required=False),
    ]
    return {
        "type": "AdaptiveCard", "version": "1.5", "body": body, "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "actions": [{"type": "Action.Submit", "title": "Calculate LD",
                     "data": {"action": SUBMIT_ACTION, "document_id": document_id, "file_name": file_name, "recalculated_from": recalculated_from}}],
    }


def _form_values(extracted: dict) -> dict:
    return {
        "po_number": extracted.get("po_number"), "vendor_name": extracted.get("vendor_name"), "currency": extracted.get("currency"),
        "total_po_value": extracted.get("total_po_value"), "invoice_value": extracted.get("invoice_value"),
        "invoice_no": extracted.get("invoice_no"), "ld_rate_percent": extracted.get("ld_rate_percent_per_week"),
        "max_ld_percent": extracted.get("max_ld_percent"), "readiness_period_days": extracted.get("readiness_period_days"),
        "readiness_start_date": extracted.get("readiness_start_date"), "material_received_date": extracted.get("material_received_date"),
        "force_majeure_days": extracted.get("force_majeure_days"),
        "week_basis": extracted.get("week_basis") if extracted.get("week_basis") in WEEK_BASES else None,
    }


def _when(value) -> str:
    return value.strftime("%d-%b-%Y %H:%M") if hasattr(value, "strftime") else str(value or "")


def _history_entry(entry: dict) -> str:
    return f"#{entry['version']} · {_when(entry['at'])} · {entry['currency']} {Decimal(str(entry['total_ld'])):,.2f}"


def build_ld_result_card(inputs: dict, result: dict, file_name: str = "", audit_id: int = None, history: list = None) -> dict:
    currency = inputs["currency"]
    history = history or []
    latest = history[-1] if history else None
    current = next((h for h in history if h["audit_id"] == audit_id), None)
    viewing_old = bool(current and current is not latest)

    def amount(value):
        return f"{currency} {Decimal(value):,.2f}"

    facts = [("PO number", inputs["po_number"]), ("Vendor", inputs["vendor_name"]),
             ("Based on", "Invoice value" if result["base_is_invoice"] else "PO value"), ("Value", amount(result["base_value"])),
             ("Expected readiness", result["expected_readiness_date"]), ("Material received", inputs["material_received_date"]),
             ("Gross delay", f"{result['gross_delay_days']} days" + (" (entered by the user)" if result.get("gross_delay_overridden") else "")),
             ("Net delay", f"{result['net_delay_days']} days"), ("Weeks charged", f"{result['weeks_charged']} · {WEEK_BASES[result.get('week_basis') or 'exact']}"),
             ("LD rate", f"{inputs['ld_rate_percent']}% per week"), ("Maximum LD", amount(result["max_ld"]))]
    if inputs.get("invoice_no"):
        facts.insert(2, ("Invoice", inputs["invoice_no"]))
    if file_name:
        facts.append(("Document", file_name))
    body = [{"type": "TextBlock", "text": "LD Calculation", "weight": "Bolder", "size": "Medium", "color": "Accent"}]
    if viewing_old:
        body.append({"type": "TextBlock", "wrap": True, "weight": "Bolder", "color": "Warning",
                     "text": f"Viewing calculation #{current['version']} of {latest['version']} ({_when(current['at'])}). This is not the current calculation."})
    elif current:
        body.append({"type": "TextBlock", "wrap": True, "isSubtle": True, "size": "Small",
                     "text": f"Calculation #{current['version']} (latest) · {_when(current['at'])}"})
    body += [
        {"type": "TextBlock", "text": f"LD: {amount(result['total_ld'])}", "weight": "Bolder", "size": "Large", "wrap": True},
        {"type": "TextBlock", "text": f"Net payable: {amount(result['net_payable'])}", "weight": "Bolder", "wrap": True},
        {"type": "FactSet", "facts": [{"title": t, "value": str(v)} for t, v in facts]},
        {"type": "TextBlock", "text": "How it was calculated", "weight": "Bolder", "spacing": "Medium"},
    ]
    body += [{"type": "TextBlock", "text": f"{n}. {step}", "wrap": True, "spacing": "None", "size": "Small"} for n, step in enumerate(result["steps"], 1)]
    if result["is_capped"]:
        body.append({"type": "TextBlock", "text": "The LD reached the maximum limit.", "wrap": True, "color": "Attention"})
    body.append({"type": "TextBlock", "wrap": True, "isSubtle": True, "size": "Small", "spacing": "Medium",
                 "text": "Calculation only: this has not been approved or posted to any system."})
    if len(history) > 1:
        shown = list(reversed(history[-MAX_HISTORY_SHOWN:]))
        if current and current not in shown:
            shown.append(current)
        body.append({"type": "Container", "separator": True, "items": [
            {"type": "TextBlock", "text": "Calculation history", "weight": "Bolder", "size": "Small"},
            {"type": "Input.ChoiceSet", "id": "calc_version", "style": "compact", "value": str(audit_id),
             "choices": [{"title": _history_entry(h) + (" (latest)" if h is latest else ""), "value": str(h["audit_id"])} for h in shown]},
            {"type": "ActionSet", "actions": [{"type": "Action.Submit", "title": "View", "data": {"action": VIEW_ACTION}}]},
        ]})
    card = {"type": "AdaptiveCard", "version": "1.5", "body": body, "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"}
    if audit_id:
        card["actions"] = [{"type": "Action.Submit", "title": "Recalculate", "data": {"action": RECALCULATE_ACTION, "audit_id": audit_id}},
                           {"type": "Action.Submit", "title": "Export Excel", "data": {"action": EXPORT_ACTION, "audit_id": audit_id}}]
        if viewing_old:
            card["actions"].append({"type": "Action.Submit", "title": "Back to latest calculation",
                                    "data": {"action": VIEW_ACTION, "audit_id": latest["audit_id"]}})
    return card


def _same_value(entered, document) -> bool:
    try:
        return Decimal(str(entered).replace(",", "")) == Decimal(str(document).replace(",", ""))
    except InvalidOperation:
        return str(entered).strip().lower() == str(document).strip().lower()


def _input_rows(inputs: dict, extracted: dict) -> list:
    from_document = _form_values(extracted) if extracted else {}
    rows = []
    for key, label in FIELD_LABELS.items():
        entered, stated = inputs.get(key), from_document.get(key)
        if key == "week_basis":
            stated = WEEK_BASES.get(stated, stated)
            entered = WEEK_BASES.get(entered, entered)
        if entered in (None, ""):
            source = f"Blank (the document said {stated})" if stated not in (None, "") else "Not entered"
        elif stated in (None, ""):
            source = "Entered by the user"
        elif _same_value(entered, stated):
            source = "From the document"
        else:
            source = f"Changed by the user (the document said {stated})"
        rows.append((label, "" if entered in (None, "") else str(entered), source))
    return rows


def build_ld_audit_card(calc: dict, document: dict, events: list) -> dict:
    inputs, result = calc["inputs"], calc["result"]
    body = [{"type": "TextBlock", "text": f"LD Audit: {calc['po_number']}", "weight": "Bolder", "size": "Medium", "color": "Accent", "wrap": True},
            {"type": "TextBlock", "text": f"Saved {_when(calc['at'])} · engine {result.get('engine_version', '')}", "isSubtle": True, "size": "Small", "spacing": "None"}]

    def section(title):
        body.append({"type": "TextBlock", "text": title, "weight": "Bolder", "spacing": "Medium"})

    section("Source document")
    if document:
        body.append({"type": "FactSet", "facts": [
            {"title": "File", "value": document["file_name"]}, {"title": "Uploaded", "value": _when(document["uploaded_at"])},
            {"title": "Size", "value": f"{int(document['size_bytes'] or 0):,} bytes"}, {"title": "SHA-256", "value": str(document["sha256"] or "")}]})
    else:
        body.append({"type": "TextBlock", "text": "No document: every value was entered by the user.", "wrap": True, "size": "Small"})
    section("Values used")
    for label, value, source in _input_rows(inputs, (document or {}).get("extracted") or {}):
        body.append({"type": "TextBlock", "wrap": True, "size": "Small", "spacing": "None", "text": f"{label}: {value or '-'} ({source})"})
    if result.get("gross_delay_overridden"):
        body.append({"type": "TextBlock", "wrap": True, "size": "Small", "color": "Attention",
                     "text": f"Gross delay was entered by the user: {result['gross_delay_days']} days. The dates give {result['gross_delay_from_dates_days']} days."})
    section("Calculation steps")
    body += [{"type": "TextBlock", "text": f"{n}. {step}", "wrap": True, "spacing": "None", "size": "Small"} for n, step in enumerate(result["steps"], 1)]
    section("Activity")
    if len(events) > MAX_EVENTS_SHOWN:
        body.append({"type": "TextBlock", "text": f"Latest {MAX_EVENTS_SHOWN} of {len(events)}.", "isSubtle": True, "size": "Small", "spacing": "None"})
    for event in events[-MAX_EVENTS_SHOWN:]:
        line = f"{_when(event['at'])} · {event['event'].replace('_', ' ').title()} · {event['by'] or ''}"
        if event["total_ld"] is not None:
            line += f" · {event['currency']} {Decimal(str(event['total_ld'])):,.2f}"
        body.append({"type": "TextBlock", "text": line, "wrap": True, "spacing": "None", "size": "Small"})
    return {"type": "AdaptiveCard", "version": "1.5", "body": body, "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "actions": [{"type": "Action.Submit", "title": "Back to calculation", "data": {"action": VIEW_ACTION, "audit_id": calc["audit_id"]}}]}



def _sheet_xml(rows: list, widths: list) -> str:
    cols = "".join(f'<col min="{n}" max="{n}" width="{width}" customWidth="1"/>' for n, width in enumerate(widths, 1))
    lines = []
    for r, row in enumerate(rows, 1):
        bold = isinstance(row, tuple)
        cells = []
        for c, value in enumerate(row):
            ref = f"{chr(65 + c)}{r}"
            if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            elif value not in (None, ""):
                text = escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value))[:32000])
                style = ' s="1"' if bold else ""
                cells.append(f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{text}</t></is></c>')
        lines.append(f'<row r="{r}">{"".join(cells)}</row>')
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<cols>{cols}</cols><sheetData>{"".join(lines)}</sheetData></worksheet>')


def _xlsx(sheets: list) -> bytes:
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rels = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    parts = {
        "[Content_Types].xml": head + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + "".join(f'<Override PartName="/xl/worksheets/sheet{n}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                  for n in range(1, len(sheets) + 1)) + "</Types>",
        "_rels/.rels": f'{head}<Relationships xmlns="{package}"><Relationship Id="rId1" Type="{rels}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'{head}<workbook xmlns="{main}" xmlns:r="{rels}"><sheets>'
        + "".join(f'<sheet name="{escape(sheet[0])}" sheetId="{n}" r:id="rId{n}"/>' for n, sheet in enumerate(sheets, 1)) + "</sheets></workbook>",
        "xl/_rels/workbook.xml.rels": f'{head}<Relationships xmlns="{package}">'
        + "".join(f'<Relationship Id="rId{n}" Type="{rels}/worksheet" Target="worksheets/sheet{n}.xml"/>' for n in range(1, len(sheets) + 1))
        + f'<Relationship Id="rId{len(sheets) + 1}" Type="{rels}/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": f'{head}<styleSheet xmlns="{main}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>',
    }
    for n, (_, rows, widths) in enumerate(sheets, 1):
        parts[f"xl/worksheets/sheet{n}.xml"] = _sheet_xml(rows, widths)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as package_file:
        for name, xml in parts.items():
            package_file.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), xml.encode("utf-8"), zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def build_ld_workbook(calc: dict, document: dict, history: list) -> bytes:
    inputs, result = calc["inputs"], calc["result"]
    version = next((h["version"] for h in history if h["audit_id"] == calc["audit_id"]), "")

    def money(key):
        return Decimal(result[key])

    summary = [("LD Calculation",), ["Calculation number", version], ["Calculated", _when(calc["at"])], ["Document", (document or {}).get("file_name") or "None"],
               ["Status", "Calculation only: not approved or posted to any system"], [],
               ("Result",), ["Currency", inputs["currency"]], ["Based on", "Invoice value" if result["base_is_invoice"] else "PO value"], ["Value", money("base_value")],
               ["Expected readiness", result["expected_readiness_date"]], ["Gross delay (days)", result["gross_delay_days"]],
               ["Gross delay from the dates (days)", result.get("gross_delay_from_dates_days", result["gross_delay_days"])],
               ["Gross delay entered by the user", "Yes" if result.get("gross_delay_overridden") else "No"], ["Net delay (days)", result["net_delay_days"]],
               ["Weeks charged", Decimal(result["weeks_charged"])], ["Week basis", WEEK_BASES[result.get("week_basis") or "exact"]], ["Weekly LD", money("weekly_ld")], ["Maximum LD", money("max_ld")],
               ["LD reached the maximum", "Yes" if result["is_capped"] else "No"], ["Total LD", money("total_ld")], ["Net payable", money("net_payable")], [],
               ("Values used", "Value", "Source")]
    summary += [list(row) for row in _input_rows(inputs, (document or {}).get("extracted") or {})]
    summary += [[], ("How it was calculated",)] + [[f"{n}. {step}"] for n, step in enumerate(result["steps"], 1)]
    versions = [("Calculation", "Date", "Currency", "Total LD")]
    versions += [[h["version"], _when(h["at"]), h["currency"], Decimal(str(h["total_ld"]))] for h in history]
    return _xlsx([("LD Calculation", summary, [36, 26, 52]), ("Calculation history", versions, [14, 22, 12, 16])])


def _export_file_name(calc: dict) -> str:
    return f"LD_{re.sub(r'[^A-Za-z0-9_-]+', '_', str(calc['po_number']))[:80]}_{calc['audit_id']}.xlsx"


def _card_activity(card: dict, activity_id: str = None) -> Activity:
    attachment = Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)
    return Activity(type=ActivityTypes.message, attachments=[attachment], **({"id": activity_id} if activity_id else {}))


async def _show_on_card(context, card: dict) -> None:
    try:
        await context.update_activity(_card_activity(card, context.activity.reply_to_id or context.activity.id))
    except Exception as ex:
        print(f"[LD] Card update failed: {type(ex).__name__}")
        await context.send_activity(_card_activity(card))



def _is_personal_chat(activity) -> bool:
    conv = getattr(activity, "conversation", None)
    return not conv or (not getattr(conv, "is_group", False) and getattr(conv, "conversation_type", "personal") in (None, "personal"))


async def handle_ld_activity(context, get_user_email, connect, gemini_key: str) -> bool:
    activity = context.activity
    value = getattr(activity, "value", None)
    action = value.get("action") if isinstance(value, dict) else None
    attachment = None if action in LD_ACTIONS else _pdf_attachment(activity)
    if action not in LD_ACTIONS and attachment is None:
        return False

    sender = getattr(activity, "from_property", None)
    object_id = getattr(sender, "aad_object_id", None)
    import access_module                                  # the LD calculator is only for people with access (roles)
    via = action or "PO upload"
    if not await access_module.can(object_id, "ld"):
        text = (getattr(activity, "text", None) or "").strip()
        if action in LD_ACTIONS or not text or LD_TEXT_RE.search(text):
            access_module.log(object_id, "ld", False, getattr(activity, "channel_id", None), via, getattr(sender, "name", None))
            await access_module.deny_activity(context, "ld")
            return True
        return False                                      # a PDF sent for something else: let the other features have it
    access_module.log(object_id, "ld", True, getattr(activity, "channel_id", None), via, getattr(sender, "name", None))
    if not _is_personal_chat(activity) or not object_id:
        await context.send_activity("LD calculations are only available in a 1:1 chat with VIRA.")
        return True
    user = {"email": await get_user_email(context, []), "object_id": object_id, "name": getattr(sender, "name", None),
            "conversation_id": getattr(getattr(activity, "conversation", None), "id", None)}
    if action == SUBMIT_ACTION:
        await _handle_submit(context, value, user, connect)
    elif action in LD_ACTIONS:
        await _handle_saved_calculation(context, action, value, user, connect)
    else:
        await background.run(context, lambda chat: _handle_upload(chat, attachment, user, connect, gemini_key), "LD PO reading")
    return True


async def _handle_upload(context, attachment, user: dict, connect, gemini_key: str) -> None:
    name = getattr(attachment, "name", None) or "document"
    if not name.lower().endswith(".pdf"):
        await context.send_activity("I can only read PDF files for LD calculations.")
        return
    await background.status(context, f"Reading {name}. This can take up to a minute.")
    try:
        name, data = await _download(attachment)
    except Exception as ex:
        print(f"[LD] Download failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I could not download that file. Please upload it again.")
        return
    if len(data) > MAX_PDF_BYTES or not data.startswith(b"%PDF"):
        await context.send_activity("Please upload a valid PDF of 14 MB or less.")
        return
    try:
        document_id = await asyncio.to_thread(_save_document, connect, user, name, data)
        await asyncio.to_thread(_write_audit, connect, "DOCUMENT_UPLOADED", user, document_id, notes=name)
    except Exception as ex:
        print(f"[LD] Document could not be stored: {type(ex).__name__}: {ex}")
        await context.send_activity("I could not save this document for the audit record, so I stopped. Please try again or contact IT.")
        return
    extracted, error = {}, "I could not read this document. Please enter the details below."
    try:
        extracted = await extract_po_terms(data, gemini_key)
        await asyncio.to_thread(_save_extraction, connect, document_id, extracted)
        await asyncio.to_thread(_write_audit, connect, "DOCUMENT_READ", user, document_id, notes=name)
        error = ""
    except Exception as ex:
        print(f"[LD] Extraction failed: {type(ex).__name__}: {ex}")
        if isinstance(ex, DocumentRejected):
            error = ("This PDF could not be read. It may be password protected or damaged. "
                     "Please upload an unprotected copy, or enter the details below.")
        await asyncio.to_thread(_write_audit, connect, "DOCUMENT_READ_FAILED", user, document_id, notes=f"{type(ex).__name__}: {ex}")
    await context.send_activity(_card_activity(build_ld_form(_form_values(extracted), extracted, document_id, name, error)))


async def _handle_submit(context, value: dict, user: dict, connect) -> None:
    document_id = value.get("document_id")
    file_name = str(value.get("file_name") or "")
    extracted = {}
    try:
        recalculated_from = int(value.get("recalculated_from") or 0) or None
        if document_id:
            document_id = int(document_id)
            document = await asyncio.to_thread(_document_info, connect, document_id, user["object_id"])
            if not document:
                await context.send_activity("This LD form belongs to another user.")
                return
            extracted = document["extracted"]
        inputs, errors = validate_form(value)
        if errors:
            await _show_on_card(context, build_ld_form(value, extracted, document_id, file_name, "Please fix: " + "; ".join(errors), recalculated_from))
            return
        result = calculate_ld(inputs)
        notes = file_name + (f" (recalculated from audit record {recalculated_from})" if recalculated_from else "")
        audit_id = await asyncio.to_thread(_write_audit, connect, "LD_CALCULATED", user, document_id, inputs, result, notes)
    except Exception as ex:
        print(f"[LD] Calculation not completed: {type(ex).__name__}: {ex}")
        await context.send_activity("I could not save the audit record, so the LD was not shown. Please try again or contact IT.")
        return
    try:
        history = await asyncio.to_thread(_calculation_history, connect, inputs["po_number"], user["object_id"])
    except Exception as ex:
        print(f"[LD] History not loaded: {type(ex).__name__}: {ex}")
        history = []
    await _show_on_card(context, build_ld_result_card(inputs, result, file_name, audit_id, history))


async def _handle_saved_calculation(context, action: str, value: dict, user: dict, connect) -> None:
    object_id = user["object_id"]
    try:
        audit_id = int(value.get("audit_id") or value.get("calc_version") or 0)
        calc = await asyncio.to_thread(_load_calculation, connect, audit_id, object_id)
        if not calc:
            await context.send_activity("I could not find that calculation among your saved LD calculations.")
            return
        document = None
        if calc["document_id"]:
            document = await asyncio.to_thread(_document_info, connect, calc["document_id"], object_id)
        file_name = (document or {}).get("file_name") or ""
        if action == RECALCULATE_ACTION:
            values = dict(calc["inputs"], gross_delay_override=calc["inputs"].get("gross_delay_override_days") or "")
            await _show_on_card(context, build_ld_form(values, (document or {}).get("extracted"), calc["document_id"], file_name,
                                                       recalculated_from=calc["audit_id"]))
        elif action == AUDIT_ACTION:
            events = await asyncio.to_thread(_audit_events, connect, calc["po_number"], calc["document_id"], object_id)
            await _show_on_card(context, build_ld_audit_card(calc, document, events))
        else:
            history = await asyncio.to_thread(_calculation_history, connect, calc["po_number"], object_id)
            if action == VIEW_ACTION:
                await _show_on_card(context, build_ld_result_card(calc["inputs"], calc["result"], file_name, calc["audit_id"], history))
            else:
                workbook = build_ld_workbook(calc, document, history)
                attachment = Attachment(content_type=FILE_CONSENT_CARD, name=_export_file_name(calc), content={
                    "description": f"LD calculation for PO {calc['po_number']}", "sizeInBytes": len(workbook),
                    "acceptContext": {"ld_export": calc["audit_id"]}, "declineContext": {"ld_export": calc["audit_id"]}})
                await context.send_activity(Activity(type=ActivityTypes.message, attachments=[attachment]))
                import validation_module      # checks the file after it is sent (VIRA web)
                await validation_module.check_created(context, _export_file_name(calc), workbook, layout=False)
    except Exception as ex:
        print(f"[LD] {action} failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I could not complete that for this LD calculation. Please try again or contact IT.")


async def handle_ld_invoke(context, get_user_email, connect) -> bool:
    activity = context.activity
    value = getattr(activity, "value", None)
    export = (value.get("context") or {}).get("ld_export") if isinstance(value, dict) else None
    if getattr(activity, "name", None) != "fileConsent/invoke" or not export:
        return False
    if value.get("action") != "accept":
        await context.send_activity("Okay, I did not create the Excel file.")
        return True
    sender = getattr(activity, "from_property", None)
    object_id = getattr(sender, "aad_object_id", None)
    import access_module
    if not await access_module.allowed_in_turn(context, "ld", "Excel export"):
        return True
    if not _is_personal_chat(activity) or not object_id:
        await context.send_activity("LD calculations are only available in a 1:1 chat with VIRA.")
        return True
    upload = value.get("uploadInfo") or {}
    try:
        if not trusted_file_url(upload.get("uploadUrl")):
            raise ValueError("Unexpected upload location")
        calc = await asyncio.to_thread(_load_calculation, connect, int(export), object_id)
        if not calc:
            await context.send_activity("I could not find that calculation among your saved LD calculations.")
            return True
        document = None
        if calc["document_id"]:
            document = await asyncio.to_thread(_document_info, connect, calc["document_id"], object_id)
        history = await asyncio.to_thread(_calculation_history, connect, calc["po_number"], object_id)
        workbook = build_ld_workbook(calc, document, history)
        user = {"email": await get_user_email(context, []), "object_id": object_id, "name": getattr(sender, "name", None),
                "conversation_id": getattr(getattr(activity, "conversation", None), "id", None)}
        file_name = upload.get("name") or _export_file_name(calc)
        await asyncio.to_thread(_write_audit, connect, "LD_EXPORTED", user, calc["document_id"], calc["inputs"], calc["result"], file_name)
        import file_unlock                           # made from a password-protected PO: same password
        workbook, _ = await file_unlock.protect_upload(file_name, workbook, context)
        headers = {"Content-Length": str(len(workbook)), "Content-Range": f"bytes 0-{len(workbook) - 1}/{len(workbook)}"}
        async with aiohttp.ClientSession() as session:
            async with session.put(upload["uploadUrl"], data=workbook, headers=headers, timeout=30) as resp:
                if resp.status not in (200, 201):
                    raise ValueError(f"Upload failed with HTTP {resp.status}")
    except Exception as ex:
        print(f"[LD] Excel export failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I could not save the Excel file. Please try again or contact IT.")
        return True
    card = Attachment(content_type=FILE_INFO_CARD, name=file_name, content_url=upload.get("contentUrl"),
                      content={"uniqueId": upload.get("uniqueId"), "fileType": upload.get("fileType") or "xlsx"})
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
    return True
