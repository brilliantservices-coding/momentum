"""The on-demand rebalance: Zerodha holdings + cash + the Friday target list -> one decision per stock."""
from fastapi.testclient import TestClient

from mom import rebalance
from mom.config import DEFAULTS, LIQUID


def X(rank, **kw):
    x = {"w_close": 110, "ma30w": 100, "ma30w_prev": 99, "rs55": 0.1, "rs55_prev": 0.1, "ma10w": 105, "rsi_w": 65,
         "rank_if_held": rank}
    return {**x, **kw}


def T(sym, rank, close, status="keep", weight=10.0, sector="IT"):
    return {"symbol": sym, "rank": rank, "sector": sector, "close": close, "stop": round(close * 0.92, 2),
            "stop_pct": 8.0, "weight_pct": weight, "status": status, "setup": "breakout" if status == "buy" else None,
            "note": "breakout above 100 on 2x weekly volume" if status == "buy" else "no pivot", "score": 1, "rs55": 5,
            "rs_rating": 90}


def week(regime="green", cap=1.0, top_n=15, rows=None):
    return {"week": "2099-01-02", "regime": {"regime": regime}, "liquid_price": 1000.0,
            "targets": {"rows": rows or [], "allocation": [], "top_n": top_n, "size_mult": 1.0 if regime == "green" else 0.5,
                        "exposure_cap": cap, "buys": regime != "red", "exposure_cap_pct": 100 * cap}}


def screen(rows):
    return {"factors": [{"key": "a", "label": "Price above 150 DMA"}],
            "rows": [{"s": s, "rank": rk, "close": c, "sec": sec, "f": "1" if rk else "0", "x": x} for s, rk, c, sec, x in rows]}


def cfg(**kw):
    return {**DEFAULTS, **kw}


def by(out):
    return {r["symbol"]: r for r in out["rows"]}


def test_decisions_for_every_holding():
    holdings = [{"symbol": "WEAK", "qty": 100, "avg": 60, "last": 50},          # exit rule fires -> SELL
                {"symbol": "STRONG", "qty": 100, "avg": 90, "last": 100},       # rank 1, 1% of 10L vs 10% target -> ADD
                {"symbol": "BIG", "qty": 1500, "avg": 80, "last": 100},         # 15% of the portfolio -> TRIM to 10%
                {"symbol": "MIDRANK", "qty": 500, "avg": 90, "last": 100},      # rank 25, fine -> HOLD
                {"symbol": "ODD", "qty": 10, "avg": 10, "last": 10},            # not in the universe -> REVIEW
                {"symbol": "FAMILY", "qty": 1000, "avg": 10, "last": 500},      # keep-out list: ignored
                {"symbol": LIQUID, "qty": 0, "avg": 0, "last": 1000}]
    sc = screen([("WEAK", None, 50, "Auto", X(80, w_close=90)), ("STRONG", 1, 100, "IT", X(1)),
                 ("BIG", 3, 100, "Banks", X(3)), ("MIDRANK", 25, 100, "Pharma", X(25)),
                 ("NEWONE", 2, 200, "Capital Goods", X(2))])
    w = week(rows=[T("STRONG", 1, 100), T("NEWONE", 2, 200, "buy", sector="Capital Goods"), T("BIG", 3, 100, sector="Banks"),
                   T("MIDRANK", 25, 100, sector="Pharma")])
    out = rebalance.build(holdings, 890_100, w, sc, cfg(keep_out="family"))
    assert out["ready"]
    # managed value: 5,000 + 10,000 + 150,000 + 50,000 + 100 + 890,100 cash = 10.05L (FAMILY not counted)
    assert round(out["value"]) == 1_105_200
    r = by(out)
    assert "FAMILY" not in r and out["not_managed"][0]["symbol"] == "FAMILY"
    assert r["WEAK"]["action"] == "SELL" and r["WEAK"]["qty"] == 100 and "30-week" in r["WEAK"]["reasons"][0]
    assert r["BIG"]["action"] == "TRIM" and 0 < r["BIG"]["qty"] < 1500 and r["BIG"]["after_pct"] <= 10.05
    assert r["STRONG"]["action"] == "ADD" and r["STRONG"]["qty"] > 0 and abs(r["STRONG"]["after_pct"] - 10) < 0.2
    assert r["MIDRANK"]["action"] == "HOLD" and r["MIDRANK"]["qty"] == 0
    assert r["ODD"]["action"] == "REVIEW"
    assert r["NEWONE"]["action"] == "BUY" and r["NEWONE"]["side"] == "BUY" and r["NEWONE"]["stop"] == 184.0
    assert abs(r["NEWONE"]["after_pct"] - 10) < 0.2
    # what is left is parked in LIQUIDBEES, keeping the 1% buffer
    assert r[LIQUID]["action"] == "BUY" and r[LIQUID]["qty"] > 0
    assert out["buffer"] * 0.9 <= out["cash_after"] <= out["buffer"] + 1000
    # sells come first in the list
    assert out["rows"][0]["action"] == "SELL"


