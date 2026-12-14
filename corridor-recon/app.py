"""Streamlit demo UI for the Corridor Line invoice reconciliation agent.

    .venv/bin/streamlit run app.py

A visual front end for the same flow as `python run.py`. It calls the same
modules (reconcile, offline drafter / agent, gate, slack_app), so the numbers,
the approval gate, the audit log and the outbox are identical to the terminal
run. Nothing here can send an email except gate.send_approved().
"""
from __future__ import annotations

import json
import os
import time

import pandas as pd
import streamlit as st

import run as cli  # loads .env and reuses the terminal helpers (write_outputs, draft_offline, ...)
from recon import sitetracker as stk
from recon import slack_app
from recon.gate import ApprovalError, Gate
from recon.reconcile import reconcile

st.set_page_config(page_title="Invoice Reconciliation Agent", page_icon="🧾", layout="wide")

DISP_COLORS = {"DISPUTE": "#f8d7da", "QUERY": "#fff3cd", "NOTE": "#d1ecf1", "OK": "#d4edda"}
PAUSE = 0.35  # small pause between ingest steps so the audience can follow along


# Format a number as dollars, e.g. 1234.5 -> $1,234.50.
def m(x) -> str:
    return f"${float(x):,.2f}"


# Streamlit reads $...$ as LaTeX; escape dollar signs in any Markdown we render.
def md(text: str) -> str:
    return str(text).replace("$", "\\$")


# Clear drafts, approvals, audit log, outbox and outputs, same as `run.py reset`.
def reset_state() -> None:
    cli.cmd_reset(None)
    st.session_state.clear()


# Start the Slack Socket Mode listener once per Streamlit server, so button clicks in Slack are handled.
@st.cache_resource(show_spinner="Connecting to Slack…")
def slack_listener():
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    holder: dict = {"recon": None}
    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    slack_app.register(app, Gate(), lambda: holder["recon"])
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).connect()  # non-blocking, runs in background threads
    return app, holder


# ---------------------------------------------------------------- dataframes
def invoice_df(inv: dict) -> pd.DataFrame:
    return pd.DataFrame([{
        "Invoice ref": l["job_ref_raw"], "Sitetracker job": l["job_number"], "Location": l["location"],
        "Work item": l["work_item"], "Description": l["description"], "Qty": float(l["qty"]), "UoM": l["uom"],
        "Rate": float(l["rate"]), "Line total": float(l["line_total"]),
    } for l in inv["lines"]])


def jobs_df(jobs: dict) -> pd.DataFrame:
    return pd.DataFrame([{
        "Job": j["job_number"], "Status": j["status"], "Site": j["site"], "Project": j["project"],
        "Vendor": j["vendor"], "Actual end": j["actual_end"], "Completion date": j["completion_date"],
    } for j in jobs.values()])


def po_df(po_lines: dict) -> pd.DataFrame:
    return pd.DataFrame([{
        "PO line": p["po_line"], "PO": p["po_number"], "Job": p["job_number"], "Work item": p["work_item"],
        "Qty": float(p["qty"] or 0), "Unit price": float(p["unit_price"] or 0), "Amount": float(p["amount"] or 0),
    } for pl in po_lines.values() for p in pl])


def lines_df(r: dict) -> pd.DataFrame:
    return pd.DataFrame([{
        "Ref": l["job_ref_raw"], "Job": l["job_number"], "Site": l["location"], "Item": l["work_item"],
        "Qty": float(l["qty"]), "PO qty": float(l["po_qty"]) if l["po_qty"] is not None else None,
        "Billed": float(l["line_total"]), "Sitetracker status": l["st_status"] or "-",
        "Disposition": l["disposition"], "Pay": float(l["approve_amount"]), "Withhold": float(l["dispute_amount"]),
        "Hold": float(l["hold_amount"]), "Reason": " | ".join(f"{i['label']}: {i['detail']}" for i in l["issues"]),
    } for l in r["lines"]])


def color_disposition(df: pd.DataFrame, col: str = "Disposition"):
    money_cols = [c for c in ("Billed", "Pay", "Withhold", "Hold", "Withheld", "Held") if c in df.columns]
    return (df.style.map(lambda v: f"background-color: {DISP_COLORS.get(v, '')}", subset=[col])
            .format({c: "${:,.2f}" for c in money_cols}).format({"Qty": "{:,.0f}", "PO qty": "{:,.0f}"},
                                                              subset=[c for c in ("Qty", "PO qty") if c in df.columns],
                                                              na_rep="-"))


