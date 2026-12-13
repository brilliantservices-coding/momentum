"""Match the Momentum book to Zerodha. The book only changes on sign-off or portal orders, so a
trade made by hand in Kite (or a sign-off whose order was never placed) leaves it out of step.
`mismatches` lists book positions whose quantity differs from Zerodha's; `apply` sets the
quantities the owner confirmed and moves the difference through the book's cash at the price
the owner confirmed, writing each correction to the trade journal."""
from __future__ import annotations

from datetime import date

from .book import get_book, save_book
from .config import BOOK, LIQUID
from .store import now_iso


def mismatches(book: dict, holdings: list[dict] | None) -> list[dict]:
    if holdings is None:
        return []
    kite = {str(h.get("symbol", "")).upper(): h for h in holdings}
    out = []
    for sym, p in sorted(book.get("positions", {}).items()):
        h = kite.get(sym) or {}
        kq = int(h.get("qty") or 0) + int(h.get("t1_qty") or 0)
        if kq == p["qty"]:
            continue
        never_bought = kq == 0 and sym == LIQUID
        price = p["entry"] if never_bought else (h.get("last") or p["entry"])
        out.append({"symbol": sym, "book_qty": p["qty"], "kite_qty": kq, "price": round(float(price), 2),
                    "cash_change": round((p["qty"] - kq) * float(price), 2),
                    "note": ("never bought in Zerodha: removed at its book price, so the money returns to cash"
                             if never_bought else
                             "sold outside the portal: enter your actual sale price" if kq < p["qty"] else
                             "Zerodha holds more than the book: the extra is added at this price")})
    return out


def apply(picked: list[dict], user: str, store) -> dict:
    book = get_book(store)
    pos, cash = dict(book.get("positions", {})), float(book["cash"])
    for o in picked:
        p = pos.get(o["symbol"])
        if not p:
            continue
        diff = int(o["kite_qty"]) - p["qty"]
        cash -= diff * o["price"]
        if o["kite_qty"] <= 0:
            pos.pop(o["symbol"])
        elif diff > 0:
            tot = p["qty"] + diff
            pos[o["symbol"]] = {**p, "qty": tot, "entry": round((p["entry"] * p["qty"] + o["price"] * diff) / tot, 2)}
        else:
            pos[o["symbol"]] = {**p, "qty": int(o["kite_qty"])}
        at = now_iso()
        store.set("mom_journal", f"sync-{at}-{o['symbol']}", {
            "at": at, "week": None, "type": "sync_sell" if diff < 0 else "sync_buy", "symbol": o["symbol"],
            "qty": abs(diff), "price": o["price"], "entry": p["entry"], "by": user, "book": BOOK,
            "pnl": round(-diff * (o["price"] - p["entry"]), 2) if diff < 0 else None,
            "reasons": ["matched the book to Zerodha from the Reconcile page", o.get("note", "")],
            "date": date.today().isoformat()})
    book.update(positions=pos, cash=round(cash, 2))
    save_book(store, book)
    store.set("mom_audit", f"{now_iso()}-booksync", {"at": now_iso(), "user": user, "action": "book_sync",
                                                    "symbols": [o["symbol"] for o in picked]})
    return {"n": len(picked), "cash": round(cash, 2)}


def parse(form, rows: list[dict]) -> list[dict]:
    """Rows ticked as sync_<SYM>, with the owner's price from syncprice_<SYM> (else the suggested one)."""
    out = []
    for r in rows:
        if form.get(f"sync_{r['symbol']}") != "on":
            continue
        try:
            price = float(str(form.get(f"syncprice_{r['symbol']}", "")).replace(",", "") or r["price"])
        except ValueError:
            price = r["price"]
        if price > 0:
            out.append({**r, "price": round(price, 2), "cash_change": round((r["book_qty"] - r["kite_qty"]) * price, 2)})
    return out
