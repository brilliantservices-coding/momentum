"""Portfolio tracker: the ideas the owner actually bought, what was paid, why, and what to do now.

holdings/{SYMBOL} keeps the lots (buys and sells: quantity, price, date), the totals derived from them (quantity,
average cost, invested, realised profit), the thesis frozen at the first buy (never overwritten; later buys add a
snapshot), the latest price, and the current signal with its reasons and history. A holding sold down to zero
moves to closed_holdings/.

Signals are rules on stored data (no model calls); the analyst's own add/trim/exit notes are shown as context:
  EXIT   a hard red flag opened since buying, the red team rejected it, score under 50 or down 10+ since buying,
         or the price above the base-case 3-year value (upside under 1.0x)
  TRIM   upside under 1.2x, the position over 1.5x its tier's maximum size, or the business now mature or at a
         cyclical peak
  REVIEW the latest full analysis is over 90 days old, or the score is missing: the analyst is asked to redo it
  ADD    thesis intact (score at least the buying score - 2, no new hard flag), upside 1.5x+, the position below
         its tier's maximum, and something good since buying (score up 3+, a better stage, a positive filing)
  HOLD   everything else
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

from .rules import SIZING
from .store import now_iso

SIGNALS = ("EXIT", "TRIM", "REVIEW", "ADD", "HOLD")  # most urgent first
ACT_ON = ("EXIT", "TRIM", "ADD", "REVIEW")
STALE_DAYS = 90
STAGE_RANK = {"turnaround": 1, "investing": 2, "inflecting": 3, "compounding": 3, "unclear": 2,
              "mature": 1, "cyclical_peak": 0}
LATE_STAGES = ("mature", "cyclical_peak")
MAX_PRICES = 400


def _num(v):
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _day(v) -> str:
    return str(v or now_iso())[:10]


def capital(store) -> float | None:
    """The money set aside for this strategy (Portfolio page). Position sizes are % of this; without it, % of
    the holdings' value."""
    return _num((store.get("control", "portfolio") or {}).get("capital"))


# ---------------------------------------------------------------- lots and totals

def totals(lots: list[dict]) -> dict:
    """Average-cost totals from the lots in date order: a sell takes quantity out at the average cost."""
    qty = cost = realised = 0.0
    first = None
    for lot in sorted(lots, key=lambda x: (x.get("date") or "", x.get("at") or "")):
        q, p = float(lot.get("qty") or 0), float(lot.get("price") or 0)
        if lot.get("side") == "sell":
            q = min(q, qty)
            avg = cost / qty if qty else 0.0
            realised += (p - avg) * q
            cost -= avg * q
            qty -= q
        else:
            first = first or lot.get("date")
            qty += q
            cost += q * p
    qty = round(qty, 6)
    return {"qty": qty, "avg_cost": round(cost / qty, 2) if qty else None, "invested": round(cost, 2),
            "realised": round(realised, 2), "first_bought": first}


def snapshot(store, sym: str, price=None) -> dict:
    """The thesis as it stands now: what the first buy is compared against later."""
    s = store.get("scores", sym) or {}
    memo = store.get("memos", sym) or {}
    rt = store.get("redteam", sym) or {}
    val = memo.get("valuation") or {}
    fund = store.get("fundamentals", sym) or {}
    price = price or fund.get("price") or val.get("current_price")
    hard = sorted(a["id"] for a in store.list("alerts", where=[("symbol", "==", sym)])
                  if a.get("severity") == "hard" and a.get("status") == "open")
    return {
        "at": now_iso(), "price": price, "score": s.get("score"), "tier": s.get("tier"), "depth": s.get("depth"),
        "families": s.get("families"), "unverified": s.get("unverified"), "evidence": s.get("evidence_confidence"),
        "score_v3": s.get("score_v3"), "stage": s.get("stage"), "model": s.get("model"),
        "base_multiple": s.get("base_multiple"),
        "values": {k: val.get(f"{k}_3y") for k in ("bear", "base", "bull")},
        "thesis": memo.get("one_sentence_thesis"), "case": memo.get("multibagger_case"),
        "drivers": memo.get("drivers") or [], "kill_criteria": memo.get("kill_criteria") or [],
        "key_risks": memo.get("key_risks") or [], "add_trim_exit": memo.get("add_trim_exit") or {},
        "bear_case": rt.get("bear_case"), "redteam_verdict": rt.get("verdict"),
        "hard_flags": hard, "facts": s.get("facts_count"), "docs": s.get("docs_count"), "analysed": s.get("analysed"),
    }


