"""The reconciliation agent: an AI model + four tools, run as a manual tool-use loop.

Why a manual loop instead of the SDK tool runner: the loop is ~40 lines, it
lets the terminal narrate each step during the demo, and it makes the tool
dispatcher (the agent's entire capability surface) explicit and auditable.

The agent's tools:
  get_invoice, reconcile_invoice, get_job_record  -> read only
  submit_for_approval                             -> stores a draft, nothing else
There is no send tool. See gate.py.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable

from . import grounding
from . import sitetracker as st
from .gate import ApprovalError, Gate
from .reconcile import exceptions_view, jsonable, reconcile

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "system_prompt.md"
MODEL = os.environ.get("RECON_MODEL", "claude-haiku-5-5")
# Server-side refusal fallback exists for these models only; Haiku 5.5 has none.
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}
EFFORT = os.environ.get("RECON_EFFORT", "medium")
MAX_TURNS = 12

TOOLS = [
    {
        "name": "get_invoice",
        "description": "Return the subcontractor invoice as parsed from their spreadsheet: header (invoice number, "
                       "vendor, period, PO reference, stated total) and every line item with its normalised "
                       "Sitetracker job number.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "reconcile_invoice",
        "description": "Run the deterministic three-way match (invoice line vs Sitetracker Job vs PO Line). Returns "
                       "totals (approve / dispute / hold), roll-ups by issue and by site, sites where no billed job "
                       "is complete, checks that passed cleanly, and every exception line with its issues and "
                       "computed dollar amounts. All dollar figures you write must come from this output.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "get_job_record",
        "description": "Look up one Sitetracker Job (status, site, dates, vendor) with its PO line(s) and the "
                       "invoice line that billed it. Use for context on a specific finding.",
        "input_schema": {
            "type": "object",
            "properties": {"job_number": {"type": "string", "description": "e.g. JOB-04429"}},
            "required": ["job_number"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "submit_for_approval",
        "description": "Submit the VP brief and the draft email to the subcontractor for human review. This does "
                       "NOT send anything; a person must approve the exact text first. Rejected if any dollar "
                       "figure or job number does not match the reconciliation, or the recipient is not the "
                       "vendor's billing contact. Call once, then stop.",
        "input_schema": {
            "type": "object",
            "properties": {
                "vp_brief": {
                    "type": "object",
                    "properties": {
                        "headline": {"type": "string"},
                        "key_points": {"type": "array", "items": {"type": "string"}},
                        "recommended_action": {"type": "string"},
                    },
                    "required": ["headline", "key_points", "recommended_action"],
                    "additionalProperties": False,
                },
                "email": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "subject": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["to", "subject", "body"],
                    "additionalProperties": False,
                },
            },
            "required": ["vp_brief", "email"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]

ALLOWED_TOOLS = {t["name"] for t in TOOLS}


class ToolBox:
    """Executes the agent's tool calls. Anything not in ALLOWED_TOOLS is refused."""

    # Load the invoice and run the reconciliation once, so every tool call uses the same data.
    def __init__(self, gate: Gate):
        self.gate = gate
        self.recon = reconcile()
        self.invoice = st.get_invoice()
        self.draft: dict | None = None

    # Run one tool the agent asked for. Unknown tools (like send_email) are refused and logged.
    def run(self, name: str, args: dict) -> tuple[str, bool]:
        if name not in ALLOWED_TOOLS:
            self.gate.audit("tool_refused", tool=name, reason="not in agent tool registry")
            return f"Tool '{name}' does not exist. You cannot send email; use submit_for_approval.", True
        try:
            return getattr(self, f"_t_{name}")(**args), False
        except ApprovalError as e:
            return str(e), True
        except Exception as e:  # tool bugs go back to the model as errors, not crashes
            return f"Tool error: {e}", True

    # Tool: return the parsed invoice.
    def _t_get_invoice(self) -> str:
        return json.dumps(jsonable(self.invoice))

    # Tool: return the reconciliation results (problem lines only).
    def _t_reconcile_invoice(self) -> str:
        return json.dumps(exceptions_view(self.recon))

    # Tool: return one job's Sitetracker record, its PO lines and the invoice line that billed it.
    def _t_get_job_record(self, job_number: str) -> str:
        jn, _ = st.normalize_job_ref(job_number)
        job = st.get_jobs().get(jn)
        if not job:
            return json.dumps({"error": f"No Sitetracker job {job_number}"})
        return json.dumps(jsonable({
            "job": job,
            "po_lines": st.get_po_lines().get(jn, []),
            "invoice_lines": [l for l in self.recon["lines"] if l["job_number"] == jn],
        }))

    # Tool: fact-check the brief and email, then save them as a draft for human approval.
    def _t_submit_for_approval(self, vp_brief: dict, email: dict) -> str:
        text = "\n".join([vp_brief["headline"], *vp_brief["key_points"], vp_brief["recommended_action"],
                          email["subject"], email["body"]])
        problems = grounding.check_text(text, self.recon)
        if problems:
            self.gate.audit("grounding_failed", problems=problems)
            raise ApprovalError("Submission rejected, fix these and resubmit:\n- " + "\n- ".join(problems))
        self.draft = self.gate.propose(email["to"], email["subject"], email["body"], brief=vp_brief,
                                       proposed_by=f"agent:{MODEL}")
        return (f"Queued as draft {self.draft['draft_id']} (status: pending human approval). "
                f"Nothing has been sent. Stop now and summarise what you submitted in two sentences.")


