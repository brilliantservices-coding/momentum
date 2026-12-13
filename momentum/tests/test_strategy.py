from datetime import date

import pandas as pd

from mom import signals, strategy
from mom.config import DEFAULTS
from synth import market, sectors


def cfg(**kw):
    return {**DEFAULTS, "min_turnover_cr": 1.0, **kw}


def ranked(px, c):
    return strategy.rank_universe(signals.metrics(px), c, None, sectors(px))


def test_rsi_bounds():
    s = pd.Series(range(1, 60), dtype=float)
    assert signals.rsi(s).iloc[-1] == 100.0
    px = market()
    r = signals.rsi(px["close"]).iloc[-1]
    assert ((r >= 0) & (r <= 100)).all()


def test_rs_against_benchmark():
    px = market()
    m = signals.metrics(px)
    c, n = px["close"]["S059"], px["nifty50"]
    expect = (c.iloc[-1] / c.iloc[-56]) / (n.iloc[-1] / n.iloc[-56]) - 1
    assert abs(m.at["S059", "rs55"] - expect) < 1e-9


def test_strong_stocks_rank_first_and_weak_fail():
    px = market()
    m = ranked(px, cfg())
    top = m[m["rank"] == 1].index[0]
    assert int(top[1:]) >= 40  # a high-drift stock
    assert not m.at["S000", "passes"]


def test_regime_green_in_uptrend_red_in_downtrend():
    up = market(index_trend=0.001)
    # make breadth high: everything rising
    up["close"] = up["close"].iloc[0] * (1 + pd.DataFrame(0.001, index=up["close"].index, columns=up["close"].columns)).cumprod()
    assert signals.regime(up, None)["regime"] == "green"
    down = market(index_trend=-0.0015)
    down["close"] = down["close"].iloc[0] * (1 - pd.DataFrame(0.001, index=down["close"].index, columns=down["close"].columns)).cumprod()
    assert signals.regime(down, None)["regime"] == "red"


def test_upgrade_needs_two_weeks():
    up = market(index_trend=0.001)
    up["close"] = up["close"].iloc[0] * (1 + pd.DataFrame(0.001, index=up["close"].index, columns=up["close"].columns)).cumprod()
    r = signals.regime(up, "red")  # both weeks are green, so it moves up one level only
    assert r["raw"] == "green" and r["regime"] == "amber"
    assert signals.regime(up, "amber")["regime"] == "green"


def test_buys_respect_limits_and_sizing():
    px = market()
    c = cfg()
    m = ranked(px, c)
    book = {"cash": 1_000_000, "positions": {}, "peak_value": 1_000_000}
    p = strategy.propose(m, book, {"regime": "green"}, c, today=date(2026, 11, 7))
    buys = [x for x in p["changes"] if x["type"] == "buy"]
    assert len(buys) <= c["max_positions"]
    for b in buys:
        assert b["qty"] * b["price"] <= 0.10 * 1_000_000 + 1
        assert (b["price"] - b["stop"]) * b["qty"] <= 0.01 * 1_000_000 + 1
        assert b["stop"] >= b["price"] * 0.92 - 0.01
    assert p["book"]["heat_after_pct"] <= c["heat_cap_pct"] + 1e-6
    assert p["book"]["cash_after"] >= 0
    # every top-15 stock is either a buy or on the watchlist with a reason
    assert len(buys) + len(p["watchlist"]) == min(15, p["counts"]["passing"])


def test_breakout_detected():
    px = market()
    m = ranked(px, cfg(rs_rating_min=0))
    r = m.loc["S058"].copy()
    r["_ext"] = 5.0
    kind, why = strategy._setup(r)
    assert kind == "breakout", why


