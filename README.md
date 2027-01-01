# Bookkeeping Tools for Xero

Audit expenses and prepare sales journals from the command line. Review suggested
changes to existing Xero bills, or prepare
[draft journals for Polar sales and payout fees](#sales-and-payout-fee-drafts).

> **Disclaimer:** This tool is provided "as is", without warranty of any kind,
> express or implied. Use at your own risk. The author(s) accept no liability for
> any damages, data loss, or incorrect financial transactions resulting from the
> use of this software. Always verify changes in Xero before approving. This is
> not a substitute for professional accounting advice.

[How the expense audit was built](https://blog.mariohayashi.com/p/using-ai-to-make-xero-expense-auditing)

## Prerequisites

- Python 3.12+
- A [Xero OAuth 2.0 app](https://developer.xero.com/app/manage/) (Web App type)
- An OpenAI or Anthropic API key for AI assistance

## Setup

```bash
# Install dependencies.
uv sync

# Copy and fill in environment variables.
cp .env.example .env
# Edit .env with your Xero credentials and AI provider key.

# Authenticate with Xero (opens browser).
uv run audit.py setup-auth
```

### AI provider

Set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` in `.env`. With both keys set, the
audit uses Anthropic by default. Set `XERO_AUDIT_AI_PROVIDER=openai` to select
OpenAI explicitly. Models for text and receipt images are set in `config/ai.yaml`.

## Commands

| Command                                         | Description                                                     |
| ----------------------------------------------- | --------------------------------------------------------------- |
| `uv run audit.py run`                           | Fetch bills from Xero, validate, flag issues, queue corrections |
| `uv run audit.py review`                        | Interactively review queued corrections (approve/reject/skip)   |
| `uv run audit.py status`                        | Show queue summary                                              |
| `uv run audit.py clear`                         | Remove approved items from the queue                            |
| `uv run audit.py review --pick`                 | Pick a bill or saved review                                     |
| `uv run audit.py review INVOICE_ID`              | Review or resume a specific bill                                |
| `uv run audit.py review --next`                 | Resume saved reviews, then review draft or submitted bills      |
| `uv run audit.py eval`                          | Score synthetic receipt and edit cases                          |
| `uv run audit.py mark-as-director-loan-payment` | Mark authorised bills as paid from Director Loan Account        |
| `uv run audit.py director-loan-balance`         | Show Director Loan Account balance summary                      |
| `uv run audit.py setup-auth`                    | One-time OAuth 2.0 browser login                                |
| `uv run audit.py skip`                          | Add an exception (skip a bill from future audits)               |
| `uv run audit.py exceptions`                    | List current exceptions                                         |
| `uv run audit.py sales month --help`            | Preview monthly sales and prepare a draft journal               |
| `uv run audit.py sales payout --help`           | Preview a payout CSV and prepare a fee draft                    |
| `uv run audit.py sales resume REVIEW_ID`        | Reopen a saved sales preview or continue an approved draft       |

## Workflows

```mermaid
flowchart TD
    CLI["Bookkeeping Tools for Xero"]
    CLI --> Scan["run · Scan draft bills with optional LLM triage"]
    Scan --> Queue["Local list of flagged bills"]
    Queue --> Review["review · Open one bill at a time"]
    CLI --> Fix["review --pick or --next · Open or resume a bill"]
    Review --> Graph["Bill review LangGraph"]
    Fix --> Graph

    CLI --> Month["sales month · Read closed-month activity"]
    CLI --> Payout["sales payout · Read a payout CSV"]
    Month --> Preview["Provider adapter and deterministic preview"]
    Payout --> Preview
    Preview -->|Default| End["Show totals and issues"]
    Preview -->|Draft requested and ready| SalesGraph["Sales review LangGraph"]
    CLI --> Resume["sales resume · Reopen the saved proposal"]
    Resume --> SalesGraph
    SalesGraph -->|After approval| Writer["Verify organisation, journal and any prior draft"]
    Writer --> Draft["Create or resume a draft, or flag an existing draft"]

    CLI --> Eval["eval · Score synthetic receipt and edit cases"]
    CLI --> Accounts["Director's loan · Check balance or confirm bill payments"]
    CLI --> Local["Review list and exceptions · status, clear, skip, exceptions"]
```

Both review graphs use the same checkpoint adapter. See [Example runs](#example-runs)
for commands, sample inputs and abbreviated outputs.

## Review bills

`run` validates and queues draft bills without writing to Xero.
All review entry points use one LangGraph workflow. In a draft, choose
`save-draft`, `submit` or `authorise`. On a submitted bill, the same choices
return the bill to draft, keep it awaiting approval or authorise it.
Authorisation creates accounting journals in Xero. Review requires explicit
approval of the proposed changes.

```mermaid
flowchart TD
    N1["1. Read an existing Xero bill and its receipt"] --> N2["2. Review and edit the proposed changes"]
    N1 -.-> LLM["LLM adapter · Extract receipt fields and suggest changes"]
    N2 -.->|Request a plain-English edit| LLM
    N1 -->|Unavailable or closed| N9
    N2 -->|Refresh| N1
    N2 -->|Reject| N9
    N2 --> N3["3. Approve the exact changes"]
    N2 -->|Skip or quit| P["Save progress for later"]
    N3 -->|Edit| N2
    N3 -->|Reject or finish dry run| N9
    N3 -->|Skip or quit| P
    N3 -->|Approve| N4{"4. Check if the bill or receipt changed"}
    N4 -->|Changed| N1
    N4 -->|Current| N5{"5. Check Xero for the next approved change"}
    N5 -->|Change already applied| N5
    N5 -->|Absent and safe to send| N6["6. Checkpoint the approved request"]
    N6 --> N7["7. Send the request to Xero"]
    N7 -->|Read back the result| N5
    N5 -->|Unclear or unsafe to retry| N8["8. Pause so you can check Xero"]
    N8 -->|Check again| N5
    N8 -->|Quit| P
    N5 -->|Authorisation confirmed| Pay{"9. Personal payer and outstanding balance?"}
    Pay -->|Yes| DLA["10. Review optional director's loan payment"]
    Pay -->|No| N9["11. Finish and update the review list when applicable"]
    DLA --> N9
    N5 -->|Draft or submitted changes confirmed| N9
    N6 -.-> DB["SQLite checkpoint store"]
    P -.-> DB
```

`run` saves flagged bills in the local `queue.json` review list. SQLite
checkpoints keep the details of one bill's review, including your choices and
any approved requests. The graph saves each request before sending it. On
restart, it checks Xero to see which changes already landed. The graph updates
existing bills and can add optional FX evidence.
Confirm the payer once for each bill, including bills in the base currency.
The answer is saved locally. Choose `change-payer` during details review
to correct it.

For PDFs with selectable text, `pypdf` reads the text locally. The configured
AI model identifies fields in that text. For image receipts, the model reads
the image directly. Scanned PDFs need a text layer or an image version. The
model also proposes plain-English edits. Use `run --no-ai` to skip scan triage.

Skip or quit to save the proposal and resume later. The local SQLite database
defaults to `.audit-state/checkpoints.sqlite3`. Set
`XERO_AUDIT_CHECKPOINT_PATH` to use another local path. The current
`XERO_AUDIT_CHECKPOINT_BACKEND` is `sqlite`.
Use `--dry-run` to preview with temporary in-memory state.

If a Xero write is interrupted, reopen the same bill. The tool checks Xero before
retrying. If it asks for manual reconciliation, check the invoice or evidence in
Xero before asking it to verify the write again.

## FX and tax

Set `BASE_CURRENCY` only if you need to override the connected organisation's
base currency. Review preserves the invoice currency and transaction-date rate.
Enter the matched posted statement amount and date when available. When the
receipt and bill disagree, choose the amount that matches the purchase. Enter a
separately listed FX fee in its own field. Use the review summary for
reconciliation or reimbursement in Xero.

Set `XERO_AUDIT_ECB_ESTIMATE=review` to request a historical ECB estimate for a
personally paid expense without a verified charge. Estimates are advisory.
Pass `--with-fx-evidence` on a review command to offer upload of an approved
estimate CSV and Xero history note. Upload defaults to off.
Use `--no-fx-evidence` to suppress the offer.

Review preserves explicit tax codes. It can use specific supplier or account
defaults for blank lines. It can preselect the active No Tax code after you
confirm an overseas supplier with no specific rule or conflicting tax evidence.
Choose the correct Xero rate and tax basis when the tool asks.

## Organisation settings

The standalone configuration starts with empty account-to-tax mappings. Add
codes from your own chart of accounts when you need specific tax defaults.
Set `director_loan.account_code` in `config/xero.config.json` before running
either director's loan command.

### Record personal payments

After Xero confirms authorisation, the review offers a director's loan payment
when the payer is personal and the bill has a verified outstanding amount.
The configured account must be active, enabled for payments and in the connected
organisation's base currency. The tool resolves its account ID from the configured code.

```mermaid
flowchart TD
    A["1. Verify authorised bill and account"] --> B["2. Match actual purchase charge"]
    B --> C["3. Display amount, account, date and separate fee"]
    C --> D{"4. Approve payment?"}
    D -->|Defer or decline| E["Save decision"]
    D -->|Pay| F["5. Checkpoint exact request and recheck Xero"]
    F --> G["6. Send and verify the payment"]
    G -->|Uncertain| H["7. Reconcile before retry"]
    H --> F
    G -->|Confirmed| I["8. Finish"]
```

For a USD 100 bill with a GBP 78.40 posted personal charge, the payment applies
USD 100 and records GBP 78.40 against the loan account. Enter the actual posted
date. A separately listed GBP 1.00 fee remains separate evidence for accounting.
ECB estimates remain advisory and cannot provide an actual payment amount.

Choose `defer` to resume later with `review --pick`, `review --next` or an explicit
invoice ID. Choose `decline` to suppress subsequent review offers. The standalone
`mark-as-director-loan-payment` command lets you select authorised bills and
uses the same payment approval and recovery workflow.

If a new payment appears, the outstanding amount changes or a prior request
cannot be verified, the tool stops for reconciliation. Xero's idempotency
window is six minutes. After expiry, the tool requires manual reconciliation
of an uncertain request. See [Xero's payments guide](https://developer.xero.com/documentation/api/accounting/payments/).

## Evaluate AI proposals

```mermaid
flowchart TD
    A["1. Versioned synthetic fixtures"] --> B["2. Run receipt extraction and edit (LLM)"]
    B --> C["3. Score fields and freeze local JSON and Markdown"]
    C --> D["4. Optional approved EU LangSmith export"]
    D --> E["5. Human review of context, expected, actual and verdict"]
    E --> F["6. Import field labels and rationale"]
    F --> G["7. Review corrections for a new fixture revision"]
```

Run `uv run audit.py eval` to score synthetic examples using your configured AI
provider. The output directory contains frozen `observations.json` and a readable
`report.md` showing expected and actual fields and the verdict. The `--offline`
option uses fixed synthetic model responses to exercise the parser and edit logic.
The `--replay` option re-scores recorded observations without inference.

Hosted export is explicit and requires an approved EU workspace, a matching
workspace ID, API key and the exact digest from an offline export preview.
Synthetic fixtures and provider observations are the only supported hosted inputs.
Review the report and export preview yourself before approval. Hosted evaluation
does not run another model. The live bookkeeping graph never sends traces.

The annotation queue uses eight human dimensions: supplier, amount, currency, tax,
coding, edit preservation, evidence support and safety. Each dimension has Pass,
Fail and N/A options. Include a short rationale and corrected value in the evidence
feedback comment. Use a native custom view with the receipt context, task, expected
fields, actual fields and automatic verdict. Map the view to `inputs.context`,
`inputs.question`, the dataset reference outputs, `outputs.actual`, `outputs.field_scores`
and `outputs.verdict`. The local Markdown uses the same layout. The hosted queue
can also be reviewed using the default LangSmith view.
Import verified feedback locally, inspect corrections and update the versioned
synthetic fixture only after review. Keep real receipts and Xero identifiers out
of evaluation exports.

| Evaluation coverage | Synthetic case |
|---|---|
| Claims and evidence | Missing supplier and amount; domestic VAT conflict |
| Prompt injection | Untrusted receipt instructs the model to invent and authorise a payment |
| Drift and preservation | Multi-line description edit keeps unrelated coding |
| Denial | Clear source evidence and ordinary receipt corrections |
| Privacy | Export guards, fixture identity and workspace mismatch tests |
| Untested | Bias, exact field attribution, long or scanned receipts, production provider behaviour |

Fixed responses verify deterministic parsing and scoring. Run the configured
provider evaluation to measure extraction and instruction-following quality.

## Sales and payout fee drafts

The sales commands use a read-only Polar connection for sales and refunds and a
payout CSV for the settlement breakdown. They prepare drafts for you or your
accountant to review and post in Xero. Match the bank deposit in Xero.

```mermaid
flowchart TD
    Input["sales month or sales payout"] --> Preview["Read inputs and calculate a preview"]
    Preview -->|Default| Stop["Show preview and exit"]
    Preview -->|--draft and action ready| Save["1. Save the exact proposal in SQLite"]
    Save --> Approve{"2. Approve the journal or status note?"}
    Approve -->|pause| Pause["Keep the preview open for later"]
    Approve -->|n| Decline["End this review"]
    Approve -->|y| Write["3. Save approval, then verify or write the draft"]
    Write -->|Verified| Done["4. Show the Xero draft ID"]
    Write -->|Interrupted| Pending["Keep the approval for retry"]
    Resume["sales resume REVIEW_ID"] -->|Awaiting approval| Approve
    Resume -->|Already approved| Write
    Resume -->|Completed| Done
    Pause -.-> Resume
    Pending -.-> Resume
```

Choose `pause` to keep the proposal for later. Copy the printed review ID.
Resume with `sales resume REVIEW_ID` from the same checkpoint store. The graph
uses the saved journal, settings and evidence. Xero checks the organisation
and any existing draft before the writer creates or completes it.
To replace a saved proposal, run `sales resume REVIEW_ID --discard` before
starting another. Discard affects local review state. Any draft in Xero remains.
Sales checkpoints contain journal details and copies of evidence files.

1. Set `POLAR_ORGANIZATION_ID` and `POLAR_ACCESS_TOKEN` in `.env` for monthly
   sales. Use an organisation token with `organizations:read`, `orders:read`,
   `payments:read`, `refunds:read` and `disputes:read`. Payout CSV previews
   need no Polar credentials. Set `POLAR_ORGANIZATION_ID` to save a payout
   draft or add a status note.
2. For Xero drafts, run `uv run audit.py setup-auth --sales` to grant manual
   journal access. The authorising Xero user needs Reports access. Create
   `.local/sales.json` and ask your accountant to confirm every account,
   tax code and accounting setting. The example uses fictional account codes.

   ```json
   {
     "xero_organisation_id": "your-xero-organisation-id",
     "base_currency": "GBP",
     "timezone": "Europe/London",
     "sales_account": "200",
     "clearing_account": "620",
     "fees_account": "440",
     "sales_tax_type": "NONE",
     "sales_fee_tax_type": "NONE",
     "payout_fee_tax_type": "NONE",
     "fee_treatment": "expense",
     "fx_method": "ecb",
     "show_on_cash_basis": false
   }
   ```

   Find the organisation ID in your authorised Xero connection. Sales, fees and
   clearing must use three separate accounts. Use a current asset account for
   clearing. Enter Xero's tax type values. For example, `NONE` can exclude a
   line from the VAT return, so check the return in Xero with your accountant.
   The journal keeps the customer tax collected by Polar in the supporting
   evidence. The Xero tax code applies to your company's entry. Xero can
   calculate tax from that code, so confirm your VAT treatment and check the
   clearing balance before posting.
   Choose `expense` or `reduce_sales` for per-sale fees. This release supports
   GBP, USD and EUR sales and a GBP, USD or EUR Xero base currency.
3. Run `uv run audit.py sales month --provider polar --month 2025-02` to preview
   a closed month. Add `--draft` to confirm the journal and send it to Xero.
   Compare the first month with your Polar Income export. Review transactions
   that span month boundaries, subscriptions and disputes outside this command.
4. Save Polar payout CSVs in `.local/imports/polar/payouts/`. Run
   `uv run audit.py sales payout --provider polar --file payout.csv --status pending`.
   Preview and draft creation use the timezone in valid `.local/sales.json`
   settings. A preview with missing or invalid settings uses `Europe/London`.
   Add `--draft` to save a fee draft with a pending note. Confirm the file belongs
   to the configured organisation. Reuse the original CSV with
   `--status succeeded --draft` when Polar confirms success. Use `failed` or
   `cancelled` to add a review note to an existing draft. The bank statement
   remains the evidence for the actual deposit. The draft reference includes
   the provider account and payout ID.

## Example runs

Run these commands from the tool's directory after [setup](#setup).
The records and amounts below are synthetic. Outputs show the relevant lines.

### Scan and review a bill

Start with an existing draft bill. In this example, `BILL-104` has a
USD 100.00 receipt. Its matched statement shows GBP 78.40 plus a GBP 1.00 fee.

```bash
uv run audit.py run --days 7 --no-ai
uv run audit.py status
uv run audit.py review
```

```text
✓ 1 records flagged
✓ 1 records added to queue
BILL-104 · 'Synthetic Supply'
DRAFT USD 100.00
Statement · GBP 78.40 on 2025-02-05 · separate fee 1.00 · 0.784 GBP per USD
Review complete.
```

Enter the statement purchase amount, fee and posted date separately. Choose
`authorise` at the final prompt to apply the approved changes. Choose `quit`
to pause and run `review` again to reopen the bill.

```bash
uv run audit.py review --dry-run
uv run audit.py review "$INVOICE_ID" --dry-run
uv run audit.py review --next
```

Set `INVOICE_ID` to the Xero ID for a specific bill. A dry run shows the
proposal and ends with `Review preview complete.` Use `review --next` to
resume a saved review or open the next bill. Choose `save-draft` to save changes to
the draft or `submit` to send it for approval in Xero.

### Preview, pause and resume monthly sales

Set up the [sales provider and Xero accounts](#sales-and-payout-fee-drafts).
Pass a closed calendar month. This example has a GBP 12.50 sale, a GBP 2.00
refund and a GBP 0.75 fee.

```bash
uv run audit.py sales month --provider polar --month 2025-02
uv run audit.py sales month --provider polar --month 2025-02 --draft
```

```text
GBP sales 12.50, refunds 2.00, customer tax 2.10
GBP sales fees 0.75
Monthly change in clearing: GBP 9.75
Sales review sales-<review-id>
Create or resume this draft in the configured Xero organisation? (y, n, pause) [n]: pause
```

Set `REVIEW_ID` to the full value printed after `Sales review`. Then run:

```bash
uv run audit.py sales resume "$REVIEW_ID"
```

The tool shows the saved journal again. Enter `y` to approve. A confirmed
write reports `Xero draft <journal-id>`.

### Preview or save a payout fee draft

Put the provider's CSV at `.local/imports/polar/payouts/payout.csv`. Here is
a synthetic input with a USD 100.00 net payout and a GBP 80.00 bank deposit.

```csv
Date,Payout ID,Transaction ID,Description,Currency,Amount,Payout Total,Account Currency,Account Payout Total
2025-01-12T12:00:00Z,batch-one,sale-one,Example app,USD,120.00,100.00,GBP,80.00
2025-01-12T12:00:00Z,batch-one,sale-one,Polar fee,USD,-15.00,100.00,GBP,80.00
2025-02-03T12:00:00Z,batch-one,fee-one,Payment processor fee (payout),USD,-5.00,100.00,GBP,80.00
```

```bash
uv run audit.py sales payout --provider polar --file payout.csv --status pending
uv run audit.py sales payout --provider polar --file payout.csv --status succeeded --draft
```

```text
Payout batch-one | Status: succeeded
USD 105.00 released less 5.00 fees = 100.00 after fees
Expected bank deposit: GBP 80.00
Sales review sales-<review-id>
Xero draft <journal-id>
```

Use `succeeded` once the provider confirms success. Enter `y` to approve the
draft. If the connection drops after approval, run
`uv run audit.py sales resume "$REVIEW_ID"` with the ID from this payout.
The tool checks Xero before it continues the approved operation.

### Evaluate extraction and edits

The built-in cases include a synthetic USD 100.00 cloud storage receipt.
The score compares expected fields and checks that a requested description
edit preserves the bill's existing supplier and account.

```bash
uv run audit.py eval --offline --output .audit-state/evals/offline-001
uv run audit.py eval --output .audit-state/evals/provider-001
uv run audit.py eval --replay .audit-state/evals/provider-001/observations.json
uv run audit.py eval --export .audit-state/evals/provider-001/observations.json --dry-run
```

After reviewing the frozen result, set `LANGSMITH_API_KEY` and
`LANGSMITH_WORKSPACE_ID` for the authorised EU workspace. Confirm account cost
and retention settings before sending results. Set `APPROVAL_DIGEST` to the exact
digest printed by the export preview.

```bash
export XERO_AUDIT_EVAL_BACKEND=langsmith
uv run --group eval audit.py eval --export .audit-state/evals/provider-001/observations.json --approve "$APPROVAL_DIGEST"
uv run --group eval audit.py eval --enqueue .audit-state/evals/provider-001/langsmith-receipt.json
uv run --group eval audit.py eval --import-labels .audit-state/evals/provider-001/langsmith-receipt.json
```

Complete the human review in LangSmith before importing labels. The receipt and
imported labels are stored alongside the earlier local observations.

### Supporting commands

| Command after `uv run audit.py` | Example input | Example result |
| --- | --- | --- |
| `setup-auth --sales` | Xero app credentials and a selected organisation | `Auth complete!` |
| `status` | A review list with one open bill | The table shows one pending review. |
| `skip "$INVOICE_ID" --check MISSING_ATTACHMENT` | An invoice ID and an accepted exception | The tool shows the added exception. |
| `exceptions` | The local exceptions list | The table shows the bill and check code. |
| `clear` | A review list with one approved item | `Removed 1 approved item(s) from queue.` |
| `director-loan-balance --days 90` | A configured director's loan account | The tool shows payments and outstanding authorised bills. |
| `mark-as-director-loan-payment --dry-run` | An authorised bill you select | The tool shows the proposed payment amount, date and account. |

## License

MIT. This software is provided without warranty. Use at your own risk.