def record(store, sym: str, side: str, qty, price, when=None, note: str = "", by: str = "") -> dict:
    """Adds a buy or sell. The first buy freezes the thesis; a sell to zero closes the holding."""
    sym = sym.upper().strip()
    qty, price = _num(qty), _num(price)
    if side not in ("buy", "sell") or not qty or qty <= 0 or not price or price <= 0:
        raise ValueError("quantity and price must be positive numbers")
    when = _day(when)
    date.fromisoformat(when)
    h = store.get("holdings", sym) or {"symbol": sym}
    lots = list(h.get("lots") or [])
    if side == "sell" and qty > totals(lots)["qty"] + 1e-9:
        raise ValueError(f"you hold {totals(lots)['qty']:g} shares of {sym}")
    lots.append({"id": uuid.uuid4().hex[:8], "side": side, "qty": qty, "price": price, "date": when,
                 "note": (note or "")[:300], "by": by, "at": now_iso()})
    h["lots"] = lots
    if side == "buy":
        snap = snapshot(store, sym, price)
        if not h.get("thesis"):
            h["thesis"] = {**snap, "bought": when, "buy_price": price}
            s = store.get("scores", sym) or {}
            h.setdefault("name", s.get("name") or (store.get("fundamentals", sym) or {}).get("name"))
            h.setdefault("tier", s.get("tier"))
        else:
            h["thesis_updates"] = (list(h.get("thesis_updates") or []) + [{**snap, "bought": when, "buy_price": price}])[-20:]
    return _save(store, sym, h)


def delete_lot(store, sym: str, lot_id: str) -> dict:
    h = store.get("holdings", sym) or {}
    h["lots"] = [x for x in h.get("lots") or [] if x.get("id") != lot_id]
    return _save(store, sym, h)


def _save(store, sym: str, h: dict) -> dict:
    t = totals(h.get("lots") or [])
    h.update(t)
    h.setdefault("since", now_iso())
    sold = any(x.get("side") == "sell" for x in h.get("lots") or [])
    if sold and t["qty"] <= 0:  # sold out: keep the record, free the slot
        stamp = now_iso()
        store.set("closed_holdings", f"{sym}-{stamp[:10]}", {**h, "closed": stamp})
        store.delete("holdings", sym)
        return {**h, "closed": stamp}
    store.set("holdings", sym, h)
    return h


# ---------------------------------------------------------------- returns

def xirr(flows: list[tuple[str, float]]) -> float | None:
    """Annualised return of dated cash flows (money paid negative), by bisection. None when it can't be told."""
    flows = [(date.fromisoformat(d[:10]), a) for d, a in flows if a]
    if len(flows) < 2 or not any(a < 0 for _, a in flows) or not any(a > 0 for _, a in flows):
        return None
    t0 = min(d for d, _ in flows)
    if max(d for d, _ in flows) - t0 < timedelta(days=30):
        return None  # under a month: an annualised figure would mislead

    def npv(r):
        return sum(a / (1 + r) ** ((d - t0).days / 365.0) for d, a in flows)
    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return round(mid * 100, 1)


def _flows(h: dict, price) -> list[tuple[str, float]]:
    out = [(x["date"], (-1 if x.get("side") != "sell" else 1) * float(x["qty"]) * float(x["price"]))
           for x in h.get("lots") or []]
    if price and h.get("qty"):
        out.append((now_iso()[:10], float(h["qty"]) * float(price)))
    return out


# ---------------------------------------------------------------- signals

def _days(iso) -> float | None:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(iso))).total_seconds() / 86400
    except (TypeError, ValueError):
        return None


