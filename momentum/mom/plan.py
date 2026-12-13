"""Part 1 of the strategy: the Friday evening ranking and target portfolio.

It looks only at the market, never at what you hold. For every stock ranked inside the exit line
it works out a stop and a target weight (1% risk to that stop, scaled for the regime, capped per
stock), and whether there is a valid entry this week. The Rebalance page (mom/rebalance.py) then
compares this with what Zerodha actually holds.
"""
from __future__ import annotations

import math

import pandas as pd

from .config import REGIME_EXPOSURE
from .strategy import _f, _setup, exit_reasons


def stop_for(r, cfg: dict) -> float:
    """Initial stop: just under the 15-day low, never more than max_stop_pct and at least 3% below."""
    entry = float(r["close"])
    stop = max(float(r["low15"]) * 0.995, entry * (1 - cfg["max_stop_pct"] / 100))
    return min(stop, entry * 0.97)


def regime_rules(regime: str, cfg: dict) -> dict:
    top_n, mult = cfg["buy_rank"], 1.0
    if regime == "amber":
        top_n, mult = min(5, top_n), 0.5
    return {"top_n": top_n, "size_mult": mult, "exposure_cap": REGIME_EXPOSURE[regime], "buys": regime != "red"}


def targets(m: pd.DataFrame, reg: dict, cfg: dict) -> dict:
    """Every stock ranked 1..exit_rank with its stop, target weight and entry status, plus the
    model allocation: the top-ranked stocks with a valid entry, filled in rank order within the
    regime's exposure cap, the sector cap and the position count."""
    rules = regime_rules(reg["regime"], cfg)
    ranked = m[m["rank"].notna()].sort_values("rank")
    rows = []
    for sym, r in ranked.head(cfg["exit_rank"]).iterrows():
        r = r.copy()
        r["_ext"] = cfg["extended_pct"]
        kind, why = _setup(r)
        stop = stop_for(r, cfg)
        stop_pct = 100 * (1 - stop / float(r["close"]))
        weight = min(cfg["position_cap_pct"], cfg["risk_pct"] * rules["size_mult"] / stop_pct * 100)
        rank = int(r["rank"])
        if rank > rules["top_n"]:
            status, note = "keep", f"keep if held; new buys only from the top {rules['top_n']}"
        elif not rules["buys"]:
            status, note = "keep", f"Red regime: no new buys ({why})"
        elif kind:
            status, note = "buy", why
        else:
            status, note = "wait", why
        rows.append({"symbol": sym, "rank": rank, "sector": r["sector"], "close": _f(r["close"]), "stop": _f(stop),
                     "stop_pct": _f(stop_pct, 1), "weight_pct": _f(weight, 1), "status": status, "setup": kind,
                     "note": note, "score": _f(r["score"]), "rs55": _f(100 * r["rs55"], 1),
                     "rs_rating": int(r["rs_rating"])})

    # Model allocation for a fresh portfolio: what the money would go into this week
    alloc, total, sectors = [], 0.0, {}
    cap = 100 * rules["exposure_cap"]
    for t in rows:
        if t["status"] != "buy" or len(alloc) >= cfg["max_positions"]:
            continue
        room = min(t["weight_pct"], cap - total, cfg["sector_cap_pct"] - sectors.get(t["sector"], 0.0))
        if room < 1:
            continue
        alloc.append({"symbol": t["symbol"], "rank": t["rank"], "weight_pct": _f(room, 1), "stop": t["stop"]})
        total += room
        sectors[t["sector"]] = sectors.get(t["sector"], 0.0) + room
    return {**rules, "exposure_cap_pct": _f(cap, 0), "rows": rows, "allocation": alloc,
            "allocated_pct": _f(total, 1), "cash_pct": _f(100 - total, 1)}


def summarize(t: dict, counts: dict, funnel: list[dict], reg_text: dict) -> list[dict]:
    out = [reg_text]
    filters = [x for x in funnel if x.get("key")]
    if funnel:
        biggest = sorted(filters, key=lambda x: -x.get("dropped", 0))[:3]
        drops = ", ".join(f"“{b['step']}” (−{b['dropped']})" for b in biggest if b.get("dropped"))
        out.append({"title": "Stock funnel", "text": (
            f"Of {funnel[0]['left']} Nifty 500 stocks with prices, {counts['passing']} passed every filter. "
            + (f"The filters that removed the most were {drops}. " if drops else "")
            + "The Screen page lists every stock with each factor marked pass or fail.")})
    buy = [r for r in t["rows"] if r["status"] == "buy"]
    wait = [r for r in t["rows"] if r["status"] == "wait"]
    if not t["buys"]:
        text = "No new buys in a Red regime. Holdings ranked inside the exit line can be kept."
    elif buy:
        text = ("Buy now: " + ", ".join(f"{r['symbol']} (rank {r['rank']}, {r['setup']}, {r['weight_pct']:g}%)" for r in buy)
                + f". The model allocation puts {t['allocated_pct']:g}% in stocks; the regime allows up to "
                  f"{t['exposure_cap_pct']:g}%.")
        if wait:
            text += " Top-ranked but waiting for an entry: " + ", ".join(r["symbol"] for r in wait) + "."
    else:
        text = ("No top-ranked stock has a valid entry this week (a breakout above its 10-week base on 1.5x volume, "
                "or a quiet pullback to a rising 10-week average). "
                + ("Waiting: " + ", ".join(r["symbol"] for r in wait) + "." if wait else ""))
    out.append({"title": "Target portfolio", "text": text})
    out.append({"title": "Next step", "text": (
        "Open Rebalance, press Refresh from Zerodha, and it turns this target into buy, add, hold, trim and sell "
        "suggestions for what you actually hold and the cash you have. Nothing here changes your holdings.")})
    return out


def exit_check(x: dict | None, cfg: dict, sym: str) -> list[str] | None:
    """Exit reasons from a screen row's `x` record, or None when the record is incomplete."""
    from .strategy import EXIT_FIELDS
    if not x or any(x.get(k) is None or (isinstance(x.get(k), float) and math.isnan(x[k])) for k in EXIT_FIELDS):
        return None
    return exit_reasons(x, cfg, sym)
