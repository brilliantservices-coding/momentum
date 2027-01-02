"""Pass 1 screen and structured red-flag rules from the strategy doc. Pure functions, unit tested."""
from __future__ import annotations

import math


def _get(m, k):
    return m.get(k)


# Change signals, grouped by what they measure: two signals from the same group (say annual and quarterly
# margin) are one piece of evidence, so an inflection needs signals from two different groups.
CHANGE_SIGNALS = [
    ("demand", "revenue_acceleration", 10, "revenue growth accelerated {:+.0f} pts (annual)"),
    ("demand", "qtr_acceleration", 10, "latest quarter growing {:+.0f} pts faster than last year"),
    ("demand", "relative_growth_gap", 10, "growing {:+.0f} pts faster than its sector"),
    ("demand", "ttm_acceleration", 10, "TTM revenue growth {:+.0f} pts above its 3-year CAGR"),
    ("margin", "margin_delta", 2, "EBITDA margin up {:+.1f} pts (annual)"),
    ("margin", "qtr_margin_delta", 2, "quarterly operating margin up {:+.1f} pts on a year ago"),
    ("returns", "incremental_roce", 25, "incremental ROCE {:.0f}%"),
    ("returns", "sales_to_capital_delta", 0.15, "sales/capital up {:+.2f}"),
    ("returns", "reinvestment_growth", 15, "reinvestment funds {:.0f}% growth at current returns"),
]


def inflection(m: dict, triggers: list | None = None) -> dict:
    """Strategy v2 change-variable screen: is the business entering an inflection? Uses annual and
    quarterly statements, growth against the sector, reinvestment, and positive filing triggers."""
    signals, groups = [], set()
    for group, key, cut, text in CHANGE_SIGNALS:
        v = m.get(key)
        if v is not None and v >= cut:
            signals.append(text.format(v))
            groups.add(group)
    for t in (triggers or [])[:3]:
        signals.append(f"filing: {t.get('label') or t.get('rule')} ({t.get('date') or ''})".replace(" ()", ""))
        groups.add("event")
    return {"inflection_candidate": len(groups) >= 2, "trigger_events": signals, "signal_groups": sorted(groups)}


def _scale(v, lo, hi):
    if v is None:
        return None
    return max(0.0, min(1.0, (float(v) - lo) / (hi - lo)))


def quant_bis(m: dict, pct: dict | None = None, triggers: list | None = None) -> dict:
    """A numbers-only Business Inflection Score (0-100) for ranking the research queue before any LLM
    call. Same components as the analyst's BIS; second_engine needs reading and is left to the analyst,
    so the total is scaled over the components that have data."""
    from .scoring import BIS_WEIGHTS
    pct = pct or {}

    def best(*xs):
        xs = [x for x in xs if x is not None]
        return max(xs) if xs else None

    def mean(*xs):
        xs = [x for x in xs if x is not None]
        return sum(xs) / len(xs) if xs else None
    parts = {
        "demand_share": best(_scale(m.get("revenue_acceleration"), 0, 15), _scale(m.get("qtr_acceleration"), 0, 15),
                             _scale(m.get("ttm_acceleration"), 0, 15),
                             _scale(m.get("relative_growth_gap"), 0, 15),
                             _scale(pct.get("revenue_growth_1y"), 50, 95)),
        "incremental_economics": mean(_scale(m.get("incremental_roce"), 10, 40),
                                      best(_scale(m.get("margin_delta"), 0, 5), _scale(m.get("qtr_margin_delta"), 0, 5))),
        "reinvestment_runway": best(_scale(m.get("reinvestment_growth"), 0, 25), _scale(m.get("cwip_to_net_block"), 5, 40)
                                    if (m.get("incremental_roce") or 0) > 15 else None),
        "competitive_reinforcement": mean(_scale(pct.get("ebitda_margin"), 40, 95), _scale(pct.get("roce"), 40, 95)),
    }
    if triggers:
        parts["demand_share"] = max(parts["demand_share"] or 0, min(1.0, 0.35 * len(triggers)))
    have = {k: v for k, v in parts.items() if v is not None}
    if not have:
        return {"total": None, "components": {}, "coverage": 0}
    pts = {k: round(v * BIS_WEIGHTS[k], 1) for k, v in have.items()}
    total = 100 * sum(pts.values()) / sum(BIS_WEIGHTS[k] for k in have)
    return {"total": round(total, 1), "components": pts, "coverage": len(have)}


