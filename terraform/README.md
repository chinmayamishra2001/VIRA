# VIRA UAT on AWS: CloudFront + ECS Fargate + EFS (Terraform)

Deploys VIRA's web app (`/app`) as one Fargate task in the **existing** UAT VPC. Terraform creates only VIRA's resources;
the VPC, subnets, NAT gateway and SQL Server already exist. There is no custom domain yet: VIRA is served at
CloudFront's own `https://<id>.cloudfront.net` address.

```
 Browsers ──HTTPS──► CloudFront  https://<id>.cloudfront.net  (AWS certificate; static files cached, rest passed through)
                           │  VPC origin (AWS network, no public load balancer)
                           ▼
                 Internal ALB (private subnets, HTTP 80, only CloudFront allowed in)
                           │  /api/messages → 404 (web-only UAT; Teams off)
                           │  everything else → HTTP 8082
                           ▼
                 ECS Fargate task "vira" (private subnets, 1 vCPU / 4 GB, desired count 1)
                   │  /data ──NFS/TLS──► EFS (access point /vira-data, UID 10001)
                   ├──► existing SQL Server (1433)
                   └──► NAT ──► Graph, login.microsoftonline.com, Gemini, Freshservice, Azure AI Search
 Settings: plain values in the task definition; keys/passwords from Secrets Manager "vira/uat/env"
 Logs: CloudWatch /ecs/vira-uat     Image builds: CodeBuild vira-uat-image (from GitHub)
```

