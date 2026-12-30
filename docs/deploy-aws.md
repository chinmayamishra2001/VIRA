# Deploying VIRA to AWS

A step-by-step guide to running VIRA (the Teams bot, the web app at `/app`, flipbooks, access requests and app feedback) on AWS.

**Recommended setup:** one Windows Server EC2 instance behind an Application Load Balancer (HTTPS), with Amazon RDS for SQL Server as the database. This is the closest match to how VIRA runs today. The PowerShell scripts, Task Scheduler jobs and paths all work as they are, so no code changes are needed.

A Linux alternative is at the end ([Appendix A](#appendix-a-running-on-linux-instead)).

**Prefer containers?** VIRA also runs in Docker: one EC2 instance with Docker Compose, or Amazon ECS on Fargate with EFS for files. See [docker.md](docker.md). The database, load balancer, certificate, DNS and Microsoft steps below (3, 4, 8, 9) are the same either way.

---

## 1. What you're deploying

```
 Teams (Azure Bot Service) ──┐
 Browsers (/app, /access) ───┤  HTTPS 443
                             ▼
               Application Load Balancer   (ACM certificate for viratest.bqubeglobal.com)
                             │  HTTP 8082 (private)
                             ▼
               EC2: Windows Server 2022 ── VIRA (python app.py, Windows service)
                 │   D:\vira-data\flipbooks, D:\vira-data\webchat_files
                 │
                 ├──► Amazon RDS for SQL Server   (database VIRA_Test, port 1433, private)
                 └──► Internet (outbound only): Microsoft Graph / login.microsoftonline.com,
                      Bot Framework, Claude API, Freshservice, Azure AI Search
```

| Part | What VIRA needs |
|---|---|
| App | Python 3.13, the packages in `requirements.txt`, listens on `PORT` (8082) |
| Database | SQL Server (any edition). 24 tables; VIRA creates or upgrades them itself on start, or use `sql/vira_migrate.sql` |
| Files on disk | Flipbooks (`FLIPBOOK_STORAGE`) and web chat uploads (`WEBCHAT_STORAGE`). These must survive restarts |
| Office → PDF | Microsoft Word/PowerPoint if installed, otherwise **LibreOffice** (used for flipbooks). Install LibreOffice; don't install Office on the server |
| Database driver | Microsoft ODBC Driver 18 for SQL Server |
| HTTPS | A public HTTPS address. Teams, Microsoft sign-in and the email buttons all need it |

> VIRA keeps flipbooks and uploads on the server's disk, so run **one** instance. Two instances behind the load balancer would each have their own files. Moving these files to S3 is a later improvement, not needed to go live.

---

## 2. Before you start

You'll need:

- [ ] An AWS account with rights to create EC2, RDS, ALB, ACM, Secrets Manager and IAM resources
- [ ] The public name VIRA will use. The Teams package already lists **`viratest.bqubeglobal.com`**, and the guide uses it below. If you choose another name, see [step 9](#9-microsoft-side-teams-sign-in-graph)
- [ ] Access to the DNS for `bqubeglobal.com` (to add one CNAME record and to validate the certificate)
- [ ] Access to the **Entra ID app registration** VIRA uses (`MICROSOFT_APP_ID`) and to its **Azure Bot** resource
- [ ] Today's `.env` values (keep them out of email and chat; you'll put them in AWS Secrets Manager)
- [ ] A shared mailbox for VIRA's emails, e.g. `vira@bqubeglobal.com` (for `VIRA_MAIL_FROM`)
- [ ] The code: the `tadesina` branch of `BQUBE-AI/VIRA_Test`

Pick one AWS region and use it for everything (for example `eu-west-1`, Ireland, or `af-south-1`, Cape Town, if it's enabled for your account).

---

## 3. Network

Use the account's default VPC to start, or a new VPC with **two public subnets** (for the load balancer) and **two private subnets** (for EC2 and RDS) in two Availability Zones. If EC2 is in a private subnet it needs a **NAT gateway** to reach the Claude API, Graph and the other services.

Create three **security groups**:

| Security group | Inbound rules | Used by |
|---|---|---|
| `vira-alb` | TCP 443 from `0.0.0.0/0`; TCP 80 from `0.0.0.0/0` (redirected to 443) | Load balancer |
| `vira-app` | TCP 8082 **from `vira-alb` only** | EC2 instance |
| `vira-db` | TCP 1433 **from `vira-app` only** | RDS |

Don't open RDP (3389) to the internet. Connect to the server with **Systems Manager → Fleet Manager → Remote Desktop** or **Session Manager** instead (set up in step 5).

---

## 4. Database: Amazon RDS for SQL Server

1. **RDS → Create database → Microsoft SQL Server.**
   - Edition: **Express** is enough to start (free licence, 20 GB limit, no Multi-AZ). Choose **Web** or **Standard** if you need more space or high availability.
   - Instance: `db.t3.small` to start. Storage: 20 GB gp3 or more, with storage autoscaling on.
   - Credentials: a master user name and a strong password. Store them in Secrets Manager (RDS can do this for you).
   - Connectivity: the VPC above, the private subnets, **Public access: No**, security group `vira-db`.
   - Backups: automated backups on, 7 days or more.
2. Note the **endpoint**, e.g. `vira-db.xxxxxxxx.eu-west-1.rds.amazonaws.com`.
3. **Create the tables.** Either:
   - let VIRA do it: it creates the database and all its tables the first time it starts, or
   - connect with SSMS from the EC2 instance, run `CREATE DATABASE VIRA_Test;`, then run **`sql/vira_migrate.sql`** (in this repo) against it. It's safe to run more than once.
4. **Bring your existing data (optional).** Your current data is in SQL Server Express on your machine (`VIRA_Test`). Two ways:
   - **Native backup/restore:** back up `VIRA_Test` to a `.bak` file, upload it to an S3 bucket, add the `SQLSERVER_BACKUP_RESTORE` option to the RDS instance's option group, then run `msdb.dbo.rds_restore_database`. (AWS docs: *"Importing and exporting SQL Server databases using native backup and restore"*.)
   - **SSMS:** right-click the database → *Tasks → Export Data-tier Application* (`.bacpac`), then import it into RDS from SSMS connected to the RDS endpoint.

   Starting empty is fine too. Roles, grants and access requests then start fresh, and administrators come from `VIRA_ADMINS`.

> If you'd rather keep your existing SQL Server (for example `LAGPRMS01`), VIRA can use it instead. The EC2 instance then needs a network path to it (site-to-site VPN or Direct Connect), and you can skip RDS.

---

## 5. Server: EC2 Windows Server

1. **IAM role** for the instance (`vira-ec2-role`) with these policies:
   - `AmazonSSMManagedInstanceCore` (remote access through Systems Manager, no open RDP)
   - `CloudWatchAgentServerPolicy` (logs, step 11)
   - read access to the VIRA secret (step 6): `secretsmanager:GetSecretValue` on that secret only
2. **Launch the instance:**
   - AMI: **Microsoft Windows Server 2022 Base**
   - Type: **`t3.large`** (2 vCPU, 8 GB). Flipbook rendering and PowerPoint building use CPU and memory. `t3.medium` works for a small pilot.
   - Network: private subnet (with a NAT gateway) or public subnet, security group `vira-app`, IAM role `vira-ec2-role`
   - Disks: C: 60 GB gp3, plus a **second gp3 volume of 100 GB** for VIRA's files (becomes `D:`)
3. **Connect** with Fleet Manager → Remote Desktop, then:
   - Bring the second disk online and format it as `D:` (Disk Management).
   - Install **Python 3.13 (64-bit)** for all users, ticking *Add to PATH*.
   - Install **Microsoft ODBC Driver 18 for SQL Server** (x64).
   - Install **LibreOffice** (default path `C:\Program Files\LibreOffice\program\soffice.exe`).
   - Install **Git for Windows**.
   - Optional: **SQL Server Management Studio** (to run the SQL scripts and check data).
4. **Get the code:**

   ```powershell
   mkdir C:\vira; cd C:\vira
   git clone --branch tadesina https://github.com/BQUBE-AI/VIRA_Test.git app
   cd app
   python -m venv venv
   .\venv\Scripts\pip install -r requirements.txt
   mkdir D:\vira-data\flipbooks, D:\vira-data\webchat_files
   ```

   Don't copy `devTools\` (playground chat logs) or `tools.txt` from your laptop to the server.

---

## 6. Settings (`.env`)

Keep the real values in **AWS Secrets Manager** as one secret (e.g. `vira/prod/env`, key/value pairs), and write them to `C:\vira\app\.env` on the server. The simplest way is to paste them by hand once over Fleet Manager. Don't commit `.env` to Git.

Settings to set or change for AWS (names only; take the values from your current `.env`):

| Setting | Value on AWS | Why |
|---|---|---|
| `PORT` | `8082` | The load balancer sends traffic here |
| `VIRA_PUBLIC_URL` | `https://viratest.bqubeglobal.com` | Sign-in redirect, email buttons (Approve/Reject), links in Teams messages. **Must be the https address** |
| `VIRA_WEB_SECRET` | a new long random value (see below) | Signs sign-in cookies. Set it, so people stay signed in across restarts |
| `VIRA_ADMINS` | the administrators' emails, comma-separated | Full access, including Roles and permissions and App feedback |
| `VIRA_MAIL_FROM` | the shared mailbox, e.g. `vira@bqubeglobal.com` | Sender of decision, manager-approval and feedback emails. Without it, emails go out from an admin's own mailbox |
| `MSSQL_SERVER` | the RDS endpoint | Database |
| `MSSQL_DATABASE` | `VIRA_Test` (or the name you created) | |
| `MSSQL_USER` / `MSSQL_PASSWORD` | an RDS login | Use a dedicated login for VIRA rather than the master user, once the database exists |
| `MSSQL_CONNECTION_STRING` | update the server, user and password to match RDS | Used by logging |
| `FLIPBOOK_STORAGE` | `D:\vira-data\flipbooks` | Keeps files on the data disk |
| `WEBCHAT_STORAGE` | `D:\vira-data\webchat_files` | |
| `LIBREOFFICE_PATH` | `C:\Program Files\LibreOffice\program\soffice.exe` | Only if installed elsewhere |
| `MICROSOFT_APP_ID`, `MICROSOFT_APP_PASSWORD`, `MICROSOFT_APP_TENANT_ID` | unchanged | Teams bot, Graph, sign-in |
| `ANTHROPIC_API_KEY` | required | AI: Claude, for the chat and every AI feature (`GEMINI_API_KEY` is no longer used) |
| `FRESHSERVICE_*`, `AZURE_SEARCH_*` | unchanged | Tickets, knowledge search |
| `PLAYGROUND` | **leave it out** | Playground mode turns off Teams authentication |
| `LLM_ROUTER` | leave it out (on) | VIRA's AI router picks the Claude model for each request (`ai_router/router.toml`: Claude only). `off` = `VIRA_CLAUDE_MODEL` for everything |

Make a random secret in PowerShell:

```powershell
[Convert]::ToBase64String((1..48 | ForEach-Object { Get-Random -Maximum 256 }) -as [byte[]])
```

---

## 7. Run VIRA as a Windows service

So VIRA starts with Windows and restarts if it stops. This uses **NSSM** (the Non-Sucking Service Manager, a small free tool):

1. Download NSSM from <https://nssm.cc/download>, then copy `win64\nssm.exe` to `C:\vira\nssm.exe`.
2. Create the service:

   ```powershell
   C:\vira\nssm.exe install VIRA "C:\vira\app\venv\Scripts\python.exe" "C:\vira\app\app.py"
   C:\vira\nssm.exe set VIRA AppDirectory "C:\vira\app"
   C:\vira\nssm.exe set VIRA AppStdout "D:\vira-data\logs\vira.log"
   C:\vira\nssm.exe set VIRA AppStderr "D:\vira-data\logs\vira.log"
   C:\vira\nssm.exe set VIRA AppRotateFiles 1
   C:\vira\nssm.exe set VIRA AppRotateBytes 10485760
   C:\vira\nssm.exe set VIRA AppExit Default Restart
   mkdir D:\vira-data\logs
   Start-Service VIRA
   ```

3. Check it's up:

   ```powershell
   Get-Service VIRA
   curl.exe -s -o NUL -w "%{http_code}`n" http://localhost:8082/   # 302 = running
   Get-Content D:\vira-data\logs\vira.log -Tail 30
   ```

   The log should say **"Starting server with Microsoft Bot Authentication enabled."** If it mentions playground or anonymous authentication, check `.env`.

**Daily chat-log report (optional):** `setup_daily_report_task.ps1` registers the 08:00 Task Scheduler job. It points at `.venv`; the venv here is `venv`, so edit `.venv` to `venv` in that script, then run it from `C:\vira\app` in an administrator PowerShell.

---

## 8. HTTPS: certificate, load balancer and DNS

1. **Certificate:** *Certificate Manager (ACM) → Request a public certificate* for `viratest.bqubeglobal.com`, with DNS validation. Add the CNAME record ACM shows to the `bqubeglobal.com` DNS and wait for *Issued*.
2. **Target group:** *EC2 → Target groups → Create*:
   - Type *Instances*, protocol **HTTP**, port **8082**, your VPC
   - Health check path **`/`**, success codes **`200-399`** (VIRA answers `/` with a redirect to `/app`)
   - Register the VIRA instance
3. **Load balancer:** *Create Application Load Balancer*:
   - Internet-facing, the two public subnets, security group `vira-alb`
   - Listener **HTTPS 443** → the target group, with the ACM certificate
   - Listener **HTTP 80** → *Redirect to HTTPS 443*
   - Attributes: **Idle timeout 300 seconds** (AI answers, flipbook and slide generation can take a while)
4. **DNS:** add a CNAME record `viratest` → the load balancer's DNS name (e.g. `vira-alb-123.eu-west-1.elb.amazonaws.com`).
5. Open `https://viratest.bqubeglobal.com/app`. You should get the Microsoft sign-in page.

---

## 9. Microsoft side: Teams, sign-in, Graph

All of these are in the Azure portal, not AWS.

1. **Azure Bot** (the bot resource for `MICROSOFT_APP_ID`) → *Configuration* → **Messaging endpoint**: `https://viratest.bqubeglobal.com/api/messages`.
2. **Entra ID → App registrations → VIRA's app → Authentication → Web → Redirect URIs**: add `https://viratest.bqubeglobal.com/auth/callback`.
3. **API permissions** stay as they are, with admin consent. The newer features rely on these application permissions, which VIRA already uses elsewhere:
   - **Mail.Send:** decision, manager-approval and feedback emails
   - **User.Read.All:** profiles, and finding a person's manager for manager approval
4. **Teams app package:** `teams_package/manifest.json` already lists `viratest.bqubeglobal.com` in `validDomains`. If you used a different name, add it there, run `package_teams.py`, and upload the new package in the Teams admin center.

---

## 10. Check that everything works

| Check | How | Expected |
|---|---|---|
| Web app | `https://viratest.bqubeglobal.com/app` | Microsoft sign-in, then the chat |
| Teams | Message VIRA in Teams | A reply (if not: messaging endpoint, step 9.1) |
| Database | VIRA log on start | No `[Access]` or SQL errors; tables exist |
| Flipbook | Upload a Word or PowerPoint file | Flipbook opens (needs LibreOffice) |
| Access request | Request a module set to *Manager approves* | Email to the manager with Approve/Reject; the buttons open `https://viratest…/access?approve=…` |
| Feedback | *Rate VIRA Web*, submit | "We've emailed you a copy" and the email arrives from `VIRA_MAIL_FROM` |
| Admin | Sign in as an admin | *Roles and permissions* and *App feedback* in the menu; not visible to others |

---

## 11. Running it day to day

- **Logs:** `D:\vira-data\logs\vira.log`. To see them in CloudWatch, install the CloudWatch agent and add that file as a log source (log group `vira/app`).
- **Alarms (CloudWatch):** ALB *UnHealthyHostCount > 0*, EC2 *CPUUtilization > 85%* for 15 min, RDS *FreeStorageSpace* low, and EC2 disk space on `D:` (through the agent).
- **Backups:**
  - RDS automated backups (step 4).
  - **AWS Backup** daily plan for the EC2 instance's volumes (flipbooks and web chat files live on `D:`).
- **Updating VIRA:**

  ```powershell
  cd C:\vira\app
  git pull
  .\venv\Scripts\pip install -r requirements.txt
  Restart-Service VIRA
  ```

  New tables and columns are added automatically on start. To prepare the database beforehand, run `sql/vira_migrate.sql`.
- **Windows updates:** use *Systems Manager → Patch Manager* with a weekly maintenance window outside working hours.

---

## 12. Security checklist

- [ ] `PLAYGROUND` is **not** set on the server (it turns off Teams authentication)
- [ ] `.env` is only on the server and in Secrets Manager; never in Git
- [ ] RDS is not publicly accessible; 1433 is open only to `vira-app`
- [ ] Port 8082 is open only to the load balancer; no RDP from the internet
- [ ] `VIRA_WEB_SECRET` is a new random value, different from your laptop's
- [ ] `devTools\` (playground chat logs) is not on the server
- [ ] `VIRA_ADMINS` lists only the right people
- [ ] Rotate `MICROSOFT_APP_PASSWORD` and the Anthropic key before they expire, and update the secret and `.env`

---

## Appendix A: Running on Linux instead

VIRA also runs on Linux (e.g. Ubuntu 24.04 on EC2, usually cheaper than Windows). Differences:

1. **One code change:** `requirements.txt` pins `pywin32`, which doesn't install on Linux. Change that line to

   ```
   pywin32==312; sys_platform == "win32"
   ```

   Flipbooks then always use LibreOffice (the Word/PowerPoint route is Windows-only).
2. Install the system packages: `python3.13`, `python3.13-venv`, **`msodbcsql18`** (from Microsoft's package repository), `unixodbc`, `libreoffice-core`, `libreoffice-writer`, `libreoffice-impress`.
3. Settings: `LIBREOFFICE_PATH=/usr/bin/soffice`, and Linux paths for `FLIPBOOK_STORAGE` and `WEBCHAT_STORAGE` (e.g. `/var/lib/vira/flipbooks`).
4. Run it as a **systemd** service instead of NSSM (`ExecStart=/opt/vira/app/venv/bin/python app.py`, `WorkingDirectory=/opt/vira/app`, `Restart=always`, `EnvironmentFile=/opt/vira/app/.env`).
5. Replace the Task Scheduler report with a cron entry or an EventBridge Scheduler rule.

Everything else (RDS, load balancer, certificate, DNS, Microsoft settings) is the same.

## Appendix B: Settings you might also need

| Setting | Default | What it does |
|---|---|---|
| `VIRA_SESSION_HOURS` | `8` | How long a web sign-in lasts |
| `WEBCHAT_MAX_UPLOAD_MB` | `50` | Largest file in the web chat |
| `WEBCHAT_DOWNLOAD_DAYS` | `7` | How long generated files can be downloaded |
| `FLIPBOOK_MAX_MB` / `FLIPBOOK_MAX_PAGES` | `50` / `300` | Flipbook limits |
| `FLIPBOOK_RETENTION_DAYS` | `7` | When flipbooks are deleted |
| `FLIPBOOK_WATERMARK` | `Generated by VIRA` | Text on every flipbook page |
| `PASSWORD_REMINDER_ENABLED` / `PASSWORD_REMINDER_HOUR_UTC` | `false` / `7` | Password-expiry reminders |
| `REPORT_SENDER_EMAIL` / `REPORT_RECIPIENT_EMAILS` | none | Daily chat-log report |
| `ALLOWED_MAILBOX_DOMAINS` | `bqubeglobal.com` | Domains for new mailbox requests |
| `SHAREPOINT_HOST` | `bqubeglobal.sharepoint.com` | Knowledge search |
