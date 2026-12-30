# Running VIRA in Docker

VIRA (the Teams bot, the web app, flipbooks, access requests and app feedback) runs in one container. The files are:

| File | What it is |
|---|---|
| `Dockerfile` | The image: Python 3.13 on Debian, SQL Server ODBC Driver 18, LibreOffice (Word/PowerPoint → PDF for flipbooks), fonts. Runs as a normal user, port **8082** |
| `.dockerignore` | Keeps `.env`, `venv`, `devTools`, uploads and other local files out of the image |
| `docker-compose.yml` | Runs VIRA, optionally with a SQL Server container for local testing |

The image holds the code only. **Settings** (`.env`) are passed in when the container starts, and **files** (flipbooks, web chat uploads) live in a volume mounted at `/data`.

---

## Before you start: the database login

Today VIRA signs in to SQL Server with your Windows account (`MSSQL_USER` and `MSSQL_PASSWORD` are empty). **A container can't use Windows sign-in**, so it needs a SQL Server login:

```sql
-- in SSMS, on the SQL Server VIRA uses
CREATE LOGIN vira_app WITH PASSWORD = '<a strong password>';
USE VIRA_Test;
CREATE USER vira_app FOR LOGIN vira_app;
ALTER ROLE db_owner ADD MEMBER vira_app;   -- VIRA creates and upgrades its own tables
```

Then in `.env`:

```
MSSQL_SERVER=<server>          # see below
MSSQL_DATABASE=VIRA_Test
MSSQL_USER=vira_app
MSSQL_PASSWORD=<the password>
```

| SQL Server | `MSSQL_SERVER` |
|---|---|
| The SQL Server container in this compose file | `db` |
| SQL Server Express on the same Windows computer as Docker | `host.docker.internal,1433`. Turn on **SQL Server and Windows Authentication mode** and **TCP/IP** (port 1433) in SQL Server Configuration Manager, then restart SQL Server |
| Amazon RDS | the RDS endpoint, e.g. `vira-db.xxxx.eu-west-1.rds.amazonaws.com` |

---

## Run it on your computer

Install **Docker Desktop**, then from the `VIRA_Test` folder:

```powershell
docker compose up -d --build        # build the image and start VIRA
docker compose logs -f vira         # watch it start; Ctrl+C stops watching, not VIRA
```

VIRA is at <http://localhost:8082/app>. The log should say *"Starting server with Microsoft Bot Authentication enabled."*

**With a SQL Server container as well** (nothing installed on your computer). Add these to `.env`:

```
MSSQL_SERVER=db
MSSQL_USER=sa
MSSQL_PASSWORD=<strong password: 8+ characters, upper and lower case, a digit>
MSSQL_SA_PASSWORD=<the same password>
```

and start with the `localdb` profile:

```powershell
docker compose --profile localdb up -d --build
```

VIRA creates the `VIRA_Test` database and all its tables on first start.

**Agents Playground:** to test the bot with `agentsplayground`, add `PLAYGROUND=true` to `.env` and restart (`docker compose up -d`). Remove it again afterwards: it turns off Teams authentication.

**Everyday commands**

```powershell
docker compose ps                    # is it running and healthy?
docker compose restart vira          # restart after changing .env
docker compose up -d --build         # after pulling new code
docker compose down                  # stop (files and database are kept in volumes)
docker compose exec vira bash        # a shell inside the container
```

---

## Run it on AWS

Two ways. Both use the same image, and the database, load balancer, certificate, DNS and Microsoft settings are as in [deploy-aws.md](deploy-aws.md) (steps 3, 4, 8 and 9).

### Option 1: one EC2 instance with Docker (simplest)

1. Launch **Amazon Linux 2023** on `t3.large` with a 30 GB disk, security group `vira-app` (port 8082 from the load balancer only), and an IAM role with `AmazonSSMManagedInstanceCore`.
2. Connect with Session Manager and install Docker and Git:

   ```bash
   sudo dnf install -y docker git
   sudo systemctl enable --now docker
   sudo mkdir -p /usr/local/lib/docker/cli-plugins
   sudo curl -sSL https://github.com/docker/compose/releases/latest/download/docker-compose-linux-x86_64 \
        -o /usr/local/lib/docker/cli-plugins/docker-compose
   sudo chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
   ```

