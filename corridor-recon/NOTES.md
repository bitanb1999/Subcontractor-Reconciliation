# Written note

> DRAFT: edit into your own voice before submitting. Items marked TODO need what you see in your live AI model and Slack runs.

## What broke, and what I changed

- **Job references didn't join.** The invoice says `04401`, Sitetracker says `JOB-04401`, and six lines say things like `4432-R2`. A naive join matches zero lines and makes the whole invoice look fraudulent. I normalised refs to `JOB-#####`, kept the suffix as data instead of discarding it, and flagged it.
- **The invoice isn't a CSV table.** It has a free-form header block and an `INVOICE TOTAL` footer row. The parser finds sections by content (the `Job Ref` header, the total row), not by fixed row numbers, and reports any row it can't parse instead of silently dropping it.
- **"Not complete" was too blunt.** My first rule disputed every non-Completed job. JOB-04433/04434 are "In Progress" but have Actual End and Completion dates, so Riverton's record is probably stale, and accusing the vendor would be wrong and embarrassing. I split them into a separate QUERY bucket: hold the money, ask for evidence, fix the record.
- **Over-PO lines were disputed in full.** For the Kessler jobs the work was done; only the excess over the PO is in question. Disputing only the excess and paying the PO quantity is both fairer and more credible.
- **The gate's state paths were fixed at import time,** so tests would have written to the real outbox. Paths are now resolved at call time.
- **A re-send of an already-sent draft gave a misleading reason** ("no approval"). It now says "already sent (no replay)".
- **The approver allowlist rejected the real approver.** `APPROVERS` was entered as a JSON-style list (`["U0…"]`) and the parser expected a bare ID, so the only allowed approver would have been blocked. The parser now accepts comma, space or JSON-list formats.
- **The first live Slack post corrupted the audit log's timestamp.** The Slack message `ts` was passed into the audit entry under the same key as the event time. It's now `message_ts`.
- TODO: anything from the live AI model run (for example, did `grounding_failed` ever fire, and on what figure?), and anything from Slack setup.

## What I stubbed, and why

| Stub | Why it's the right call for a demo |
|---|---|
| Sitetracker = CSV exports behind `recon/sitetracker.py` | The brief says to assume the system exists. Everything above that file sees clean dicts, so swapping in SOQL changes one file. |
| Invoice intake = parsing the vendor's CSV | Real intake would be an AP inbox plus OCR or vendor portal. Not what's being evaluated. |
| `send_email` = log to `state/outbox.jsonl` (per the spec) | No mail should leave a demo. The gate in front of it is real. |
| Vendor master = one hard-coded billing contact | Restricts recipients without building a vendor database. |
| Approval store = a JSON file | One process, one demo. Production would use a DB table with row locks. |
| Offline drafter (templates) | So an SE with no API key or a bad network can still run the full flow. It's labelled as template output everywhere and is not a recording of a model run. |

## What I'd build next (one more day)

- Write back to Sitetracker: create Invoice / Invoice Line records with the disposition, and open a task to fix the stale job statuses (04433/04434).
- A month-over-month view: did the withheld lines get re-billed, and when did the jobs actually complete? That's the VP's real question: "how much were we paying early, every month?"
- Run it on every invoice automatically, alerting only when there are exceptions.
- Approver identity tied to SSO, and a second approver required above a dollar threshold.

## What I'd deliberately never build

- **Letting the model decide what to pay.** Dispositions come from rules the AP team can read and change. The model explains them; it doesn't make them.
- **Auto-send with no human, even for "small" disputes.** A dispute email is a commercial action with a long-term partner.
- **A multi-agent setup.** One agent with four tools does the job. More agents would add latency and new ways to fail with nothing gained.
- **Fuzzy matching of unmatched lines to "the closest job".** A line that doesn't match is a finding, not something to guess about.

## Where I used AI, and how I checked it

- **What was mine:** the architecture and workflow design, how the data is processed, and how the results are exposed to the Riverton VP.
- **What AI helped with:** implementing that architecture, writing code snippets where needed, debugging, probing for loopholes, making sure the tests pass and every guardrail I could think of is covered, and writing model-friendly, cookbook-style prompts. AI also drafted the Markdown docs, which I proofread and edited afterwards.
- **Checking the numbers:** before writing the engine I computed every finding independently with a throwaway script, and pinned those values ($45,705.50 / $10,472.50 / $116,751.50, Two Rivers $33,747.00) as test assertions. The engine had to reproduce them. Approve + dispute + hold must equal the invoice total, and a test asserts that too.
- **Checking the gate:** tests attack it rather than just exercising the happy path: send without approval, edit after approval, edit the stored text behind the gate's back, replay a used approval, approve a stale preview, a non-allowlisted approver, an unknown recipient. A scripted fake AI model tries to call `send_email` and submits an invented dollar figure; both are refused and audited.
- **Checking the model at runtime:** `grounding.py` rejects any brief or email containing a dollar figure or job number that isn't in the reconciliation. Tolerance for "$45.7K"-style rounding is limited to the precision actually written.
- **Checking my own judgment:** TODO: what you changed after reading the agent's drafts (tone, what it led with, anything it got wrong).