def test_red_regime_no_buys_and_trims_exposure():
    px = market()
    c = cfg()
    m = ranked(px, c)
    good = [s for s in m.sort_values("score", ascending=False).index[:5]]
    positions = {s: {"qty": 1000, "entry": float(m.at[s, "close"]) * 0.9, "stop": float(m.at[s, "close"]) * 0.8,
                     "entry_date": "2026-06-01"} for s in good}
    book = {"cash": 10_000, "positions": positions}
    p = strategy.propose(m, book, {"regime": "red"}, c, today=date(2026, 11, 7))
    assert not [x for x in p["changes"] if x["type"] == "buy"]
    assert p["book"]["exposure_after_pct"] <= 20 * 1.02 + 1e-6


def test_exit_rules_fire():
    px = market()
    c = cfg()
    m = ranked(px, c)
    weak = "S000"
    close = float(m.at[weak, "close"])
    book = {"cash": 0, "positions": {weak: {"qty": 10, "entry": close * 2, "stop": close * 1.5, "entry_date": "2026-01-05"}}}
    p = strategy.propose(m, book, {"regime": "green"}, c, today=date(2026, 11, 7))
    sell = [x for x in p["changes"] if x["type"] == "sell" and x["symbol"] == weak]
    assert sell and any("stop" in r for r in sell[0]["reasons"]) and any("rank" in r for r in sell[0]["reasons"])


def test_trailing_stop_raises():
    px = market()
    c = cfg()
    m = ranked(px, c)
    s = m[m["passes"]].sort_values("score", ascending=False).index[0]
    close = float(m.at[s, "close"])
    book = {"cash": 0, "positions": {s: {"qty": 10, "entry": close / 1.3, "stop": close / 1.3 * 0.92,
                                         "entry_date": "2026-05-01", "max_close": close}}}
    p = strategy.propose(m, book, {"regime": "green"}, c, today=date(2026, 11, 7))
    rs = [x for x in p["changes"] if x["type"] == "raise_stop"]
    assert rs and rs[0]["new_stop"] >= close / 1.3


def test_ist_and_next_run():
    from datetime import datetime, timezone
    from portal.app import ist, next_run
    assert ist("2026-11-07T07:00:00+00:00") == "07 Nov 2026, 12:30 IST"
    assert ist("2026-11-06") == "Fri 06 Nov 2026"
    assert next_run(datetime(2026, 11, 7, 1, 0, tzinfo=timezone.utc)) == "Fri 13 Nov 2026, 18:30 IST"
    assert next_run(datetime(2026, 11, 7, 3, 0, tzinfo=timezone.utc)) == "Fri 13 Nov 2026, 18:30 IST"
    assert next_run(datetime(2026, 11, 13, 14, 0, tzinfo=timezone.utc)) == "Fri 20 Nov 2026, 18:30 IST"


def test_liquid_parking_and_summary():
    px = market()
    c = cfg()
    m = ranked(px, c)
    book = {"cash": 1_000_000, "positions": {}, "peak_value": 1_000_000}
    p = strategy.propose(m, book, {"regime": "red", "raw": "red", "index_close": 1, "ma40w": 2, "above_ma40": False,
                                   "ma40_rising": False, "breadth": 0.3}, c, today=date(2026, 11, 7), liquid_price=1000.0)
    park = [x for x in p["changes"] if x["type"] == "park"]
    assert park and park[0]["qty"] == 990 and p["book"]["cash_after"] == 10_000
    p["regime"] = {"regime": "red", "raw": "red", "index_close": 1, "ma40w": 2, "above_ma40": False,
                   "ma40_rising": False, "breadth": 0.3}
    p["funnel"] = strategy.funnel(m)
    text = " ".join(x["text"] for x in strategy.summarize(p, c))
    assert "Red regime rule" in text and "LIQUIDBEES" in text and "below a falling 40-week average" in text
    assert "estimate" not in text

    # no LIQUIDBEES quote this week: the summary says the price is an estimate
    p2 = strategy.propose(m, {"cash": 1_000_000, "positions": {}}, p["regime"], c, today=date(2026, 11, 7))
    p2["regime"], p2["funnel"] = p["regime"], p["funnel"]
    assert p2["liquid"]["price_estimated"]
    assert "is an estimate" in " ".join(x["text"] for x in strategy.summarize(p2, c))

    # next week in Green: parked units are sold to fund the buys
    book = {"cash": 10_000, "positions": {"LIQUIDBEES": {"qty": 990, "entry": 1000.0, "stop": 0, "liquid": True,
                                                         "entry_date": "2026-11-09"}}}
    p = strategy.propose(m, book, {"regime": "green"}, c, today=date(2026, 11, 14), liquid_price=1000.0)
    buys = [x for x in p["changes"] if x["type"] == "buy"]
    assert buys and p["changes"][0]["type"] == "unpark"
    assert not any(x["symbol"] == "LIQUIDBEES" and x["type"] == "sell" for x in p["changes"])
    spent = sum(b["qty"] * b["price"] for b in buys)
    assert abs(p["liquid"]["qty_after"] * 1000 + p["book"]["cash_after"] + spent - 1_000_000) < 5  # prices are rounded to paise


