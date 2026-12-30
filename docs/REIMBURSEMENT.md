# Reimbursements

Staff claim back what they paid for work. They upload receipts, check what VIRA read, and send the claim. The manager, HR and Finance approve it, Finance pays it as usual, and records the payment in VIRA. It is part of VIRA: same server, sign-in, database and menu (**Business Document Services > Reimbursements**).

## Set it up

1. **Install the packages.** `pip install -r requirements.txt` adds one package, `rapidocr`, which reads the receipts. It brings its own models and needs no other program.
   On a server without internet, `offline_packages` doesn't hold it yet. On a computer with internet and the same Python version, run `pip download -r requirements.txt -d offline_packages`, then copy the folder over.
2. **Install [Ollama](https://ollama.com/download)** on the VIRA server, or on one it can reach, and get the model:

   ```
   ollama pull qwen2.5:3b
   ```

   With Docker Compose, use `docker compose --profile ollama up -d --build`, then `docker compose exec ollama ollama pull qwen2.5:3b`, with `OLLAMA_BASE_URL=http://ollama:11434` in `.env`.
   Ollama has no sign-in of its own, so only the VIRA server should be able to reach its port (11434).
3. **Copy the settings you need** from `.env.example` into `.env`. Restart VIRA.
4. **Say who approves.** In **Roles and permissions**, create two roles and give them to people, groups or departments:

   | Role | Module |
   |---|---|
   | HR approvers | Reimbursements: HR approval |
   | Finance approvers | Reimbursements: Finance approval and payment |

   Don't add these modules to an administrator role: VIRA ignores them there, so that IT can't approve payments by accident. Give each role to at least two people, because nobody can approve their own claim or two steps of the same claim. The person who gave Finance approval may also record the payment.
5. **Do the two checks below** before staff use it.

The tables (`dbo.Reimb...`) are created on first use.

## Check it before staff use it

The automated tests use a stand-in for SQL Server and a pretend Ollama. These two checks cover the real ones.

**1. The database.** Use an empty test database on a local SQL Server, never UAT or production. The test deletes the claims it makes.

```powershell
$env:VIRA_DB_TESTS = "1"; $env:MSSQL_SERVER = "localhost"; $env:MSSQL_DATABASE = "VIRA_Test"
python -m pytest tests/test_reimbursement.py -k sql_server -v
```

It should say `1 passed`. `skipped` means it did not run.

**2. How well receipts are read.** Try 10 to 20 of your own receipts. This saves nothing:

```
python reimbursement_ai.py receipt.jpg
```

It prints the text, the details and anything left empty. If the text is right but the details are poor, try a larger model (`ollama pull qwen2.5:7b`, then `OLLAMA_MODEL=qwen2.5:7b`).

## How a claim moves

| Status | Who acts | Next |
|---|---|---|
| Draft | The employee adds receipts and confirms the details of each | Waiting for manager |
| Waiting for manager | Their manager in Microsoft Entra ID | Waiting for HR |
| Waiting for HR | Anyone with the HR role | Waiting for Finance |
| Waiting for Finance | Anyone with the Finance role | Ready to pay |
| Ready to pay | Finance pays outside VIRA, then records the date, method and reference | Paid |

- **Rejecting** needs a reason. The employee corrects the claim and sends it again: all approvals are asked for again, and the number and history stay.
- **Until Finance approves**, the employee can take the claim back to correct it, or cancel it.
- **No usable manager** (none listed, account disabled, or the CEO/COO): VIRA asks the next manager up. If there is none, HR takes the claim first, and approvers see that no manager approved it.
- **If Microsoft's directory can't be read**, the claim isn't sent and the employee is asked to try again.
- **One currency per claim.** Reports never add currencies together. An Excel export holds at most 10,000 receipts; a longer period is refused, not cut short.

## How receipts are read

1. PDF, JPG and PNG files are accepted by their content, not their name: up to 10 MB each, 10 per claim, 10 pages per PDF. Files locked with a password are refused, and so are PDFs that take too long to open.
2. The text is read on the VIRA server. PDFs that already hold text use it directly.
3. Ollama turns the text into merchant, date, invoice number, currency, amounts, category and items.
4. VIRA looks for every value in the receipt's text. **What isn't there is left empty** and named. A "$" alone doesn't say which dollar, so the currency stays empty. Sums that don't add up are pointed out, never corrected. The category is a suggestion.
5. The employee confirms every receipt. Approvers see what was changed, and possible duplicates in the same claim and in others.

Receipts and their text go to no cloud service. If Ollama is down, the employee fills in the details by hand; **Read again** tries once more.

## Who sees what

A claim, its receipts and its history are visible to the employee, the manager it was sent to, anyone who decided on it, and HR and Finance once it reached them. For everyone else, administrators included, it doesn't exist. Merchants, notes, reasons, receipt text and payment references are encrypted in the database (see [CHAT_ENCRYPTION.md](CHAT_ENCRYPTION.md)). The receipt files are stored in the database without that encryption, like the files of access requests.

## When something goes wrong

| What people see | What to do |
|---|---|
| "The local AI isn't available right now" | Is Ollama running? Is `OLLAMA_BASE_URL` right, as seen from the VIRA server? |
| "The local AI model isn't installed" | `ollama pull` the model in `OLLAMA_MODEL` |
| "The local AI took too long" | Raise `OLLAMA_TIMEOUT_SECONDS`, or use a smaller model or a faster server |
| Receipts stay on "Waiting to be read" | Is VIRA's log saying "Receipt reader paused"? Is `REIMBURSEMENT_READER` off on every server? |
| "VIRA found nobody to tell about the next step" | Give someone the HR or Finance role (step 4) |
| A claim is stuck with someone who is away | The employee takes it back and sends it again after the manager in Entra ID is changed |

## Try it without Microsoft, SQL Server or Ollama

```powershell
pip install pytest
python tests/e2e/reimbursement_server.py      # http://127.0.0.1:8098, made-up people, temporary data
python -m pytest tests/test_reimbursement.py
```

## Not included

VIRA doesn't move money, convert currencies, approve from a Teams card or send reminders.
