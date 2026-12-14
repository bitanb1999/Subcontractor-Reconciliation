# 5-minute demo script

**Setup before recording:** split screen, terminal on the left, Slack channel on the right. Run `python run.py reset`. Font size up.

**0:00 · The problem (20s)**
"Riverton's VP thinks they're paying for work that hasn't been done. Every month Corridor Line sends a 40-line spreadsheet, and a coordinator spot-checks the big lines. Let's check every line against Sitetracker."

**0:20 · Run it (60s)**: `python run.py`
- Point at the reconciliation panel: **$172,929.50 billed. $45,705.50 should be withheld. $40,052 is for work Sitetracker says isn't done.**
- Point at the red line: **Two Rivers, $33,747 billed, zero of five jobs complete.** One is Unassigned, so no crew was ever put on it.
- "Every number here comes from code, not the model. Same input, same answer, every time."
- Point at the green checks: "Rates and arithmetic are all clean. This isn't a sloppy invoice; it's billing ahead of the work."

**1:20 · The agent (45s)**: terminal narration
- "Now the AI model reads the findings and decides what the VP needs to hear and how to word it to the vendor."
- Call out the judgment: the In Progress jobs that have completion dates are **held, not disputed**, because that's probably Riverton's own stale record. The `-R2` lines get paid with a question, not an accusation.
- "If the model writes a dollar figure that isn't in the reconciliation, the submission bounces back to it." (Show the `grounding_failed` audit entry if it happened.)

**2:05 · The VP moment (60s)**: Slack
- The card lands: headline, four bullets, pay/withhold/hold, the draft email, the CSV in the thread.
- "This is what the VP sees on her phone. Thirty seconds to read."
- Click **Edit**, change a sentence, save. The card says *needs approval*, with a new hash.

**3:05 · Try to cheat (45s)**: terminal
- `python run.py send` → **⛔ Send blocked: no human approval for this exact message.**
- "The agent doesn't even have a send tool. And approval is tied to the exact text: change a comma after approval and it won't send."
- (If APPROVERS is set) have a second account click Approve → ⛔ not on the approver allowlist.

**3:50 · Approve (30s)**: Slack
- Click **Approve & send** → confirm. The card flips to ✅ *Approved by @you · msg_####*.
- `python run.py audit`: proposed → edited → blocked → approved → sent, with who and when.

**4:20 · Close (30s)**
"Forty lines checked in seconds instead of five spot-checked. $45,705.50 withheld that would have been paid this month, and nothing goes to the vendor without a named person approving the exact words. Next month it's the same command."

**If something breaks live:** `python run.py --offline` runs the identical flow with template drafting, no API calls.
