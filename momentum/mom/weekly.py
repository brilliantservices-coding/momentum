"""The weekly job: `python -m mom.weekly [--force]`. Cloud Scheduler runs it on Friday evening.

It downloads prices, computes the signals and the ranking, and writes the target portfolio to
`mom_weeks/{week}` with status "ranked". It never looks at or changes your holdings: the
Rebalance page compares the target with Zerodha on demand.
"""
from __future__ import annotations

import logging
import os
import sys
import time
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone

from . import data as mdata
from . import plan, signals, strategy
from .book import get_book, get_cfg, save_book
from .config import DEFAULTS, LIQUID
from .store import get_store, now_iso

log = logging.getLogger("mom.weekly")


def week_id(d: date) -> str:
    """Week ending Friday, e.g. 2026-11-06 (a Saturday run reviews the week that just closed)."""
    return (d - timedelta(days=(d.weekday() - 4) % 7)).isoformat()


def quality_rules(cfg: dict) -> list[tuple]:
    """(key in fundamentals, label, threshold as shown, test, applies to financials). Thresholds
    come from Settings, so they can be loosened or tightened without a deploy."""
    c = {**DEFAULTS, **(cfg or {})}
    rules = [("mcap", "market cap ₹ cr", f"> {c['q_min_mcap_cr']:,.0f}", lambda v: v > c["q_min_mcap_cr"], True),
             ("sales_cagr_3y", "3y sales growth %", f"> {c['q_min_sales_cagr']:g}", lambda v: v > c["q_min_sales_cagr"], True),
             ("profit_cagr_3y", "3y profit growth %", f"> {c['q_min_profit_cagr']:g}", lambda v: v > c["q_min_profit_cagr"], True),
             ("pledge", "promoter pledge %", f"< {c['q_max_pledge']:g}", lambda v: v < c["q_max_pledge"], True),
             ("roce", "ROCE %", f"> {c['q_min_roce']:g}", lambda v: v > c["q_min_roce"], False),
             ("debt_to_equity", "debt/equity", f"< {c['q_max_de']:g}", lambda v: v < c["q_max_de"], False)]
    if int(c["q_cfo_positive"]):
        rules.append(("cfo_3y", "3y operating cash flow", "> 0", lambda v: v > 0, True))
    return rules


def quality_from_fundamentals(store, sectors: dict, cfg: dict | None = None) -> dict:
    """Optional Screener.in quality filter, using the fundamentals the multibagger portal already
    imported (shared Firestore). Stocks without a record are 'unknown' and not blocked."""
    out, rules = {}, quality_rules(cfg)
    for f in store.list("fundamentals"):
        sym = str(f.get("symbol") or f.get("id") or "").upper()
        fin = "financ" in sectors.get(sym, {}).get("industry", "").lower()
        failed = [f"{label} {f[k]:g} (needs {need})" for k, label, need, ok, for_fin in rules
                  if (for_fin or not fin) and isinstance(f.get(k), (int, float)) and not ok(f[k])]
        out[sym] = {"passed": not failed, "failed": failed}
    return out


def build(px: dict, sectors: dict, store, today: date) -> dict:
    cfg = get_cfg(store)
    book = get_book(store)
    prev = (store.list("mom_weeks", order_by="week", limit=1) or [None])[0]
    reg = signals.regime(px, prev.get("regime", {}).get("regime") if prev else None)
    m = signals.metrics(px)
    quality = quality_from_fundamentals(store, sectors, cfg)
    m = strategy.rank_universe(m, cfg, quality or None, sectors)
    t = plan.targets(m, reg, cfg)
    top = t["top_n"]
    funnel = strategy.funnel(m) + [
        {"step": f"Top {top} by momentum score" + (" (Red regime: no new buys)" if not t["buys"] else
                                                   " (Amber regime)" if reg["regime"] == "amber" else ""),
         "left": int(min(top, m["rank"].notna().sum()))},
        {"step": "Valid entry this week (breakout or pullback)", "left": sum(r["status"] == "buy" for r in t["rows"])},
        {"step": "In the model allocation", "left": len(t["allocation"])},
    ]
    setups = {r["symbol"]: (f"buy: {r['setup']}" if r["status"] == "buy" else f"watch: {r['note']}")
              for r in t["rows"] if r["rank"] <= top}
    counts = {"universe": int(len(m)), "passing": int(m["passes"].sum()),
              "template": int(m["template"].fillna(False).sum())}
    ranked = m[m["rank"].notna()].sort_values("rank")
    proposal = {
        "plan": "targets", "targets": t, "regime": reg, "funnel": funnel, "counts": counts, "changes": [],
        "screen": strategy.screen_rows(m, setups),
        "factors": [{"key": k, "label": l} for k, l in m.attrs["factors"]],
        "ranking": [{"rank": int(r["rank"]), "symbol": s, "score": strategy._f(r["score"]),
                     "close": strategy._f(r["close"]), "sector": r["sector"], "rs55": strategy._f(100 * r["rs55"], 1),
                     "rs123": strategy._f(100 * r["rs123"], 1), "rs_rating": int(r["rs_rating"]),
                     "rsi_w": int(round(r["rsi_w"]))} for s, r in ranked.head(cfg["exit_rank"]).iterrows()],
        "liquid_price": px.get("liquid_price"),
    }
    proposal["summary"] = plan.summarize(t, counts, funnel, strategy.regime_summary(reg))
    fmeta = store.get("control", "fundamentals") or {}
    proposal["quality_source"] = (f"{len(quality)} stocks from the Screener export uploaded {fmeta.get('imported', '')}"
                                  if quality else "none uploaded")
    proposal["fundamentals_imported"] = fmeta.get("imported") if quality else None
    return proposal, m, book