def evaluate(h: dict, s: dict, memo: dict, rt: dict, alerts: list, triggers: list, price, weight=None) -> dict:
    """The signal for one holding and 2-4 plain reasons with the numbers behind them."""
    th = h.get("thesis") or {}
    bought = th.get("bought") or (h.get("since") or "")[:10]
    score, score0 = _num(s.get("score")), _num(th.get("score"))
    tier = s.get("tier")
    stage, stage0 = s.get("stage"), th.get("stage")
    val = memo.get("valuation") or {}
    base = _num(val.get("base_3y"))
    if base and price:
        upside = round(base / float(price), 2)
    elif s.get("base_multiple") is not None and s.get("price_at_analysis") and price:
        upside = round(float(s["base_multiple"]) * float(s["price_at_analysis"]) / float(price), 2)
    else:
        upside = _num(s.get("base_multiple"))
    new_hard = [a for a in alerts if a.get("severity") == "hard" and a.get("status") == "open"
                and a["id"] not in (th.get("hard_flags") or []) and (a.get("created") or "")[:10] >= bought]
    new_soft = [a for a in alerts if a.get("severity") == "soft" and a.get("status") == "open"
                and (a.get("created") or "")[:10] >= bought]
    good_news = [t for t in triggers if (t.get("date") or t.get("created") or "")[:10] >= bought]
    rt_after = rt.get("verdict") == "reject" and (rt.get("written") or "")[:10] >= bought
    max_pct = SIZING.get(tier, SIZING.get(th.get("tier"), (None, None)))[1]
    delta = round(score - score0, 1) if score is not None and score0 is not None else None

    def sc():
        return f"score {score0:g} → {score:g}" if delta is not None else (f"score {score:g}" if score is not None else "no score")
    exit_, trim, review, add_ok, add_why = [], [], [], [], []
    for a in new_hard[:2]:
        exit_.append(f"new hard red flag since buying: {str(a.get('rule') or '').replace('_', ' ')}"
                     + (f" ({a.get('detail')})" if a.get("detail") else "") + f", {str(a.get('created'))[:10]}")
    if rt_after:
        exit_.append(f"the red team rejected the thesis on {str(rt.get('written'))[:10]}")
    if score is not None and score < 50:
        exit_.append(f"{sc()}: conviction below 50")
    elif delta is not None and delta <= -10:
        exit_.append(f"{sc()}: down {abs(delta):g} since buying")
    if upside is not None and upside < 1.0:
        exit_.append(f"base case {upside}x: the price is above the 3-year base-case value")
    if upside is not None and 1.0 <= upside < 1.2:
        trim.append(f"base case only {upside}x: the price has run ahead of value")
    if weight is not None and max_pct and weight > 1.5 * max_pct:
        trim.append(f"position {weight:.1f}% of the portfolio, over 1.5x the tier {tier} maximum of {max_pct:g}%")
    if stage in LATE_STAGES and stage != stage0:
        trim.append(f"stage now {stage.replace('_', ' ')} (was {str(stage0 or 'unknown').replace('_', ' ')} when bought)")
    age = _days(s.get("analysed"))
    if not s or score is None:
        review.append("no current score: the analyst is asked to analyse it")
    elif s.get("depth") == "triage":
        review.append("only a quick triage on file: the analyst is asked for a full memo")
    elif age is not None and age > STALE_DAYS:
        review.append(f"the latest full analysis is {age:.0f} days old: the analyst is asked to redo it")
    # ADD: thesis intact, cheap enough, room to grow, and something good happened
    intact = score is not None and (score0 is None or score >= score0 - 2) and not new_hard and not rt_after
    if intact and upside is not None and upside >= 1.5 and (weight is None or not max_pct or weight < max_pct):
        if delta is not None and delta >= 3:
            add_why.append(f"{sc()}: thesis stronger")
        if stage0 and stage and STAGE_RANK.get(stage, 2) > STAGE_RANK.get(stage0, 2):
            add_why.append(f"stage moved up: {stage0.replace('_', ' ')} → {stage.replace('_', ' ')}")
        if good_news:
            t = good_news[-1]
            add_why.append(f"positive filing since buying: {(t.get('subject') or t.get('rule') or '')[:90]} "
                           f"({str(t.get('date') or '')[:10]})")
        if add_why:
            add_ok = [*add_why[:2], f"base case {upside}x upside" + (f"; position {weight:.1f}% vs tier {tier} maximum "
                                                                     f"{max_pct:g}%" if weight is not None and max_pct else "")]
    if exit_:
        sig, reasons = "EXIT", exit_
    elif trim:
        sig, reasons = "TRIM", trim
    elif review:
        sig, reasons = "REVIEW", review
    elif add_ok:
        sig, reasons = "ADD", add_ok
    else:
        sig = "HOLD"
        reasons = [f"thesis intact: {sc()}" if intact else f"{sc()}: watch it"]
        if upside is not None:
            reasons.append(f"base case {upside}x" + (" (add only above 1.5x)" if upside < 1.5 else ""))
        if not add_why and intact and upside is not None and upside >= 1.5:
            reasons.append("no new positive development since buying, so no add yet")
    if new_soft and sig in ("HOLD", "ADD"):
        reasons.append(f"{len(new_soft)} soft red flag{'s' if len(new_soft) != 1 else ''} since buying")
    if stage and stage0 and stage != stage0 and not any("stage" in r for r in reasons):
        reasons.append(f"stage {stage0.replace('_', ' ')} → {stage.replace('_', ' ')}")
    return {"signal": sig, "reasons": reasons[:4], "upside": upside, "score": score, "score_at_buy": score0,
            "score_delta": delta, "stage": stage, "stage_at_buy": stage0, "tier": tier, "max_pct": max_pct,
            "new_hard": len(new_hard), "new_soft": len(new_soft), "good_news": len(good_news),
            "analyst_says": (memo.get("add_trim_exit") or {})}