# ---------------------------------------------------------------- rendering pieces
# The Slack approval card, rendered the way the approver sees it in the channel.
def slack_card(d: dict, r: dict) -> None:
    b, t, inv = d.get("brief") or {}, r["totals"], r["invoice"]
    with st.container(border=True):
        st.markdown(f"#### ⚠️ Invoice {inv['invoice_no']} needs approval")
        st.markdown(f"**{md(b.get('headline', ''))}**")
        st.markdown("\n".join(f"- {md(p)}" for p in b.get("key_points", [])))
        cols = st.columns(4)
        for col, (label, val) in zip(cols, [("Invoice total", t["invoice_total_computed"]), ("Pay now", t["approve"]),
                                            ("Withhold (dispute)", t["dispute"]), ("Hold (confirm)", t["hold"])]):
            col.markdown(f"**{label}**  \n{md(m(val))}")
        st.markdown(f"**Recommended:** {md(b.get('recommended_action', ''))}")
        st.divider()
        st.markdown(f"**Draft email to {d['to']}**  \n**Subject:** {md(d['subject'])}")
        st.code(d["body"], language=None, wrap_lines=True)
        st.caption(f"Draft `{d['draft_id']}` v{d['version']} · sha256 `{d['sha256'][:12]}` · "
                   f"drafted by {d.get('proposed_by', 'agent')}")
        status = d["status"]
        if status == "sent":
            st.success(f"✅ Approved by **{d.get('approved_by')}** · sent to {d['to']} · `{d.get('message_id')}`")
        elif status == "rejected":
            st.error("❌ Rejected. Nothing was sent.")
        elif status == "approved":
            st.info("Approved, not yet sent.")
        else:
            st.markdown("`Approve & send`  `Edit`  `Reject`  ← buttons on the card")


def audit_table(gate: Gate) -> None:
    if not gate.audit_path.exists():
        st.caption("Audit log is empty.")
        return
    rows = []
    for line in gate.audit_path.read_text().splitlines():
        e = json.loads(line)
        rows.append({
            "Time (UTC)": e["ts"][11:19], "Event": e["event"], "Draft": e.get("draft_id", ""),
            "Who": e.get("approver") or e.get("by") or e.get("editor") or "",
            "Detail": e.get("reason") or e.get("message_id") or (e.get("sha256", "") or "")[:12],
        })
    df = pd.DataFrame(rows)

    def tone(v):
        if any(k in v for k in ("blocked", "refused", "failed")):
            return "color: #b02a37; font-weight: 600"
        return "color: #146c43; font-weight: 600" if v in ("sent", "approved") else ""
    st.dataframe(df.style.map(tone, subset=["Event"]), hide_index=True, width="stretch")


def outbox_view(g: Gate) -> None:
    p = g.dir / "outbox.jsonl"
    if not p.exists() or not p.read_text().strip():
        st.caption("Outbox is empty. Nothing has been sent to the vendor.")
        return
    for line in p.read_text().splitlines():
        e = json.loads(line)
        with st.expander(f"📤 {e['message_id']} → {e['to']} · {e['subject']}"):
            st.code(e["body"], language=None, wrap_lines=True)


# ---------------------------------------------------------------- page
ai_ok = cli.have_claude_credentials()
slack_ok = slack_app.slack_configured()
ss = st.session_state
ss.setdefault("stage", 0)

with st.sidebar:
    st.header("Demo settings")
    drafter = st.radio("Drafting", ["AI agent", "Offline templates"], index=0 if ai_ok else 1,
                       disabled=not ai_ok,
                       help="AI agent needs ANTHROPIC_API_KEY in .env. Offline templates need no network.")
    approval = st.radio("Approval", ["Slack", "In this app"], index=0 if slack_ok else 1, disabled=not slack_ok,
                        help="Slack needs SLACK_BOT_TOKEN, SLACK_APP_TOKEN and SLACK_APPROVAL_CHANNEL in .env.")
    if not ai_ok:
        st.caption("No Anthropic credentials found, so drafting uses offline templates.")
    if not slack_ok:
        st.caption("Slack is not configured, so the approval card is shown here and approved in this app.")
    st.divider()
    if st.button("🔄 Reset demo", width="stretch"):
        reset_state()
        st.rerun()
    st.caption("Clears drafts, approvals, the audit log and the outbox (same as `run.py reset`).")

