"""Portfolio agent: turns scores into order tickets for human approval (`proposals/`). No LLM, no orders.

Entry: tier A-C, red-teamed if tier A/B, no open hard flag, a base-case 3-year value of at least 1.5x today's
price (an unknown base case doesn't block), not already held or proposed.
Exit: held and (score below 50 or an open hard flag). Sizes follow the tier table (starter % of
portfolio at cost); holdings count is capped at 25 names.

Pending buy tickets are kept in step with the latest score: one that no longer qualifies is withdrawn, and one
whose score or tier moved is updated in place. It also keeps the idea log (mb/idealog.py).
"""
from __future__ import annotations

from .. import idealog
from ..rules import SIZING
from ..store import now_iso

MAX_NAMES = 25
MIN_BASE_MULTIPLE = 1.5


def entry_block(s: dict, hard: set, held: dict) -> str | None:
    """Why a scored stock gets no buy ticket, or None when it qualifies."""
    sym, tier = s["id"], s.get("tier")
    if sym in held:
        return "already held"
    if tier not in SIZING or s.get("depth") == "triage":
        return f"tier {tier or 'none'}: no ticket below tier C"
    if sym in hard:
        return "open hard red flag"
    if s.get("redteam_needed"):
        return "waiting for the red team"
    bm = s.get("base_multiple")
    if bm is not None and bm < MIN_BASE_MULTIPLE:
        return f"base case {bm}x is below {MIN_BASE_MULTIPLE}x: the price already reflects the case"
    return None


def _reason(tier: str, score, bm) -> str:
    starter, cap = SIZING[tier]
    return (f"Tier {tier} at {score}" + (f", base case {bm}x in 3 years" if bm is not None else ", no base-case value yet")
            + f": starter {starter}% of portfolio at cost, build to {cap}% only as drivers are confirmed. Buy in 2-4 "
            "tranches over 2-6 weeks if illiquid; avoid within 2 days of a 20%+ move.")


def run(store, log) -> dict:
    held = {h["id"]: h for h in store.list("holdings")}
    scores = {s["id"]: s for s in store.list("scores")}
    # one equality filter only: severity + status!= would need a composite Firestore index
    hard = {a.get("symbol") for a in store.list("alerts", where=[("severity", "==", "hard")])
            if a.get("status") != "dismissed"}
    stamp = now_iso()

    # 1. Keep pending buy tickets in step with the latest scores: one per stock, withdrawn when it stops qualifying.
    pending_all = sorted(store.list("proposals", where=[("status", "==", "pending")]),
                         key=lambda p: p.get("created") or "", reverse=True)
    pending, withdrawn, refreshed = {}, 0, 0
    for p in pending_all:
        sym = p.get("symbol")
        if p.get("action") != "buy starter":
            pending.setdefault(sym, p)
            continue
        s = scores.get(sym)
        why = "a newer ticket for the same stock" if sym in pending else (
            "no score any more" if not s else entry_block(s, hard, held))
        if why:
            store.set("proposals", p["id"], {"status": "withdrawn", "withdrawn": stamp, "withdrawn_why": why}, merge=True)
            withdrawn += 1
            continue
        pending[sym] = p
        if (s.get("score"), s.get("tier"), s.get("base_multiple")) != (p.get("score"), p.get("tier"), p.get("base_multiple")):
            starter, cap = SIZING[s["tier"]]
            store.set("proposals", p["id"], {"score": s.get("score"), "tier": s["tier"], "base_multiple": s.get("base_multiple"),
                                             "size_pct": starter, "max_pct": cap, "refreshed": stamp,
                                             "reason": _reason(s["tier"], s.get("score"), s.get("base_multiple"))},
                      merge=True)
            refreshed += 1

    # 2. New tickets.
    new = {}
    for s in sorted(scores.values(), key=lambda s: -(s.get("score") or 0)):
        sym, tier, score = s["id"], s.get("tier"), s.get("score") or 0
        if sym in pending:
            continue
        if sym in held:
            if score < 50 or sym in hard:
                why = "open hard red flag: exit fully" if sym in hard else f"conviction {score} below 50: exit in stages"
                new[f"{sym}-exit-{stamp[:10]}"] = {"symbol": sym, "action": "exit", "tier": tier, "score": score,
                                                   "size_pct": held[sym].get("size_pct"), "reason": why}
            continue
        if entry_block(s, hard, held):
            continue
        if len(held) + sum(1 for p in pending.values() if p.get("action") == "buy starter") \
                + sum(1 for p in new.values() if p["action"] == "buy starter") >= MAX_NAMES:
            break
        starter, cap = SIZING[tier]
        new[f"{sym}-buy-{stamp[:10]}"] = {
            "symbol": sym, "action": "buy starter", "tier": tier, "score": score, "size_pct": starter,
            "max_pct": cap, "base_multiple": s.get("base_multiple"), "reason": _reason(tier, score, s.get("base_multiple")),
            "memo_link": f"/stock/{sym}", "redteam_link": f"/stock/{sym}#redteam"}
    store.set_many("proposals", {k: {**v, "status": "pending", "created": stamp} for k, v in new.items()})

    log_out = idealog.update(store, scores=scores)
    log.info("proposals: %d new, %d withdrawn, %d refreshed; idea log %s", len(new), withdrawn, refreshed, log_out)
    return {"new_proposals": len(new), "withdrawn": withdrawn, "refreshed": refreshed, "held": len(held), **log_out}