# Liquidity gate scaled by market cap (Shreyas, 12 Dec 2026): minimum average daily traded value in ₹ lakh.
# (market cap up to, ₹ cr; minimum lakh/day); above the last band, LIQUIDITY_LARGE_LAKH. Settings can override.
LIQUIDITY_BANDS = ((1000, 25), (5000, 50))
LIQUIDITY_LARGE_LAKH = 100


def liquidity_bands(cfg: dict | None = None) -> tuple:
    """((cap_cr, lakh), ...) plus the large-cap minimum, from Settings when set."""
    c = cfg or {}
    try:
        bands = ((float(c.get("liq_small_cap_cr") or 1000), float(c.get("liq_small_lakh") or 25)),
                 (float(c.get("liq_mid_cap_cr") or 5000), float(c.get("liq_mid_lakh") or 50)))
        return bands, float(c.get("liq_large_lakh") or LIQUIDITY_LARGE_LAKH)
    except (TypeError, ValueError):
        return LIQUIDITY_BANDS, LIQUIDITY_LARGE_LAKH


def liquidity_min_cr(mcap, bands=None) -> float:
    """Minimum average daily traded value (₹ cr) for a company of this size."""
    bands, large = bands or (LIQUIDITY_BANDS, LIQUIDITY_LARGE_LAKH)
    for cap, lakh in bands:
        if mcap is not None and mcap < cap:
            return lakh / 100
    return large / 100