3. Get the code, add `.env` (from Secrets Manager; see deploy-aws.md step 6), and start:

   ```bash
   sudo git clone --branch tadesina https://github.com/BQUBE-AI/VIRA_Test.git /opt/vira && cd /opt/vira
   sudo nano .env                      # paste the settings; chmod 600 afterwards
   sudo chmod 600 .env
   sudo docker compose up -d --build
   ```

4. Point the load balancer's target group (instance type, port **8082**, health check `/`, success codes `200-399`) at the instance.

`restart: unless-stopped` brings VIRA back after a reboot. The `vira-data` volume is on the instance's disk, so back it up with **AWS Backup** (EBS snapshots).

### Option 2: Amazon ECS on Fargate (no server to manage)

1. **ECR:** create a repository `vira`, then build and push from your computer:

   ```powershell
   $acct = "<account id>"; $region = "eu-west-1"; $repo = "$acct.dkr.ecr.$region.amazonaws.com/vira"
   aws ecr get-login-password --region $region | docker login --username AWS --password-stdin "$acct.dkr.ecr.$region.amazonaws.com"
   docker build --platform linux/amd64 -t "${repo}:1.0" .
   docker push "${repo}:1.0"
   ```

2. **EFS** (shared, persistent storage for `/data`): create a file system in the VIRA VPC with an **access point**: path `/vira-data`, owner and POSIX user **UID 10001, GID 10001**, permissions `750`. Its security group allows NFS (TCP 2049) from the VIRA task's security group.
3. **Secrets:** keep the settings in Secrets Manager as one secret (`vira/prod/env`, one key per setting).
4. **Task definition** (Fargate, Linux/X86_64):
   - CPU **1 vCPU**, memory **4 GB** (LibreOffice and page rendering need room)
   - Container `vira`: image `<repo>:1.0`, port **8082**
   - **Secrets:** each setting from the secret, e.g. name `ANTHROPIC_API_KEY`, value from `arn:aws:secretsmanager:<region>:<acct>:secret:vira/prod/env-xxxx:ANTHROPIC_API_KEY::`
   - Do **not** set `PLAYGROUND`
   - Volume: EFS file system with the access point and **transit encryption** on, mounted at **`/data`**
   - Logging: `awslogs`, log group `/ecs/vira`
   - Task role: none needed. Execution role: `AmazonECSTaskExecutionRolePolicy` plus `secretsmanager:GetSecretValue` on the secret
5. **Service:** launch type Fargate, **desired tasks 1**, private subnets (with a NAT gateway), load balancer = the ALB, target group type **IP**, port 8082, health check `/` with success codes `200-399`. Deployment: minimum healthy **100%**, maximum **200%** (the new task starts before the old one stops).
6. **Updating:** build and push a new tag (`:1.1`), create a new task definition revision with it, and update the service.

> Run **one** task. VIRA keeps some state in memory (permission caches, background jobs such as flipbook clean-up and password reminders), so two copies at once would repeat that work. During a deployment the two overlap for a minute; that's fine.

---

## Good to know

- **Settings in the image:** none. `.env` is in `.dockerignore`. Pass settings at run time (`env_file`, or ECS secrets).
- **Times** are shown in `TZ`, by default `Africa/Lagos`. Change it in `.env` (e.g. `TZ=Europe/London`).
- **Word and PowerPoint files** are converted with LibreOffice in the container. Password-protected Office files can't be converted that way, so ask people to upload a PDF instead (VIRA tells them so).
- **Fonts:** the image has Carlito and Caladea (same sizes as Calibri and Cambria) and Liberation (Arial, Times New Roman), so converted documents keep their layout. Documents with other fonts may reflow slightly.
- **Daily chat-log report** (`send_daily_report.py`) isn't part of the image. It needs `pandas`, which isn't in `requirements.txt` (and isn't installed in the current venv either). To use it, add `pandas` and run it on a schedule with `docker compose run --rm vira python send_daily_report.py` (cron, or an EventBridge Scheduler rule running an ECS task).
- **`pywin32`** is only installed on Windows (`requirements.txt` has a `sys_platform == "win32"` marker), so the same `requirements.txt` works for the Windows server and the image.
