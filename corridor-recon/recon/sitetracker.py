"""Data access layer.

STUB: In production these would be Sitetracker (Salesforce) SOQL queries and an
AP inbox / OCR intake for the invoice. For the demo they read the CSV exports
in ./data and return clean, friendly-keyed dicts. The agent and the
reconciliation engine only ever see the shapes returned here, so swapping in
the real APIs means changing this file and nothing else.
"""
from __future__ import annotations

import csv
import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

DATA_DIR = Path(os.environ.get("RECON_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))

INVOICE_FILE = "CorridorLine_Invoice_MAR2026.csv"
JOBS_FILE = "sitetracker_jobs_export.csv"
PO_LINES_FILE = "sitetracker_po_lines_export.csv"

# Stubbed vendor master: the only addresses the agent is allowed to draft to.
VENDOR_CONTACTS = {
    "Corridor Line Construction LLC": {"billing_email": "ap@corridorline.example"},
}

_JOB_REF = re.compile(r"^\s*(?:JOB-)?0*(\d{1,6})(?:-([A-Za-z0-9]+))?\s*$", re.IGNORECASE)


# Turn text like '$1,234.50' into an exact Decimal. Returns None if it isn't a number.
def money(value: str | float | int | None) -> Decimal | None:
    if value is None:
        return None
    s = str(value).strip().replace("$", "").replace(",", "")
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


# Turn the vendor's job reference into Sitetracker's format, keeping any suffix such as R2.
def normalize_job_ref(raw: str) -> tuple[str | None, str | None]:
    """'04401' -> ('JOB-04401', None); '4432-R2' -> ('JOB-04432', 'R2')."""
    m = _JOB_REF.match(raw or "")
    if not m:
        return None, None
    return f"JOB-{int(m.group(1)):05d}", (m.group(2).upper() if m.group(2) else None)


# Read a CSV file into a list of rows.
def _rows(path: Path) -> list[list[str]]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return [row for row in csv.reader(f)]


# Read the vendor's invoice file: header details, line items and any rows we couldn't read.
def get_invoice(path: Path | None = None) -> dict:
    """Parse the subcontractor's own spreadsheet format.

    Layout: a free-form header block (vendor name, 'Key,Value' rows), then a
    'Job Ref,...' table, then a footer row containing 'INVOICE TOTAL'.
    We locate sections by content, not by fixed row numbers.
    """
    path = path or DATA_DIR / INVOICE_FILE
    rows = _rows(path)
    header: dict = {"vendor": None, "stated_total": None}
    lines: list[dict] = []
    parse_warnings: list[str] = []
    table_cols: list[str] | None = None

    for i, row in enumerate(rows, start=1):
        cells = [c.strip() for c in row]
        if not any(cells):
            continue
        if table_cols is None:
            if cells[0].lower() == "job ref":
                table_cols = [c.lower() for c in cells]
                continue
            non_empty = [c for c in cells if c]
            if len(non_empty) == 1 and header["vendor"] is None:
                header["vendor"] = non_empty[0]
            elif len(non_empty) >= 2:
                key = non_empty[0].lower().replace(" ", "_")
                header[key] = non_empty[1]
            continue
        # inside the line-item table
        if any("invoice total" in c.lower() for c in cells):
            header["stated_total"] = next((money(c) for c in reversed(cells) if money(c) is not None), None)
            continue
        rec = dict(zip(table_cols, cells))
        job_number, suffix = normalize_job_ref(rec.get("job ref", ""))
        qty, rate, total = money(rec.get("qty")), money(rec.get("rate")), money(rec.get("line total"))
        if job_number is None or None in (qty, rate, total):
            parse_warnings.append(f"Row {i}: could not parse line {cells!r}")
            continue
        lines.append({
            "line_no": len(lines) + 1,
            "job_ref_raw": rec.get("job ref"),
            "job_number": job_number,
            "ref_suffix": suffix,
            "location": rec.get("location"),
            "work_item": rec.get("work item"),
            "description": rec.get("description"),
            "uom": rec.get("uom"),
            "qty": qty,
            "rate": rate,
            "line_total": total,
        })

    # Vendor name on the invoice is shorter than the Sitetracker account name.
    if header.get("vendor") and header["vendor"].upper().startswith("CORRIDOR LINE"):
        header["vendor_account"] = "Corridor Line Construction LLC"
    header["invoice_no"] = header.pop("invoice_no", None)
    return {"header": header, "lines": lines, "parse_warnings": parse_warnings}


# Load every Sitetracker job (status, site, dates, vendor), looked up by job number.
def get_jobs() -> dict[str, dict]:
    """Sitetracker Job records keyed by Job Number."""
    out = {}
    with open(DATA_DIR / JOBS_FILE, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            num = r["sitetracker__Job_Number__c"].strip()
            out[num] = {
                "job_number": num,
                "name": r["Name"].strip(),
                "status": r["sitetracker__Job_Status__c"].strip(),
                "site": r["Site_Name__c"].strip(),
                "project": r["sitetracker__Project__r.Name"].strip(),
                "vendor": r["sitetracker__Vendor__r.Name"].strip(),
                "scheduled_start": r["sitetracker__Scheduled_Start__c"].strip() or None,
                "actual_end": r["sitetracker__Actual_End__c"].strip() or None,
                "completion_date": r["sitetracker__st_Job_Completion_Date__c"].strip() or None,
            }
    return out


# Load the purchase order lines (approved quantity and price), grouped by job number.
def get_po_lines() -> dict[str, list[dict]]:
    """Sitetracker PO Lines keyed by Job Number (a job can have several)."""
    out: dict[str, list[dict]] = {}
    with open(DATA_DIR / PO_LINES_FILE, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            job = r["sitetracker__st_Job__r.sitetracker__Job_Number__c"].strip()
            out.setdefault(job, []).append({
                "po_line": r["Name"].strip(),
                "po_number": r["sitetracker__st_Purchase_Order__r.Name"].strip(),
                "job_number": job,
                "work_item": r["Work_Item_Code__c"].strip(),
                "qty": money(r["sitetracker__Quantity__c"]),
                "unit_price": money(r["sitetracker__Unit_Price__c"]),
                "amount": money(r["sitetracker__Amount__c"]),
                "cost_category": r["sitetracker__st_Cost_Category__r.Name"].strip(),
            })
    return out
