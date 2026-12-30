# VIRA conversation encryption: setup and deployment

Every user message and VIRA reply that VIRA stores in the database is encrypted with **AES-128** (AES-128-GCM, which also detects tampering).
VIRA encrypts the text before writing it and decrypts it when reading it, so users and admins see everything as normal inside VIRA.
Anyone reading the database directly (SQL login, SSMS, Power BI, a backup) sees only `enc128:…`.

The code is in `chatlog_crypto.py`.

---

## 1. What is encrypted

| Table | Encrypted columns | What it holds |
|---|---|---|
| `ChatLogs` | `UserMessage`, `ViraResponse` | Every question and VIRA's answer |
| `WebChatMessages` | `ActivityJson` | Web app conversations: every message and reply |
| `BotState` | `State` | Teams conversation state, including the recent conversation |
| `ExternalChatHistory` | `Question`, `Answer` | VIRA External questions and answers |
| `ExternalChatBlockLog` | `Question` | VIRA External questions that were refused |
| `UserFeedback` | `Comments`, `ConversationHistory` | The rated conversation and the comment on it |
| `KnowledgeSearchAudit` | `Query` | The user's question as searched in the knowledge base |
| `DocFiles`, `PptDecks` | `Request` | What the user asked VIRA to write or present |
| `UserMemoryLog` | `UserText`, `ViraText` | Memory across chats: exchanges waiting to be summarised |
| `UserMemory` | `Text` | Memory across chats: what VIRA remembers about the person |

**Not encrypted:** who (email, user ID), when (dates), status and IDs. These stay readable so searches, filters and reports keep working.
So someone with database access can see *who* talked to VIRA and *when*, but not *what* was said.

Other tables (roles, permissions, settings, system logs, sessions) hold no conversation text and are not encrypted.

---

## 2. The key

- One key encrypts everything: `CHATLOG_ENCRYPTION_KEY`, 16 random bytes (128 bits) in base64.
- It is kept in VIRA's `.env` file, which is never committed to Git.
- **Only whoever has the key can read the conversations.** People with database access alone cannot.
- **If the key is lost, the encrypted conversations can never be read again.** There is no recovery.

### Key rules

1. **Back it up** in a password manager or a key vault (for example Azure Key Vault). Never send it by email or chat.
2. **Use the same key on every VIRA server** that shares the database (for example, if Teams and the web app run on separate servers).
   A different key cannot read what another key encrypted.
3. **Put the key on the VIRA app server only.** Never put it on the database server, so the database server only ever holds ciphertext.
4. Limit who can sign in to the app server and open VIRA's folder: anyone who can read `.env` can read the key.

### Making a new key (only for a brand-new setup)

```powershell
python chatlog_crypto.py newkey
```

This prints a line like `CHATLOG_ENCRYPTION_KEY=...`. **Do not make a new key for a database that already holds encrypted
conversations**: use the existing key. A new key would make the old conversations unreadable.

---

## 3. Our setup: two servers

```
 ┌───────────────────────────┐   encrypted text only   ┌─────────────────────────┐
 │  VIRA app server          │ ──────────────────────▶ │  Database server        │
 │  (code + .env with KEY)   │ ◀────────────────────── │  (SQL Server, no key)   │
 │  encrypts / decrypts      │                         │  stores enc128:…        │
 └───────────────────────────┘                         └─────────────────────────┘
```

Encryption and decryption happen only on the app server. Nothing needs to be installed or changed on the database server.

---

## 4. Deployment steps

### A. Before you start (on the developer laptop)

1. Back up the key: copy the `CHATLOG_ENCRYPTION_KEY=...` line from the laptop's `.env`
   (`C:\AI-Development\VIRA_Test\.env`) into the password manager or key vault.
2. Make sure the code is committed, pushed and merged into the branch the server runs from.

### B. Database server (whoever manages SQL Server: DBA or IT)

3. **Back up the database**, at least the tables in section 1. Step 8 changes existing rows.

### C. VIRA app server

4. Stop VIRA.
5. Get the new code, in VIRA's folder:
   ```powershell
   git pull
   ```
6. Add the key to the app server's `.env`, the **same** line as on the laptop:
   ```
   CHATLOG_ENCRYPTION_KEY=<the key>
   ```
