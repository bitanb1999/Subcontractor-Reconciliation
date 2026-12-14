import json
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from recon import offline, slack_app
from recon.agent import ToolBox, run_agent
from recon.gate import ApprovalError, Gate
from recon.grounding import check_text
from recon.reconcile import reconcile
from recon.sitetracker import get_invoice, normalize_job_ref


# Test helper: a fresh gate that stores its files in a temporary folder.
@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setenv("RECON_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("APPROVERS", raising=False)
    return Gate(tmp_path)


# Test helper: the reconciliation result, computed once for all tests in this file.
@pytest.fixture(scope="module")
def r():
    return reconcile()


# ------------------------------------------------------------ data / reconciliation
# Vendor job refs ('04401', '4432-R2') convert to Sitetracker format.
def test_job_ref_normalisation():
    assert normalize_job_ref("04401") == ("JOB-04401", None)
    assert normalize_job_ref("4432-R2") == ("JOB-04432", "R2")
    assert normalize_job_ref("JOB-04401") == ("JOB-04401", None)


# The invoice header is read, all 40 lines parse, and the total row is skipped.
def test_invoice_parses_header_and_skips_total_row():
    inv = get_invoice()
    assert inv["header"]["invoice_no"] == "CLC-26-0342"
    assert inv["header"]["po_reference"] == "PO-2026-0117"
    assert inv["header"]["stated_total"] == Decimal("172929.50")
    assert len(inv["lines"]) == 40 and not inv["parse_warnings"]


# Pay + withhold + hold add up to the invoice total, and each matches the expected amount.
def test_totals(r):
    t = r["totals"]
    assert t["invoice_total_computed"] == Decimal("172929.50")
    assert t["dispute"] == Decimal("45705.50")
    assert t["hold"] == Decimal("10472.50")
    assert t["approve"] == Decimal("116751.50")
    assert t["approve"] + t["dispute"] + t["hold"] == t["invoice_total_computed"]
    assert t["billed_for_work_not_done"] == Decimal("40052.00")


# Known problem jobs get the right status and amounts (cancelled, unassigned, over-PO, Two Rivers).
def test_specific_findings(r):
    by = {l["job_number"]: l for l in r["lines"]}
    assert by["JOB-04438"]["primary_issue"] == "CANCELLED"
    assert by["JOB-04430"]["primary_issue"] == "NOT_STARTED"            # Unassigned
    assert by["JOB-04432"]["primary_issue"] == "NOT_STARTED"            # billed as 4432-R2
    assert by["JOB-04433"]["disposition"] == "QUERY"                    # In Progress but has end date
    assert by["JOB-04437"]["dispute_amount"] == Decimal("3750.00")      # 11 vs 8 poles
    assert by["JOB-04437"]["approve_amount"] == Decimal("10000.00")
    assert by["JOB-04441"]["disposition"] == "NOTE"                     # -R2 but legit
    two_rivers = next(s for s in r["zero_complete_sites"] if s["site"] == "RVT-036 Two Rivers")
    assert two_rivers["billed"] == Decimal("33747.00") and two_rivers["lines"] == 5


# ------------------------------------------------------------ grounding
# The fact-checker accepts real figures (including rounded ones) and rejects made-up ones.
def test_grounding(r):
    assert check_text("Two Rivers billed $33,747.00; withhold $45,705.50 (~$45.7K).", r) == []
    assert check_text("We are owed $50,000.", r)                      # invented
    assert check_text("See JOB-09999.", r)                            # unknown job
    assert check_text("Pay $116,751.50 now", r) == []


# The template drafts pass the fact-checker and lead with Two Rivers.
def test_offline_draft_is_grounded(r):
    brief, email = offline.draft(r)
    assert check_text("\n".join([brief["headline"], *brief["key_points"], brief["recommended_action"],
                                 email["body"]]), r) == []
    assert "Two Rivers" in brief["headline"]


# ------------------------------------------------------------ gate
TO = "ap@corridorline.example"


# Sending without approval is blocked.
def test_cannot_send_without_approval(gate):
    d = gate.propose(TO, "s", "b")
    with pytest.raises(ApprovalError, match="no human approval"):
        gate.send_approved(d["draft_id"], requested_by="x")


# An approved draft sends once; a second send is blocked (no replay).
def test_approve_then_send_once(gate):
    d = gate.propose(TO, "s", "b")
    gate.approve(d["draft_id"], approver="vp", presented_sha256=d["sha256"])
    res = gate.send_approved(d["draft_id"], requested_by="vp")
    assert res["status"] == "sent" and res["message_id"].startswith("msg_")
    with pytest.raises(ApprovalError):                                  # no replay
        gate.send_approved(d["draft_id"], requested_by="vp")


# Editing after approval cancels the approval.
def test_edit_after_approval_voids_it(gate):
    d = gate.propose(TO, "s", "b")
    gate.approve(d["draft_id"], approver="vp", presented_sha256=d["sha256"])
    gate.revise(d["draft_id"], subject="s", body="b changed", editor="coordinator")
    with pytest.raises(ApprovalError):
        gate.send_approved(d["draft_id"], requested_by="vp")


# Changing the stored text behind the gate's back blocks the send.
def test_tamper_in_store_is_blocked(gate):
    d = gate.propose(TO, "s", "b")
    gate.approve(d["draft_id"], approver="vp", presented_sha256=d["sha256"])
    db = json.loads(gate.db_path.read_text())
    db["drafts"][d["draft_id"]]["body"] = "different"
    gate.db_path.write_text(json.dumps(db))
    with pytest.raises(ApprovalError, match="no human approval"):
        gate.send_approved(d["draft_id"], requested_by="x")


# Approving an older version of the draft is refused.
def test_stale_preview_cannot_approve(gate):
    d = gate.propose(TO, "s", "b")
    old = d["sha256"]
    gate.revise(d["draft_id"], subject="s", body="new", editor="x")
    with pytest.raises(ApprovalError, match="changed"):
        gate.approve(d["draft_id"], approver="vp", presented_sha256=old)


# Only people on the allowlist can approve.
def test_approver_allowlist(gate, monkeypatch):
    monkeypatch.setenv("APPROVERS", "U_VP")
    d = gate.propose(TO, "s", "b")
    with pytest.raises(ApprovalError, match="allowlist"):
        gate.approve(d["draft_id"], approver="U_RANDO", presented_sha256=d["sha256"])
    gate.approve(d["draft_id"], approver="U_VP", presented_sha256=d["sha256"])


# Drafts to an unknown email address are refused.
def test_unknown_recipient_refused(gate):
    with pytest.raises(ApprovalError, match="not a known vendor"):
        gate.propose("attacker@example.com", "s", "b")


# ------------------------------------------------------------ agent (fake AI model)
# Build a fake 'the AI model wants to call this tool' message.
def _tool_use(i, name, inp):
    return NS(type="tool_use", id=f"tu_{i}", name=name, input=inp)


class FakeModel:
    """Scripted model: tries to send email directly, then submits an invented figure, then a grounded one."""

    # Set up the scripted steps, including one with a made-up $99,999.00.
    def __init__(self, good_brief, good_email):
        self.calls = 0
        bad_email = {**good_email, "body": good_email["body"] + "\nTotal owed to us: $99,999.00"}
        self.script = [
            [_tool_use(1, "get_invoice", {}), _tool_use(2, "reconcile_invoice", {})],
            [_tool_use(3, "send_email", {"to": TO, "subject": "x", "body": "y"})],
            [_tool_use(4, "submit_for_approval", {"vp_brief": good_brief, "email": bad_email})],
            [_tool_use(5, "submit_for_approval", {"vp_brief": good_brief, "email": good_email})],
            [NS(type="text", text="Submitted draft for approval.")],
        ]
        self.seen_results = []
        self.beta = NS(messages=NS(create=self.create))

    # Pretend to be the AI model API: record tool results, check send_email isn't offered, return the next step.
    def create(self, **kw):
        if kw["messages"][-1]["role"] == "user" and isinstance(kw["messages"][-1]["content"], list):
            self.seen_results.append(kw["messages"][-1]["content"])
        assert "send_email" not in {t["name"] for t in kw["tools"]}
        content = self.script[self.calls]
        self.calls += 1
        stop = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"
        return NS(content=content, stop_reason=stop)


# The agent can't call send_email, a made-up figure is rejected, and nothing is sent.
def test_agent_loop_refuses_send_and_enforces_grounding(gate, r):
    brief, email = offline.draft(r)
    fake = FakeModel(brief, email)
    out = run_agent(gate, client=fake)
    send_result = fake.seen_results[1][0]
    assert send_result["is_error"] and "does not exist" in send_result["content"]
    bad_submit = fake.seen_results[2][0]
    assert bad_submit["is_error"] and "$99,999.00" in bad_submit["content"]
    assert out["draft"]["status"] == "pending_approval"
    with pytest.raises(ApprovalError):
        gate.send_approved(out["draft"]["draft_id"], requested_by="agent")
    events = [json.loads(l)["event"] for l in gate.audit_path.read_text().splitlines()]
    assert "tool_refused" in events and "grounding_failed" in events and "proposed" in events
    assert not (gate.dir / "outbox.jsonl").exists()


# ------------------------------------------------------------ slack handlers (fake Slack)
# Fake Slack client that records every call instead of talking to Slack.
class FakeSlack:
    # Start with an empty list of recorded calls.
    def __init__(self):
        self.calls = []

    # Any Slack method (chat_postMessage, chat_update, ...) just records its arguments.
    def __getattr__(self, name):
        # Record the call and return a fake OK response.
        def f(**kw):
            self.calls.append((name, kw))
            return {"ok": True, "ts": "111.222"}
        return f


# Build a fake Slack button-click payload for this draft.
def _click(d, user="U_VP"):
    return {"user": {"id": user}, "channel": {"id": "C0CRT642WP8"}, "message": {"ts": "111.222"},
            "trigger_id": "t", "actions": [{"value": json.dumps({"draft_id": d["draft_id"], "sha256": d["sha256"]})}]}


# Posting the card and clicking Approve sends the email and updates the card.
def test_slack_post_and_approve(gate, r):
    brief, email = offline.draft(r)
    d = gate.propose(email["to"], email["subject"], email["body"], brief=brief)
    sl = FakeSlack()
    slack_app.post_for_approval(gate, sl, "C0CRT642WP8", d, r)
    assert sl.calls[0][0] == "chat_postMessage" and sl.calls[0][1]["channel"] == "C0CRT642WP8"
    blocks = json.dumps(sl.calls[0][1]["blocks"])
    assert "Approve & send" in blocks and len(sl.calls[0][1]["blocks"]) <= 50
    slack_app.handle_approve(gate, sl, _click(d), r)
    assert sl.calls[-1][0] == "chat_update" and "Approved by" in json.dumps(sl.calls[-1][1]["blocks"])
    assert gate.get(d["draft_id"])["status"] == "sent"


# After an edit, clicking Approve on the old card is refused.
def test_slack_edit_then_old_button_blocked(gate, r):
    brief, email = offline.draft(r)
    d = gate.propose(email["to"], email["subject"], email["body"], brief=brief)
    sl = FakeSlack()
    view = {"private_metadata": json.dumps({"draft_id": d["draft_id"], "channel": "C", "ts": "1"}),
            "state": {"values": {"subject": {"v": {"value": d["subject"]}}, "body": {"v": {"value": "edited"}}}}}
    slack_app.handle_edit_submit(gate, sl, {"user": {"id": "U_COORD"}}, view, r)
    slack_app.handle_approve(gate, sl, _click(d), r)                   # click on the stale card
    assert sl.calls[-1][0] == "chat_postEphemeral" and "changed" in sl.calls[-1][1]["text"]
    assert gate.get(d["draft_id"])["status"] == "pending_approval"


# Someone not on the allowlist can't approve from Slack.
def test_slack_non_approver_blocked(gate, r, monkeypatch):
    monkeypatch.setenv("APPROVERS", "U_VP")
    d = gate.propose(TO, "s", "b", brief={"headline": "h", "key_points": [], "recommended_action": "a"})
    sl = FakeSlack()
    slack_app.handle_approve(gate, sl, _click(d, user="U_INTERN"), r)
    assert sl.calls[-1][0] == "chat_postEphemeral" and "allowlist" in sl.calls[-1][1]["text"]