def _quote(sym: str):
    from . import yahoo
    rec = yahoo.fetch(sym, 0, 1e12, retries=2, light=True) or {}
    return rec.get("price")


def refresh(store, fetch_prices: bool = False, log=None) -> dict:
    """Prices, totals and signals for every holding; records signal changes; asks the analyst to redo stale ones."""
    from . import requests
    hs = store.list("holdings")
    stamp = now_iso()
    prices = {}
    for h in hs:
        sym = h["id"]
        p = None
        if fetch_prices:
            try:
                p = _quote(sym)
            except Exception as exc:  # a missing quote keeps the last price
                if log:
                    log.warning("price %s: %s", sym, exc)
        p = p or (store.get("fundamentals", sym) or {}).get("price") or h.get("price")
        prices[sym] = _num(p)
    values = {h["id"]: (h.get("qty") or 0) * (prices[h["id"]] or h.get("avg_cost") or 0) for h in hs}
    cap = capital(store)
    base = cap or sum(values.values()) or None
    changed, asked = [], []
    for h in hs:
        sym, price = h["id"], prices[h["id"]]
        weight = round(100 * values[sym] / base, 2) if base and h.get("qty") else None
        s = store.get("scores", sym) or {}
        ev = evaluate(h, s, store.get("memos", sym) or {}, store.get("redteam", sym) or {},
                      store.list("alerts", where=[("symbol", "==", sym)]),
                      store.list("triggers", where=[("symbol", "==", sym)]), price,
                      weight if cap else None)  # size rules only against the capital set for the strategy
        patch = {"price": price, "price_at": stamp, "weight": weight, "eval": ev,
                 "value": round(values[sym], 2) if h.get("qty") else None,
                 "pnl": round(values[sym] - (h.get("invested") or 0), 2) if h.get("qty") and price else None,
                 "xirr": xirr(_flows(h, price)), "peak_price": max(x for x in (price, _num(h.get("peak_price"))) if x)
                 if price or h.get("peak_price") else None}
        if price and h.get("qty") and h.get("invested"):
            patch["pnl_pct"] = round(100 * (values[sym] / h["invested"] - 1), 1)
        if price and patch["peak_price"]:
            patch["drawdown_pct"] = round(100 * (price / patch["peak_price"] - 1), 1)
        pts = list(h.get("prices") or [])
        if price and (not pts or pts[-1][0] != stamp[:10]):
            pts.append([stamp[:10], price])
        elif price:
            pts[-1] = [stamp[:10], price]
        patch["prices"] = pts[-MAX_PRICES:]
        if ev["signal"] != h.get("signal") or ev["reasons"][:1] != (h.get("reasons") or [])[:1]:
            hist = list(h.get("signal_history") or []) + [{"at": stamp, "signal": ev["signal"], "reasons": ev["reasons"],
                                                            "price": price}]
            patch.update(signal_history=hist[-60:], signal_at=stamp)
            if ev["signal"] != h.get("signal"):
                changed.append(f"{sym} {h.get('signal') or 'new'} → {ev['signal']}")
        patch.update(signal=ev["signal"], reasons=ev["reasons"])
        if ev["signal"] == "REVIEW" and (_days(h.get("review_asked")) or 999) > 7:
            requests.add(store, "analyst", sym, "portfolio tracker")
            patch["review_asked"] = stamp
            asked.append(sym)
        store.set("holdings", sym, patch, merge=True)
    return {"holdings": len(hs), "signals_changed": changed, "analyst_asked": asked,
            "signals": {s: sum(1 for h in store.list("holdings") if h.get("signal") == s) for s in SIGNALS}}


def summary(hs: list[dict]) -> dict:
    """Totals for the Portfolio page."""
    inv = sum(h.get("invested") or 0 for h in hs if h.get("qty"))
    val = sum(h.get("value") or 0 for h in hs if h.get("qty"))
    real = sum(h.get("realised") or 0 for h in hs)
    flows = [f for h in hs for f in _flows(h, h.get("price"))]
    return {"invested": round(inv, 2), "value": round(val, 2), "pnl": round(val - inv, 2),
            "pnl_pct": round(100 * (val / inv - 1), 1) if inv else None, "realised": round(real, 2),
            "xirr": xirr(flows), "n": len(hs)}


def needs_you(hs: list[dict]) -> list[dict]:
    """Holdings whose signal asks for a decision and that the owner hasn't marked seen, plus approved ideas
    with no purchase recorded."""
    return [h for h in hs if (h.get("signal") in ACT_ON and (h.get("seen_at") or "") < (h.get("signal_at") or ""))
            or not h.get("lots")]