def pass1(m: dict, pct: dict | None = None, triggers: list | None = None, liquidity=None, strict: bool = False,
          min_known: int = 4) -> dict:
    """Returns {rule: True|False|None}, gates, the two lanes and an overall verdict for one company.

    Strategy v2: sector-aware and relative. Each stock is also judged against its own industry (pct holds
    its percentile within the industry for ROCE, growth, margins and cash conversion), so a top-quartile
    company in a low-return industry is not failed by a fixed bar. Lenders skip cash-conversion and leverage
    tests; cyclicals are judged on mid-cycle (3-year average) ROCE, not spot P/E.

    Two lanes, either qualifies: Compounder (most of the seven quality rules, as before) and Inflection
    (change signals from two independent groups plus basic health: no leverage or promoter failure, positive
    operating margin, pledge 20% or less). Pass 1 ranks the research queue; it never approves an investment.

    strict=True applies the rules as they were before 14 Dec 2026 (promoter, leverage and margin health all
    blocking; no net-cash or near-breakeven exceptions), for the hindsight test's before/after comparison.
    min_known (default 4) is how many of the seven rules need data for the Compounder lane; the hindsight test
    lowers it, because rebuilt history leaves fewer rules with data. The live screen always uses 4.
    """
    from .playbooks import classify, critical_missing
    g = lambda k: _get(m, k)  # noqa: E731
    pct = pct or {}
    top = lambda k, cut=70: pct.get(k) is not None and pct[k] >= cut  # noqa: E731
    rules: dict[str, bool | None] = {}
    pb = classify(m)
    lender, cyclical = pb["playbook"] == "lender" or is_financial(m), pb["playbook"] == "cyclical"
    inf = inflection(m, triggers)
    relative = []

    s3, q, g1 = g("sales_cagr_3y"), g("qtr_sales_yoy"), g("revenue_growth_1y")
    if s3 is None and q is None and g1 is None and not inf["inflection_candidate"]:
        rules["growth"] = None
    else:
        absolute = (s3 or -1e9) >= 15 or (q or -1e9) >= 25
        rel = (top("sales_cagr_3y", 75) and (s3 or 0) >= 10) or (top("revenue_growth_1y", 75) and (g1 or 0) >= 10)
        rules["growth"] = bool(absolute or rel or inf["inflection_candidate"])
        if rel and not absolute:
            relative.append("growth top quartile of its industry")

    roce, roce_avg = g("roce"), g("roce_3y_avg")
    if cyclical:
        rules["roce"] = None if roce_avg is None else bool(roce_avg >= 15 or (top("roce_3y_avg") and roce_avg >= 10))
    elif roce is None:
        rules["roce"] = None
    else:
        absolute = roce >= 15 or (roce_avg is not None and roce >= 10 and roce - roce_avg >= 5)
        rel = top("roce") and roce >= 10
        rules["roce"] = bool(absolute or rel)
        if rel and not absolute:
            relative.append("ROCE top 30% of its industry")

    cfo, ebitda3 = g("cfo_3y"), g("ebitda_3y")
    if cfo is None or not ebitda3 or is_financial(m):
        rules["cash_conversion"] = None
    else:
        ratio = cfo / ebitda3 if ebitda3 > 0 else -1
        rules["cash_conversion"] = bool(ratio >= 0.7 or (top("cash_conversion") and ratio >= 0.5))

    debt, cash, ebitda, de = g("debt"), g("cash"), g("ebitda"), g("debt_to_equity")
    lev = None
    if debt is not None and ebitda:
        lev = ebitda > 0 and (debt - (cash or 0)) / ebitda < 2
    elif de is not None:
        lev = de < 1
    sn, s3b = g("shares_now"), g("shares_3y_back")
    if lev is not None and sn and s3b:
        lev = lev and (sn / s3b - 1) < 0.10
    rules["balance_sheet"] = None if lev is None or lender else bool(lev)

    prom, pledge, pch = g("promoter"), g("pledge"), g("promoter_change")
    rules["promoter"] = None if prom is None else bool(prom > 40 and (pledge or 0) < 5 and (pch or 0) >= 0)

    pe = g("pe")
    growth = g("profit_cagr_3y") if g("profit_cagr_3y") is not None else s3
    rules["valuation"] = None if pe is None or growth is None or cyclical else bool(0 < pe <= max(growth, 0) * 1.5)

    dd, dd3 = g("debtor_days"), g("debtor_days_3y_back")
    rules["working_capital"] = None if dd is None or dd3 is None else bool(dd <= dd3 * 1.1 + 5)

    mcap, liq = g("mcap"), g("avg_traded_value_cr")
    gates = {
        "mcap_range": None if mcap is None else bool(mcap >= 500),  # floor only: no upper limit
        "liquidity": None if liq is None else bool(liq >= liquidity_min_cr(mcap, liquidity)),
        **early_rejects(m, strict),
    }
    gates_ok = all(v is not False for v in gates.values())
    known = [v for v in rules.values() if v is not None]
    met = sum(known)
    need = max(min_known, math.ceil(0.7 * len(known)))  # "most of these, not necessarily all"
    margin = g("opm_qtr") if g("opm_qtr") is not None else g("ebitda_margin")
    # Inflection lane (Shreyas, 14 Dec 2026): only real health failures block it. Promoter holding under 40%,
    # a pledge of 5-20% or promoter selling (often an OFS) are warnings: professionally run and PE-backed
    # companies are where many early multibaggers come from. Debt that funds growth capex and a loss-maker
    # turning fast (near breakeven) are allowed, with a warning.
    capex_debt, turning = (False, False) if strict else (growth_capex(m), near_breakeven(m))
    health = {"balance_sheet": rules["balance_sheet"] is not False or capex_debt or (net_cash(m) and not strict),
              "operating_margin_positive": margin is None or margin > 0 or turning,
              "pledge_20_or_less": (pledge or 0) <= 20}
    if strict:
        health["promoter"] = rules["promoter"] is not False
    warnings = []
    if prom is not None and prom <= 40:
        warnings.append(f"promoter holding {prom:.0f}% (professionally run or PE-backed?)")
    if pledge is not None and 5 <= pledge <= 20:
        warnings.append(f"promoter pledge {pledge:.1f}%")
    if pch is not None and pch < 0:
        warnings.append(f"promoter stake down {abs(pch):.1f} pts (an offer for sale, or steady selling?)")
    if rules["balance_sheet"] is False and capex_debt:
        warnings.append("borrowing to fund growth capex")
    if turning:
        warnings.append("still near breakeven: margins turning fast, cash covers the burn")
    lanes = {"compounder": len(known) >= min_known and met >= need and gates_ok,
             "inflection": inf["inflection_candidate"] and gates_ok and all(health.values())}
    passed = lanes["compounder"] or lanes["inflection"]
    review = not passed and gates_ok and (inf["inflection_candidate"] or len(known) < 4)
    qb = quant_bis(m, pct, triggers)
    priority = (10 * met - 5 * (len(known) - met) + (15 if lanes["inflection"] else 0)
                + 0.5 * (qb["total"] or 0) + 4 * min(len(triggers or []), 3))
    missing = [k for k, v in rules.items() if v is None]
    return {"rules": rules, "gates": gates, "met": met, "known": len(known), "passed": passed,
            "lanes": lanes, "lane": "both" if all(lanes.values()) else next((k for k, v in lanes.items() if v), None),
            "health": health, "warnings": warnings, "relative_passes": relative,
            "screen_status": "PASS" if passed else "REVIEW" if review else "FAIL", **pb, **inf,
            "quant_bis": qb["total"], "quant_bis_parts": qb["components"],
            "research_priority": round(priority, 1), "missing_critical_fields": missing,
            "missing_sector_data": critical_missing(pb["playbook"], m)}