def test_unpark_without_buys_says_why():
    px = market()
    c = cfg()
    m = ranked(px, c)
    book = {"cash": -50_000, "positions": {"LIQUIDBEES": {"qty": 900, "entry": 1000.0, "stop": 0, "liquid": True,
                                                         "entry_date": "2026-11-09"}}}
    p = strategy.propose(m, book, {"regime": "red"}, c, today=date(2026, 11, 14), liquid_price=1000.0)
    un = [x for x in p["changes"] if x["type"] == "unpark"]
    assert un and not any(x["type"] == "buy" for x in p["changes"])
    assert "below its 1% buffer" in un[0]["reasons"][0] and "this week's buys" not in un[0]["reasons"][0]


def test_quality_reasons_are_named():
    from mom import weekly

    class S:
        def list(self, coll):
            return [{"symbol": "CRAFT", "mcap": 35000, "sales_cagr_3y": 20, "profit_cagr_3y": 9, "pledge": 0,
                     "cfo_3y": 500, "roce": 13.5, "debt_to_equity": 0.6},
                    {"symbol": "BANKX", "mcap": 9000, "sales_cagr_3y": 15, "profit_cagr_3y": 20, "roce": 8}]
    tight = {"q_min_profit_cagr": 15, "q_min_roce": 15}
    q = weekly.quality_from_fundamentals(S(), {"BANKX": {"industry": "Financial Services"}}, tight)
    assert not q["CRAFT"]["passed"]
    assert q["CRAFT"]["failed"] == ["3y profit growth % 9 (needs > 15)", "ROCE % 13.5 (needs > 15)"]
    assert q["BANKX"]["passed"]  # ROCE is not applied to financials
    assert weekly.quality_from_fundamentals(S(), {}, {})["CRAFT"]["passed"]  # default bars are light
    weak = weekly.quality_from_fundamentals(type("W", (), {"list": lambda self, c: [{"symbol": "W", "roce": 5}]})(), {}, {})
    assert weak["W"]["failed"] == ["ROCE % 5 (needs > 8)"]


def test_price_frames_drop_duplicate_labels():
    import numpy as np
    import pandas as pd
    from mom.data import _dedupe
    idx = pd.to_datetime(["2026-12-10", "2026-12-11", "2026-12-11"])
    a = pd.DataFrame({"X": [np.nan, np.nan, np.nan], "Y": [1.0, 2.0, 2.5]}, index=idx)
    b = pd.DataFrame({"X": [5.0, 6.0, 6.5]}, index=idx)
    out = _dedupe(pd.concat([a, b], axis=1))
    assert list(out.columns) == ["X", "Y"] and not out.index.has_duplicates
    assert out.loc["2026-12-11", "X"] == 6.5 and out.loc["2026-12-11", "Y"] == 2.5
    out.reindex(columns=["Y", "X"])  # no "duplicate labels" error
