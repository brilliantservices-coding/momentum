"""Hindsight test: would the screen have caught today's multibaggers early, and how many duds would it have
picked with them? (Shreyas, 14 Dec 2026.)

For each stock, the numbers are rebuilt as they stood N months ago from Yahoo's annual statements and price
history, using only statements whose fiscal year ended at least REPORT_LAG_DAYS before that date (results are
out by then), and the price, market cap, P/E and traded value at that date. Promoter holding, pledge and
surveillance have no history on Yahoo, so they are unknown (a rule with no data neither passes nor fails).
Quarterly numbers aren't rebuilt (Yahoo keeps only five quarters).

The screen (mb.rules.pass1, with industry percentiles over the rebuilt sample) then runs on those numbers twice:
the current rules and the rules before 14 Dec 2026 (strict=True). The outcome is the price multiple from that
date to the latest close; 3x or more counts as a multibagger.

Caveats shown on the page: Yahoo keeps about four years of annual statements, so the further back, the fewer
rules have data (36 months back leaves one year: no growth or change signals). The sample is today's universe,
so companies that have since delisted or shrunk out of it are missing (survivorship bias flatters hit rates).
"""
from __future__ import annotations

import random
import statistics
import time
from datetime import date, datetime, timedelta, timezone

from . import yahoo
from .store import now_iso

OFFSETS = (12, 24, 36)     # months back
REPORT_LAG_DAYS = 75       # a fiscal year counts once its results are out
WINNER_MULTIPLE = 3.0
CACHE_DAYS = 14
DEFAULT_SAMPLE = 400
KNOWN_WINNERS = [  # the owner's six plus well-known Indian multibaggers of 2021-2025 (the outcome is measured, not assumed)
    "LALPATHLAB", "CUPID", "ATHERENERG", "LAURUSLABS", "SAILIFE", "CRAFTSMAN",
    "KAYNES", "APARINDS", "BSE", "CDSL", "DIXON", "PGEL", "SUZLON", "RVNL", "HAL", "BEL", "MAZDOCK", "COCHINSHIP",
    "BDL", "GRSE", "TRENT", "POLYCAB", "KEI", "CGPOWER", "KPITTECH", "PERSISTENT", "ZENTEC", "NETWEB", "INOXWIND",
    "ANANTRAJ", "KPIGREEN", "JWL", "TITAGARH", "WAAREERTL", "SHILPAMED", "GRAVITA",
]


# ---------------------------------------------------------------- rebuilding the numbers

def _cut(df, as_of: date):
    """The statement columns (fiscal years) whose results were out by `as_of`, newest first."""
    if df is None or getattr(df, "empty", True):
        return None
    keep = [c for c in df.columns if (c.date() if hasattr(c, "date") else c) + timedelta(days=REPORT_LAG_DAYS) <= as_of]
    return df[keep] if keep else None


def _price_on(hist: list, d: date):
    """Last close on or before d, and the 60-day average traded value (₹) before it."""
    before = [(x, c, v) for x, c, v in hist if x <= d and c]
    if not before:
        return None, None
    close = before[-1][1]
    window = [c * (v or 0) for x, c, v in before if x > d - timedelta(days=60)]
    return close, (sum(window) / len(window) if window else None)


def rebuild(raw: dict, months_back: int, today: date | None = None) -> dict | None:
    """The fundamentals record as it stood `months_back` months ago, plus the outcome since. None when Yahoo
    has no statement or price from before then."""
    today = today or datetime.now(timezone.utc).date()
    as_of = today - timedelta(days=round(months_back * 30.44))
    hist = raw.get("history") or []
    price, traded = _price_on(hist, as_of)
    inc, bal, cf = (_cut(raw.get(k), as_of) for k in ("income", "balance", "cashflow"))
    if price is None or inc is None or bal is None:
        return None
    ni = (yahoo._row(inc, "net_income") or [None])[0]
    now = hist[-1][1] if hist else None
    mcap_then = past_mcap(raw, price, yahoo._row(bal, "shares"))
    info = {k: (raw.get("info") or {}).get(k) for k in ("longName", "shortName", "sector", "industry")}
    info.update(currentPrice=price, marketCap=mcap_then,
                trailingPE=(mcap_then / ni) if mcap_then and ni and ni > 0 else None,
                averageVolume=(traded / price) if traded and price else None)
    m = yahoo.metrics(info, inc, bal, cf, None)
    m["promoter"] = None  # no history: unknown, not failed
    later = [c for x, c, _ in hist if x > as_of and c]
    m.update(as_of=as_of.isoformat(), statements=len(inc.columns), months_back=months_back, mcap_fixed=True,
             price_then=round(price, 2), price_now=now,
             multiple=round(now / price, 2) if now and price else None,
             max_multiple=round(max(later) / price, 2) if later and price else None)
    return m


