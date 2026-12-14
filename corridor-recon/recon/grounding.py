"""Check that every dollar figure and job number in model-written text exists
in the deterministic reconciliation. This is how we validate the LLM's output
instead of trusting it."""
from __future__ import annotations

import re
from decimal import Decimal

_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s?([KkMm])?\b")
_JOB = re.compile(r"\bJOB-\d{5}\b")


# Collect every dollar amount in the reconciliation. These are the only figures the AI may quote.
def allowed_amounts(recon: dict) -> set[Decimal]:
    vals: set[Decimal] = set()

    # Go through nested dicts and lists, collecting every Decimal it finds.
    def walk(o):
        if isinstance(o, Decimal):
            vals.add(o)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)
    walk({k: recon[k] for k in ("totals", "by_issue", "by_site", "zero_complete_sites", "lines")})
    return {v.quantize(Decimal("0.01")) for v in vals if v > 0}


# Fact-check AI text: flag any $ amount or job number that isn't in the reconciliation.
def check_text(text: str, recon: dict) -> list[str]:
    """Return human-readable problems; empty list means grounded."""
    allowed = allowed_amounts(recon)
    jobs = {l["job_number"] for l in recon["lines"]}
    problems = []
    for m in _MONEY.finditer(text):
        num = Decimal(m.group(1).replace(",", ""))
        unit = (m.group(2) or "").upper()
        if unit:
            scale = Decimal(1000) if unit == "K" else Decimal(1_000_000)
            target = num * scale
            # "$45.7K" is fine if it is a rounding of a real figure at the precision written
            decimals = len(m.group(1).split(".")[1]) if "." in m.group(1) else 0
            tol = scale / (Decimal(10) ** decimals) / 2
            ok = any(abs(a - target) <= tol for a in allowed)
        else:
            ok = num.quantize(Decimal("0.01")) in allowed
        if not ok:
            problems.append(f"Dollar figure '{m.group(0).strip()}' does not match any amount in the reconciliation")
    for j in set(_JOB.findall(text)):
        if j not in jobs:
            problems.append(f"{j} is not a job on this invoice")
    return problems