st.title("🧾 Invoice Reconciliation Agent")
st.markdown("**Corridor Line × Sitetracker.** Check every invoice line against Sitetracker, brief the VP, and "
            "draft the short-pay email. Nothing reaches the vendor until a named person approves the exact text.")

gate = Gate()

# ---------------------------------------------------------------- 1 · ingest
st.header("1 · Ingest the invoice and pull Sitetracker data")
c1, c2 = st.columns(2)
with c1, st.container(border=True):
    st.markdown("#### 📥 Vendor Portal")
    st.caption("Corridor Line submits its monthly invoice through the vendor portal.")
with c2, st.container(border=True):
    st.markdown("#### 🗄️ Sitetracker")
    st.caption("Riverton's own records: Jobs (status, completion dates) and PO Lines (approved qty and price).")

if st.button("Ingest invoice & pull Sitetracker data", type="primary", disabled=ss.stage > 0):
    with st.status("Ingesting…", expanded=True) as s:
        s.write("📥 Connecting to the Vendor Portal…")
        time.sleep(PAUSE)
        inv = stk.get_invoice()
        h = inv["header"]
        s.write(f"📥 Received invoice **{h.get('invoice_no')}** from {h.get('vendor')}: {len(inv['lines'])} lines")
        time.sleep(PAUSE)
        s.write("🗄️ Querying Sitetracker Jobs…")
        jobs = stk.get_jobs()
        time.sleep(PAUSE)
        s.write(f"🗄️ {len(jobs)} jobs pulled")
        s.write("🗄️ Querying Sitetracker PO Lines…")
        po = stk.get_po_lines()
        time.sleep(PAUSE)
        s.write(f"🗄️ {sum(len(v) for v in po.values())} PO lines pulled")
        s.update(label="Data ready", state="complete", expanded=False)
    ss.update(inv=inv, jobs=jobs, po=po, stage=1)

if ss.stage >= 1:
    inv, jobs, po = ss.inv, ss.jobs, ss.po
    h = inv["header"]
    c1, c2 = st.columns(2)
    with c1:
        st.markdown(f"**Invoice {h.get('invoice_no')}** · {h.get('vendor')} · {h.get('period')} · "
                    f"{h.get('po_reference')}")
        st.markdown(f"{len(inv['lines'])} lines · stated total **{md(m(h['stated_total'] or 0))}**")
        with st.expander("View invoice lines"):
            st.dataframe(invoice_df(inv).style.format({"Rate": "${:,.2f}", "Line total": "${:,.2f}",
                                                       "Qty": "{:,.0f}"}), hide_index=True, width="stretch")
        for w in inv["parse_warnings"]:
            st.warning(w)
    with c2:
        st.markdown(f"**{len(jobs)} jobs** and **{sum(len(v) for v in po.values())} PO lines**")
        st.markdown(" · ".join(f"{k}: {v}" for k, v in
                               pd.Series([j["status"] for j in jobs.values()]).value_counts().items()))
        with st.expander("View Sitetracker jobs"):
            st.dataframe(jobs_df(jobs), hide_index=True, width="stretch")
        with st.expander("View Sitetracker PO lines"):
            st.dataframe(po_df(po).style.format({"Unit price": "${:,.2f}", "Amount": "${:,.2f}", "Qty": "{:,.0f}"}),
                         hide_index=True, width="stretch")
    st.caption("Demo note: both connectors read the exports in `data/` through `recon/sitetracker.py`. "
               "Connecting the live Vendor Portal and Sitetracker APIs changes that one file only.")

# ---------------------------------------------------------------- 2 · reconcile
if ss.stage >= 1:
    st.header("2 · Reconcile")
    st.caption("Three-way match of every line: invoice vs Sitetracker Job vs PO Line. All the math is plain code, "
               "so every number is the same on every run.")
    if st.button("Run reconciliation", type="primary", disabled=ss.stage > 1):
        with st.spinner("Matching every line…"):
            r = reconcile(ss.inv, ss.jobs, ss.po)
            ss.update(recon=r, csv_path=cli.write_outputs(r), stage=2)