NOT_UNDER_SURVEILLANCE = {"", "no", "none", "nil", "na", "n a", "0", "false", "n", "-", "nan", "not in surveillance"}


def under_surveillance(v) -> bool | None:
    """Exchange surveillance (ASM/GSM, trade-to-trade) from a text or yes/no column; None when unknown."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v > 0
    txt = " ".join(str(v).lower().replace("/", " ").split())
    return txt not in NOT_UNDER_SURVEILLANCE


def net_cash(m: dict) -> bool:
    """More cash than debt: interest cover says nothing about such a company."""
    debt, cash = _get(m, "debt"), _get(m, "cash")
    return debt is not None and cash is not None and cash >= debt


def near_breakeven(m: dict) -> bool:
    """A loss-maker turning: operating margin at or below 5% but up 8+ points on a year ago, revenue growing
    20%+, and cash covering at least two years of its recent operating cash burn (or more cash than debt
    when the burn is unknown). Such a company skips the interest-cover, cash-flow and Piotroski early rejects
    and counts as healthy on margin in the inflection lane (Shreyas, 14 Dec 2026: catch turnarounds early)."""
    g = lambda k: _get(m, k)  # noqa: E731
    margin = g("opm_qtr") if g("opm_qtr") is not None else g("ebitda_margin")
    up = max((v for v in (g("qtr_margin_delta"), g("margin_delta")) if v is not None), default=None)
    growth = max((v for v in (g("revenue_growth_1y"), g("sales_cagr_3y")) if v is not None), default=None)
    if margin is None or margin > 5 or up is None or up < 8 or growth is None or growth < 20:
        return False
    cash, cfo3 = g("cash"), g("cfo_3y")
    if cash is None:
        return False
    if cfo3 is not None:
        burn = max(0.0, -cfo3 / 3)
        return burn == 0 or cash >= 2 * burn
    return net_cash(m)


def growth_capex(m: dict) -> bool:
    """Debt that funds visible growth: sales up 15%+ (3-year or latest year), capital work in progress rising
    or capex at 2x+ depreciation, and leverage still bounded (net debt under 4x EBITDA, or debt/equity under 1.5)."""
    g = lambda k: _get(m, k)  # noqa: E731
    growth = max((v for v in (g("sales_cagr_3y"), g("revenue_growth_1y")) if v is not None), default=None)
    if growth is None or growth < 15:
        return False
    cw, cw0, c2d, cwnb = g("cwip"), g("cwip_prev"), g("capex_to_depreciation"), g("cwip_to_net_block")
    building = (cw is not None and cw0 is not None and cw > cw0) or (c2d is not None and c2d >= 2) \
        or (cwnb is not None and cwnb >= 15)
    if not building:
        return False
    debt, cash, ebitda, de = g("debt"), g("cash"), g("ebitda"), g("debt_to_equity")
    if debt is not None and ebitda and ebitda > 0:
        return (debt - (cash or 0)) / ebitda < 4
    return de is not None and de < 1.5


def early_rejects(m: dict, strict: bool = False) -> dict:
    """Early rejects, applied as gates before any LLM stage: {check: True (ok) | False (rejected) | None (no data)}.
    Unknown data never rejects. Lenders skip the interest-coverage and operating-cash-flow checks (interest is
    their cost of goods, and loan growth is an operating cash outflow)."""
    g = lambda k: _get(m, k)  # noqa: E731
    fin = is_financial(m)
    pledge, ic, pio = g("pledge"), g("interest_coverage"), g("piotroski")
    cfo_neg = m.get("cfo_negative_3y")
    surv = under_surveillance(m.get("surveillance"))
    turning = near_breakeven(m) and not strict  # a loss-maker turning fast is judged on the turn, not past losses
    cash_rich = net_cash(m) and not strict
    return {
        "pledge_20_or_less": None if pledge is None else bool(pledge <= 20),
        "interest_coverage": None if ic is None or fin or turning or cash_rich else bool(ic >= 2),
        "cfo_positive_recently": None if cfo_neg is None or fin or turning else not bool(cfo_neg),
        "piotroski": None if pio is None or turning else bool(pio > 2),
        "no_surveillance": None if surv is None else not surv,
    }


FINANCIAL_WORDS = ("bank", "financ", "nbfc", "insurance", "broker", "capital market", "asset management",
                   "lending", "credit")


def is_financial(m: dict) -> bool:
    """Lenders and brokers: loan growth is an operating cash outflow, so the cash-conversion test doesn't apply."""
    text = f"{m.get('sector') or ''} {m.get('industry') or ''}".lower()
    return any(w in text for w in FINANCIAL_WORDS)


