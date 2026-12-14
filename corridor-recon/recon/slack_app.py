"""Slack approval surface (Bolt for Python, Socket Mode: no public URL needed).

The agent never touches this module. It posts one approval card to the
channel; the buttons call recon.gate on behalf of the human who clicked.

Handlers are plain functions taking (gate, client, body) so they can be
tested with a fake Slack client; register() wires them into Bolt.
"""
from __future__ import annotations

import json
import os
from datetime import datetime

from .gate import ApprovalError, Gate

APPROVE, EDIT, REJECT, VIEW = "recon_approve", "recon_edit", "recon_reject", "recon_view"
EDIT_MODAL = "recon_edit_submit"


# Format a number as dollars, e.g. 1234.5 -> $1,234.50.
def _m(x) -> str:
    return f"${float(x):,.2f}"


# Build the Slack approval card: headline, totals, draft email and Approve/Edit/Reject buttons.
def card_blocks(draft: dict, recon: dict, *, note: str | None = None, final: str | None = None) -> list[dict]:
    brief = draft.get("brief") or {}
    t, inv = recon["totals"], recon["invoice"]
    src = draft.get("proposed_by", "agent")
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"⚠️ Invoice {inv['invoice_no']} needs approval"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*{brief.get('headline', '')}*"}},
        {"type": "section", "text": {"type": "mrkdwn",
                                     "text": "\n".join(f"• {p}" for p in brief.get("key_points", []))}},
        {"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*Invoice total*\n{_m(t['invoice_total_computed'])}"},
            {"type": "mrkdwn", "text": f"*Pay now*\n{_m(t['approve'])}"},
            {"type": "mrkdwn", "text": f"*Withhold (dispute)*\n{_m(t['dispute'])}"},
            {"type": "mrkdwn", "text": f"*Hold (confirm)*\n{_m(t['hold'])}"},
        ]},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*Recommended:* {brief.get('recommended_action', '')}"}},
        {"type": "divider"},
        {"type": "section", "text": {"type": "mrkdwn",
                                     "text": f"*Draft email to {draft['to']}*\n*Subject:* {draft['subject']}\n"
                                             f"```{draft['body'][:2600]}```"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            f"Draft `{draft['draft_id']}` v{draft['version']} · sha256 `{draft['sha256'][:12]}` · drafted by {src}"
            + (f"\n{note}" if note else "")}]},
    ]
    if final:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": final}})
    else:
        value = json.dumps({"draft_id": draft["draft_id"], "sha256": draft["sha256"]})
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "style": "primary", "action_id": APPROVE, "value": value,
             "text": {"type": "plain_text", "text": "Approve & send"},
             "confirm": {"title": {"type": "plain_text", "text": "Send this email?"},
                         "text": {"type": "mrkdwn", "text": f"Send exactly this text to {draft['to']}."},
                         "confirm": {"type": "plain_text", "text": "Send"},
                         "deny": {"type": "plain_text", "text": "Cancel"}}},
            {"type": "button", "action_id": EDIT, "value": value, "text": {"type": "plain_text", "text": "Edit"}},
            {"type": "button", "style": "danger", "action_id": REJECT, "value": value,
             "text": {"type": "plain_text", "text": "Reject"}},
        ]})
    return blocks


# Post the approval card to the channel and attach the full line-by-line CSV in a thread.
def post_for_approval(gate: Gate, client, channel: str, draft: dict, recon: dict, findings_csv: str | None = None) -> dict:
    resp = client.chat_postMessage(channel=channel, text=f"Invoice {recon['invoice']['invoice_no']} needs approval",
                                   blocks=card_blocks(draft, recon))
    gate.audit("slack_posted", draft_id=draft["draft_id"], channel=channel, message_ts=resp["ts"])
    if findings_csv:
        try:
            client.files_upload_v2(channel=channel, thread_ts=resp["ts"], file=findings_csv,
                                   title="Line-by-line reconciliation",
                                   initial_comment="Full line-by-line reconciliation (all 40 lines).")
        except Exception as e:  # attachment is nice-to-have; never block approval on it
            gate.audit("slack_attach_failed", error=str(e))
    return resp


# Slack user ID of the person who clicked.
def _who(body: dict) -> str:
    return body["user"]["id"]


# Current local time, for 'Approved by ... at ...' notes.
def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