| File | Creates |
|---|---|
| `ecr.tf` | ECR repository `vira-uat` (immutable tags, scan on push, keep last 20) |
| `codebuild.tf` | GitHub connection and CodeBuild project `vira-uat-image`: builds the image from the `tadesina` branch in AWS and pushes it to ECR (`codebuild/buildspec.yml`) |
| `secrets.tf` | Empty Secrets Manager secret `vira/uat/env` (you fill it; values never touch Terraform state) |
| `efs.tf` | Encrypted EFS with backups, mount targets in the private subnets, access point, policy (task role + TLS only) |
| `iam.tf` | Execution role (pull image, logs, read the secret) and task role (EFS, ECS Exec, and the IDP's JWT secret when `idp_jwt_secret_arn` is set) |
| `security_groups.tf` | ALB (CloudFront only), task and EFS groups; optional 1433 rule on the existing DB group |
| `alb.tf` | Internal ALB, HTTP listener, target group, `/api/messages` block |
| `cloudfront.tf` | CloudFront VPC origin and distribution (no caching except `/static/*`; forwards the browser's Host header, which VIRA's cross-site check needs) |
| `ecs.tf` | Cluster, log group, task definition, service (rolling deploy with automatic rollback) |

State is in the S3 bucket `vira-terraform-state-912564796433` (see `versions.tf`).

## Before you start

- Terraform ≥ 1.10, AWS CLI v2, PowerShell. **No Docker needed**: CodeBuild builds the image in AWS.
  (`scripts/push-image.ps1` is there if you do have Docker and prefer to build locally.)
- Signed in: `aws login --region eu-west-1` (sessions expire daily). Terraform uses the `vira-uat` profile:
  `$env:AWS_PROFILE = "vira-uat"`.
- Behind Zscaler: `AWS_CA_BUNDLE` must point to a bundle with the Zscaler root certificates.
- Someone who can **install GitHub apps on the `BQUBE-AI` organisation**, to give AWS access to `VIRA_Test` once.
- IDs of the UAT VPC, two private subnets (with a NAT route), and the DB's security group.
- A **SQL Server login** for VIRA (containers can't use Windows sign-in). See `docs/docker.md` → "Before you start".
- Your current `.env` values, and access to VIRA's Entra ID app registration.

Windows PowerShell 5.1 splits `-target=name.with.dots`; keep the quotes around `'-target=...'` as below.

## Phase 1: repository, secret, GitHub connection, image

**1a. Create the first resources**

```powershell
cd terraform
copy terraform.tfvars.example terraform.tfvars   # fill it in
terraform init
terraform apply '-target=aws_ecr_repository.vira' '-target=aws_secretsmanager_secret.env' '-target=aws_codestarconnections_connection.github'
```

**1b. Things to do by hand**

1. **GitHub access:** in GitHub, `https://github.com/organizations/BQUBE-AI/settings/installations` → *AWS Connector
   for GitHub* → **Configure** → give it access to **VIRA_Test** (install it first if it isn't listed). Needs an
   organisation owner.
2. **GitHub connection:** AWS console → CodeBuild → *Settings → Connections* (eu-west-1) → `vira-uat-github`
   (*Pending*) → **Update pending connection** → under *GitHub Apps* pick **BQUBE-AI** (not a personal account) →
   **Connect**. The status becomes *Available*.
3. **Secret:** fill `vira/uat/env` with the keys and passwords as JSON. Every key in `secret_keys` must be present, or
   the task won't start. This asks for each value without echoing it and deletes the temporary file afterwards
   (leave `VIRA_WEB_SECRET` empty to generate one):

   ```powershell
   $keys = "MICROSOFT_APP_ID","MICROSOFT_APP_PASSWORD","MICROSOFT_APP_TENANT_ID","GEMINI_API_KEY","FRESHSERVICE_API_KEY","AZURE_SEARCH_API_KEY","MSSQL_PASSWORD","VIRA_WEB_SECRET","VIRA_WEBHOOK_KEY"
   $h = [ordered]@{}
   foreach ($k in $keys) {
     $s = Read-Host -AsSecureString $k
     $v = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
     if ($k -eq "VIRA_WEB_SECRET" -and -not $v) { $v = [Convert]::ToBase64String((1..48 | ForEach-Object { Get-Random -Maximum 256 }) -as [byte[]]) }
     $h[$k] = $v
   }
   $f = Join-Path $env:TEMP "vira-secret.json"
   [IO.File]::WriteAllText($f, ($h | ConvertTo-Json -Compress), (New-Object Text.UTF8Encoding($false)))
   aws secretsmanager put-secret-value --region eu-west-1 --secret-id vira/uat/env --secret-string "file://$f" --query VersionId --output text
   Remove-Item $f
   ```

**1c. Build the image (after the connection is *Available*)**

```powershell
terraform apply '-target=aws_codebuild_project.image'
cd ..
.\terraform\scripts\build-image.ps1 -Tag uat-0001     # same tag as image_tag in terraform.tfvars
```

The script starts CodeBuild, prints a console link to the live log, and waits. It ends with
*Image built and pushed with tag uat-0001*.

## Phase 2: everything else

```powershell
terraform -chdir=terraform apply
terraform -chdir=terraform output
```

Creates EFS, the internal ALB, CloudFront and the ECS service. CloudFront takes 5 to 15 minutes to deploy.

1. **Entra ID:** App registrations → VIRA → Authentication → Web → add the `entra_redirect_uri` output
   (`https://<id>.cloudfront.net/auth/callback`). Until then, sign-in fails with a redirect URI error.
2. **Database:** if `db_security_group_id` was left null, ask the DB owner to allow TCP 1433 from `task_security_group_id`.
3. **SharePoint group sync:** VIRA rebuilds `/data/sharepoint_group_map.json` every hour (`sharepoint_group_sync.py`),
   signing in to SharePoint as the VIRA app with a certificate held in the secret as `SHAREPOINT_CERT_PEM`.
   - Create it once: `python terraform\scripts\new-sharepoint-cert.py` (needs `pip install cryptography`). It stores the
     certificate and key in the secret and saves the public `.cer` to Downloads.
   - Upload the `.cer` in Entra → App registrations → VIRA → Certificates & secrets → Certificates.
   - It's valid 2 years. To renew: run it again with `--replace`, upload the new `.cer`, apply (new task), delete the old
     certificate in Entra.
   - Without a working certificate, the map goes stale after 2 hours and knowledge search hides documents that are
     shared only through SharePoint groups (it never shows more than it should).
   - Logs: lines starting `[SharePoint Sync]`.

## Check it works

| Check | Expected |
|---|---|
| `aws ecs describe-services --cluster vira-uat --services vira-uat --query "services[0].deployments"` | One `PRIMARY` deployment, `rolloutState: COMPLETED` |
| CloudWatch log group `/ecs/vira-uat` | *"Starting server with Microsoft Bot Authentication enabled."*; no SQL errors |
| `<public_url>/app` | Microsoft sign-in, then the chat |
| `<public_url>/api/messages` | `404 Not found` (Teams endpoint blocked) |
| Upload a Word/PowerPoint file as a flipbook | Opens (LibreOffice in the image; files on EFS) |
| Force a new task (`aws ecs update-service --cluster vira-uat --service vira-uat --force-new-deployment`) | Flipbooks and uploads still there afterwards |

## Releasing a new version

```powershell
# after the new code is pushed to the tadesina branch on GitHub
.\terraform\scripts\build-image.ps1 -Tag uat-0002
# terraform.tfvars: image_tag = "uat-0002"
terraform -chdir=terraform apply
```

CodeBuild builds whatever is on GitHub, not your local copy: push first. To build another branch once:
`build-image.ps1 -Tag uat-0003 -Branch some-branch`.

The new task starts, passes the health check, then the old one stops. If the new one keeps failing, ECS rolls back.

## Troubleshooting

- **Image build fails:** the script prints the last log lines; the full log is at the console link it printed, or
  `aws logs tail /codebuild/vira-uat-image --since 1h`. `authorization failed for primary source` means the GitHub app
  on `BQUBE-AI` doesn't have access to `VIRA_Test` (Phase 1b, step 1) or the connection is linked to a personal
  account. A tag that already exists is refused (tags are immutable: pick a new one).
- **CloudFront shows 502/504:** the task isn't healthy yet (check the target group and `/ecs/vira-uat`), or a single
  request took longer than CloudFront's 60-second origin timeout.
- **Web app says a request was blocked / 403 on actions:** CloudFront must forward the browser's Host header
  (`Managed-AllViewer` origin request policy in `cloudfront.tf`); VIRA compares it with the Origin header.
- **Task stops right away:** `aws ecs describe-tasks ... --query "tasks[0].stoppedReason"`. `ResourceInitializationError`
  with *secrets* means a key from `secret_keys` is missing in the secret JSON; with *EFS* check the mount targets and the
  EFS security group.
- **Unhealthy target:** check the log group. Most often the database: wrong `MSSQL_SERVER`, no 1433 rule, or a login
  that doesn't exist.
- **Shell in the task:**
  `aws ecs execute-command --cluster vira-uat --task <task-id> --container vira --interactive --command "bash"`
  (needs the Session Manager plugin for the AWS CLI).
- **Settings change:** change `environment_variables` (plain) or the secret, then
  `aws ecs update-service --cluster vira-uat --service vira-uat --force-new-deployment` (secrets are read at task start).

## Notes

- **One task only.** VIRA keeps background jobs and caches in memory; `desired_count` is validated to 0 or 1.
- **Never set `PLAYGROUND`.** A Terraform `check` warns if it appears in `environment_variables`.
- **Custom domain later:** request an ACM certificate for the name **in us-east-1** (CloudFront only uses that
  region), add `aliases` and `viewer_certificate { acm_certificate_arn = ... }` to the distribution, point a CNAME at
  the distribution, then update the Entra redirect URI (`VIRA_PUBLIC_URL` follows the distribution if you change
  `local.public_url`).
- **Teams later:** set `enable_teams_endpoint = true` and set the Azure Bot messaging endpoint to
  `<public_url>/api/messages`.
- **Translations** that VIRA generates at run time are written into the image (`static/i18n`) and are lost when the task
  is replaced; they're regenerated on demand.
- **Daily chat-log report** isn't scheduled here: `send_daily_report.py` needs `pandas`, which isn't in
  `requirements.txt`.

## Vira IDP sign-in key (read at run time)

VIRA signs each person in to the Vira IDP with the IDP's own `JWT_SECRET` (see `idp_auth.py`). The key stays in the
**IDP's own secret** in this AWS account and is never copied anywhere: not into VIRA's secret (`vira/uat/env`), not into
`secret_keys`, not into any env file. Terraform picks the secret by `environment` (`uat`/`test` ->
`omniparse-idp/app`, `prod` -> `omniparse-idp/app-prod`, field `JWT_SECRET`; `local.idp_secrets` in `main.tf`) and

- passes its ARN (an address, not the key) to the container as `IDP_JWT_SECRET_ARN`, and
- lets the task role call `secretsmanager:GetSecretValue` on that one secret only (TEST and PROD never on the same
  task), plus `kms:Decrypt` on `idp_jwt_secret_kms_key_arn` if the secret uses a customer-managed key.

The app reads the key in the background at start-up, keeps it in memory only, and reads it again every 6 hours or
when the IDP refuses a pass (the key was rotated). Until it has the key, VIRA uses the shared `IDP_TOKEN`. The log
shows `Read the IDP key from AWS Secrets Manager.` (never the key), or the AWS error code (e.g.
`AccessDeniedException`). `idp_jwt_secret_arn` overrides the secret (`"off"` turns it off).