# Businesses where 3 years of profit with little operating cash is normal (customer advances and work in progress
# at shipyards and defence suppliers, land and inventory at developers, cash held in subsidiaries at holding
# companies and conglomerates): the profit-without-cash flag is soft for them instead of an automatic reject.
CASH_LAG_WORDS = ("real estate", "realty", "property", "properties", "residential", "commercial construction",
                  "shipbuild", "shipyard", "ship building", "defence", "defense", "aerospace", "diversified", "conglomerate", "holding")


def cash_lag_business(m: dict) -> bool:
    text = f"{m.get('sector') or ''} {m.get('industry') or ''}".lower()
    return any(w in text for w in CASH_LAG_WORDS)


def structured_flags(m: dict) -> list[dict]:
    """Red flags detectable from the fundamentals export. Each: {rule, severity, detail}."""
    flags = []
    g = m.get
    if g("pledge") is not None and g("pledge") > 20:
        flags.append({"rule": "pledge_above_20", "severity": "hard", "detail": f"Promoter pledge {g('pledge'):.1f}%"})
    elif g("pledge") is not None and g("pledge_prev") is not None and g("pledge") > g("pledge_prev") + 1:
        big = g("pledge") - g("pledge_prev") >= 5 or g("pledge") > 10  # small rises from a low base are soft
        flags.append({"rule": "pledge_rising", "severity": "hard" if big else "soft",
                      "detail": f"Pledge up from {g('pledge_prev'):.1f}% to {g('pledge'):.1f}%"})
    if g("cfo_3y") is not None and (g("profit_3y") or 0) > 0 and g("cfo_3y") <= 0.1 * g("profit_3y") \
            and not is_financial(m):
        lag = cash_lag_business(m)
        flags.append({"rule": "profit_without_cash", "severity": "soft" if lag else "hard",
                      "detail": f"3y operating cash flow {g('cfo_3y'):.0f} vs 3y profit {g('profit_3y'):.0f}"
                                + (" (normal for this kind of business, so soft)" if lag else "")})
    if g("contingent_liabilities") is not None and g("net_worth") and g("contingent_liabilities") > 0.25 * g("net_worth"):
        flags.append({"rule": "contingent_liabilities", "severity": "soft",
                      "detail": f"Contingent liabilities {g('contingent_liabilities'):.0f} > 25% of net worth {g('net_worth'):.0f}"})
    if g("debtor_days") is not None and g("debtor_days_3y_back") and g("debtor_days") > 1.25 * g("debtor_days_3y_back") + 5:
        flags.append({"rule": "receivables_rising", "severity": "soft",
                      "detail": f"Debtor days {g('debtor_days_3y_back'):.0f} → {g('debtor_days'):.0f} over 3 years"})
    if g("cwip") is not None and g("cwip_prev") and g("cwip") > 2 * g("cwip_prev") and g("cwip") > 10:
        flags.append({"rule": "cwip_jump", "severity": "soft",
                      "detail": f"CWIP {g('cwip_prev'):.0f} → {g('cwip'):.0f}"})
    if g("shares_now") and g("shares_3y_back") and g("shares_now") / g("shares_3y_back") - 1 > 0.10:
        flags.append({"rule": "equity_dilution", "severity": "soft",
                      "detail": f"Share count up {100 * (g('shares_now') / g('shares_3y_back') - 1):.0f}% in 3 years"})
    if g("promoter_change") is not None and g("promoter_change") <= -2:
        flags.append({"rule": "promoter_selling", "severity": "soft",
                      "detail": f"Promoter holding change {g('promoter_change'):.1f} pp"})
    return flags


