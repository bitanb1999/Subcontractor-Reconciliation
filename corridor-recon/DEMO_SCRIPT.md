# 5-minute demo script

Two ways to run the demo. **Use the Streamlit UI (Option A).** The terminal (Option B) runs the same flow and is the backup if the browser misbehaves. Both give the same numbers and use the same approval gate, audit log and outbox.

---

## Option A: Streamlit UI (recommended)

**Setup before recording:**

- `.venv/bin/streamlit run app.py` and open the browser tab it prints (usually <http://localhost:8501>).
- Click **🔄 Reset demo** in the sidebar.
- Check the sidebar: **Drafting = AI agent**, **Approval = Slack**. (If either is greyed out, that key is missing from `.env`; see the fallbacks at the end.)
- Split screen: browser on the left, Slack channel on the right. Zoom the browser to about 125%.
- Don't run `python run.py` against Slack at the same time. Only one listener should handle the buttons.

**0:00 · The problem (20s)**
"Riverton's VP thinks they're paying for work that hasn't been done. Every month Corridor Line sends a 40-line spreadsheet, and a coordinator spot-checks the big lines. Let's check every line against Sitetracker."

**0:20 · Ingest (20s)**: section 1, click **Ingest invoice & pull Sitetracker data**

- "The invoice comes in from the Vendor Portal. On our side we pull Jobs and PO Lines from Sitetracker, our system of record."
- Open **View invoice lines** briefly: "This is the vendor's own spreadsheet, refs like `04401` and `4432-R2`. Sitetracker calls them `JOB-04401`. The agent normalises that, so nothing gets lost in the join."
- If asked: in the demo both connectors read exports; going live means changing one file.

**0:40 · Reconcile (50s)**: section 2, click **Run reconciliation**

- Point at the four numbers: **$172,929.50 billed. $116,751.50 pay now. $45,705.50 withheld. $10,472.50 on hold.**
- Point at the red banner: **$40,052 is for work Sitetracker says isn't done.**
- Point at the red line: **Two Rivers, $33,747 billed, zero of five jobs complete.** One is Unassigned, so no crew was ever put on it.
- "Every number here comes from code, not the model. Same input, same answer, every time."
- Point at the green checks: "Rates and arithmetic are all clean. This isn't a sloppy invoice; it's billing ahead of the work."
- Optional: open **All 40 lines** to show every line has a disposition and a reason; **Download line-by-line CSV** is what AP would keep.

**1:30 · The agent (40s)**: section 3, click **Draft brief & email**

- The status panel shows the agent's steps live (tool calls, turns).
- "Now the AI model reads the findings and decides what the VP needs to hear and how to word it to the vendor."
- Call out the judgment: the In Progress jobs that have completion dates are **held, not disputed**, because that's probably Riverton's own stale record. The `-R2` lines get paid with a question, not an accusation.
- "If the model writes a dollar figure that isn't in the reconciliation, the submission bounces back to it." (Show the `grounding_failed` row in section 5 if it happened.)

**2:10 · The VP moment (55s)**: section 4, click **Post to Slack for approval**, then switch to Slack

- The page confirms the card was posted to the channel. "From here, everything happens in Slack, same as always."
- The card lands: headline, bullets, pay/withhold/hold, the draft email, the CSV in the thread.
- "This is what the VP sees on her phone. Thirty seconds to read."
- Click **Edit**, change a sentence, save. The card says *needs approval*, with a new hash. Back in the browser, section 5 already shows the `revised` event.

**3:05 · Try to cheat (45s)**: browser, section 4

- Open **🛡️ Try to send without approval**, click **Send directly** → **⛔ Send blocked: no human approval for this exact message.**
- "The agent doesn't even have a send tool. And approval is tied to the exact text: change a comma after approval and it won't send."
- (If APPROVERS is set) have a second account click Approve in Slack → ⛔ not on the approver allowlist.

**3:50 · Approve (30s)**: Slack, then browser

- In Slack click **Approve & send** → confirm. The card flips to ✅ *Approved by @you · msg_####*.
- Back in the browser, section 5 updates on its own: draft status 🟢 Sent, the audit log reads proposed → edited → blocked → approved → sent with who and when, and the email appears in the outbox.

**4:20 · Close (30s)**
"Forty lines checked in seconds instead of five spot-checked. $45,705.50 withheld that would have been paid this month, and nothing goes to the vendor without a named person approving the exact words. Next month it's the same few clicks."

**If something breaks live (UI):**

- AI agent fails or the network is flaky: the page switches to the offline templates automatically. Or set **Drafting = Offline templates** in the sidebar before you start.
- Slack won't post or won't respond: set **Approval = In this app**. The Slack card is shown in the page with **Approve & send / Edit / Reject** buttons that go through the same gate.
- Need a clean start: **🔄 Reset demo**.
- The browser itself is the problem: switch to Option B.

---

## Option B: terminal (backup)

**Setup before recording:** split screen, terminal on the left, Slack channel on the right. Run `.venv/bin/python run.py reset`. Font size up. Close the Streamlit app if it's running.

**0:00 · The problem (20s)**: same opening as Option A.

**0:20 · Run it (60s)**: `.venv/bin/python run.py`

- The reconciliation panel prints first: same four numbers, same red line for Two Rivers, same green checks. Use the Option A talking points.
- `.venv/bin/python run.py reconcile --all` shows every line if anyone asks.

**1:20 · The agent (45s)**: terminal narration of the agent's steps. Same talking points as Option A.

**2:05 · The VP moment (60s)**: Slack. The card lands; click **Edit**, change a sentence, save.

**3:05 · Try to cheat (45s)**: in a second terminal tab

- `.venv/bin/python run.py send` → **⛔ Send blocked: no human approval for this exact message.**

**3:50 · Approve (30s)**: Slack

- Click **Approve & send** → confirm. The card flips to ✅.
- `.venv/bin/python run.py audit`: proposed → edited → blocked → approved → sent, with who and when.

**4:20 · Close (30s)**: same as Option A ("Next month it's the same command.").

**If something breaks live (terminal):**

- `.venv/bin/python run.py --offline` drafts with templates, no API calls.
- `.venv/bin/python run.py --terminal` approves in the terminal instead of Slack.
- `.venv/bin/python run.py --offline --terminal` needs no network at all.
