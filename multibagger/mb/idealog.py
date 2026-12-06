"""Idea log: the date, price, tier and score when a stock first becomes an idea (tier A-C after a full analysis)
and when it stops being one, kept in `idea_log/` for a future track record. Rows are never rewritten: each spell
as an idea is one document `{symbol}-{date it became an idea}`, closed with `dropped`/`drop_price` when it ends.
"""
from __future__ import annotations

from .store import now_iso

IDEA_TIERS = ("A", "B", "C")


def is_idea(s: dict | None) -> bool:
    return bool(s) and s.get("tier") in IDEA_TIERS and s.get("depth") != "triage"


def _price(store, sym: str):
    f = store.get("fundamentals", sym) or {}
    if f.get("price") is not None:
        return f.get("price")
    val = (store.get("memos", sym) or {}).get("valuation") or {}
    return val.get("current_price")


def update(store, scores: dict | None = None) -> dict:
    scores = scores if scores is not None else {s["id"]: s for s in store.list("scores")}
    open_rows = {r.get("symbol"): r for r in store.list("idea_log") if not r.get("dropped")}
    stamp = now_iso()
    opened = closed = 0
    for sym, s in scores.items():
        if is_idea(s) and sym not in open_rows:
            store.set("idea_log", f"{sym}-{stamp[:10]}", {
                "symbol": sym, "name": s.get("name"), "since": stamp, "price": _price(store, sym),
                "tier": s.get("tier"), "score": s.get("score"), "base_multiple": s.get("base_multiple"),
                "evidence": s.get("evidence_confidence")})
            opened += 1
    for sym, row in open_rows.items():
        s = scores.get(sym)
        if not is_idea(s):
            store.set("idea_log", row["id"], {"dropped": stamp, "drop_price": _price(store, sym),
                                              "drop_tier": (s or {}).get("tier"), "drop_score": (s or {}).get("score")},
                      merge=True)
            closed += 1
    return {"ideas_opened": opened, "ideas_closed": closed}
