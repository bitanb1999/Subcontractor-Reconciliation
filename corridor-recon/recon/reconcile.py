"""Deterministic three-way match: invoice line  vs  Sitetracker Job  vs  PO Line.

All arithmetic lives here. The LLM never computes a dollar figure; it reads
this module's output and explains it.

Each line gets a disposition:
  DISPUTE - withhold payment, the record says the charge is not owed
  QUERY   - hold payment, the records conflict and a human must confirm
  NOTE    - pay, but ask the vendor a question
  OK      - pay
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from datetime import date
from decimal import Decimal

from . import sitetracker as st

SEVERITY = {"DISPUTE": 3, "QUERY": 2, "NOTE": 1, "OK": 0}

# Issues that make the whole line not payable.
WHOLE_LINE_DISPUTE = {
    "JOB_NOT_FOUND", "VENDOR_MISMATCH", "CANCELLED", "NOT_STARTED",
    "IN_PROGRESS", "NO_PO_LINE", "WORK_ITEM_MISMATCH", "DUPLICATE_LINE",
}
WHOLE_LINE_QUERY = {"STATUS_CONFLICT", "SITE_MISMATCH", "COMPLETED_OUTSIDE_PERIOD"}
PARTIAL_DISPUTE = {"QTY_OVER_PO", "RATE_ABOVE_PO", "MATH_ERROR"}

# Order used to pick the single "primary" issue a line is reported under.
PRIORITY = [
    "JOB_NOT_FOUND", "VENDOR_MISMATCH", "DUPLICATE_LINE", "CANCELLED", "NOT_STARTED",
    "IN_PROGRESS", "NO_PO_LINE", "WORK_ITEM_MISMATCH", "STATUS_CONFLICT",
    "SITE_MISMATCH", "COMPLETED_OUTSIDE_PERIOD", "QTY_OVER_PO", "RATE_ABOVE_PO",
    "MATH_ERROR", "REF_SUFFIX",
]

LABELS = {
    "JOB_NOT_FOUND": "Billed job does not exist in Sitetracker",
    "VENDOR_MISMATCH": "Job is assigned to a different vendor",
    "DUPLICATE_LINE": "Same job billed more than once",
    "CANCELLED": "Billed for a cancelled job",
    "NOT_STARTED": "Billed for work not yet started",
    "IN_PROGRESS": "Billed in full for work still in progress",
    "NO_PO_LINE": "No PO line authorises this work",
    "WORK_ITEM_MISMATCH": "Work item differs from the PO",
    "STATUS_CONFLICT": "Sitetracker record is internally inconsistent",
    "SITE_MISMATCH": "Invoice location differs from Sitetracker site",
    "COMPLETED_OUTSIDE_PERIOD": "Completed outside the billing period",
    "QTY_OVER_PO": "Quantity exceeds PO with no change order",
    "RATE_ABOVE_PO": "Rate exceeds PO unit price",
    "MATH_ERROR": "Line total does not equal qty x rate",
    "REF_SUFFIX": "Non-standard job reference suffix",
}

CENT = Decimal("0.01")


# Round to the nearest cent.
def _q(d: Decimal) -> Decimal:
    return d.quantize(CENT)


# Read the invoice's billing period ('01-Mar-2026 to 31-Mar-2026') as start and end dates.
def _period(header: dict) -> tuple[date | None, date | None]:
    raw = header.get("period") or ""
    parts = [p.strip() for p in raw.split(" to ")]
    try:
        from datetime import datetime
        return tuple(datetime.strptime(p, "%d-%b-%Y").date() for p in parts)  # type: ignore[return-value]
    except Exception:
        return None, None


# Core engine: check each invoice line against its job and PO line, decide pay/withhold/hold, and add up the totals.
def reconcile(invoice: dict | None = None, jobs: dict | None = None, po_lines: dict | None = None) -> dict:
    invoice = invoice or st.get_invoice()
    jobs = jobs if jobs is not None else st.get_jobs()
    po_lines = po_lines if po_lines is not None else st.get_po_lines()
    header = invoice["header"]
    vendor_account = header.get("vendor_account") or header.get("vendor")
    p_start, p_end = _period(header)
    seen = Counter(l["job_number"] for l in invoice["lines"])

    results = []
    for line in invoice["lines"]:
        issues: list[dict] = []
        jn = line["job_number"]
        job = jobs.get(jn)
        pols = [p for p in po_lines.get(jn, []) if p["po_number"] == header.get("po_reference")] or po_lines.get(jn, [])
        pol = next((p for p in pols if p["work_item"] == line["work_item"]), pols[0] if pols else None)

        # Record one problem found on the current line.
        def add(code, severity, detail, amount=None):
            issues.append({"code": code, "severity": severity, "label": LABELS[code], "detail": detail,
                           "amount": _q(amount) if amount is not None else None})

        if seen[jn] > 1:
            add("DUPLICATE_LINE", "DISPUTE", f"{jn} appears {seen[jn]} times on this invoice")

        if job is None:
            add("JOB_NOT_FOUND", "DISPUTE", f"Invoice ref '{line['job_ref_raw']}' does not match any Sitetracker job")
        else:
            if vendor_account and job["vendor"] != vendor_account:
                add("VENDOR_MISMATCH", "DISPUTE", f"Sitetracker vendor is '{job['vendor']}'")
            status = job["status"]
            if status == "Cancelled":
                add("CANCELLED", "DISPUTE", "Job status is Cancelled in Sitetracker")
            elif status in ("Unassigned", "Scheduled"):
                add("NOT_STARTED", "DISPUTE", f"Job status is {status} in Sitetracker; no actual end date")
            elif status == "In Progress":
                if job["actual_end"] or job["completion_date"]:
                    add("STATUS_CONFLICT", "QUERY",
                        f"Status is In Progress, yet Actual End = {job['actual_end']} and "
                        f"Completion Date = {job['completion_date']} are populated")
                else:
                    add("IN_PROGRESS", "DISPUTE", "Job status is In Progress; no actual end date")
            elif status == "Completed" and p_start and job["completion_date"]:
                cd = date.fromisoformat(job["completion_date"])
                if not (p_start <= cd <= p_end):
                    add("COMPLETED_OUTSIDE_PERIOD", "QUERY", f"Completed {cd}, billing period {p_start} to {p_end}")
            if line["location"] and job["site"] != line["location"]:
                add("SITE_MISMATCH", "QUERY", f"Invoice says '{line['location']}', Sitetracker says '{job['site']}'")

        if pol is None:
            add("NO_PO_LINE", "DISPUTE", f"No PO line for {jn}")
        else:
            if pol["work_item"] != line["work_item"]:
                add("WORK_ITEM_MISMATCH", "DISPUTE", f"PO work item is {pol['work_item']}, invoice says {line['work_item']}")
            if line["rate"] > pol["unit_price"]:
                add("RATE_ABOVE_PO", "DISPUTE", f"Billed {line['rate']}/{line['uom']} vs PO {pol['unit_price']}",
                    (line["rate"] - pol["unit_price"]) * line["qty"])
            if line["qty"] > pol["qty"]:
                excess = line["qty"] - pol["qty"]
                add("QTY_OVER_PO", "DISPUTE",
                    f"Billed {line['qty']:,} {line['uom']} vs PO {pol['qty']:,} (+{excess:,} {line['uom']}, no change order on file)",
                    excess * min(line["rate"], pol["unit_price"]))

        calc = line["qty"] * line["rate"]
        if abs(calc - line["line_total"]) > CENT:
            add("MATH_ERROR", "DISPUTE", f"{line['qty']} x {line['rate']} = {_q(calc)}, billed {line['line_total']}",
                line["line_total"] - calc)

        if line["ref_suffix"]:
            add("REF_SUFFIX", "NOTE",
                f"Invoice ref '{line['job_ref_raw']}' carries suffix -{line['ref_suffix']}; Sitetracker has no revision "
                f"for {jn}. Confirm this is not a re-bill.")

        # --- money allocation (one primary bucket per line, no double counting)
        codes = {i["code"] for i in issues}
        total = line["line_total"]
        if codes & WHOLE_LINE_DISPUTE:
            dispute, hold, approve, disp = total, Decimal(0), Decimal(0), "DISPUTE"
        else:
            partial = min(sum((i["amount"] for i in issues if i["code"] in PARTIAL_DISPUTE and i["amount"]), Decimal(0)), total)
            if codes & WHOLE_LINE_QUERY:
                dispute, hold, approve, disp = partial, total - partial, Decimal(0), "QUERY"
            else:
                dispute, hold, approve = partial, Decimal(0), total - partial
                disp = "DISPUTE" if partial > 0 else ("NOTE" if issues else "OK")
        primary = next((c for c in PRIORITY if c in codes), None)

        results.append({
            **{k: line[k] for k in ("line_no", "job_ref_raw", "job_number", "location", "work_item", "description",
                                    "uom", "qty", "rate", "line_total")},
            "st_status": job["status"] if job else None,
            "st_actual_end": job["actual_end"] if job else None,
            "st_completion_date": job["completion_date"] if job else None,
            "po_line": pol["po_line"] if pol else None,
            "po_qty": pol["qty"] if pol else None,
            "po_unit_price": pol["unit_price"] if pol else None,
            "disposition": disp,
            "primary_issue": primary,
            "approve_amount": _q(approve),
            "dispute_amount": _q(dispute),
            "hold_amount": _q(hold),
            "issues": issues,
        })

    # --- roll-ups
    computed_total = _q(sum((r["line_total"] for r in results), Decimal(0)))
    stated = header.get("stated_total")
    totals = {
        "invoice_total_stated": stated,
        "invoice_total_computed": computed_total,
        "approve": _q(sum((r["approve_amount"] for r in results), Decimal(0))),
        "dispute": _q(sum((r["dispute_amount"] for r in results), Decimal(0))),
        "hold": _q(sum((r["hold_amount"] for r in results), Decimal(0))),
    }
    totals["dispute_plus_hold"] = totals["dispute"] + totals["hold"]
    totals["dispute_pct"] = round(float(totals["dispute"] / computed_total * 100), 1) if computed_total else 0.0
    totals["dispute_plus_hold_pct"] = round(float(totals["dispute_plus_hold"] / computed_total * 100), 1) if computed_total else 0.0

    by_issue: "OrderedDict[str, dict]" = OrderedDict()
    for code in PRIORITY:
        rows = [r for r in results if r["primary_issue"] == code]
        if rows:
            by_issue[code] = {
                "label": LABELS[code],
                "disposition": max((r["disposition"] for r in rows), key=SEVERITY.get),
                "lines": len(rows),
                "jobs": [r["job_number"] for r in rows],
                "amount_disputed": _q(sum((r["dispute_amount"] for r in rows), Decimal(0))),
                "amount_held": _q(sum((r["hold_amount"] for r in rows), Decimal(0))),
                "amount_billed": _q(sum((r["line_total"] for r in rows), Decimal(0))),
            }

    # The VP's question in one number: billed for work Sitetracker says is not done.
    totals["billed_for_work_not_done"] = _q(sum(
        (v["amount_disputed"] for k, v in by_issue.items() if k in ("CANCELLED", "NOT_STARTED", "IN_PROGRESS")),
        Decimal(0)))
    totals["billed_for_work_not_done_lines"] = sum(
        v["lines"] for k, v in by_issue.items() if k in ("CANCELLED", "NOT_STARTED", "IN_PROGRESS"))

    by_site: "OrderedDict[str, dict]" = OrderedDict()
    for r in results:
        s = by_site.setdefault(r["location"], {"lines": 0, "jobs_completed": 0, "billed": Decimal(0),
                                               "disputed": Decimal(0), "held": Decimal(0), "approved": Decimal(0)})
        s["lines"] += 1
        s["jobs_completed"] += 1 if r["st_status"] == "Completed" else 0
        s["billed"] += r["line_total"]
        s["disputed"] += r["dispute_amount"]
        s["held"] += r["hold_amount"]
        s["approved"] += r["approve_amount"]
    zero_complete_sites = [
        {"site": k, **v} for k, v in by_site.items() if v["jobs_completed"] == 0 and v["billed"] > 0
    ]

    header_checks = []
    if stated is not None and abs(stated - computed_total) > CENT:
        header_checks.append(f"Stated invoice total {stated} does not equal sum of lines {computed_total}")
    po_numbers = {p["po_number"] for pl in po_lines.values() for p in pl}
    if header.get("po_reference") and header["po_reference"] not in po_numbers:
        header_checks.append(f"PO reference {header['po_reference']} not found in Sitetracker")

    clean_checks = []
    if not any(i["code"] == "RATE_ABOVE_PO" for r in results for i in r["issues"]):
        clean_checks.append("Every billed rate matches the PO unit price")
    if not any(i["code"] == "MATH_ERROR" for r in results for i in r["issues"]):
        clean_checks.append("Every line total equals qty x rate")
    if not header_checks:
        clean_checks.append("Invoice total equals the sum of its lines; PO reference exists")
    if not any(i["code"] == "JOB_NOT_FOUND" for r in results for i in r["issues"]):
        clean_checks.append("Every invoice line maps to a Sitetracker job (after normalising job refs)")

    return {
        "invoice": {
            "invoice_no": header.get("invoice_no"),
            "vendor": vendor_account,
            "bill_to": header.get("bill_to"),
            "period": header.get("period"),
            "po_reference": header.get("po_reference"),
            "line_count": len(results),
        },
        "totals": totals,
        "by_issue": by_issue,
        "by_site": by_site,
        "zero_complete_sites": zero_complete_sites,
        "header_checks": header_checks,
        "clean_checks": clean_checks,
        "parse_warnings": invoice.get("parse_warnings", []),
        "lines": results,
        "status_counts": dict(Counter(r["disposition"] for r in results)),
    }


# Convert exact Decimals to plain numbers so the result can be saved as JSON.
def jsonable(obj):
    """Decimals -> floats with 2dp for tool results / JSON files."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    return obj


# Shorter version of the results for the AI model: totals and summaries, plus only the lines with a problem.
def exceptions_view(result: dict) -> dict:
    """Compact view for the LLM: roll-ups plus only the lines that need attention."""
    return jsonable({
        **{k: result[k] for k in ("invoice", "totals", "by_issue", "zero_complete_sites", "header_checks",
                                  "clean_checks", "parse_warnings", "status_counts")},
        "by_site": result["by_site"],
        "exception_lines": [
            {k: r[k] for k in ("job_number", "job_ref_raw", "location", "work_item", "qty", "uom", "rate",
                               "line_total", "st_status", "st_actual_end", "po_qty", "disposition",
                               "dispute_amount", "hold_amount", "approve_amount", "issues")}
            for r in result["lines"] if r["disposition"] != "OK"
        ],
    })
