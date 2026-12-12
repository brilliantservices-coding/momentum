"""Scoring v3, run beside v2 (Shreyas, 12 Dec 2026): business model and stage from data, family weights tilted a
little by stage, the governance floor, unverified families at 35%, and red flags that are normal for a business
model counted as soft. v2 still decides tiers and buy tickets; v3 is stored as score_v3 / tier_v3 / stage /
model on each scores record so the two can be compared before switching.

Design: "Multibagger scoring v3: stage, sector and business model" (claude.ai artifact SQ4s4H9UpPKZWs7z2CFe59).
"""
from __future__ import annotations

from .rules import conviction, tier_for, tier_gates

VERSION = "v3-2026-12-13"
UNVERIFIED_SHARE_V3 = 0.35
MAX_TILT = 5

MODELS = {
    "capacity": "Capacity manufacturer", "order_book": "Order-book / project", "brand": "Brand and distribution",
    "asset_light": "Asset-light services and software", "balance_sheet": "Balance-sheet (lender, insurer)",
    "fee_platform": "Fee platform", "regulated": "Regulated / annuity", "land_bank": "Land bank / real estate",
    "commodity": "Commodity cyclical", "general": "General",
}
PLAYBOOK_MODEL = {
    "manufacturing": "capacity", "chemicals": "capacity", "auto": "capacity", "pharma": "capacity",
    "capital_goods": "order_book", "power": "order_book", "consumer": "brand", "retail": "brand",
    "it_services": "asset_light", "software": "asset_light", "telecom_digital": "asset_light",
    "lender": "balance_sheet", "capital_markets": "fee_platform", "hospitals": "regulated",
    "real_estate": "land_bank", "cyclical": "commodity", "general": "general",
}
# Industry words that override the playbook's default model.
MODEL_WORDS = [
    ("regulated", ("utilit", "transmission", "gas distribution", "city gas", "power generation")),
    ("order_book", ("defence", "defense", "shipbuild", "shipyard", "construction", "engineering", "epc", "railway",
                    "infrastructure")),
]
STAGES = {
    "investing": "Investing", "inflecting": "Inflecting", "compounding": "Compounding", "mature": "Mature",
    "cyclical_peak": "Cyclical peak", "turnaround": "Turnaround", "unclear": "Unclear",
}
# Modest tilts by stage (at most ±5 points of 100 per family; governance never below its base).
TILTS = {
    "investing": {"visibility": +5, "financial": -5},
    "inflecting": {"visibility": +3, "theme": -3},
    "compounding": {"financial": +5, "visibility": -5},
    "mature": {"valuation": +5, "theme": -5},
    "cyclical_peak": {"valuation": +5, "financial": -5},
    "turnaround": {"governance": +3, "management": +2, "ecosystem": -2, "theme": -3},
}
# Red flags that are normal for a business model (always, or only in the given stages): soft in v3, not hard.
NORMAL_FLAGS = {
    "order_book": {"profit_without_cash": None, "receivables_rising": None},
    "land_bank": {"profit_without_cash": None},
    "capacity": {"cwip_jump": ("investing",)},
    "regulated": {"cwip_jump": ("investing",)},
    "commodity": {"cwip_jump": ("investing",)},
}
DEMAND_FACTS = ("order_book", "order_win", "customer", "presales", "capacity", "recurring_revenue", "loan_growth")


