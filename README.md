# 🧾 How the Invoice Reconciliation Agent Works

> **In one sentence:** A subcontractor sends us a monthly bill. Our system checks every line against what Sitetracker says was actually done, tells the VP what's wrong, and writes a polite "we're only paying part of this" email. **A real person has to approve that email before it can go out.**

---

## 🗺️ The big picture

```mermaid
flowchart LR
    A["📄 Invoice +<br/>🏗️ Sitetracker"] --> B["🧮 Calculator<br/>does the math"]
    B --> C["🤖 AI model<br/>writes brief + email<br/>(facts checked)"]
    C --> D["👤 Human<br/>approves in Slack"]
    D --> E["📧 Email sent"]
```

---

## 👥 Who does what (the cast)

| Role | Who / what | What it does | What it is **not** allowed to do |
| --- | --- | --- | --- |
| 🧮 **The Calculator** | Plain Python code | Matches each invoice line to its job and PO line. Decides: pay, withhold, or hold. | Write anything persuasive. It only does math. |
| 🤖 **The Writer** | AI model | Decides what to lead with, how to word things, what to ask the vendor for. | Change any number. **Send** any email. It doesn't even have a "send" button. |
| 🔍 **The Fact-Checker** | Code | Rejects any draft that mentions a dollar amount or job number that doesn't appear in the Calculator's results. | Let a made-up figure through. |
| 🔒 **The Locked Outbox** | Code ("the gate") | Holds drafts. It is the **only** thing that can send email, and only after approval. | Send anything that wasn't approved word for word. |
| 👤 **The Approver** | A named human in Slack | Reads the brief and the email, then clicks Approve, Edit or Reject. | Be skipped. |
| 📒 **The Logbook** | Audit file | Writes down every action and who did it. | Be skipped either. |

---

## 🧠 Why we split it this way

**Code does the math. AI does the words. A human makes the call.**

- 💵 **Money math is never left to the AI.** Numbers come from rules the finance team can read. They're identical on every run and can be traced back to the source files.
- ✍️ **The AI handles judgment and tone.** For example, "this job was cancelled" (a dispute) needs different wording from "your record says done but ours says in progress" (a polite question).
- 👤 **A person always has the final say.** A dispute email to a long-term partner is a business decision, so it's never fully automatic.

---

## 🛡️ How we make sure the AI can't "go rogue"

Think of it like a bank cheque that needs a signature:

1. **The AI has no pen.** Sending email isn't one of its tools. If it tries anyway, the request is refused and logged.
2. **The signature matches the exact cheque.** When someone approves, the system takes a digital fingerprint of the exact recipient, subject and body. If even one character changes afterwards, the send is blocked.
3. **Each signature works once.** An approval can't be reused for a second email.
4. **Only named people can sign.** Approvers can be limited to a list of Slack users, and the email can only go to the vendor's billing contact.
5. **Everything is on camera.** Every step goes into the logbook.

---

## 🚦 What the Calculator decides for each invoice line

| Status | Meaning | What happens to the money |
| --- | --- | --- |
| 🟢 **OK** | Job done, quantity and price match | Pay it |
| 🔵 **NOTE** | Fine, but something odd we want to ask about (e.g. a "-R2" label) | Pay it, and ask the question |
| 🟡 **QUERY** | Records disagree, and it might be *our* data that's wrong | Hold it and ask for proof. No accusation. |
| 🔴 **DISPUTE** | Job not done, cancelled, never assigned, or billed over the PO | Withhold it (for over-PO lines, only the extra amount) |

---

## 📊 The result for March (invoice CLC-26-0342)

| | Amount |
| --- | --- |
| Total billed | **$172,929.50** |
| ✅ Pay now | **$116,751.50** |
| 🔴 Withhold (dispute) | **$45,705.50** (26.4%) |
| 🟡 Hold until confirmed | **$10,472.50** |

> 💡 **Headline:** The Two Rivers site (RVT-036) billed **$33,747.00**, and **none** of its 5 jobs are complete. One was never even assigned to a crew.

---

## 🔌 What's real vs. simulated in this demo

| Piece | In the demo | In production |
| --- | --- | --- |
| Sitetracker data | CSV exports | Live Sitetracker API (only one file changes) |
| Invoice intake | Vendor's CSV file | AP inbox / vendor portal / OCR |
| Sending email | Written to a log file instead of sent | Real email service, behind the same gate |
| Approval storage | A JSON file | A database table |
| Slack approval | ✅ Real | ✅ Real |
| AI model | ✅ Real (or offline templates if there's no API key) | ✅ Real |