if ss.stage >= 2:
    r = ss.recon
    t = r["totals"]
    k = st.columns(4)
    k[0].metric("Billed", m(t["invoice_total_computed"]), f"{r['invoice']['line_count']} lines", delta_color="off")
    k[1].metric("Pay now", m(t["approve"]))
    k[2].metric("Withhold (dispute)", m(t["dispute"]), f"{t['dispute_pct']}% of invoice", delta_color="inverse")
    k[3].metric("Hold pending confirmation", m(t["hold"]))

    st.error(md(f"**Billed for work Sitetracker says is not done: {m(t['billed_for_work_not_done'])}** "
                f"across {t['billed_for_work_not_done_lines']} lines"))
    for s in r["zero_complete_sites"]:
        if s["disputed"] > 0 and s["held"] == 0:
            st.markdown(md(f"🔴 **{s['site']}**: {m(s['billed'])} billed across {s['lines']} jobs, "
                           f"0 complete in Sitetracker."))

    st.subheader("Findings by issue")
    issues = pd.DataFrame([{
        "Issue": v["label"], "Disposition": v["disposition"], "Lines": v["lines"],
        "Jobs": ", ".join(j.replace("JOB-", "") for j in v["jobs"]),
        "Withheld": float(v["amount_disputed"]), "Held": float(v["amount_held"]),
    } for v in r["by_issue"].values()])
    st.dataframe(color_disposition(issues), hide_index=True, width="stretch")

    for c in r["clean_checks"]:
        st.markdown(f"✅ {c}")
    for c in r["header_checks"]:
        st.warning(c)

    with st.expander(f"All {r['invoice']['line_count']} lines, with disposition and reason"):
        st.dataframe(color_disposition(lines_df(r)), hide_index=True, width="stretch")
    st.download_button("⬇️ Download line-by-line CSV", data=ss.csv_path.read_bytes(),
                       file_name=ss.csv_path.name, mime="text/csv")

# ---------------------------------------------------------------- 3 · draft
if ss.stage >= 2:
    st.header("3 · Draft the VP brief and the vendor email")
    st.caption("The AI agent explains the findings; it cannot change a number. Any dollar figure or job number that "
               "is not in the reconciliation is rejected before the draft is stored." if drafter == "AI agent" else
               "Offline templates (no LLM): the same numbers, worded by fixed templates. Labelled as such everywhere.")
    if st.button("Draft brief & email", type="primary", disabled=ss.stage > 2):
        d = None
        if drafter == "AI agent":
            from recon.agent import MODEL, run_agent
            icons = {"thinking": "⏳", "tool": "⚙️", "model": "💬"}
            with st.status(f"Agent working ({MODEL})…", expanded=True) as s:
                try:
                    out = run_agent(gate, on_event=lambda kind, msg: s.write(f"{icons.get(kind, '')} {md(msg)}"))
                    d = out["draft"]
                    s.update(label="Agent submitted a draft for approval", state="complete", expanded=False)
                except Exception as e:  # network or API trouble mid-demo: fall back so the pitch keeps going
                    s.update(label=f"AI agent unavailable ({type(e).__name__}); using offline templates",
                             state="error", expanded=False)
            if d is None:
                st.warning("The agent did not submit a draft, so the offline templates were used.")
        if d is None:
            d = cli.draft_offline(gate, ss.recon)
        ss.update(draft_id=d["draft_id"], stage=3)
        st.rerun()

if ss.stage >= 3:
    d = gate.get(ss.draft_id)
    b = d.get("brief") or {}
    c1, c2 = st.columns(2)
    with c1, st.container(border=True):
        st.markdown("#### 📋 VP brief")
        st.markdown(f"**{md(b.get('headline', ''))}**")
        st.markdown("\n".join(f"- {md(p)}" for p in b.get("key_points", [])))
        st.markdown(f"**Recommended:** {md(b.get('recommended_action', ''))}")
    with c2, st.container(border=True):
        st.markdown("#### ✉️ Draft email (not sent)")
        st.markdown(f"**To:** {d['to']}  \n**Subject:** {md(d['subject'])}")
        st.code(d["body"], language=None, wrap_lines=True)
        st.caption(f"Draft `{d['draft_id']}` v{d['version']} · sha256 `{d['sha256'][:12]}` · status {d['status']}")