def past_mcap(raw: dict, price_then, shares_then: list | None = None):
    """Market cap (₹, not crore) on the as-of date. Yahoo's prices are adjusted for splits and bonuses but old
    balance sheets can count the shares before them, so shares x price can understate a company that split
    since. Today's share count (today's market cap / today's price, one snapshot) x the adjusted price then is
    right whatever the splits (it ignores shares issued since, a smaller error). Falls back to shares x price."""
    info = raw.get("info") or {}
    mcap_now, p_now = info.get("marketCap"), info.get("currentPrice") or info.get("regularMarketPrice")
    if mcap_now and p_now and price_then:
        return mcap_now / p_now * price_then
    shares = (shares_then or [None])[0]
    return shares * price_then if shares and price_then else None


def corrected(rec: dict, fund: dict | None) -> dict:
    """A stored record rebuilt before the split fix (2 Jan 2027): market cap and P/E from today's share count
    (fundamentals' market cap / price, one snapshot) x the adjusted price then. Left as is without both."""
    fund = fund or {}
    mcap_now, p_now = fund.get("mcap"), fund.get("price")
    if rec.get("mcap_fixed") or not mcap_now or not p_now or not rec.get("price_then"):
        return rec
    m = dict(rec)
    m["mcap"] = round(float(mcap_now) / float(p_now) * rec["price_then"], 2)
    if rec.get("pe") and rec.get("mcap"):
        m["pe"] = round(rec["pe"] * m["mcap"] / rec["mcap"], 2)
    m["mcap_fixed"] = True
    return m


def fetch_raw(symbol: str) -> dict | None:
    """Annual statements, a little info and weekly price history for one NSE symbol (5 Yahoo requests)."""
    import yfinance as yf
    t = yf.Ticker(f"{symbol}.NS")
    h = t.history(period="5y", interval="1wk", auto_adjust=True)
    if h is None or h.empty:
        return None
    hist = [(i.date(), float(r["Close"]), float(r.get("Volume") or 0) / 5) for i, r in h.iterrows()]  # per day
    info = {}
    try:
        info = t.get_info() or {}
    except Exception:
        pass
    return {"info": info, "income": t.income_stmt, "balance": t.balance_sheet, "cashflow": t.cashflow, "history": hist}


# ---------------------------------------------------------------- the test

def sample(store, size: int = DEFAULT_SAMPLE, seed: int = 14) -> list[str]:
    """Known winners first, then a fixed random sample of the universe (same seed, same sample)."""
    known = list(dict.fromkeys(((store.get("control", "missed_winners") or {}).get("symbols") or []) + KNOWN_WINNERS))
    rest = sorted(f["id"] for f in store.list("fundamentals", fields=("mcap",)) if f["id"] not in known)
    random.Random(seed).shuffle(rest)
    return known + rest[:max(0, size)]


def collect(store, symbols: list[str], log=None, fetch=fetch_raw, pace: float = 1.0, out_of_time=lambda: False) -> dict:
    """Rebuilds and stores hindsight_data/{SYM} (all offsets) for symbols not done in the last CACHE_DAYS."""
    done = fresh = failed = 0
    for sym in symbols:
        if out_of_time():
            return {"done": done, "cached": fresh, "failed": failed, "more_to_do": True}
        old = store.get("hindsight_data", sym) or {}
        if old.get("at") and (datetime.now(timezone.utc) - datetime.fromisoformat(old["at"])).days < CACHE_DAYS:
            fresh += 1
            continue
        try:
            raw = fetch(sym)
            recs = {str(mb): rebuild(raw, mb) for mb in OFFSETS} if raw else {}
        except Exception as exc:
            msg = str(exc).lower()
            if log:
                log.warning("hindsight %s: %s", sym, exc)
            if any(w in msg for w in ("too many requests", "429", "invalid crumb", "unauthorized")):
                time.sleep(30)
            failed += 1
            continue
        store.set("hindsight_data", sym, {"symbol": sym, "at": now_iso(), "offsets": {k: v for k, v in recs.items() if v}})
        done += 1
        time.sleep(pace)
    return {"done": done, "cached": fresh, "failed": failed, "more_to_do": False}