# Keyword rules for exchange announcements: (rule, severity, any-of phrases), matched lower-case.
FILING_RULES = [
    ("auditor_resignation", "hard", ["resignation of statutory auditor", "resignation of auditor", "auditor has resigned",
                                     "statutory auditors resign"]),
    ("qualified_opinion", "hard", ["qualified opinion", "adverse opinion", "disclaimer of opinion"]),
    ("regulatory_action", "hard", ["sebi order", "show cause notice", "enforcement directorate", "sfio",
                                   "search and seizure", "income tax search", "forensic audit"]),
    ("default", "hard", ["default in payment", "delay in payment of interest", "insolvency", "nclt admit"]),
    ("rating_downgrade", "soft", ["downgrade", "rating watch with negative"]),
    ("preferential_issue", "soft", ["preferential allotment", "preferential issue", "convertible warrants"]),
    ("cfo_cs_change", "soft", ["resignation of chief financial officer", "resignation of cfo",
                               "resignation of company secretary"]),
    ("name_change", "soft", ["change of name", "change in name of the company"]),
]


# Context that makes a hard filing match less serious (soft) or a non-event (skipped).
SOFTEN = {"default": ["subsidiary"], "auditor_resignation": ["subsidiary"],
          "regulatory_action": ["commercial taxes", "gst", "goods and services tax", "income tax department"]}
SKIP = {"regulatory_action": ["granting exemption", "exemption order", "order granting"]}


# Positive event triggers in exchange announcements (strategy v2 leading indicators): (rule, label, any-of).
POSITIVE_RULES = [
    ("order_win", "order win", ["letter of award", "letter of intent", "bagged", "order worth", "orders worth",
                                "receipt of order", "received an order", "receipt of purchase order", "work order",
                                "awarding of order", "order received", "new order", "secures order", "contract worth"]),
    ("capacity", "capacity commissioned", ["commencement of commercial production", "commercial production",
                                           "commissioning of", "commissioned", "capacity expansion", "new plant",
                                           "commencement of operations"]),
    ("rating_upgrade", "credit rating upgrade", ["upgrade", "upgraded", "outlook revised to positive"]),
    ("approval", "approval or qualification", ["usfda approval", "approval from", "received approval",
                                               "product approval", "type approval", "empanel", "qualified as"]),
    ("promoter_buying", "promoter buying", ["acquisition of shares by promoter", "promoter group acquired",
                                            "creeping acquisition", "allotment of warrants to promoter"]),
    ("fund_raise", "growth fund raise", ["qualified institutions placement", "qip"]),
]
POSITIVE_SKIP = ["downgrade", "withdrawn", "cancellation of order", "cancelled", "termination"]


def positive_triggers(text: str) -> list[dict]:
    t = (text or "").lower()
    if any(x in t for x in POSITIVE_SKIP):
        return []
    out = []
    for r, label, phrases in POSITIVE_RULES:
        if r == "rating_upgrade" and "rating" not in t:
            continue
        hit = next((p for p in phrases if p in t), None)
        if hit:
            out.append({"rule": r, "label": label, "detail": hit})
    return out


def filing_flags(text: str) -> list[dict]:
    t = (text or "").lower()
    out = []
    for r, sev, phrases in FILING_RULES:
        hit = next((p for p in phrases if p in t), None)
        if hit is None or any(x in t for x in SKIP.get(r, [])):
            continue
        if sev == "hard" and any(x in t for x in SOFTEN.get(r, [])):
            sev = "soft"
        out.append({"rule": r, "severity": sev, "detail": hit})
    return out


# ---- Conviction score (strategy doc: "Combining signals into a confidence score") ----
WEIGHTS = {"theme": 15, "financial": 20, "management": 20, "visibility": 15, "ecosystem": 10,
           "valuation": 10, "governance": 10}