7. Install the requirements, then start VIRA the way it normally runs on that server (service, scheduled task or script):
   ```powershell
   pip install -r requirements.txt
   ```
   From now on, all new conversations are written encrypted. On startup VIRA also widens the encrypted columns
   (encrypted text is longer than the original text).
8. Encrypt the conversations already in the database, **once**:
   ```powershell
   python chatlog_crypto.py seal
   ```
   It connects to the database server using the settings in `.env` and prints how many rows it encrypted in each table.
   It is safe to run again: rows that are already encrypted are skipped.

### D. Check that it worked

9. Send VIRA a message (Teams or the web app), then look at the newest rows in SQL:
   ```sql
   SELECT TOP 3 Email, LEFT(UserMessage, 40), LEFT(ViraResponse, 40) FROM ChatLogs ORDER BY Id DESC;
   SELECT TOP 3 LEFT(ActivityJson, 40) FROM dbo.WebChatMessages ORDER BY Id DESC;
   ```
   The text columns must start with `enc128:`.
10. Open VIRA and check that old and new conversations show normally (web chat history, Teams chat).
11. If the server sends the daily chat report, check that the next one shows readable messages.

---

## 5. Permissions

- The database account in the app server's `.env` (`MSSQL_USER` / `MSSQL_CONNECTION_STRING`) needs:
  - **UPDATE** on the tables in section 1 (for the one-time `seal`; VIRA already writes to them), and
  - **ALTER** on those tables, once (VIRA widens the encrypted columns to `NVARCHAR(MAX)` on its first start).
  If the DBA prefers, they can widen the columns themselves before step 7:
  ```sql
  ALTER TABLE dbo.ExternalChatHistory  ALTER COLUMN Question NVARCHAR(MAX) NOT NULL;
  ALTER TABLE dbo.ExternalChatBlockLog ALTER COLUMN Question NVARCHAR(MAX) NULL;
  ALTER TABLE dbo.KnowledgeSearchAudit ALTER COLUMN Query    NVARCHAR(MAX) NULL;
  ALTER TABLE dbo.UserMemory           ALTER COLUMN Text     NVARCHAR(MAX) NOT NULL;
  ```
  (The other encrypted columns are already `NVARCHAR(MAX)`. Skip any table that does not exist yet.)
- Recommended, separately: ask the DBA to confirm the connection to SQL Server is encrypted (TLS, `Encrypt=yes`).
  Conversation text is already encrypted before it leaves the app server; TLS also protects everything else on the wire.

---

## 6. Troubleshooting

| What you see | Cause | Fix |
|---|---|---|
| VIRA prints `CHATLOG_ENCRYPTION_KEY is not set: conversations are written in plain text` | The key is missing from `.env`, or VIRA was not restarted | Add the line from step 6 and restart VIRA. Then run `seal` again to encrypt what was written meanwhile. |
| VIRA shows `[encrypted: can't be read with this key]` | The key on this server is different from the one that encrypted the data | Put the original key in `.env` and restart. |
| `CHATLOG_ENCRYPTION_KEY must be 16 bytes` | The key line is incomplete or was changed | Copy the full line again from the backup. |
| `seal` fails with a permission error | The database account cannot UPDATE or ALTER the tables | Ask the DBA (see section 5). |
| An external tool (Power BI, SQL report) shows `enc128:…` | Expected: only VIRA can decrypt | Read the data through VIRA, or ask the developers for a decrypted export. |

---

## 7. Testing locally (developer laptop)

1. Make sure `.env` has a `CHATLOG_ENCRYPTION_KEY` line, then start VIRA (Power Automate flow or `devTools/start-local.ps1`).
2. Open `http://localhost:3978/app` (Ctrl+F5), chat, and open older conversations: everything should read normally.
3. See that it is stored encrypted, from the project folder:
   ```powershell
   .\venv\Scripts\python.exe -c "from config import bot_storage as S; c=S._get_connection().cursor(); [print(t, '->', str(c.execute(f'SELECT TOP 1 {col} FROM {t} ORDER BY 1 DESC').fetchone()[0])[:50]) for t,col in [('ChatLogs','UserMessage'),('dbo.WebChatMessages','ActivityJson'),('BotState','State')]]"
   ```
   Each value should start with `enc128:`.
