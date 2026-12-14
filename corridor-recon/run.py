#!/usr/bin/env python3
"""Corridor Line invoice reconciliation agent: demo entry point.

  python run.py                 full run: reconcile -> agent drafts -> human approves in Slack (or terminal)
  python run.py --offline       same, but drafts with templates instead of the AI model (no API key needed)
  python run.py --terminal      force terminal approval even if Slack is configured
  python run.py reconcile       just the deterministic reconciliation table
  python run.py send [DRAFT]    try to send a draft directly (demonstrates the gate blocking it)
  python run.py audit           print the audit log
  python run.py reset           clear drafts, approvals, audit log and outbox
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from recon import offline
from recon.gate import ApprovalError, Gate
from recon.grounding import check_text
from recon.reconcile import reconcile

console = Console()
OUT = ROOT / "out"
COLORS = {"DISPUTE": "red", "QUERY": "yellow", "NOTE": "cyan", "OK": "green"}


# Format a number as dollars, e.g. 1234.5 -> $1,234.50.
def m(x) -> str:
    return f"${float(x):,.2f}"


# ---------------------------------------------------------------- reporting
# Print the reconciliation summary: totals, findings by issue, problem sites, clean checks (and every line with --all).
def show_reconciliation(r: dict, *, all_lines: bool = False) -> None:
    inv, t = r["invoice"], r["totals"]
    console.print(Panel.fit(
        f"[bold]{inv['vendor']}[/] · invoice [bold]{inv['invoice_no']}[/] · {inv['period']} · {inv['po_reference']}\n"
        f"{inv['line_count']} lines · billed [bold]{m(t['invoice_total_computed'])}[/]\n\n"
        f"[green]Pay now      {m(t['approve']):>14}[/]\n"
        f"[red]Withhold     {m(t['dispute']):>14}[/]  ({t['dispute_pct']}%)\n"
        f"[yellow]Hold/confirm {m(t['hold']):>14}[/]\n\n"
        f"[bold red]Billed for work Sitetracker says is not done: {m(t['billed_for_work_not_done'])}[/]",
        title="Reconciliation", border_style="blue"))

    tb = Table(title="Findings by issue", show_lines=False)
    for c in ("Issue", "Disposition", "Lines", "Jobs", "Disputed", "Held"):
        tb.add_column(c, justify="right" if c in ("Lines", "Disputed", "Held") else "left")
    for code, v in r["by_issue"].items():
        col = COLORS[v["disposition"]]
        tb.add_row(v["label"], f"[{col}]{v['disposition']}[/]", str(v["lines"]),
                   ", ".join(j.replace("JOB-", "") for j in v["jobs"]), m(v["amount_disputed"]), m(v["amount_held"]))
    console.print(tb)

    for s in r["zero_complete_sites"]:
        if s["disputed"] > 0 and s["held"] == 0:
            console.print(f"[bold red]▶ {s['site']}: {m(s['billed'])} billed across {s['lines']} jobs, "
                          f"0 complete in Sitetracker.[/]")
    console.print("[green]✓ " + "\n✓ ".join(r["clean_checks"]) + "[/]")

    if all_lines:
        lt = Table(title="All lines")
        for c in ("Ref", "Job", "Site", "Item", "Qty", "PO qty", "Billed", "ST status", "Disp.", "Dispute", "Hold"):
            lt.add_column(c)
        for l in r["lines"]:
            col = COLORS[l["disposition"]]
            lt.add_row(l["job_ref_raw"], l["job_number"], l["location"], l["work_item"], f"{l['qty']:,}",
                       f"{l['po_qty']:,}" if l["po_qty"] is not None else "-", m(l["line_total"]),
                       l["st_status"] or "-", f"[{col}]{l['disposition']}[/]", m(l["dispute_amount"]),
                       m(l["hold_amount"]))
        console.print(lt)


# Save the line-by-line reconciliation to out/reconciliation_<invoice>.csv and return its path.
def write_outputs(r: dict) -> Path:
    OUT.mkdir(exist_ok=True)
    path = OUT / f"reconciliation_{r['invoice']['invoice_no']}.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["invoice_ref", "job_number", "site", "work_item", "qty", "uom", "rate", "line_total",
                    "sitetracker_status", "actual_end", "po_line", "po_qty", "po_unit_price", "disposition",
                    "approve", "dispute", "hold", "issues"])
        for l in r["lines"]:
            w.writerow([l["job_ref_raw"], l["job_number"], l["location"], l["work_item"], l["qty"], l["uom"],
                        l["rate"], l["line_total"], l["st_status"], l["st_actual_end"], l["po_line"], l["po_qty"],
                        l["po_unit_price"], l["disposition"], l["approve_amount"], l["dispute_amount"],
                        l["hold_amount"], " | ".join(f"{i['label']}: {i['detail']}" for i in l["issues"])])
    return path


# Print the VP brief and the draft email (with its version and fingerprint) in the terminal.
def show_draft(d: dict) -> None:
    b = d.get("brief") or {}
    console.print(Panel(
        f"[bold]{b.get('headline', '')}[/]\n\n" + "\n".join(f"• {p}" for p in b.get("key_points", []))
        + f"\n\n[bold]Recommended:[/] {b.get('recommended_action', '')}",
        title="VP brief", border_style="magenta"))
    console.print(Panel(f"[bold]To:[/] {d['to']}\n[bold]Subject:[/] {d['subject']}\n\n{d['body']}",
                        title=f"Draft email {d['draft_id']} v{d['version']} · sha256 {d['sha256'][:12]} · "
                              f"status {d['status']}", border_style="yellow"))


# ---------------------------------------------------------------- drafting
# True if an Anthropic API key or token is available, so we can use the AI model (Anthropic SDK in this implementation).
def have_claude_credentials() -> bool:
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    return (Path.home() / ".config" / "anthropic").exists()


# Let the AI agent read the data and submit a draft, printing each step as it happens.
def draft_with_agent(gate: Gate) -> dict | None:
    from recon.agent import MODEL, run_agent

    console.rule(f"[bold]Agent ({MODEL})")
    icons = {"thinking": "[dim]…", "tool": "[cyan]⚙", "model": "[white]💬"}

    # Print one agent step (thinking, tool call or model text) with an icon.
    def on_event(kind, msg):
        console.print(f"{icons.get(kind, '')} {msg}[/]")

    with console.status("Agent working…"):
        out = run_agent(gate, on_event=on_event)
    return out["draft"]


# No-AI fallback: build the brief and email from templates, fact-check them, then store the draft.
def draft_offline(gate: Gate, r: dict) -> dict:
    console.rule("[bold]Offline drafter (templates, no LLM)")
    brief, email = offline.draft(r)
    problems = check_text("\n".join([brief["headline"], *brief["key_points"], brief["recommended_action"],
                                     email["body"]]), r)
    if problems:
        raise SystemExit("Offline template failed grounding: " + "; ".join(problems))
    return gate.propose(email["to"], email["subject"], email["body"], brief=brief, proposed_by="offline-template")


# ---------------------------------------------------------------- approval
# Ask a person in the terminal to approve, edit, reject or skip the draft.
def approve_in_terminal(gate: Gate, d: dict) -> None:
    console.rule("[bold]Human approval (terminal)")
    show_draft(d)
    approver = os.environ.get("TERMINAL_APPROVER") or console.input("Your name (approver): ").strip() or "unknown"
    while True:
        choice = console.input("[bold]\\[a]pprove & send · \\[e]dit · \\[r]eject · \\[q]uit without sending: [/]").strip().lower()
        if choice == "a":
            try:
                gate.approve(d["draft_id"], approver=approver, presented_sha256=d["sha256"])
                res = gate.send_approved(d["draft_id"], requested_by=approver)
                console.print(f"[bold green]✅ Sent by approval of {approver}: {res['message_id']}[/]")
            except ApprovalError as e:
                console.print(f"[bold red]⛔ {e}[/]")
            return
        if choice == "e":
            editor = os.environ.get("EDITOR", "nano")
            tmp = OUT / f"{d['draft_id']}_edit.txt"
            OUT.mkdir(exist_ok=True)
            tmp.write_text(f"{d['subject']}\n---\n{d['body']}")
            os.system(f'{editor} "{tmp}"')
            subject, _, body = tmp.read_text().partition("\n---\n")
            d = gate.revise(d["draft_id"], subject=subject.strip(), body=body.rstrip("\n"), editor=approver)
            console.print("[yellow]Edited: new hash, needs approval.[/]")
            show_draft(d)
        elif choice == "r":
            gate.reject(d["draft_id"], approver=approver, reason="rejected in terminal")
            console.print("[red]❌ Rejected. Nothing was sent.[/]")
            return
        elif choice == "q":
            console.print("Left pending. Nothing was sent.")
            return


# Post the approval card to Slack and keep listening for button clicks until Ctrl-C.
def approve_in_slack(gate: Gate, d: dict, r: dict, csv_path: Path) -> None:
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    from recon import slack_app

    channel = os.environ["SLACK_APPROVAL_CHANNEL"]
    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    slack_app.register(app, gate, lambda: r)
    slack_app.post_for_approval(gate, app.client, channel, d, r, findings_csv=str(csv_path))
    console.rule("[bold]Waiting for human approval in Slack")
    console.print(f"Posted draft [bold]{d['draft_id']}[/] to channel {channel}. The agent is finished; "
                  f"only a person clicking in Slack can send it. Ctrl-C to stop listening.")
    if not os.environ.get("APPROVERS"):
        console.print("[yellow]⚠ APPROVERS is not set, so anyone in the channel can approve. "
                      "Set APPROVERS=U0123... in .env to restrict it.[/]")
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()


# ---------------------------------------------------------------- commands
# Main flow: reconcile -> draft (AI model or templates) -> human approval (Slack or terminal).
def cmd_run(args) -> None:
    gate = Gate()
    r = reconcile()
    show_reconciliation(r)
    csv_path = write_outputs(r)
    console.print(f"[dim]Line-by-line file: {csv_path.relative_to(ROOT)}[/]")

    if args.offline or not have_claude_credentials():
        if not args.offline:
            console.print("[yellow]No Anthropic credentials found; using the offline drafter. "
                          "Set ANTHROPIC_API_KEY to use the AI model.[/]")
        d = draft_offline(gate, r)
    else:
        d = draft_with_agent(gate)
        if d is None:
            raise SystemExit("Agent finished without submitting a draft. See state/audit.jsonl.")

    from recon.slack_app import slack_configured
    if slack_configured() and not args.terminal:
        show_draft(d)
        approve_in_slack(gate, d, r, csv_path)
    else:
        approve_in_terminal(gate, d)


# Return the draft with this ID, or the most recent one if no ID is given.
def _pick(gate: Gate, draft_id: str | None) -> dict:
    d = gate.get(draft_id) if draft_id else gate.latest_draft()
    if not d:
        raise SystemExit("No drafts yet. Run `python run.py` first.")
    return d


# Try to send a draft directly, skipping approval. Used in the demo to show the gate blocking it.
def cmd_send(args) -> None:
    gate = Gate()
    d = _pick(gate, args.draft)
    console.print(f"Attempting to send draft {d['draft_id']} (status {d['status']}) without going through approval…")
    try:
        res = gate.send_approved(d["draft_id"], requested_by="cli:direct-send")
        console.print(f"[green]Sent {res['message_id']} (an unused approval for this exact text existed).[/]")
    except ApprovalError as e:
        console.print(f"[bold red]⛔ {e}[/]")


# Print the audit log as a table: who did what, and when.
def cmd_audit(args) -> None:
    p = Gate().audit_path
    if not p.exists():
        return console.print("Audit log is empty.")
    t = Table(title=str(p.relative_to(ROOT)))
    for c in ("time (UTC)", "event", "draft", "who", "detail"):
        t.add_column(c)
    for line in p.read_text().splitlines():
        e = json.loads(line)
        who = e.get("approver") or e.get("by") or e.get("editor") or ""
        detail = e.get("reason") or e.get("message_id") or (e.get("sha256", "") or "")[:12]
        col = "red" if "blocked" in e["event"] or "refused" in e["event"] or "failed" in e["event"] else (
            "green" if e["event"] in ("sent", "approved") else "white")
        t.add_row(e["ts"][11:19], f"[{col}]{e['event']}[/]", e.get("draft_id", ""), who, str(detail))
    console.print(t)


# Wipe the state/ and out/ folders for a fresh demo run.
def cmd_reset(args) -> None:
    for p in (ROOT / "state", OUT):
        shutil.rmtree(p, ignore_errors=True)
        p.mkdir()
    console.print("State cleared.")


# Read the command-line arguments and run the matching command.
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="draft with templates instead of the AI model")
    ap.add_argument("--terminal", action="store_true", help="approve in the terminal even if Slack is configured")
    sub = ap.add_subparsers(dest="cmd")
    rc = sub.add_parser("reconcile")
    rc.add_argument("--all", action="store_true", help="show every line")
    for name in ("send",):
        sp = sub.add_parser(name)
        sp.add_argument("draft", nargs="?")
    sub.add_parser("audit")
    sub.add_parser("reset")
    args = ap.parse_args()
    if args.cmd == "reconcile":
        r = reconcile()
        show_reconciliation(r, all_lines=args.all)
        console.print(f"[dim]Wrote {write_outputs(r).relative_to(ROOT)}[/]")
    elif args.cmd == "send":
        cmd_send(args)
    elif args.cmd == "audit":
        cmd_audit(args)
    elif args.cmd == "reset":
        cmd_reset(args)
    else:
        cmd_run(args)


if __name__ == "__main__":
    main()