TIERS = [(75, "A"), (62, "B"), (52, "C"), (50, "Research")]  # Research: no capital, re-screen later
RULES_VERSION = "v2-2026-12-12"  # governance floor from data
CONFIDENCE = ["Low", "Moderate", "High"]
SIZING = {"A": (4.0, 8.0), "B": (2.5, 5.0), "C": (1.0, 2.0)}  # starter %, max % of portfolio (cost)
STRONG_SHARE = 0.6      # a family is strong at 60%+ of its weight (and verified)
UNVERIFIED_SHARE = 0.5  # a family with no usable evidence gets half its weight
SOFT_FLAG_COST = 3


def tier_for(score: float, unverified: int = 0, gates: dict | None = None) -> str:
    """Tier from the score; two or more unverified families cap it at C; failed tier gates downgrade it."""
    tier = next((t for cut, t in TIERS if score >= cut), "Reject")
    if unverified >= 2 and tier in ("A", "B"):
        tier = "C"
    if gates is not None:
        if tier == "A" and not gates.get("a_ok"):
            tier = "B"
        if tier == "B" and not gates.get("b_ok"):
            tier = "C"
    return tier


def convergence(signals: list) -> dict:
    """Sector Signal Convergence Test: 3+ confirmed signals from 2+ independent source groups, none failed,
    and at least one confirmed from a primary filing (P1)."""
    confirmed = [x for x in signals or [] if str(x.get("status", "")).upper() == "CONFIRMED"]
    groups = {str(x.get("source_group") or x.get("source") or i).strip().lower() for i, x in enumerate(confirmed)}
    failed = [x.get("signal") for x in signals or [] if str(x.get("status", "")).upper() == "FAILED"]
    p1 = any(str(x.get("source_grade", "")).upper() == "P1" for x in confirmed)
    passed = len(confirmed) >= 3 and len(groups) >= 2 and not failed and p1
    why = []
    if len(confirmed) < 3:
        why.append(f"{len(confirmed)} confirmed signals (needs 3)")
    if len(groups) < 2:
        why.append(f"{len(groups)} independent source groups (needs 2)")
    if failed:
        why.append("failed: " + ", ".join(str(f) for f in failed))
    if not p1:
        why.append("no confirmed signal from a primary filing")
    return {"passed": passed, "confirmed": len(confirmed), "source_groups": len(groups), "failed": failed,
            "reasons": why}


def evidence_confidence(model_says: str | None, unverified: int, conv: dict) -> str:
    """Evidence Confidence, separate from the score: the model's rating, capped by what the record shows.
    Share of weight in verified families stands in for evidence coverage (80% High, 60% Moderate)."""
    cap = "High"
    if unverified >= 3:
        cap = "Low"
    elif unverified >= 1 or not conv.get("passed"):
        cap = "Moderate"
    said = model_says if model_says in CONFIDENCE else "Low"
    return min(said, cap, key=CONFIDENCE.index)


def tier_gates(score: dict, confidence: str, conv: dict, base_multiple, hard_flags: int = 0) -> dict:
    """Strategy v2 tier gates. A: High confidence, convergence passed, 5+ families at 60%+, base-case 3-year
    value 2.5x+ and no hard flag. B: at least Moderate confidence and no hard flag. Failing a gate downgrades."""
    a_why = []
    if confidence != "High":
        a_why.append(f"evidence confidence {confidence}")
    if not conv.get("passed"):
        a_why.append("sector convergence not passed")
    if (score.get("strong_families") or 0) < 5:
        a_why.append(f"{score.get('strong_families') or 0} families at 60%+ (needs 5)")
    if base_multiple is None or base_multiple < 2.5:
        a_why.append("base-case 3-year value below 2.5x" if base_multiple is not None else "no base-case value")
    if hard_flags:
        a_why.append("hard red flag")
    b_ok = CONFIDENCE.index(confidence) >= 1 and not hard_flags
    return {"a_ok": not a_why, "b_ok": b_ok, "a_missing": a_why,
            "b_missing": [] if b_ok else [f"evidence confidence {confidence} (needs Moderate)"]}


