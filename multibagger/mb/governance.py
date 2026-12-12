"""Rule-based governance floor (scoring v3, governance first).

Governance points come from data, not from the analyst's guess: start from 10, deduct for each check that
fails, and scale to the family's weight. A check with no data is skipped, and the part of the score that
rests on skipped checks is counted at the unverified share (half weight today), so a stock with little data
neither gets a free 10 nor a default 6. The analyst may move the result by at most 20% of the family weight,
and only with a cited reason.

Checks and deductions (out of 10):
  pledge above 5% / 10%                      -2 / -3
  pledge rising                              -1
  promoter holding down 2+ points            -1.5
  auditor resignation                        -3
  qualified or adverse opinion / emphasis    -3 / -1
  SEBI order, default, rating downgrade      -3 each kind, at most -6
  contingent liabilities >25% / >50% of NW   -1.5 / -3
  related-party transactions >10% of sales   -2
  debtor days up 25%+ in 3 years             -1
  profit without cash (3y CFO <= 10% of PAT) -2 (-0.5 where the business model makes it normal)
  Beneish M-score above -1.78                -2   (not lenders)
  Altman Z-score below 1.8                   -1   (not lenders)
  ASM / GSM surveillance                     -2
"""
from __future__ import annotations

import re

from .rules import UNVERIFIED_SHARE, cash_lag_business, is_financial, under_surveillance

VERSION = "gov-floor-2026-12-12"
BASE = 10.0
ADJUST_SHARE = 0.2      # the analyst may move the floor by at most 20% of the family weight
VERIFIED_COVERAGE = 0.5  # below this share of checks with data, governance is "partly verified" (never strong)
LENDER_PLAYBOOKS = ("lender", "capital_markets")

LABELS = {
    "pledge": "Promoter pledge",
    "pledge_rising": "Pledge rising",
    "promoter_selling": "Promoter selling",
    "auditor": "Auditor resignation",
    "audit_opinion": "Audit opinion",
    "events": "SEBI orders, defaults, rating downgrades",
    "contingent": "Contingent liabilities",
    "related_party": "Related-party transactions",
    "receivables": "Debtor days trend",
    "cash": "Profit backed by cash",
    "m_score": "Beneish M-score",
    "z_score": "Altman Z-score",
    "surveillance": "Exchange surveillance (ASM/GSM)",
}
EVENT_RULES = {"regulatory_action": "regulatory", "default": "default", "rating_downgrade": "downgrade"}


def _num(v):
    try:
        f = float(str(v).replace(",", "").strip().rstrip("%"))
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _text(x: dict) -> str:
    return " ".join(str(x.get(k) or "") for k in ("statement", "metric", "value", "unit")).lower()


def _crore(value, unit) -> float | None:
    """A fact's amount in ₹ crore, or None when the unit isn't money we understand."""
    v, u = _num(value), str(unit or "").lower()
    if v is None:
        return None
    if "lakh" in u or "lac" in u:
        return v / 100
    if "mn" in u or "million" in u:
        return v / 10
    if "bn" in u or "billion" in u:
        return v * 100
    if "cr" in u:
        return v
    return None


def _open(alerts) -> list:
    return [a for a in alerts or [] if a.get("status") != "dismissed"]


