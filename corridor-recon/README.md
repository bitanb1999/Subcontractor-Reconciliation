# Invoice Reconciliation Agent: Corridor Line × Sitetracker

Reconciles a subcontractor's monthly invoice against Sitetracker Jobs and PO Lines, writes a brief for the VP of Construction, drafts a short-pay email to the subcontractor, and **cannot send it until a named human approves that exact text in Slack** (or in the terminal).

**The finding for March (invoice CLC-26-0342, $172,929.50):**

| | |
|---|---|
| Pay now | **$116,751.50** |
| Withhold (dispute) | **$45,705.50** (26.4%) |
| Hold pending confirmation | **$10,472.50** |
| Billed for work Sitetracker says is not done | **$40,052.00** across 8 lines |
| **Headline** | **RVT-036 Two Rivers billed $33,747.00 and none of its 5 jobs are complete. One was never assigned to a crew.** |

---

## Run it (SE quick start, about 5 minutes)

```bash
cd corridor-recon
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env          # fill in what you have; everything is optional
.venv/bin/python run.py reset
.venv/bin/python run.py
```

What happens depends on what is in `.env`:

| `.env` has | Drafting | Approval |
|---|---|---|
| nothing | offline templates (no LLM; labelled as such) | terminal prompt |
| `ANTHROPIC_API_KEY` | AI agent (default `claude-haiku-5-5` via Anthropic SDK) | terminal prompt |
| + the three `SLACK_*` values | AI agent | Slack card in the channel |

Other commands:

```bash
.venv/bin/python run.py reconcile --all   # the deterministic reconciliation, every line
.venv/bin/python run.py send              # try to send the latest draft directly: the gate blocks it
.venv/bin/python run.py audit             # who proposed, edited, approved, was blocked, sent
.venv/bin/python run.py --offline         # force the no-LLM drafter (safe for a flaky network)
.venv/bin/python run.py --terminal        # approve in the terminal even if Slack is configured
.venv/bin/python -m pytest -q             # 17 tests: numbers, gate, fake-AI-model agent, fake-Slack handlers
```

Outputs: `out/reconciliation_CLC-26-0342.csv` (every line, with its disposition and reason), `state/audit.jsonl`, and `state/outbox.jsonl` (what `send_email` "sent").

### Demo UI (Streamlit)

```bash
.venv/bin/streamlit run app.py
```

Opens in the browser and walks through the same flow step by step, which is easier to follow in a pitch than the terminal:

1. **Ingest**: the invoice from the Vendor Portal, and Jobs and PO Lines pulled from Sitetracker (in this demo both read the exports in `data/`).
2. **Reconcile**: the same findings as the terminal: pay / withhold / hold, the Two Rivers headline, findings by issue, clean checks, every line, and a CSV download.
3. **Draft**: the VP brief and the vendor email (AI agent, or offline templates).
4. **Approval**: posts the approval card to Slack and keeps listening for the buttons, exactly as `run.py` does. Without Slack (or with *Approval: In this app* in the sidebar), the card is shown in the page and approved there through the same gate.
5. **Audit trail**: the audit log and the outbox, refreshing on their own so clicks in Slack show up.

It uses the same modules, state and outbox as `run.py`, so the numbers and the approval gate are identical. *Reset demo* in the sidebar is the same as `run.py reset`. Run either the UI or `run.py` against Slack at one time, not both, so only one listener handles the buttons.

### Slack setup (one time, about 10 minutes)

1. https://api.slack.com/apps → **Create New App → From a manifest** → paste `slack_manifest.yaml` → Create.
2. **Basic Information → App-Level Tokens → Generate**, scope `connections:write` → copy the `xapp-...` token to `SLACK_APP_TOKEN`.
3. **Install App → Install to Workspace** → copy the `xoxb-...` token to `SLACK_BOT_TOKEN`.
4. In the channel (`SLACK_APPROVAL_CHANNEL`, default `C0CRT642WP8`) type `/invite @Invoice Recon Agent`.
5. Optional, recommended: put your Slack member ID in `APPROVERS` so only you can approve.

Socket Mode means no public URL, ngrok or hosting. `run.py` keeps listening for button clicks until you press Ctrl-C.

---

## How it works

```
run.py
 ├─ reconcile.py   deterministic three-way match: invoice line vs Sitetracker Job vs PO Line. All the money math.
 ├─ agent.py       AI model, with 4 tools: get_invoice, reconcile_invoice, get_job_record, submit_for_approval
 │                 └─ submit_for_approval → grounding.py checks every $ figure and JOB- number against the
 │                    reconciliation, then gate.propose() stores a DRAFT. That is all the agent can do.
 ├─ slack_app.py   posts the approval card; Approve / Edit / Reject buttons call the gate for the human who clicked
 └─ gate.py        the only caller of mailer.send_email (the spec's stub)
```

**Why the agent cannot route around approval**

1. `send_email` is not in the agent's tool list. The dispatcher refuses unknown tool names and audits the attempt (`tool_refused`).
2. `gate.send_approved()` recomputes the SHA-256 of the exact recipient, subject and body it is about to send, and needs an **unused** approval for that hash. If anything changes after approval, the send is blocked. Approvals are single-use (no replay).
3. Approve must present the hash of the version the human was shown. After an edit, a click on a stale card fails.
4. Approvers can be restricted to an allowlist of Slack member IDs. Recipients are restricted to the vendor's billing contact.
5. Every step is appended to `state/audit.jsonl`.

**Why code does the math and the model does the words.** The reconciliation is plain Python, so every number can be checked against the source files and is identical on every run. The AI model's job is judgment and wording: what leads the VP brief, how to word a dispute vs. a question, what to ask the vendor for. Then `grounding.py` rejects any submission containing a dollar figure or job number that is not in the reconciliation, and the model has to fix it.

**Judgment calls in the data** (each one is a design decision, not a bug):

| Data issue | What the agent does |
|---|---|
| Invoice refs `04401` vs Sitetracker `JOB-04401`; some refs like `4432-R2` | Normalise to `JOB-#####`, keep the suffix, and flag it |
| `-R2` lines 4439–4443: real, completed jobs with their own PO lines | **NOTE**: pay them, and ask what "R2" means |
| `4432-R2`: job is only Scheduled | **DISPUTE** (not started), and the suffix is noted too |
| JOB-04433/04434: "In Progress" but with actual end and completion dates | **QUERY**: hold, ask for evidence, don't accuse. Riverton's own record is likely stale. |
| Kessler: quantity above PO on completed jobs | **DISPUTE the excess only**: pay the PO quantity, ask for the change order |
| JOB-04438 Cancelled, JOB-04430 Unassigned | **DISPUTE** the full line |
| Rates, arithmetic, invoice total | All clean, and the brief says so, which makes the exceptions credible |

## Files

| Path | What |
|---|---|
| `prompts/system_prompt.md` | The agent's instructions (plain text) |
| `recon/` | Engine, agent, gate, Slack handlers, offline drafter |
| `app.py` | Streamlit demo UI (same flow as `run.py`, step by step) |
| `tests/test_all.py` | Includes a scripted fake AI model that tries `send_email` and invents a dollar figure |
| `slack_manifest.yaml`, `.env.example` | Setup |
| `NOTES.md` | Written note: what broke, what's stubbed, what's next, AI usage |
| `DEMO_SCRIPT.md` | The 5-minute walkthrough |
