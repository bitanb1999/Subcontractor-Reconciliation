"""Offline drafter: a deterministic, template-based stand-in for the LLM.

Used with `--offline` or when no Anthropic credentials are found, so an SE can
run the whole demo (reconciliation, Slack approval, gate, audit) with no API
key and no network risk. It is labelled as template output everywhere it
appears; it is not a recording of a model run.
"""
from __future__ import annotations

from .sitetracker import VENDOR_CONTACTS


# Format a number as dollars, e.g. 1234.5 -> $1,234.50.
def _m(d) -> str:
    return f"${d:,.2f}"


# Write the VP brief and vendor email from fixed templates (no AI), using only reconciliation numbers.
def draft(recon: dict) -> tuple[dict, dict]:
    inv, t, bi = recon["invoice"], recon["totals"], recon["by_issue"]
    lines = {l["job_number"]: l for l in recon["lines"]}
    zero = sorted(recon["zero_complete_sites"], key=lambda s: -s["disputed"])
    top = zero[0] if zero and zero[0]["disputed"] > 0 else None

    headline = (f"{top['site']} was billed {_m(top['billed'])} and none of its {top['lines']} jobs are complete in "
                f"Sitetracker." if top else
                f"{_m(t['billed_for_work_not_done'])} on this invoice is for work Sitetracker says is not done.")
    pts = [f"{_m(t['billed_for_work_not_done'])} across {t['billed_for_work_not_done_lines']} lines billed for "
           f"work that is cancelled, not started or still in progress."]
    if "CANCELLED" in bi:
        pts.append(f"Includes a cancelled job: {', '.join(bi['CANCELLED']['jobs'])} ({_m(bi['CANCELLED']['amount_disputed'])}).")
    if "QTY_OVER_PO" in bi:
        pts.append(f"{_m(bi['QTY_OVER_PO']['amount_disputed'])} billed above PO quantities with no change order "
                   f"({', '.join(bi['QTY_OVER_PO']['jobs'])}).")
    if "STATUS_CONFLICT" in bi:
        pts.append(f"{_m(bi['STATUS_CONFLICT']['amount_held'])} on hold: our own records conflict for "
                   f"{', '.join(bi['STATUS_CONFLICT']['jobs'])} (In Progress but dated complete).")
    pts.append("Rates, line arithmetic and the invoice total all check out.")
    brief = {
        "headline": headline,
        "key_points": pts,
        "recommended_action": f"Pay {_m(t['approve'])} now, withhold {_m(t['dispute'])}, and hold {_m(t['hold'])} "
                              f"pending completion evidence.",
    }

    # Build one section of the email listing every job with this kind of problem.
    def block(code, intro):
        if code not in bi:
            return []
        out = [intro]
        for j in bi[code]["jobs"]:
            l = lines[j]
            amt = l["dispute_amount"] or l["hold_amount"] or l["line_total"]
            extra = (f"PO qty {l['po_qty']:,}, billed {l['qty']:,} {l['uom']}" if code == "QTY_OVER_PO"
                     else f"Sitetracker status: {l['st_status']}")
            out.append(f"  - {j} {l['work_item']} at {l['location']}: {_m(amt)} ({extra})")
        return out + [""]

    body = [
        "Hello Corridor Line Accounts Receivable team,",
        "",
        f"We have reconciled invoice {inv['invoice_no']} ({inv['period']}, {inv['po_reference']}) against our "
        f"Sitetracker job records. We will pay {_m(t['approve'])} now. {_m(t['dispute'])} is withheld and "
        f"{_m(t['hold'])} is on hold, as detailed below.",
        "",
        *block("CANCELLED", "Withheld: job cancelled in Sitetracker"),
        *block("NOT_STARTED", "Withheld: work not yet started"),
        *block("IN_PROGRESS", "Withheld: work still in progress"),
        *block("QTY_OVER_PO", "Withheld (excess only): quantity above the PO. Please send the change order or "
                              "field documentation for the additional quantity."),
        *block("STATUS_CONFLICT", "On hold: please send completion evidence (as-built, photos or signed field "
                                  "ticket). We will release payment once confirmed."),
    ]
    if "REF_SUFFIX" in bi:
        body += [f"Question: lines for {', '.join(bi['REF_SUFFIX']['jobs'])} carry a '-R2' suffix on the job "
                 f"reference. These are approved for payment; please confirm what the suffix means.", ""]
    body += ["Please re-bill the withheld lines on a future invoice once the work is complete in Sitetracker.",
             "", "Thank you,", "Riverton Broadband Partners, Construction Accounts Payable"]
    email = {
        "to": next(iter(VENDOR_CONTACTS.values()))["billing_email"],
        "subject": f"Invoice {inv['invoice_no']}: short-pay and disputed lines",
        "body": "\n".join(body),
    }
    return brief, email