def test_regime_limit_sells_weakest_and_liquid_pays_for_buys():
    holdings = [{"symbol": "A", "qty": 1000, "avg": 90, "last": 100}, {"symbol": "B", "qty": 1000, "avg": 90, "last": 100},
                {"symbol": LIQUID, "qty": 300, "avg": 1000, "last": 1000}]
    sc = screen([("A", 2, 100, "IT", X(2)), ("B", 30, 100, "Auto", X(30))])
    w = week("amber", 0.55, 5, rows=[T("A", 2, 100), T("B", 30, 100, sector="Auto")])
    out = rebalance.build(holdings, 0, w, sc, cfg())
    r = by(out)
    # value 5L; each stock is 20%, above the 10% per-stock cap, so both are trimmed to 10%
    assert r["A"]["action"] == r["B"]["action"] == "TRIM" and r["A"]["qty"] == 500
    assert abs(out["stocks_after_pct"] - 20) < 0.1 and r[LIQUID]["side"] == "BUY"
    # now Red: 20% limit, B (weakest rank) goes first
    w = week("red", 0.20, 15, rows=[T("A", 2, 100), T("B", 30, 100, sector="Auto")])
    out = rebalance.build(holdings, 0, w, sc, cfg(position_cap_pct=50))
    r = by(out)
    assert r["B"]["action"] == "SELL" and "Red regime" in r["B"]["reasons"][0]
    assert out["stocks_after_pct"] <= 20.5 and r["A"]["action"] in ("HOLD", "TRIM")
    assert r[LIQUID]["side"] == "BUY"  # sale proceeds parked


def test_not_ready_without_targets_or_money():
    assert not rebalance.build([], 100, {"week": "x"}, {}, cfg())["ready"]
    assert "No money" in rebalance.build([], 0, week(), screen([]), cfg())["why"]


def test_portal_rebalance_to_orders(monkeypatch):
    from mom import kite
    from mom.store import get_store
    from portal import app as appmod
    store = get_store()
    sc = screen([("WEAK", None, 50, "Auto", X(80, w_close=90)), ("NEWONE", 1, 200, "IT", X(1))])
    store.set("mom_weeks", "2099-01-09", {**week(rows=[T("NEWONE", 1, 200, "buy")]), "week": "2099-01-09",
                                          "status": "ranked", "counts": {}})
    store.set("mom_screens", "2099-01-09", sc)
    monkeypatch.setattr(kite, "configured", lambda: True)
    sent = []

    def fake_call(path, payload=None, timeout=30):
        sent.append((path, payload))
        if path == "/check":
            return {"holdings_count": 1, "cash_available": 200000,
                    "holdings": [{"symbol": "WEAK", "qty": 20, "t1_qty": 0, "avg": 60, "last": 50}]}
        if path in ("/gtt-list",):
            return {"triggers": []}
        if path == "/order":
            return {"order_id": f"O{len(sent)}", "status": "OPEN", "filled_qty": 0}
        raise AssertionError(path)
    monkeypatch.setattr(kite, "call", fake_call)
    client = TestClient(appmod.app)
    try:
        page = client.post("/reconcile/refresh?next=rebalance", follow_redirects=True).text
        assert "Read 1 holdings" in page and "<h1>Rebalance</h1>" in page
        assert "act-sell" in page and "act-buy" in page and 'name="sel_NEWONE"' in page
        # planning with more money changes the buy size
        assert client.get("/rebalance?cash=500000").status_code == 200
        form = {"origin": "rebalance", "sel_NEWONE": "on", "side_NEWONE": "BUY", "qty_NEWONE": "50",
                "price_NEWONE": "200", "stop_NEWONE": "184", "sel_WEAK": "on", "side_WEAK": "SELL", "qty_WEAK": "20",
                "price_WEAK": "50"}
        review = client.post("/orders/review", data=form).text
        assert "Confirm orders" in review and 'value="rebalance"' in review and "parked cash" not in review
        assert not any(p == "/order" for p, _ in sent)
        out = client.post("/orders/place", data={**form, "confirm": "on"}, follow_redirects=True).text
        assert "Sent 2 order(s)" in out and "<h1>Rebalance</h1>" in out
        assert ("/order", {"symbol": "WEAK", "side": "SELL", "qty": 20, "price": 50.0}) in sent
    finally:
        for coll in ("mom_weeks", "mom_screens", "mom_orders", "mom_journal", "mom_portfolio", "mom_kite", "mom_audit"):
            for d in store.list(coll):
                store.delete(coll, d["id"])