def _n(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def business_model(fund: dict, playbook: str | None) -> str:
    text = f"{fund.get('sector') or ''} {fund.get('industry') or ''}".lower()
    for model, words in MODEL_WORDS:
        if any(w in text for w in words) and playbook not in ("lender", "capital_markets", "real_estate"):
            return model
    return PLAYBOOK_MODEL.get(playbook or "general", "general")


def _order_book_ratio(fund: dict, facts) -> float | None:
    rev = _n(fund.get("revenue")) or _n(fund.get("revenue_ttm"))
    if not rev or rev <= 0:
        return None
    best = None
    for x in facts or []:
        if x.get("type") != "order_book":
            continue
        v, unit = _n(str(x.get("value") or "").replace(",", "")), str(x.get("unit") or "").lower()
        if v is None:
            continue
        v = v / 100 if "lakh" in unit else v * 100 if ("bn" in unit or "billion" in unit) else v
        if "cr" in unit or "lakh" in unit or "bn" in unit or "billion" in unit:
            best = max(best or 0, v / rev)
    return best


def investing_test(model: str, fund: dict, facts=()) -> tuple[bool | None, str]:
    """The model's own "investing" test (section 2 of the design). None when the data can't tell."""
    g = lambda k: _n(fund.get(k))  # noqa: E731
    if model in ("capacity", "regulated", "commodity", "general"):
        c2d, cwip = g("capex_to_depreciation"), g("cwip_to_net_block")
        if c2d is None and cwip is None:
            return None, ""
        hit = (c2d or 0) >= 2 or (cwip or 0) >= 30
        return hit, f"capex {c2d:.1f}x depreciation" if c2d is not None and c2d >= 2 else \
            (f"CWIP {cwip:.0f}% of net block" if cwip is not None else "")
    if model == "order_book":
        r = _order_book_ratio(fund, facts)
        if r is None:
            return None, ""
        return r >= 2, f"order book {r:.1f}x revenue"
    if model in ("brand", "asset_light", "fee_platform"):
        rate, md = g("reinvestment_rate"), g("margin_delta")
        if rate is None or md is None:
            return None, ""
        return rate >= 50 and md < 0, f"reinvesting {rate:.0f}% of profit while margin fell {md:.1f} pts"
    return None, ""


def stage(model: str, fund: dict, facts=()) -> dict:
    """Stage from the direction of the numbers, checked in this order: cyclical peak, turnaround, investing,
    inflecting, compounding, mature; "unclear" when none holds."""
    g = lambda k: _n(fund.get(k))  # noqa: E731
    roce, roce3, cagr = g("roce"), g("roce_3y_avg"), g("sales_cagr_3y")
    g1, acc, qacc = g("revenue_growth_1y"), g("revenue_acceleration"), g("qtr_acceleration")
    md, qmd, inc = g("margin_delta"), g("qtr_margin_delta"), g("incremental_roce")
    cfo, pat, rate = g("cfo_3y"), g("profit_3y"), g("reinvestment_rate")
    margin_up = (md is not None and md > 0) or (qmd is not None and qmd > 0)
    if model == "commodity" and roce is not None and roce3 and roce >= 20 and roce >= 1.3 * roce3:
        return {"stage": "cyclical_peak", "why": f"ROCE {roce:.0f}% vs 3-year average {roce3:.0f}%"}
    if ((roce3 is not None and roce3 < 8) or (pat is not None and pat <= 0)) and margin_up:
        return {"stage": "turnaround", "why": "weak returns or losses, margins now rising"}
    inv, why = investing_test(model, fund, facts)
    if inv and (roce3 is None or roce3 >= 10 or (inc is not None and inc > 0)):
        return {"stage": "investing", "why": why}
    if acc is not None and acc > 0 and (qacc is None or qacc > 0) and margin_up:
        return {"stage": "inflecting", "why": f"growth accelerating ({acc:+.0f} pts) and margins rising"}
    if cagr is not None and cagr >= 15 and roce3 is not None and roce3 >= 12 and (cfo is None or cfo > 0):
        return {"stage": "compounding", "why": f"3-year sales growth {cagr:.0f}%, ROCE {roce3:.0f}%"}
    if cagr is not None and cagr < 10 and (g1 is None or g1 < 10) and (rate is None or rate < 30):
        return {"stage": "mature", "why": f"3-year sales growth {cagr:.0f}%, little reinvestment"}
    return {"stage": "unclear", "why": "no stage test holds on the data we have"}


def tilted(weights: dict, stage_id: str) -> dict:
    """Weights with the stage tilt applied in pairs, so the total stays 100; no family goes below 0 and
    governance never below its base."""
    w = dict(weights)
    plus = {k: v for k, v in TILTS.get(stage_id, {}).items() if v > 0 and k in w}
    minus = {k: -v for k, v in TILTS.get(stage_id, {}).items() if v < 0 and k in w and k != "governance"}
    take = {k: min(min(v, MAX_TILT), w[k]) for k, v in minus.items()}
    pool = sum(take.values())
    want = sum(min(v, MAX_TILT) for v in plus.values()) or 1
    for k, v in take.items():
        w[k] -= v
    for k, v in plus.items():
        w[k] += pool * min(v, MAX_TILT) / want
    return {k: round(v, 2) for k, v in w.items()}


def classify(fund: dict, playbook: str | None, facts=()) -> dict:
    model = business_model(fund or {}, playbook)
    st = stage(model, fund or {}, facts)
    return {"model": model, "model_label": MODELS[model], "stage": st["stage"], "stage_label": STAGES[st["stage"]],
            "stage_why": st["why"]}


def _flags(alerts, model: str, stage_id: str) -> tuple[int, int, list]:
    hard = soft = 0
    softened = []
    normal = NORMAL_FLAGS.get(model, {})
    for a in alerts or []:
        if a.get("status") == "dismissed":
            continue
        sev, rule = a.get("severity"), a.get("rule")
        if sev == "hard" and rule in normal and (normal[rule] is None or stage_id in normal[rule]):
            sev = "soft"
            softened.append(rule)
        hard += sev == "hard"
        soft += sev == "soft"
    return hard, soft, softened


def guards_ok(fund: dict, facts) -> tuple[bool, list]:
    """Leniency for investing or turnaround companies needs documented demand and a fundable plan (the
    track-record guard waits for project-delay facts)."""
    why = []
    if not any(x.get("type") in DEMAND_FACTS for x in facts or []):
        why.append("no documented demand (orders, customers, offtake) in the facts")
    ic = _n((fund or {}).get("interest_coverage"))
    if ic is not None and ic < 3:
        why.append(f"interest cover {ic:.1f} (needs 3)")
    return not why, why


def shadow(score: dict, memo: dict, fund: dict, playbook: str | None, alerts=(), facts=(), gov: dict | None = None,
           redteam: dict | None = None) -> dict:
    """v3 beside v2 for one analysed stock. score: the v2 scores record; memo: its memo (for the analyst's
    governance adjustment). Returns the fields to merge into scores/."""
    cls = classify(fund, playbook, facts)
    w2 = score.get("weights") or {}
    pts2 = score.get("families") or {}
    out = {"v3_version": VERSION, **{k: cls[k] for k in ("model", "stage", "stage_why")}}
    if score.get("depth") == "triage" or not w2 or not pts2:
        return out
    w3 = tilted(w2, cls["stage"])
    unv = [k for k in score.get("unverified") or [] if k != "governance"]
    pts = {}
    for k, w in w3.items():
        p, old = _n(pts2.get(k)), _n(w2.get(k))
        pts[k] = (p / old * w) if p is not None and old else 0.0
    partial = []
    if gov is not None and "governance" in w3:
        from .governance import points as gov_points
        gp = gov_points(gov, w3["governance"], (memo.get("families") or {}).get("governance"))
        pts["governance"] = gp["points"]
        if gp["unverified"]:
            unv.append("governance")
        if gp["partly_verified"]:
            partial.append("governance")
    hard, soft, softened = _flags(alerts, cls["model"], cls["stage"])
    sc = conviction(pts, hard, soft, unv, w3, partial, unverified_share=UNVERIFIED_SHARE_V3)
    if softened:
        sc["notes"].append("normal for this business model, counted soft: " + ", ".join(sorted(set(softened))))
    conf = score.get("evidence_confidence") or "Low"
    gates = tier_gates(sc, conf, {"passed": bool(score.get("convergence_passed"))}, score.get("base_multiple"), hard)
    total = sc["score"]
    if redteam:
        if redteam.get("verdict") == "reject":
            total = 0.0
        else:
            total = max(0.0, round(total + max(-15.0, min(0.0, _n(redteam.get("score_adjustment")) or 0)), 1))
    tier = tier_for(total, len(sc["unverified"]), gates)
    if cls["stage"] in ("investing", "turnaround"):
        ok, why = guards_ok(fund, facts)
        if not ok and tier in ("A", "B"):
            tier = "C"
            sc["notes"].append("tier capped at C: " + "; ".join(why))
    out.update({"score_v3": total, "tier_v3": tier, "weights_v3": w3,
                "families_v3": {k: round(v, 2) for k, v in sc["families"].items()},
                "unverified_v3": sc["unverified"], "notes_v3": sc["notes"]})
    return out


def refresh(store, symbol: str) -> dict:
    """Recompute and save the v3 fields for one stock from what is stored (no model calls)."""
    from . import governance
    score = store.get("scores", symbol) or {}
    if not score:
        return {}
    memo = store.get("memos", symbol) or {}
    fund = store.get("fundamentals", symbol) or {}
    cand = store.get("candidates", symbol) or {}
    pb = score.get("playbook") or cand.get("playbook")
    alerts = store.list("alerts", where=[("symbol", "==", symbol)])
    facts = store.list("facts", where=[("symbol", "==", symbol)])
    docs = store.list("documents", where=[("symbol", "==", symbol)])
    gov = governance.floor(fund, alerts, facts, docs, pb)
    rt = store.get("redteam", symbol) if score.get("redteamed") else None
    out = shadow(score, memo, fund, pb, alerts, facts, gov, rt)
    store.set("scores", symbol, out, merge=True)
    return out