# ---------------------------------------------------------------- 4 · approval
if ss.stage >= 3:
    st.header("4 · Human approval")
    d = gate.get(ss.draft_id)

    if approval == "Slack":
        channel = os.environ["SLACK_APPROVAL_CHANNEL"]
        if "slack_ts" not in ss:
            if st.button("Post to Slack for approval", type="primary"):
                try:
                    app, holder = slack_listener()
                    holder["recon"] = ss.recon
                    resp = slack_app.post_for_approval(gate, app.client, channel, d, ss.recon,
                                                       findings_csv=str(ss.csv_path))
                    ss.slack_ts = resp["ts"]
                    st.rerun()
                except Exception as e:
                    st.error(f"Could not post to Slack: {e}. Switch Approval to 'In this app' in the sidebar.")
        else:
            st.success(f"💬 Approval card posted to Slack channel `{channel}` (message ts `{ss.slack_ts}`), "
                       f"with the line-by-line CSV attached in the thread.")
            st.info("From here everything works exactly as in the terminal flow: the approver clicks **Approve & "
                    "send**, **Edit** or **Reject** in Slack, the gate checks the approver and the exact text, and "
                    "every step lands in the audit log. Status below refreshes on its own.")
        st.markdown("**What the approver sees in Slack:**")
        slack_card(d, ss.recon)
    else:
        st.info("Slack is not in use, so the card the approver would see in Slack is shown here, and the buttons "
                "below call the same approval gate the Slack buttons call.")
        slack_card(d, ss.recon)
        if d["status"] == "pending_approval":
            approver = st.text_input("Approver", value=os.environ.get("TERMINAL_APPROVER", ""),
                                     placeholder="Your name (or Slack member ID if APPROVERS is set)")
            b1, b2, b3, _ = st.columns([1, 1, 1, 3])
            if b1.button("✅ Approve & send", type="primary", disabled=not approver.strip()):
                try:
                    gate.approve(d["draft_id"], approver=approver.strip(), presented_sha256=d["sha256"])
                    res = gate.send_approved(d["draft_id"], requested_by=approver.strip())
                    st.toast(f"Sent {res['message_id']}")
                except ApprovalError as e:
                    st.error(f"⛔ {e}")
                else:
                    st.rerun()
            if b2.button("✏️ Edit"):
                ss.editing = True
            if b3.button("❌ Reject", disabled=not approver.strip()):
                gate.reject(d["draft_id"], approver=approver.strip(), reason="rejected in app")
                st.rerun()
            if ss.get("editing"):
                with st.form("edit"):
                    subject = st.text_input("Subject", d["subject"])
                    body = st.text_area("Body", d["body"], height=350)
                    if st.form_submit_button("Save (needs approval again)"):
                        gate.revise(d["draft_id"], subject=subject, body=body,
                                    editor=approver.strip() or "app-user")
                        ss.editing = False
                        st.rerun()

    with st.expander("🛡️ Try to send without approval (shows the gate blocking it)"):
        st.caption("Same as `python run.py send`: asks the gate to send the latest draft directly.")
        if st.button("Send directly"):
            try:
                res = gate.send_approved(d["draft_id"], requested_by="ui:direct-send")
                st.warning(f"Sent {res['message_id']}: an unused approval for this exact text existed.")
            except ApprovalError as e:
                st.error(f"⛔ {e}")


# ---------------------------------------------------------------- 5 · audit
# Re-reads the gate every few seconds so clicks made in Slack show up here without a manual refresh.
@st.fragment(run_every=3 if approval == "Slack" else None)
def live_status() -> None:
    g = Gate()
    d = g.get(ss.draft_id)
    label = {"pending_approval": "🟡 Pending approval", "approved": "🔵 Approved", "sent": "🟢 Sent",
             "rejected": "🔴 Rejected"}.get(d["status"], d["status"])
    st.markdown(f"**Draft status:** {label} · v{d['version']} · sha256 `{d['sha256'][:12]}`")
    c1, c2 = st.columns([3, 2])
    with c1:
        st.markdown("**Audit log** (`state/audit.jsonl`)")
        audit_table(g)
    with c2:
        st.markdown("**Outbox** (`state/outbox.jsonl`: what `send_email` sent)")
        outbox_view(g)


if ss.stage >= 3:
    st.header("5 · Audit trail")
    live_status()
