"""Hindsight test: numbers rebuilt with no look-ahead, outcomes, both rule sets, and the page."""
import logging
from datetime import date, timedelta

import pandas as pd

import test_read_only
from test_read_only import ADMIN, VIEWER

portal = test_read_only.portal
LOG = logging.getLogger("t")
TODAY = date(2026, 12, 14)
YEARS = [pd.Timestamp(f"{y}-03-31") for y in (2026, 2025, 2024, 2023)]  # newest first, like Yahoo


def _df(rows: dict) -> pd.DataFrame:
    return pd.DataFrame({c: {k: v[i] for k, v in rows.items()} for i, c in enumerate(YEARS)})


def _raw(rev, ebitda, debt=(0, 0, 0, 0), price_then=100.0, price_now=400.0, shares=1e7):
    cr = 1e7
    inc = _df({"Total Revenue": [r * cr for r in rev], "EBITDA": [e * cr for e in ebitda],
               "EBIT": [e * 0.8 * cr for e in ebitda], "Net Income": [e * 0.5 * cr for e in ebitda],
               "Interest Expense": [1 * cr] * 4})
    bal = _df({"Total Assets": [r * 0.8 * cr for r in rev], "Current Liabilities": [r * 0.2 * cr for r in rev],
               "Total Debt": [d * cr for d in debt], "Cash And Cash Equivalents": [5 * cr] * 4,
               "Stockholders Equity": [r * 0.5 * cr for r in rev], "Ordinary Shares Number": [shares] * 4})
    cf = _df({"Operating Cash Flow": [e * 0.8 * cr for e in ebitda]})
    start = TODAY - timedelta(days=5 * 365)
    hist = []
    for i in range(0, 5 * 52):
        d = start + timedelta(weeks=i)
        hist.append((d, price_then if d < TODAY - timedelta(days=500) else price_now, 2e6))
    hist.append((TODAY, price_now, 2e6))
    return {"info": {"longName": "Test Ltd", "sector": "Industrials", "industry": "Machinery"},
            "income": inc, "balance": bal, "cashflow": cf, "history": hist}


def test_rebuild_uses_only_results_out_by_then():
    from mb import hindsight
    raw = _raw(rev=[900, 600, 400, 300], ebitda=[180, 110, 60, 40])
    m = hindsight.rebuild(raw, 24, TODAY)  # 14 Dec 2024: FY24 (Mar 2024) and FY23 out, FY25 not yet
    assert m["as_of"] in ("2024-12-13", "2024-12-14") and m["statements"] == 2
    assert m["revenue"] == 400 and round(m["revenue_growth_1y"]) == 33  # FY24 vs FY23, nothing later
    assert m["price_then"] == 100 and m["multiple"] == 4.0 and m["promoter"] is None
    assert m["mcap"] == 100 * 1e7 / 1e7  # shares x price then, in ₹ cr
    assert hindsight.rebuild(raw, 60, TODAY) is None  # no price or results from then


def test_evaluate_compares_rule_sets_and_explains_misses():
    from mb import hindsight
    rows = []
    # a levered grower (debt funds growth): blocked by the old rules' debt health, caught by today's
    win = _raw(rev=[900, 600, 400, 250], ebitda=[180, 110, 70, 30], debt=[200, 200, 200, 100], price_now=500)
    for i in range(12):
        dud = _raw(rev=[100, 101, 100, 99], ebitda=[10, 10, 10, 10], price_now=110)
        rows.append({"id": f"DUD{i}", "offsets": {"24": hindsight.rebuild(dud, 24, TODAY)}})
    rows.append({"id": "LAURUSLABS", "offsets": {"24": hindsight.rebuild(win, 24, TODAY)}})
    out = hindsight.evaluate(rows, ["LAURUSLABS", "CUPID"])
    o = out["offsets"]["24"]
    assert o["stocks"] == 13 and o["winners"] == 1
    k = o["known"][0]
    assert k["id"] == "LAURUSLABS" and k["multiple"] == 5.0
    assert "current" in k and "before_14_dec" in k
    assert set(o["sets"]) == {"current", "before_14_dec"}
    assert out["known_missing"] == ["CUPID"]
    for s in o["sets"].values():
        assert all({"check", "winners_pct", "others_pct"} <= set(b) for b in s["rule_blocks"])


