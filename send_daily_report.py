import os
import sys
import datetime
import base64
import html
import io
import requests
import xlsxwriter
from dotenv import load_dotenv

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(override=True)

from mssql_storage import MssqlStorage

def get_graph_token():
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
        resp = requests.post(url, data=payload, headers=headers, timeout=10)
        if resp.status_code == 200:
            return resp.json().get("access_token")
        else:
            print(f"[Graph API Token Error] {resp.status_code} - {resp.text}")
            return None
    except Exception as e:
        print(f"[Graph API Token Exception] {e}")
        return None

def send_daily_report():
    sender = os.getenv("REPORT_SENDER_EMAIL")
    recipients_str = os.getenv("REPORT_RECIPIENT_EMAILS")
    
    if not sender or not recipients_str:
        print("[Daily Report Error] Missing REPORT_SENDER_EMAIL or REPORT_RECIPIENT_EMAILS in .env")
        return
        
    recipients = [r.strip() for r in recipients_str.split(",") if r.strip()]
    if not recipients:
        print("[Daily Report Error] No valid recipients found in REPORT_RECIPIENT_EMAILS")
        return
        
    print(f"Starting daily report generation. Sender: {sender}, Recipients: {recipients}")
    
    columns = ["Email", "UserMessage", "ViraResponse", "Timestamp", "Classification"]
    storage = MssqlStorage()
    conn = None
    try:
        conn = storage._get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT Email, UserMessage, ViraResponse, Timestamp, Classification
            FROM ChatLogs
            WHERE Timestamp >= DATEADD(hour, -24, GETDATE())
            ORDER BY Timestamp ASC
        """)
        import chatlog_crypto                          # the messages are stored encrypted (AES-128)
        rows = [(email, chatlog_crypto.decrypt(message, "UserMessage"), chatlog_crypto.decrypt(reply, "ViraResponse"), at, kind)
                for email, message, reply, at, kind in cursor.fetchall()]
        print(f"Fetched {len(rows)} logs from the last 24 hours.")
    except Exception as db_ex:
        print(f"[Daily Report DB Error] {db_ex}")
        return
    finally:
        try:
            if conn:
                conn.close()
        except Exception:
            pass

    today_str = datetime.datetime.now().strftime("%Y-%m-%d")
    report_filename = f"chatlogs_report_{today_str}.xlsx"

    try:                                   # built in memory: no copy of the chat logs is left on disk
        buf = io.BytesIO()
        book = xlsxwriter.Workbook(buf, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False})
        sheet = book.add_worksheet("ChatLogs")
        bold = book.add_format({"bold": True})
        when = book.add_format({"num_format": "yyyy-mm-dd hh:mm:ss"})
        sheet.write_row(0, 0, columns, bold)
        for r, row in enumerate(rows, start=1):
            for c, value in enumerate(row):
                if isinstance(value, datetime.datetime):
                    sheet.write_datetime(r, c, value, when)
                elif value is None:
                    sheet.write_blank(r, c, None)
                else:
                    sheet.write_string(r, c, str(value)[:32000])   # Excel's cell limit is 32,767 characters
        sheet.set_column(0, 0, 32)
        sheet.set_column(1, 2, 60)
        sheet.set_column(3, 3, 20)
        sheet.set_column(4, 4, 24)
        sheet.freeze_panes(1, 0)
        book.close()
        encoded_file = base64.b64encode(buf.getvalue()).decode("utf-8")
        print(f"Generated Excel report in memory: {report_filename}")
    except Exception as excel_ex:
        print(f"[Daily Report Excel Generation Error] {excel_ex}")
        return

    token = get_graph_token()
    if not token:
        print("[Daily Report Token Error] Failed to obtain Graph API access token")
        return

    to_recipients = [{"emailAddress": {"address": email}} for email in recipients]
    
    email_payload = {
        "message": {
            "subject": f"VIRA Chatlogs Daily Report - {today_str}",
            "body": {
                "contentType": "HTML",
                "content": f"""
                <html>
                <body>
                    <p>Dear Team,</p>
                    <p>Please find attached the daily VIRA chatlogs report for <b>{html.escape(today_str)}</b> ({len(rows)} messages).</p>
                    <p>This report contains all user queries, VIRA responses, timestamps, and classifications from the last 24 hours.</p>
                    <br/>
                    <p>Best regards,<br/><b>VIRA IT Support Bot</b></p>
                </body>
                </html>
                """
            },
            "toRecipients": to_recipients,
            "attachments": [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": report_filename,
                    "contentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "contentBytes": encoded_file
                }
            ]
        }
    }
    
    send_url = f"https://graph.microsoft.com/v1.0/users/{sender}/sendMail"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    
    try:
        resp = requests.post(send_url, json=email_payload, headers=headers, timeout=15)
        if resp.status_code == 202:
            print("Daily report email sent successfully via Graph API.")
        else:
            print(f"[Daily Report Email Send Error] {resp.status_code} - {resp.text}")
    except Exception as send_ex:
        print(f"[Daily Report Email Send Exception] {send_ex}")

if __name__ == "__main__":
    send_daily_report()