def conviction(families: dict, hard_flags: int = 0, soft_flags: int = 0, unverified=(), weights=None,
               partial=(), unverified_share: float = UNVERIFIED_SHARE) -> dict:
    """families: {name: points awarded (0..weight)}; unverified: families with no usable evidence; partial:
    families scored from too little data to count as strong (the governance floor below 50% coverage).

    Revised 8 Nov 2026 (strategy doc, "Combining signals into a confidence score"): unverified families
    get 50% of their weight and never count as strong; strong = 60%+ of weight; +5 for 5+ strong
    families, capped at 60 with fewer than 3; each soft flag costs 3 points (3+ reject); a hard flag zeroes
    the score; tiers A 75+, B 62+, C 52+, and 2+ unverified families cap the tier at C.
    """
    weights = weights or WEIGHTS
    unv = sorted(k for k in set(unverified) if k in weights)
    pts = {k: (unverified_share * w if k in unv else max(0.0, min(float(families.get(k) or 0), w)))
           for k, w in weights.items()}
    total = sum(pts.values())
    strong = sum(1 for k, w in weights.items() if k not in unv and k not in partial and pts[k] >= STRONG_SHARE * w)
    notes = []
    if unv:
        notes.append(f"unverified ({unverified_share:.0%} of weight): {', '.join(unv)}")
    if strong >= 5:
        total += 5
        notes.append("agreement bonus +5 (5+ families at 60%+ of weight)")
    elif strong < 3 and total > 60:
        total = 60
        notes.append("capped at 60 (fewer than 3 families at 60%+ of weight)")
    total = min(total, 100)
    if hard_flags:
        total = 0
        notes.append("hard red flag: score set to 0")
    elif soft_flags >= 3:
        total = 0
        notes.append("3+ soft red flags: reject")
    elif soft_flags:
        total -= SOFT_FLAG_COST * soft_flags
        notes.append(f"{soft_flags} soft red flag(s): -{SOFT_FLAG_COST * soft_flags}")
    total = round(max(0.0, min(total, 100)), 1)
    tier = tier_for(total, len(unv))
    if tier == "C" and len(unv) >= 2 and total >= TIERS[1][0]:
        notes.append("tier capped at C (2+ unverified families)")
    return {"score": total, "tier": tier, "families": pts, "strong_families": strong, "unverified": unv,
            "notes": notes, "weights": dict(weights)}


RULE_LABELS = {"growth": "Growth (3y sales CAGR 15%+, quarterly YoY 25%+, top quartile of its industry, or an inflection)",
               "roce": "ROCE 15%+ (or 10%+ and rising 5 pts, or 10%+ and top 30% of its industry)",
               "cash_conversion": "Cash conversion (3y CFO / EBITDA 70%+, or 50%+ and top 30% of its industry)",
               "balance_sheet": "Balance sheet (net debt / EBITDA under 2, dilution under 10%)",
               "promoter": "Promoter (holding 40%+, pledge under 5%, not selling)",
               "valuation": "Valuation (P/E at most 1.5x growth)", "working_capital": "Working capital (debtor days not rising)"}
GATE_LABELS = {"mcap_range": "Market cap ₹500 cr+", "liquidity": "Liquidity (₹25 lakh/day under ₹1,000 cr market cap, ₹50 lakh to ₹5,000 cr, ₹1 cr above; Settings)",
               "pledge_20_or_less": "Promoter pledge 20% or less",
               "interest_coverage": "Interest coverage 2x+ (not for lenders)",
               "cfo_positive_recently": "Operating cash flow positive in at least 1 of the last 3 years (not for lenders)",
               "piotroski": "Piotroski score 3+",
               "no_surveillance": "Not under exchange surveillance (ASM/GSM)"}
EARLY_REJECTS = ("pledge_20_or_less", "interest_coverage", "cfo_positive_recently", "piotroski", "no_surveillance")


def pass1_reasons(c: dict, min_known: int = 4) -> list[str]:
    """Why a screened company did not pass, in funnel order (empty list when it passed)."""
    out = []
    if (c.get("lanes") or {}).get("compounder") is False and (c.get("inflection_candidate") and
                                                              not (c.get("lanes") or {}).get("inflection")):
        bad = [k.replace("_", " ") for k, ok in (c.get("health") or {}).items() if not ok]
        if bad:
            out.append("inflection lane blocked by health check: " + ", ".join(bad))
    for g, ok in (c.get("gates") or {}).items():
        if ok is False:
            out.append(f"fails {GATE_LABELS.get(g, g)}")
    known, met = c.get("known") or 0, c.get("met") or 0
    if known < min_known:
        out.append(f"only {known} of 7 rules have data (needs {min_known})")
    else:
        need = max(min_known, math.ceil(0.7 * known))
        if met < need:
            out.append(f"met {met} of {known} rules (needs {need})")
    if c.get("blocked_by"):
        out.append(c["blocked_by"])
    return out