def test_collect_caches_and_reports(env):
    from mb import hindsight
    store, _ = env
    calls = []

    def fake(sym):
        calls.append(sym)
        return _raw(rev=[900, 600, 400, 300], ebitda=[180, 110, 60, 40]) if sym != "NODATA" else None
    got = hindsight.collect(store, ["AAA", "NODATA"], fetch=fake, pace=0)
    assert got["done"] == 2 and store.get("hindsight_data", "AAA")["offsets"]
    assert hindsight.collect(store, ["AAA"], fetch=fake, pace=0)["cached"] == 1 and calls == ["AAA", "NODATA"]
    out = hindsight.report(store)
    assert out["stocks_rebuilt"] == 1 and store.get("control", "hindsight")["offsets"]


def test_hindsight_page(portal):
    pa, client, started = portal
    from mb import hindsight
    store = pa.get_store()
    a = client(ADMIN)
    assert "No results yet" in a.get("/hindsight").text
    a.post("/hindsight/run", data={"sample": "50"})
    assert started and started[-1][0] == "hindsight"
    assert store.get("control", "hindsight_settings")["sample"] == 50
    raw = _raw(rev=[900, 600, 400, 300], ebitda=[180, 110, 60, 40])
    for i, sym in enumerate(["CUPID", "X1", "X2"]):
        store.set("hindsight_data", sym, {"symbol": sym, "at": "2026-12-14T00:00:00+00:00",
                                          "offsets": {"24": hindsight.rebuild(raw, 24)}})
    r = a.post("/hindsight/recheck", follow_redirects=True)
    assert "Re-checked 3 rebuilt stocks" in r.text and "Known winners" in r.text and "Which checks block winners" in r.text
    assert client(VIEWER).get("/hindsight").status_code == 403


def test_past_market_cap_survives_splits():
    """A 10:1 split since: the old balance sheet counts a tenth of today's shares against a split-adjusted price,
    so shares x price is 10x too small. Today's market cap scaled by the price change is right."""
    from mb import hindsight
    raw = _raw(rev=[900, 600, 400, 300], ebitda=[180, 110, 60, 40], shares=1e6)  # pre-split share count
    raw["info"].update(marketCap=4000 * 1e7, currentPrice=400)  # ₹4,000 cr today = 10 cr shares x ₹400
    m = hindsight.rebuild(raw, 24, TODAY)
    assert m["mcap"] == 1000 and m["mcap_fixed"]
    old = {"mcap": 100, "pe": 5.0, "price_then": 100, "price_now": 400}  # stored before the fix
    c = hindsight.corrected(old, {"mcap": 4000, "price": 400})
    assert c["mcap"] == 1000 and c["pe"] == 50 and c["mcap_fixed"]
    assert hindsight.corrected(old, None) is old and hindsight.corrected(c, {"mcap": 9999, "price": 1})["mcap"] == 1000


def test_judges_on_the_rules_with_data():
    """Rebuilt history leaves 2-3 rules with data: the hindsight test judges on those; the live screen needs 4."""
    from mb.rules import pass1, pass1_reasons
    m = {"roce": 30, "roce_avg_3y": 25, "debt": 0, "cash": 50, "ebitda": 100, "debt_to_equity": 0,
         "mcap": 2000, "avg_traded_value_cr": 5}
    live, past = pass1(m), pass1(m, min_known=2)
    assert live["known"] == 2 and live["met"] == 2
    assert not live["lanes"]["compounder"] and "needs 4" in " ".join(pass1_reasons(live))
    assert past["lanes"]["compounder"] and past["passed"]