# Approve button: approve this exact version, send it, and update the card. Errors are shown only to the clicker.
def handle_approve(gate: Gate, client, body: dict, recon: dict) -> None:
    v = json.loads(body["actions"][0]["value"])
    user, channel, ts = _who(body), body["channel"]["id"], body["message"]["ts"]
    try:
        gate.approve(v["draft_id"], approver=user, presented_sha256=v["sha256"])
        res = gate.send_approved(v["draft_id"], requested_by=user)
    except ApprovalError as e:
        client.chat_postEphemeral(channel=channel, user=user, text=f"⛔ {e}")
        return
    d = gate.get(v["draft_id"])
    client.chat_update(channel=channel, ts=ts, text="Approved and sent",
                       blocks=card_blocks(d, recon, final=f"✅ *Approved by <@{user}>* at {_stamp()} · sent to "
                                                          f"{d['to']} · `{res['message_id']}`"))


# Reject button: mark the draft rejected and update the card.
def handle_reject(gate: Gate, client, body: dict, recon: dict) -> None:
    v = json.loads(body["actions"][0]["value"])
    user, channel, ts = _who(body), body["channel"]["id"], body["message"]["ts"]
    try:
        gate.reject(v["draft_id"], approver=user, reason="rejected in Slack")
    except ApprovalError as e:
        client.chat_postEphemeral(channel=channel, user=user, text=f"⛔ {e}")
        return
    d = gate.get(v["draft_id"])
    client.chat_update(channel=channel, ts=ts, text="Rejected",
                       blocks=card_blocks(d, recon, final=f"❌ *Rejected by <@{user}>* at {_stamp()}. Nothing was sent."))


# Edit button: open a pop-up with the subject and body ready to edit.
def open_edit_modal(gate: Gate, client, body: dict) -> None:
    v = json.loads(body["actions"][0]["value"])
    d = gate.get(v["draft_id"])
    meta = json.dumps({"draft_id": d["draft_id"], "channel": body["channel"]["id"], "ts": body["message"]["ts"]})
    client.views_open(trigger_id=body["trigger_id"], view={
        "type": "modal", "callback_id": EDIT_MODAL, "private_metadata": meta,
        "title": {"type": "plain_text", "text": "Edit draft email"},
        "submit": {"type": "plain_text", "text": "Save (needs approval)"},
        "blocks": [
            {"type": "input", "block_id": "subject", "label": {"type": "plain_text", "text": "Subject"},
             "element": {"type": "plain_text_input", "action_id": "v", "initial_value": d["subject"]}},
            {"type": "input", "block_id": "body", "label": {"type": "plain_text", "text": "Body"},
             "element": {"type": "plain_text_input", "action_id": "v", "multiline": True,
                         "initial_value": d["body"][:3000]}},
        ],
    })


# Save the edit from the pop-up, then refresh the card so the new version needs approval.
def handle_edit_submit(gate: Gate, client, body: dict, view: dict, recon: dict) -> None:
    meta = json.loads(view["private_metadata"])
    vals = view["state"]["values"]
    user = body["user"]["id"]
    d = gate.revise(meta["draft_id"], subject=vals["subject"]["v"]["value"], body=vals["body"]["v"]["value"],
                    editor=user)
    client.chat_update(channel=meta["channel"], ts=meta["ts"], text="Draft edited, needs approval",
                       blocks=card_blocks(d, recon, note=f"✏️ Edited by <@{user}> at {_stamp()}. "
                                                         f"Previous approval (if any) is void; approve this version."))


# Connect the Slack buttons and the edit pop-up to the handlers above.
def register(app, gate: Gate, recon_provider) -> None:
    """Wire handlers into a Bolt App. recon_provider() returns the current reconciliation."""

    # Approve button clicked.
    @app.action(APPROVE)
    def _a(ack, body, client):
        ack()
        handle_approve(gate, client, body, recon_provider())

    # Reject button clicked.
    @app.action(REJECT)
    def _r(ack, body, client):
        ack()
        handle_reject(gate, client, body, recon_provider())

    # Edit button clicked.
    @app.action(EDIT)
    def _e(ack, body, client):
        ack()
        open_edit_modal(gate, client, body)

    # Edit pop-up submitted.
    @app.view(EDIT_MODAL)
    def _s(ack, body, view, client):
        ack()
        handle_edit_submit(gate, client, body, view, recon_provider())


# True if all three Slack settings are present in .env.
def slack_configured() -> bool:
    return all(os.environ.get(k) for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_APPROVAL_CHANNEL"))
