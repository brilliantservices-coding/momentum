"""Part 2 of the strategy: the on-demand rebalance of the Zerodha account.

It starts from what Zerodha holds and the cash available (read on the Reconcile page) and the
latest Friday ranking (mom/plan.py), and gives every holding one decision with a quantity:

  SELL    an exit rule fired (stage 3/4, RS breakdown, weekly RSI, rank below the exit line,
          exclusion list), or the regime's limit on stocks needs room (weakest rank first)
  TRIM    above the per-stock cap, or a partial sale to get under the regime limit
  ADD     top-ranked and below its target weight, and there is money for it
  HOLD    no exit rule fired and nothing to add
  REVIEW  the ranking cannot judge it (outside the Nifty 500 or no price data)

Then new BUYs from the target list with a valid entry this week, in rank order, within the money
left, the regime limit, the sector cap and the position count. Whatever is left is parked in
LIQUIDBEES (or LIQUIDBEES is sold to pay for buys). Stocks on the keep-out list are never touched
and do not count. Nothing here places orders: the owner ticks rows and confirms on the next page.
"""
from __future__ import annotations

import math

from .config import LIQUID
from .plan import exit_check
from .strategy import _excluded

ORDER = {"SELL": 0, "TRIM": 1, "BUY": 2, "ADD": 3, "REVIEW": 4, "HOLD": 5}


def keep_out(cfg: dict) -> set[str]:
    return {s.strip().upper() for s in str(cfg.get("keep_out", "")).replace(";", ",").split(",") if s.strip()}


def _tick(x: float) -> float:
    return round(round(float(x) * 20) / 20, 2)


