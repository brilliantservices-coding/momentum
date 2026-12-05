"""Stop-loss GTTs in Zerodha for the Momentum book.

Each stock in the book should have one active GTT in Kite: SELL the book's quantity (or what
Zerodha holds, if less) when the price falls to the book's stop. `build` compares the book with
the GTTs Kite reports and suggests PLACE, UPDATE or OK per stock (and lists GTTs for stocks the
book no longer holds). `apply` sends the ones the owner confirmed through the relay.
"""
from __future__ import annotations

from . import kite
from .config import LIQUID
from .store import now_iso

GAP = 0.0025  # Kite rejects a trigger too close to the last price; keep the stop at least 0.25% below


def build(book: dict, prices: dict, holdings: list[dict], gtts: list[dict] | None) -> dict:
    kite_qty = {h["symbol"]: int(h.get("qty") or 0) for h in holdings or []}
    kite_last = {h["symbol"]: h.get("last") for h in holdings or []}
    by_sym: dict[str, list[dict]] = {}
    for g in gtts or []:
        if g.get("side") == "SELL":
            by_sym.setdefault(g["symbol"], []).append(g)
    rows = []
    for sym, p in sorted(book.get("positions", {}).items()):
        if sym == LIQUID or p.get("liquid"):
            continue
        stop, bq = round(float(p.get("stop") or 0), 2), int(p["qty"])
        kq = kite_qty.get(sym)
        qty = min(bq, kq) if kq is not None else bq
        last = kite_last.get(sym) or prices.get(sym) or p["entry"]
        existing = (by_sym.pop(sym, None) or [None])[0]
        r = {"symbol": sym, "book_qty": bq, "kite_qty": kq, "qty": qty, "stop": stop, "last": last,
             "gtt": existing, "gtt_id": (existing or {}).get("gtt_id")}
        if gtts is None:
            r["action"], r["note"] = "UNKNOWN", "GTTs not read yet: press Refresh from Zerodha"
        elif holdings and not kq:
            r["action"], r["note"] = "WAIT", "Zerodha does not hold it yet (order not filled?)"
        elif not stop:
            r["action"], r["note"] = "WAIT", "the book has no stop for it"
        elif last and stop >= last * (1 - GAP):
            r["action"], r["note"] = "SELL?", f"price {last} is at or under the stop {stop}: the exit rule says sell"
        elif not existing:
            r["action"], r["note"] = "PLACE", "no stop-loss GTT in Zerodha"
        elif abs(float(existing.get("trigger") or 0) - stop) > 0.01 or int(existing.get("qty") or 0) != qty:
            r["action"] = "UPDATE"
            r["note"] = f"Zerodha GTT is {existing.get('qty')} @ {existing.get('trigger')}; book wants {qty} @ {stop}"
        else:
            r["action"], r["note"] = "OK", f"GTT {existing.get('gtt_id')} matches the book"
        rows.append(r)
    orphans = [g for gs in by_sym.values() for g in gs]
    return {"rows": rows, "orphans": orphans, "read": gtts is not None,
            "todo": sum(r["action"] in ("PLACE", "UPDATE") for r in rows)}


def parse(form, data: dict) -> list[dict]:
    """Picks the rows ticked on the form (gtt_<SYM> / gttdel_<ID>), using the server's own numbers."""
    picked = []
    for r in data["rows"]:
        if form.get(f"gtt_{r['symbol']}") == "on" and r["action"] in ("PLACE", "UPDATE"):
            picked.append({"op": r["action"], "symbol": r["symbol"], "qty": r["qty"], "trigger": r["stop"],
                           "last_price": r["last"], "gtt_id": r["gtt_id"]})
    for g in data["orphans"]:
        if form.get(f"gttdel_{g['gtt_id']}") == "on":
            picked.append({"op": "DELETE", "symbol": g["symbol"], "qty": g.get("qty"), "trigger": g.get("trigger"),
                           "gtt_id": g["gtt_id"]})
    return picked


def apply(picked: list[dict], user: str, store) -> list[dict]:
    out = []
    for o in picked:
        rec = {**o, "at": now_iso(), "by": user}
        try:
            if o["op"] == "DELETE":
                res = kite.call("/gtt-delete", {"gtt_id": o["gtt_id"]})
            else:
                res = kite.call("/gtt", {k: o[k] for k in ("symbol", "qty", "trigger", "last_price", "gtt_id")})
            rec.update(status="OK", gtt_id=res.get("gtt_id"), price=res.get("price"))
        except kite.RelayError as exc:
            rec.update(status="FAILED", message=str(exc))
        store.set("mom_audit", f"{rec['at']}-gtt-{o['symbol']}", {"action": f"gtt_{o['op'].lower()}", **rec})
        out.append(rec)
    return out
