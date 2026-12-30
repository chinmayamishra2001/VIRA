# Protecting master and reviewing changes

Only a repository **admin** can apply these settings. Everyone else follows the "Day-to-day" steps at the end.

## Why

- A change pushed straight to master goes out with the next deploy, without a test run or a second pair of eyes.
- The **Tests** workflow (`.github/workflows/tests.yml`) compiles every file and runs the test suite on each push and
  pull request. It only protects master once master *requires* it to pass.

## 1. Protect master (admin, about 5 minutes)

GitHub → the repository → **Settings → Rules → Rulesets → New ruleset → New branch ruleset**.
(On an older plan the same options are under **Settings → Branches → Add branch protection rule**.)

| Setting | Value |
|---|---|
| Ruleset name | `master` |
| Enforcement status | **Active** |
| Target branches | **Include default branch** (master) |
| Restrict deletions | On |
| Block force pushes | On |
| Require a pull request before merging | On |
| · Required approvals | **1** |
| · Dismiss stale pull request approvals when new commits are pushed | On |
| · Require approval of the most recent reviewable push | On (the author can't approve their own last change) |
| · Require conversation resolution before merging | On |
| Require status checks to pass | On |
| · Status check | **`test`** (shown as *Tests / test*; it appears in the list after the workflow has run once) |
| · Require branches to be up to date before merging | On |

Save it.

### Let the two VIRA workflows keep working

- **Features PDF** (`features-pdf.yml`) commits the rebuilt PDF back to the branch that was pushed, master included.
  With the ruleset on, that commit to master is refused. Choose one:
  - in the ruleset, **Bypass list → Add bypass → Repository admin / GitHub Actions** (simplest), or
  - change its trigger to `branches-ignore: [master]`, so the PDF is rebuilt on the working branch and reaches master
    through the pull request.
- **Master sync** (`master-sync.yml`) only pushes to the other branches, so it is not affected.

## 2. Code owners (optional)

Create `.github/CODEOWNERS` to ask specific people to review specific areas, for example:

```
# Every change: one of the maintainers
*                     @<maintainer-1> @<maintainer-2>
# Sign-in, access and encryption: the security owner too
web_auth.py           @<security-owner>
access_module.py      @<security-owner>
chatlog_crypto.py     @<security-owner>
idp_*.py              @<security-owner>
terraform/            @<security-owner>
```

Then tick **Require review from Code Owners** in the ruleset.

## 3. Secrets

- **Settings → Code security → Secret scanning** and **Push protection**: On. A push that contains a key or password
  is stopped before it reaches GitHub.
- `.env` is in `.gitignore`. Never commit it. Server secrets live in the server's environment or AWS Secrets Manager.

## Day-to-day (everyone)

1. Work on your own branch (for example `tadesina`). Never commit to master directly.
2. Before pushing, run:
   ```
   python -m compileall -q -x "offline_packages|devTools|venv|\.venv" .
   python -m pytest -q
   ```
3. Push your branch and open a pull request into master
   (`https://github.com/Bqubeglobal/VIRA_Test/compare/master...<your-branch>`).
4. Wait for the **Tests** check to go green, then ask a colleague to review.
5. The reviewer looks for: tests for the change, no secrets or personal data, no chat text in logs, and modules only
   shown to people who have access to them.
6. Merge when approved. The master-sync workflow then brings master into every other branch.
7. Before a release, also run the browser and database checks on a developer machine against the **local** test
   database (never UAT or production):
   ```
   set VIRA_E2E=1
   set VIRA_TEST_MSSQL_SERVER=<your local SQL Server>
   python -m pytest -q tests/e2e
   ```