def run(force: bool = False, px: dict | None = None, sectors: dict | None = None, today: date | None = None) -> dict:
    store = get_store()
    today = today or datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    wid = week_id(today)
    run_id = os.getenv("CLOUD_RUN_EXECUTION") or f"weekly-{uuid.uuid4().hex[:8]}"
    lines: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda rec: lines.append(f"{rec.levelname} {rec.getMessage()}")
    for name in ("mom.weekly", "mom.data"):
        logging.getLogger(name).addHandler(handler)
        logging.getLogger(name).setLevel(logging.INFO)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)

    existing = store.get("mom_weeks", wid)
    if existing and existing.get("status") == "signed_off" and not force:
        log.info("week %s already signed off; nothing to do", wid)
        return {"status": "skipped", "week": wid}

    t0 = time.monotonic()
    store.set("mom_runs", run_id, {"status": "running", "started": now_iso(), "week": wid})
    universe_updated = now_iso()
    try:
        if sectors is None:
            try:
                sectors = mdata.nifty500_constituents()
                universe_updated = now_iso()
                store.set("mom_universe", "current", {"symbols": sectors, "updated": universe_updated})
            except Exception as exc:
                cached = store.get("mom_universe", "current")
                if not cached:
                    raise
                log.warning("using cached Nifty 500 list from %s: %s", cached.get("updated"), exc)
                sectors = cached["symbols"]
                universe_updated = cached.get("updated")
        log.info("universe: %d symbols", len(sectors))
        if px is None:
            px = mdata.prices(sorted(sectors) + [LIQUID])
        if LIQUID in px["close"].columns:  # the parking ETF is priced but never screened
            last = px["close"][LIQUID].dropna()
            px["liquid_price"] = float(last.iloc[-1]) if len(last) else None
            for k in ("close", "high", "low", "volume"):
                px[k] = px[k].drop(columns=[LIQUID])
        if not px.get("liquid_price"):
            log.warning("no %s price from Yahoo; the parking quantity uses an estimate", LIQUID)
        log.info("prices: %d symbols with data, last bar %s", px["close"].shape[1], px["close"].index[-1].date())
        proposal, m, book = build(px, sectors, store, today)

        # Bookkeeping that is not a trade: highest close since entry, used by the +10% trailing rule
        if book.get("positions"):
            for sym, p in book["positions"].items():
                if sym in m.index and m.at[sym, "close"] == m.at[sym, "close"]:
                    p["max_close"] = max(float(p.get("max_close", p["entry"])), float(m.at[sym, "close"]))
            save_book(store, book)

        for w in store.list("mom_weeks", where=[("status", "==", "pending")]):
            if w["id"] != wid:
                store.set("mom_weeks", w["id"], {"status": "superseded", "superseded_by": wid}, merge=True)
        screen = {"week": wid, "factors": proposal.pop("factors"), "rows": proposal.pop("screen"), "created": now_iso()}
        doc = {"week": wid, "status": "ranked", "created": now_iso(), "run_id": run_id,
               "data_as_of": str(px["close"].index[-1].date()), "universe_updated": universe_updated,
               "prices_count": int(px["close"].shape[1]), "universe_count": len(sectors), **proposal}
        store.set("mom_weeks", wid, doc)
        store.set("mom_screens", wid, screen)
        chk = (store.get("mom_kite", "last") or {}).get("check") or {}
        value = (sum(float(h.get("qty") or 0) * float(h.get("last") or 0) for h in chk.get("holdings") or [])
                 + float(chk.get("cash_available") or 0)) if chk else None
        store.set("mom_perf", wid, {"week": wid, "account_value": value or None,
                                    "nifty500": float(px["nifty500"].iloc[-1]), "nifty50": float(px["nifty50"].iloc[-1])})
        summary = {"week": wid, "regime": proposal["regime"]["regime"], "buy_now": len(proposal["targets"]["allocation"]),
                   "passing": proposal["counts"]["passing"]}
        status = "succeeded"
        log.info("week %s: %s", wid, summary)
    except Exception as exc:
        status, summary = "failed", {"error": f"{type(exc).__name__}: {exc}"}
        log.error(traceback.format_exc())
    store.set("mom_runs", run_id, {"status": status, "started": store.get("mom_runs", run_id)["started"],
                                    "finished": now_iso(), "duration_s": round(time.monotonic() - t0, 1),
                                    "week": wid, "summary": summary, "log": lines[-200:]})
    if status == "failed" and __name__ == "__main__":
        raise SystemExit(1)
    return {"status": status, "week": wid, "summary": summary}


if __name__ == "__main__":
    out = run(force="--force" in sys.argv or os.getenv("MOM_FORCE") == "1")
    print(out)
    if out["status"] == "failed":
        sys.exit(1)