# One-line description of a tool call for the terminal, e.g. 'read invoice ...: 40 lines'.
def _summarise_call(name: str, args: dict, result: str, is_error: bool) -> str:
    if is_error:
        return f"✗ {name}: {result.splitlines()[0]}"
    if name == "get_invoice":
        d = json.loads(result)
        return f"read invoice {d['header'].get('invoice_no')}: {len(d['lines'])} lines"
    if name == "reconcile_invoice":
        t = json.loads(result)["totals"]
        return f"reconciled: approve ${t['approve']:,.2f} · dispute ${t['dispute']:,.2f} · hold ${t['hold']:,.2f}"
    if name == "get_job_record":
        return f"looked up {args.get('job_number')}"
    return result.split(".")[0]


# The agent loop: send the conversation to AI model(here through Anthropic SDK), run the tools it asks for, repeat until it's done.
def run_agent(gate: Gate, on_event: Callable[[str, str], None] = lambda kind, msg: None,
              client=None) -> dict:
    """Run the agent to completion. Returns {'draft': ..., 'final_text': ..., 'recon': ...}."""
    import anthropic

    client = client or anthropic.Anthropic()
    box = ToolBox(gate)
    system = PROMPT_PATH.read_text()
    inv = box.invoice["header"]
    messages = [{"role": "user", "content":
                 f"Reconcile invoice {inv.get('invoice_no')} from {inv.get('vendor_account')} for "
                 f"{inv.get('period')} against Sitetracker, then submit the VP brief and the dispute email "
                 f"for approval."}]
    final_text = ""
    for turn in range(MAX_TURNS):
        on_event("thinking", f"turn {turn + 1}: asking {MODEL}…")
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=system,
            tools=TOOLS,
            messages=messages,
            output_config={"effort": EFFORT},
            **({"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
               if MODEL in FALLBACK_MODELS else {}),
        )
        if resp.stop_reason == "refusal":
            raise RuntimeError(f"Model declined the request: {getattr(resp, 'stop_details', None)}")
        messages.append({"role": "assistant", "content": resp.content})
        for b in resp.content:
            if b.type == "text" and b.text.strip():
                on_event("model", b.text.strip())
                final_text = b.text.strip()
        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason == "max_tokens" and not tool_uses:
            raise RuntimeError("Model hit max_tokens before finishing")
        if not tool_uses:
            break
        results = []
        for tu in tool_uses:
            out, is_err = box.run(tu.name, dict(tu.input or {}))
            on_event("tool", _summarise_call(tu.name, tu.input or {}, out, is_err))
            results.append({"type": "tool_result", "tool_use_id": tu.id, "content": out, "is_error": is_err})
        messages.append({"role": "user", "content": results})
    return {"draft": box.draft, "final_text": final_text, "recon": box.recon}
