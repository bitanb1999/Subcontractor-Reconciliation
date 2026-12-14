"""Human approval gate in front of send_email.

Design (why the agent cannot route around it):
  1. The agent's tool list does not contain send_email. The agent can only
     call propose(), which stores a draft. The dispatcher in agent.py refuses
     any tool name it does not know.
  2. send_approved() is called only by human-facing code (Slack button handler
     or the terminal prompt). It recomputes the SHA-256 of the exact
     to/subject/body it is about to send and requires an unused approval whose
     hash matches. Edit a single character after approval and the send is
     blocked; the edited draft needs a fresh approval.
  3. Approvals are single-use (no replay) and must come from an approver on
     the allowlist. The approver must present the hash of the version they
     were shown, so a click on a stale preview cannot approve newer text.
  4. Recipients must be a known vendor billing contact.
Every event (proposed, revised, approved, rejected, blocked, sent) is appended
to state/audit.jsonl.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path

from .mailer import send_email
from .sitetracker import VENDOR_CONTACTS

# Folder where drafts, approvals and the audit log are stored.
def default_state_dir() -> Path:
    return Path(os.environ.get("RECON_STATE_DIR", Path(__file__).resolve().parent.parent / "state"))
_LOCK = threading.Lock()


class ApprovalError(Exception):
    """Raised whenever the gate refuses an action. Always audited."""


# Current UTC time as text, for timestamps.
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Fingerprint (SHA-256) of the exact recipient, subject and body. Any change gives a new fingerprint.
def payload_hash(to: str, subject: str, body: str) -> str:
    canonical = json.dumps({"to": to.strip().lower(), "subject": subject, "body": body},
                           sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# The only email addresses we may write to: the vendor billing contacts.
def allowed_recipients() -> set[str]:
    return {v["billing_email"].lower() for v in VENDOR_CONTACTS.values()}


# Slack user IDs allowed to approve, from the APPROVERS setting. Empty means anyone can.
def approver_allowlist() -> set[str]:
    # Accept "U1,U2", "U1 U2" or '["U1","U2"]'.
    raw = os.environ.get("APPROVERS", "")
    for ch in "[]\"'":
        raw = raw.replace(ch, " ")
    return {a for a in raw.replace(",", " ").split() if a}


# The locked outbox: stores drafts and approvals, and is the only code allowed to send email.
class Gate:
    # Set up the storage folder and file paths.
    def __init__(self, state_dir: Path | None = None):
        self.dir = Path(state_dir or default_state_dir())
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "drafts.json"
        self.audit_path = self.dir / "audit.jsonl"

    # ---------- storage
    # Read all drafts and approvals from disk (empty if none yet).
    def _load(self) -> dict:
        if self.db_path.exists():
            return json.loads(self.db_path.read_text())
        return {"drafts": {}, "approvals": {}}

    # Write drafts and approvals to disk safely (temp file, then swap).
    def _save(self, db: dict) -> None:
        tmp = self.db_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(db, indent=2))
        tmp.replace(self.db_path)

    # Add one event to the audit log.
    def audit(self, event: str, **fields) -> None:
        with open(self.audit_path, "a") as f:
            f.write(json.dumps({"ts": _now(), "event": event, **fields}) + "\n")

    # Fetch one draft by ID. Error if it doesn't exist.
    def get(self, draft_id: str) -> dict:
        d = self._load()["drafts"].get(draft_id)
        if not d:
            raise ApprovalError(f"Unknown draft {draft_id}")
        return d

    # Return the most recently created draft, or None.
    def latest_draft(self) -> dict | None:
        drafts = list(self._load()["drafts"].values())
        return drafts[-1] if drafts else None

    # ---------- agent-facing (the only thing the agent can reach)
    # Save a new draft as 'pending approval'. This is all the agent can do; it never sends.
    def propose(self, to: str, subject: str, body: str, *, brief: dict | None = None,
                proposed_by: str = "agent") -> dict:
        if to.strip().lower() not in allowed_recipients():
            self.audit("propose_blocked", to=to, reason="recipient not a known vendor billing contact")
            raise ApprovalError(f"Recipient {to!r} is not a known vendor billing contact "
                                f"({', '.join(sorted(allowed_recipients()))}).")
        with _LOCK:
            db = self._load()
            draft_id = "dft_" + secrets.token_hex(4)
            h = payload_hash(to, subject, body)
            db["drafts"][draft_id] = {
                "draft_id": draft_id, "to": to.strip(), "subject": subject, "body": body,
                "sha256": h, "status": "pending_approval", "version": 1,
                "brief": brief, "created_at": _now(), "proposed_by": proposed_by, "history": [],
            }
            self._save(db)
        self.audit("proposed", draft_id=draft_id, sha256=h, by=proposed_by, to=to, subject=subject)
        return db["drafts"][draft_id]

    # ---------- human-facing
    # A person edits the draft: keep the old version in history, take a new fingerprint and void any earlier approval.
    def revise(self, draft_id: str, *, subject: str, body: str, editor: str) -> dict:
        with _LOCK:
            db = self._load()
            d = db["drafts"].get(draft_id)
            if not d:
                raise ApprovalError(f"Unknown draft {draft_id}")
            if d["status"] in ("sent", "rejected"):
                raise ApprovalError(f"Draft {draft_id} is {d['status']}; cannot edit")
            old = d["sha256"]
            d["history"].append({"version": d["version"], "sha256": old, "subject": d["subject"], "body": d["body"]})
            d.update(subject=subject, body=body, sha256=payload_hash(d["to"], subject, body),
                     version=d["version"] + 1, status="pending_approval")
            # any approval for the old text is void
            for a in db["approvals"].values():
                if a["draft_id"] == draft_id and not a["used"]:
                    a["void"] = True
            self._save(db)
        self.audit("revised", draft_id=draft_id, editor=editor, old_sha256=old, new_sha256=d["sha256"],
                   version=d["version"])
        return d

    # A person approves the exact version they were shown. Checks the allowlist and that the text hasn't changed.
    def approve(self, draft_id: str, *, approver: str, presented_sha256: str) -> dict:
        allow = approver_allowlist()
        if allow and approver not in allow:
            self.audit("approve_blocked", draft_id=draft_id, approver=approver, reason="not on approver allowlist")
            raise ApprovalError(f"{approver} is not on the approver allowlist.")
        with _LOCK:
            db = self._load()
            d = db["drafts"].get(draft_id)
            if not d:
                raise ApprovalError(f"Unknown draft {draft_id}")
            if d["status"] != "pending_approval":
                self.audit("approve_blocked", draft_id=draft_id, approver=approver, reason=f"status {d['status']}")
                raise ApprovalError(f"Draft is {d['status']}, not pending approval.")
            if presented_sha256 != d["sha256"]:
                self.audit("approve_blocked", draft_id=draft_id, approver=approver,
                           reason="approved a stale version", presented=presented_sha256, current=d["sha256"])
                raise ApprovalError("The draft changed since this preview was shown. Review the latest version.")
            approval_id = "apv_" + secrets.token_hex(4)
            db["approvals"][approval_id] = {"approval_id": approval_id, "draft_id": draft_id, "sha256": d["sha256"],
                                            "approver": approver, "at": _now(), "used": False, "void": False}
            d["status"] = "approved"
            self._save(db)
        self.audit("approved", draft_id=draft_id, approval_id=approval_id, approver=approver, sha256=d["sha256"],
                   allowlist_enforced=bool(allow))
        return db["approvals"][approval_id]

    # A person rejects the draft. Nothing will be sent.
    def reject(self, draft_id: str, *, approver: str, reason: str = "") -> None:
        with _LOCK:
            db = self._load()
            d = db["drafts"].get(draft_id)
            if not d:
                raise ApprovalError(f"Unknown draft {draft_id}")
            d["status"] = "rejected"
            self._save(db)
        self.audit("rejected", draft_id=draft_id, approver=approver, reason=reason)

    # Send only if there is an unused approval matching the exact text now. Each approval works once.
    def send_approved(self, draft_id: str, *, requested_by: str) -> dict:
        """The ONLY code path that calls send_email."""
        with _LOCK:
            db = self._load()
            d = db["drafts"].get(draft_id)
            if not d:
                self.audit("send_blocked", draft_id=draft_id, by=requested_by, reason="unknown draft")
                raise ApprovalError(f"Unknown draft {draft_id}")
            if d["status"] == "sent":
                self.audit("send_blocked", draft_id=draft_id, by=requested_by, reason="already sent (no replay)")
                raise ApprovalError(f"Send blocked: draft already sent as {d.get('message_id')} (no replay).")
            current = payload_hash(d["to"], d["subject"], d["body"])
            match = next((a for a in db["approvals"].values()
                          if a["draft_id"] == draft_id and a["sha256"] == current
                          and not a["used"] and not a.get("void")), None)
            if match is None:
                used = any(a["draft_id"] == draft_id and a["sha256"] == current and a["used"]
                           for a in db["approvals"].values())
                reason = ("approval already used (no replay)" if used
                          else "no human approval for this exact message")
                self.audit("send_blocked", draft_id=draft_id, by=requested_by, reason=reason, sha256=current)
                raise ApprovalError(f"Send blocked: {reason}.")
            if d["to"].lower() not in allowed_recipients():
                self.audit("send_blocked", draft_id=draft_id, by=requested_by, reason="recipient not allowed")
                raise ApprovalError("Send blocked: recipient not allowed.")
            match["used"] = True
            result = send_email(d["to"], d["subject"], d["body"])
            d.update(status="sent", message_id=result["message_id"], sent_at=_now(), approved_by=match["approver"])
            self._save(db)
        self.audit("sent", draft_id=draft_id, approval_id=match["approval_id"], approver=match["approver"],
                   sha256=current, message_id=result["message_id"], to=d["to"])
        return {**result, "approver": match["approver"], "draft_id": draft_id}