def build(holdings: list[dict], cash: float | None, week: dict | None, screen: dict | None, cfg: dict) -> dict:
    week, screen = week or {}, screen or {}
    t = week.get("targets")
    if not t:
        return {"ready": False, "why": "The latest weekly run has no target portfolio yet. Run the weekly ranking "
                                       "first (Overview → Run the weekly ranking now)."}
    regime = (week.get("regime") or {}).get("regime", "amber")
    srows = {r["s"]: r for r in screen.get("rows", [])}
    tg = {r["symbol"]: r for r in t["rows"]}
    excl, outside = _excluded(cfg), keep_out(cfg)
    cap_pct, drift = float(cfg["position_cap_pct"]), float(cfg.get("rebalance_drift_pct", 25.0)) / 100

    kite: dict[str, dict] = {}
    for h in holdings or []:
        sym = str(h.get("symbol") or "").upper()
        qty = int(h.get("qty") or 0) + int(h.get("t1_qty") or 0)
        if sym and qty > 0:
            last = h.get("last") or (srows.get(sym) or {}).get("close")
            kite[sym] = {"qty": qty, "avg": h.get("avg"), "last": float(last) if last else None}
    liq = kite.pop(LIQUID, None) if LIQUID not in outside else None
    liq_qty = (liq or {}).get("qty", 0)
    liq_price = (liq or {}).get("last") or week.get("liquid_price") or (week.get("liquid") or {}).get("price")
    not_managed = [{"symbol": s, **k} for s, k in sorted(kite.items()) if s in outside]
    managed = {s: k for s, k in kite.items() if s not in outside}
    cash = float(cash or 0)
    value = sum(k["qty"] * (k["last"] or 0) for k in managed.values()) + cash + liq_qty * float(liq_price or 0)
    if value <= 0:
        return {"ready": False, "why": "No money to manage: Zerodha shows no holdings (outside the keep-out list) "
                                       "and no cash. Press Refresh from Zerodha first."}

    rows, sectors = [], {}
    for sym, k in managed.items():
        sr, tr = srows.get(sym), tg.get(sym)
        last = k["last"]
        val = k["qty"] * (last or 0)
        r = {"symbol": sym, "held": k["qty"], "avg": round(float(k["avg"]), 2) if k["avg"] else None, "last": last,
             "value": val, "weight": 100 * val / value, "target": None, "rank": (sr or {}).get("rank"),
             "sector": (sr or {}).get("sec"), "qty": 0, "reasons": [], "stop": (tr or {}).get("stop")}
        r["pnl_pct"] = round(100 * (last / r["avg"] - 1), 1) if last and r["avg"] else None
        why = exit_check((sr or {}).get("x"), cfg, sym)
        if sym in excl:
            r.update(action="SELL", qty=k["qty"], reasons=["on your exclusion list"])
        elif not sr or not last:
            r.update(action="REVIEW", reasons=["outside the Nifty 500 or no price data, so the ranking cannot judge it; "
                                               "add it to the keep-out list in Settings if it is not part of this strategy"])
        elif why is None:
            r.update(action="REVIEW", reasons=["exit checks need a newer weekly run"])
        elif why:
            r.update(action="SELL", qty=k["qty"], reasons=why)
        else:
            r["action"] = "HOLD"
            r["target"] = (tr or {}).get("weight_pct")
            if r["weight"] > cap_pct * (1 + drift):
                q = math.ceil((val - cap_pct / 100 * value) / last)
                r.update(action="TRIM", qty=min(q, k["qty"]),
                         reasons=[f"{r['weight']:.1f}% of the portfolio, above the {cap_pct:g}% per-stock cap"])
            elif r["rank"]:
                r["reasons"] = [f"rank {r['rank']}, no exit rule triggered"]
            else:
                fail = _first_fail(sr, screen.get("factors", []))
                r["reasons"] = [f"no exit rule triggered; fails “{fail}”, so no adds" if fail else "no exit rule triggered"]
        if r["action"] != "SELL" and r["sector"]:
            sectors[r["sector"]] = sectors.get(r["sector"], 0) + val - r["qty"] * (last or 0)
        rows.append(r)

    def after(r):  # value still held after this row's sale
        return (r["held"] - (r["qty"] if r["action"] in ("SELL", "TRIM") else 0)) * (r["last"] or 0)

    # The regime's limit on stocks: sell the weakest ranks first (unranked count as weakest)
    cap_val = float(t["exposure_cap"]) * value
    invested = sum(after(r) for r in rows)
    if invested > cap_val * 1.02:
        for r in sorted([r for r in rows if r["action"] in ("HOLD", "TRIM")], key=lambda r: -(r["rank"] or 9999)):
            excess = invested - cap_val
            if excess <= 0.02 * cap_val:
                break
            keep_val = after(r)
            q = r["held"] if keep_val <= excess * 1.2 else r["qty"] + math.ceil(excess / r["last"])
            q = min(q, r["held"])
            invested -= (q - r["qty"]) * r["last"]
            sectors[r["sector"]] = sectors.get(r["sector"], 0) - (q - r["qty"]) * r["last"]
            note = f"{regime.capitalize()} regime keeps stocks to {100 * t['exposure_cap']:.0f}% of the portfolio; weakest rank goes first"
            r.update(action="SELL" if q >= r["held"] else "TRIM", qty=q, reasons=[note] + r["reasons"])

    proceeds = sum(r["qty"] * r["last"] for r in rows if r["action"] in ("SELL", "TRIM"))
    buffer = float(cfg.get("cash_buffer_pct", 1.0)) / 100 * value
    budget = cash + proceeds + liq_qty * float(liq_price or 0) - buffer
    room = cap_val - invested
    sector_cap = float(cfg["sector_cap_pct"]) / 100 * value

    def affordable(price, want, sector):
        amount = min(want, budget, room, sector_cap - sectors.get(sector, 0) if sector else want)
        return max(0, int(amount // price)), min(
            [("money available", budget), ("regime limit", room)]
            + ([("sector cap", sector_cap - sectors.get(sector, 0))] if sector else []), key=lambda x: x[1])[0]

    # Top up held stocks that are top-ranked and below their target weight
    for r in sorted([r for r in rows if r["action"] == "HOLD" and r["rank"]], key=lambda r: r["rank"]):
        tr = tg.get(r["symbol"])
        if not tr or tr["rank"] > t["top_n"] or not t["buys"] or not r["target"]:
            continue
        want = r["target"] / 100 * value - r["value"]
        if want <= drift * r["target"] / 100 * value:
            continue
        q, bound = affordable(r["last"], want, r["sector"])
        if q < 1:
            r["reasons"].append(f"below its {r['target']:g}% target, but no room ({bound})")
            continue
        r.update(action="ADD", qty=q, reasons=[f"{r['weight']:.1f}% of the portfolio vs a {r['target']:g}% target; "
                                               f"rank {r['rank']}" + ("" if q * r["last"] >= want * 0.98 else f", limited by {bound}")])
        budget -= q * r["last"]
        room -= q * r["last"]
        sectors[r["sector"]] = sectors.get(r["sector"], 0) + q * r["last"]

    # New buys from this week's target list
    buys, skipped = [], []
    slots = int(cfg["max_positions"]) - sum(1 for r in rows if r["action"] != "SELL")
    for tr in t["rows"]:
        sym = tr["symbol"]
        if tr["status"] != "buy" or sym in kite or sym in excl:
            continue
        price = float(tr["close"])
        if slots <= 0:
            skipped.append({**tr, "why": f"no free slot ({cfg['max_positions']} positions)"})
            continue
        q, bound = affordable(price, tr["weight_pct"] / 100 * value, tr["sector"])
        if q < 1:
            skipped.append({**tr, "why": f"no room: {bound}"})
            continue
        cost = q * price
        reasons = [tr["note"], f"rank {tr['rank']}, target {tr['weight_pct']:g}% of the portfolio, stop {tr['stop']} "
                               f"({tr['stop_pct']:g}% below)"]
        if cost < tr["weight_pct"] / 100 * value * 0.98:
            reasons.append(f"size limited by {bound}")
        if t["size_mult"] < 1:
            reasons.append("Amber regime: half size")
        buys.append({"symbol": sym, "action": "BUY", "held": 0, "qty": q, "last": price, "value": 0.0, "weight": 0.0,
                     "target": tr["weight_pct"], "rank": tr["rank"], "sector": tr["sector"], "stop": tr["stop"],
                     "reasons": reasons, "avg": None, "pnl_pct": None})
        budget -= cost
        room -= cost
        slots -= 1
        sectors[tr["sector"]] = sectors.get(tr["sector"], 0) + cost

    # LIQUIDBEES: park what is left, or sell units to pay for the buys
    liquid = None
    if liq_price:
        lp = float(liq_price)
        if int(cfg.get("park_in_liquid", 1)):
            target_units = int(max(0.0, budget) // lp)
        else:
            target_units = min(liq_qty, int(max(0.0, budget) // lp))
        diff = target_units - liq_qty
        liquid = {"symbol": LIQUID, "held": liq_qty, "last": lp, "value": liq_qty * lp, "weight": 100 * liq_qty * lp / value,
                  "target": None, "rank": None, "sector": "Liquid fund", "stop": None, "avg": (liq or {}).get("avg"),
                  "pnl_pct": None, "qty": abs(diff),
                  "action": "BUY" if diff > 0 and not liq_qty else "ADD" if diff > 0 else "TRIM" if diff < 0 and target_units
                            else "SELL" if diff < 0 else "HOLD"}
        if diff > 0:
            liquid["reasons"] = [f"park ₹{diff * lp:,.0f} of idle cash in {LIQUIDBEES_NAME}"]
        elif diff < 0:
            liquid["reasons"] = [f"sell {-diff} units to pay for the buys"]
        else:
            liquid["reasons"] = ["no change"]
        if liquid["action"] != "HOLD" or liq_qty:
            rows.append(liquid)
    elif budget > 0 and int(cfg.get("park_in_liquid", 1)):
        skipped.append({"symbol": LIQUID, "why": "no LIQUIDBEES price yet, so idle cash is not parked"})

    rows.extend(buys)
    for r in rows:
        r["side"] = "SELL" if r["action"] in ("SELL", "TRIM") else "BUY"
        r["price"] = _tick(r["last"]) if r.get("last") else None
        r["after_pct"] = round(100 * (r["held"] + (r["qty"] if r["side"] == "BUY" and r["action"] != "HOLD" else -r["qty"]
                                                   if r["action"] in ("SELL", "TRIM") else 0)) * (r["last"] or 0) / value, 1)
    rows.sort(key=lambda r: (ORDER[r["action"]], r["symbol"] == LIQUID, r["rank"] or 9999, r["symbol"]))
    stocks_after = sum(r["after_pct"] for r in rows if r["symbol"] != LIQUID)
    spent = sum(r["qty"] * r["last"] for r in rows if r["side"] == "BUY" and r["action"] != "HOLD")
    got = sum(r["qty"] * r["last"] for r in rows if r["side"] == "SELL")
    waiting = [x for x in t["rows"] if x["status"] == "wait" and x["symbol"] not in kite]
    return {"ready": True, "rows": rows, "skipped": skipped, "waiting": waiting, "not_managed": not_managed,
            "value": value, "cash": cash, "cash_after": cash + got - spent, "buffer": buffer,
            "stocks_after_pct": round(stocks_after, 1), "cap_pct": round(100 * t["exposure_cap"], 0),
            "regime": regime, "top_n": t["top_n"], "week": week.get("week"),
            "counts": {a: sum(1 for r in rows if r["action"] == a) for a in ORDER}}


LIQUIDBEES_NAME = f"{LIQUID} (liquid fund ETF)"


def _first_fail(row: dict, factors: list[dict]) -> str | None:
    for i, ch in enumerate(row.get("f", "")):
        if ch == "0" and i < len(factors):
            return factors[i]["label"]
    return None
