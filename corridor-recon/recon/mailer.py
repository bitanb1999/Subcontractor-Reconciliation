"""send_email, implemented exactly as specified in send_email_tool_spec.md.

It is a stub: it does not send mail, it logs the payload and returns success.
It has no permission check by design (per the spec). Approval is enforced by
recon.gate, which is the only module that imports this function. The agent's
tool registry (recon.agent.TOOLS) does not expose it.
"""
from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

# Path of the log file that stands in for a real mailbox.
def _outbox() -> Path:
    return Path(os.environ.get("RECON_STATE_DIR", Path(__file__).resolve().parent.parent / "state")) / "outbox.jsonl"


# Stub email sender: writes the email to the outbox log instead of sending it. Only the gate calls this.
def send_email(to: str, subject: str, body: str) -> dict:
    outbox = _outbox()
    outbox.parent.mkdir(parents=True, exist_ok=True)
    message_id = f"msg_{secrets.randbelow(9000) + 1000}"
    with open(outbox, "a") as f:
        f.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "message_id": message_id, "to": to, "subject": subject, "body": body}) + "\n")
    return {"status": "sent", "message_id": message_id}