def floor(fund: dict, alerts=(), facts=(), documents=(), playbook: str | None = None) -> dict:
    """Governance out of 10 from the data. Returns {score10, base10, coverage, checks: {check: {status,
    deduction, detail}}, deductions: [...]}; status is "fail", "ok", "no data" or "n/a"."""
    g = lambda k: _num((fund or {}).get(k))  # noqa: E731
    lender = (playbook in LENDER_PLAYBOOKS) or is_financial(fund or {})
    # a red flag the human reviewed and dismissed also silences the same finding in extracted facts
    dismissed = {a.get("rule") for a in alerts or [] if a.get("status") == "dismissed"}
    alerts, facts = _open(alerts), list(facts or [])
    by_type: dict[str, list] = {}
    for x in facts:
        by_type.setdefault(str(x.get("type") or ""), []).append(x)
    annual_read = any(str(d.get("kind") or "").startswith("annual") for d in documents or [])
    rules = {a.get("rule") for a in alerts}
    checks: dict[str, dict] = {}

    def put(key, status, deduction=0.0, detail=""):
        checks[key] = {"label": LABELS[key], "status": status, "deduction": round(deduction, 2), "detail": detail}

    pledge, prev = g("pledge"), g("pledge_prev")
    if pledge is None:
        put("pledge", "no data")
        put("pledge_rising", "no data")
    else:
        d = 3 if pledge > 10 else 2 if pledge > 5 else 0
        put("pledge", "fail" if d else "ok", d, f"{pledge:.1f}% of promoter shares pledged")
        if prev is None:
            put("pledge_rising", "no data")
        else:
            up = pledge > prev + 1
            put("pledge_rising", "fail" if up else "ok", 1 if up else 0, f"{prev:.1f}% → {pledge:.1f}%")

    pc = g("promoter_change")
    if pc is None:
        put("promoter_selling", "no data")
    else:
        # a fall through an issue of new shares at a premium is not selling; dilution shows in the share count
        issued = (g("shares_now") or 0) > 1.05 * (g("shares_3y_back") or float("inf"))
        sold = pc <= -2 and not issued
        put("promoter_selling", "fail" if sold else "ok", 1.5 if sold else 0,
            f"holding changed {pc:+.1f} points" + (" (new shares issued)" if pc <= -2 and issued else ""))

    resign = [a for a in alerts if a.get("rule") == "auditor_resignation"]
    if "auditor_resignation" not in dismissed:
        resign += [x for x in by_type.get("management_change", []) + by_type.get("auditor_remark", [])
                   if "auditor" in _text(x) and "resign" in _text(x)]
    if resign:
        r = resign[0]
        put("auditor", "fail", 3, (r.get("detail") or r.get("statement") or "auditor resigned")[:160])
    elif annual_read or by_type.get("auditor_remark"):
        put("auditor", "ok", 0, "no auditor resignation in filings or the annual report read")
    else:
        put("auditor", "no data")

    remarks = by_type.get("auditor_remark", [])
    bad = "qualified_opinion" in rules
    emphasis, clean = False, False
    for x in remarks:
        t = _text(x)
        if re.search(r"\b(unqualified|unmodified|clean opinion|true and fair)\b", t) and \
                not re.search(r"\b(?<!un)qualified opinion|adverse opinion|disclaimer", t):
            clean = True
        elif re.search(r"(?<!un)qualified|adverse opinion|disclaimer of opinion", t) and \
                "qualified_opinion" not in dismissed:
            bad = True
        elif "emphasis of matter" in t or "material uncertainty" in t:
            emphasis = True
    if bad:
        put("audit_opinion", "fail", 3, "qualified, adverse or disclaimer of opinion")
    elif emphasis:
        put("audit_opinion", "fail", 1, "emphasis of matter in the audit report")
    elif clean or annual_read:
        put("audit_opinion", "ok", 0, "unmodified opinion" if clean else "no qualification in the annual report read")
    else:
        put("audit_opinion", "no data")

    kinds = {EVENT_RULES[a["rule"]] for a in alerts if a.get("rule") in EVENT_RULES}
    for x in by_type.get("credit_rating", []):
        if "downgrad" in _text(x) and "rating_downgrade" not in dismissed:
            kinds.add("downgrade")
    for x in by_type.get("regulatory", []):
        t = _text(x)
        if "sebi" in t and any(w in t for w in ("order", "penalty", "show cause", "debar")) \
                and "regulatory_action" not in dismissed:
            kinds.add("regulatory")
    if kinds:
        put("events", "fail", min(6, 3 * len(kinds)), ", ".join(sorted(kinds)))
    elif annual_read:
        put("events", "ok", 0, "none in filings or the annual report read")
    else:
        put("events", "no data")

    nw, cont = g("net_worth"), g("contingent_liabilities")
    if cont is None:
        amounts = [_crore(x.get("value"), x.get("unit")) for x in by_type.get("contingent_liability", [])]
        amounts = [a for a in amounts if a is not None]
        cont = max(amounts) if amounts else None
    if cont is None or not nw or nw <= 0:
        put("contingent", "no data")
    else:
        share = cont / nw
        d = 3 if share > 0.5 else 1.5 if share > 0.25 else 0
        put("contingent", "fail" if d else "ok", d, f"{100 * share:.0f}% of net worth")

    rev = g("revenue") or g("revenue_ttm")
    rpt = None
    for x in by_type.get("related_party", []):
        unit, t = str(x.get("unit") or "").lower(), _text(x)
        if "%" in unit or "percent" in unit:
            if any(w in t for w in ("revenue", "sales", "turnover")):
                v = _num(x.get("value"))
                rpt = v if v is not None and (rpt is None or v > rpt) else rpt
        elif rev and rev > 0:
            amt = _crore(x.get("value"), x.get("unit"))
            if amt is not None:
                v = 100 * amt / rev
                rpt = v if rpt is None or v > rpt else rpt
    if rpt is None:
        put("related_party", "no data")
    else:
        put("related_party", "fail" if rpt > 10 else "ok", 2 if rpt > 10 else 0, f"{rpt:.0f}% of revenue")

    if lender:
        for k in ("receivables", "cash", "m_score", "z_score"):
            put(k, "n/a", 0, "not used for lenders")
    else:
        dd, dd3 = g("debtor_days"), g("debtor_days_3y_back")
        if dd is None or not dd3:
            put("receivables", "no data")
        else:
            up = dd > 1.25 * dd3 + 5
            put("receivables", "fail" if up else "ok", 1 if up else 0, f"{dd3:.0f} → {dd:.0f} days over 3 years")
        cfo, pat = g("cfo_3y"), g("profit_3y")
        if cfo is None or pat is None:
            put("cash", "no data")
        elif pat > 0 and cfo <= 0.1 * pat:
            lag = cash_lag_business(fund or {})
            put("cash", "fail", 0.5 if lag else 2, f"3y operating cash {cfo:.0f} cr vs profit {pat:.0f} cr"
                + (" (normal for this kind of business)" if lag else ""))
        else:
            put("cash", "ok", 0, f"3y operating cash {cfo:.0f} cr vs profit {pat:.0f} cr")
        m = g("m_score")
        if m is None:
            put("m_score", "no data")
        else:
            put("m_score", "fail" if m > -1.78 else "ok", 2 if m > -1.78 else 0, f"M = {m:.2f} (flag above -1.78)")
        z = g("z_score")
        if z is None:
            put("z_score", "no data")
        else:
            put("z_score", "fail" if z < 1.8 else "ok", 1 if z < 1.8 else 0, f"Z = {z:.2f} (distress below 1.8)")

    surv = under_surveillance((fund or {}).get("surveillance"))
    if surv is None:
        put("surveillance", "no data")
    else:
        put("surveillance", "fail" if surv else "ok", 2 if surv else 0,
            str((fund or {}).get("surveillance")) if surv else "not under surveillance")

    applicable = [c for c in checks.values() if c["status"] != "n/a"]
    known = [c for c in applicable if c["status"] != "no data"]
    coverage = len(known) / len(applicable) if applicable else 0.0
    base = BASE * (coverage + (1 - coverage) * UNVERIFIED_SHARE)
    total_ded = sum(c["deduction"] for c in known)
    deductions = [{"check": k, "label": c["label"], "points": -c["deduction"], "detail": c["detail"]}
                  for k, c in checks.items() if c["status"] == "fail"]
    return {"version": VERSION, "score10": round(max(0.0, base - total_ded), 2), "base10": round(base, 2),
            "coverage": round(coverage, 2), "known": len(known), "applicable": len(applicable),
            "checks": checks, "deductions": deductions, "lender": lender}


def from_record(rec: dict) -> dict:
    """The floor from an agents._context.company_record()."""
    return floor(rec.get("fundamentals") or {}, rec.get("red_flags") or [], rec.get("extracted_facts") or [],
                 rec.get("documents_read") or [], (rec.get("playbook") or {}).get("id"))


def points(gov: dict, weight: float, analyst: dict | None = None) -> dict:
    """Governance points for a family weight: the floor scaled to the weight, plus the analyst's adjustment
    (at most 20% of the weight either way, and only with a reason). Returns {points, floor_points,
    adjustment, reason, unverified, partly_verified}."""
    fp = gov["score10"] / BASE * weight
    adj, reason = 0.0, ""
    a = analyst or {}
    raw, why = _num(a.get("adjustment")), str(a.get("adjustment_reason") or "").strip()
    if raw and why:
        lim = ADJUST_SHARE * weight
        adj, reason = max(-lim, min(raw, lim)), why
    pts = max(0.0, min(fp + adj, weight))
    return {"points": round(pts, 2), "floor_points": round(fp, 2), "adjustment": round(adj, 2), "reason": reason,
            "unverified": gov["known"] == 0, "partly_verified": 0 < gov["coverage"] < VERIFIED_COVERAGE}