def _med(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 2) if xs else None


MIN_KNOWN = 2  # rebuilt history leaves fewer rules with data: judge on the ones that have it (the live screen needs 4)


def evaluate(rows: list[dict], known: list[str], liquidity=None, mcap_now: dict | None = None,  # id -> {mcap, price}
             min_known: int = MIN_KNOWN) -> dict:
    """Both rule sets at every offset: picks, hits, hit rate, recall, median multiples, rule-by-rule blocks,
    and each known winner's verdict."""
    from .peers import percentiles
    from .rules import pass1, pass1_reasons
    out = {}
    for mb in OFFSETS:
        recs = [dict(corrected(r["offsets"][str(mb)], (mcap_now or {}).get(r["id"])), id=r["id"])
                for r in rows if str(mb) in (r.get("offsets") or {})]
        recs = [r for r in recs if r.get("multiple") is not None]
        if not recs:
            continue
        pct = percentiles(recs)
        winners = {r["id"] for r in recs if r["multiple"] >= WINNER_MULTIPLE}
        by_set, verdicts = {}, {}
        for name, strict in (("current", False), ("before_14_dec", True)):
            picks, blocks = [], {}
            for r in recs:
                res = pass1(r, pct.get(r["id"]), None, liquidity, strict=strict, min_known=min_known)
                if res["passed"]:
                    picks.append(r)
                checks = {**{f"rule:{k}": v for k, v in res["rules"].items()},
                          **{f"gate:{k}": v for k, v in res["gates"].items()},
                          **({f"health:{k}": v for k, v in res["health"].items()} if res.get("inflection_candidate") else {})}
                for k, v in checks.items():
                    if v is False:
                        b = blocks.setdefault(k, [0, 0])
                        b[0 if r["id"] in winners else 1] += 1
                if r["id"] in known:
                    verdicts.setdefault(r["id"], {})[name] = {
                        "passed": res["passed"], "lane": res.get("lane"), "why": pass1_reasons({**res, "id": r["id"]}, min_known)[:3],
                        "signals": res.get("signal_groups") or [], "warnings": res.get("warnings") or []}
            hits = [p for p in picks if p["id"] in winners]
            nw, nd = len(winners) or 1, (len(recs) - len(winners)) or 1
            by_set[name] = {
                "picks": len(picks), "hits": len(hits),
                "hit_rate": round(100 * len(hits) / len(picks), 1) if picks else None,
                "recall": round(100 * len(hits) / len(winners), 1) if winners else None,
                "median_pick": _med([p["multiple"] for p in picks]),
                "rule_blocks": sorted(({"check": k, "winners": w, "winners_pct": round(100 * w / nw, 1), "others": o,
                                        "others_pct": round(100 * o / nd, 1)} for k, (w, o) in blocks.items()),
                                      key=lambda x: -(x["winners_pct"] - x["others_pct"]))}
        known_rows = []
        for r in recs:
            if r["id"] in known:
                known_rows.append({"id": r["id"], "name": r.get("name"), "as_of": r.get("as_of"),
                                   "mcap_then": r.get("mcap"), "multiple": r["multiple"], "statements": r.get("statements"),
                                   **{k: v for k, v in verdicts.get(r["id"], {}).items()}})
        out[str(mb)] = {"stocks": len(recs), "winners": len(winners), "median_all": _med([r["multiple"] for r in recs]),
                        "sets": by_set, "known": sorted(known_rows, key=lambda x: -x["multiple"]),
                        "coverage": round(statistics.mean(r.get("statements") or 0 for r in recs), 1),
                        "mcap_fixed": sum(1 for r in recs if r.get("mcap_fixed"))}
    missing = sorted(set(known) - {r["id"] for r in rows if r.get("offsets")})
    return {"offsets": out, "known_missing": missing, "evaluated": now_iso()}


def report(store, liquidity=None) -> dict:
    """Re-checks the stored rebuilt numbers with today's rules (no Yahoo calls) and saves control/hindsight."""
    rows = store.list("hindsight_data")
    known = list(dict.fromkeys(((store.get("control", "missed_winners") or {}).get("symbols") or []) + KNOWN_WINNERS))
    mcap_now = {f["id"]: f for f in store.list("fundamentals", fields=("mcap", "price"))}
    out = evaluate(rows, known, liquidity, mcap_now)
    out["min_known"] = MIN_KNOWN
    out["stocks_rebuilt"] = sum(1 for r in rows if r.get("offsets"))
    store.set("control", "hindsight", out)
    return out
