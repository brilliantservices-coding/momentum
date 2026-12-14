"""Portfolio tracker: lots and totals, the frozen thesis, signals with reasons, tickets, and the private pages."""
import logging
from datetime import datetime, timedelta, timezone

import test_read_only
from test_read_only import ADMIN, VIEWER

portal = test_read_only.portal  # the signed-in portal fixture

LOG = logging.getLogger("t")


def _days_ago(n):
    return (datetime.now(timezone.utc) - timedelta(days=n)).isoformat(timespec="seconds")


def _seed(store, sym="ALPHA", score=60, tier="C", base=300, price=100, stage="inflecting"):
    store.set("scores", sym, {"symbol": sym, "name": "Alpha Ltd", "score": score, "tier": tier, "depth": "deep",
                              "analysed": _days_ago(5), "stage": stage, "base_multiple": base / price,
                              "price_at_analysis": price, "evidence_confidence": "Moderate"})
    store.set("memos", sym, {"valuation": {"base_3y": base, "bull_3y": base * 2, "bear_3y": base / 3},
                             "one_sentence_thesis": "capacity doubling", "drivers": [{"driver": "utilisation",
                                                                                     "proof_metric": "75%"}],
                             "kill_criteria": ["promoter pledge"], "add_trim_exit": {"add": "on dips"}})
    store.set("fundamentals", sym, {"name": "Alpha Ltd", "price": price})


def test_totals_and_xirr():
    from mb import holdings
    lots = [{"side": "buy", "qty": 10, "price": 100, "date": "2026-01-01"},
            {"side": "buy", "qty": 10, "price": 200, "date": "2026-02-01"},
            {"side": "sell", "qty": 5, "price": 300, "date": "2026-03-01"}]
    t = holdings.totals(lots)
    assert t["qty"] == 15 and t["avg_cost"] == 150 and t["invested"] == 2250 and t["realised"] == 750
    assert t["first_bought"] == "2026-01-01"
    assert holdings.xirr([("2025-01-01", -100), ("2026-01-01", 120)]) == 20.0
    assert holdings.xirr([("2026-01-01", -100), ("2026-01-05", 120)]) is None  # under a month


def test_record_freezes_thesis_and_sell_to_zero_closes(env):
    from mb import holdings
    store, _ = env
    _seed(store)
    holdings.record(store, "alpha", "buy", 10, 100, "2026-12-01", "starter")
    h = store.get("holdings", "ALPHA")
    assert h["qty"] == 10 and h["thesis"]["score"] == 60 and h["thesis"]["buy_price"] == 100
    assert h["thesis"]["kill_criteria"] == ["promoter pledge"] and h["thesis"]["stage"] == "inflecting"
    store.set("scores", "ALPHA", {"score": 70}, merge=True)
    holdings.record(store, "ALPHA", "buy", 10, 120, "2026-12-05")
    h = store.get("holdings", "ALPHA")
    assert h["thesis"]["score"] == 60 and h["thesis_updates"][0]["score"] == 70  # the first thesis is kept
    try:
        holdings.record(store, "ALPHA", "sell", 50, 130)
        raise AssertionError("oversold")
    except ValueError:
        pass
    out = holdings.record(store, "ALPHA", "sell", 20, 130)
    assert out["closed"] and store.get("holdings", "ALPHA") is None
    assert store.list("closed_holdings")[0]["realised"] == 400  # average cost 110, sold at 130


def _signal(store, **patch):
    from mb import holdings
    holdings.refresh(store)
    return store.get("holdings", "ALPHA")


def test_signals(env):
    from mb import holdings
    store, _ = env
    _seed(store)
    holdings.record(store, "ALPHA", "buy", 10, 100, _days_ago(10)[:10])
    h = _signal(store)
    assert h["signal"] == "HOLD" and any("no new positive development" in r for r in h["reasons"])
    # something good since buying, still cheap: ADD
    store.set("triggers", "t1", {"symbol": "ALPHA", "rule": "order_win", "subject": "Order win of 500 cr",
                                 "date": _days_ago(2)[:10]})
    h = _signal(store)
    assert h["signal"] == "ADD" and any("Order win" in r for r in h["reasons"]) and any("3.0x" in r for r in h["reasons"])
    # price ran up: TRIM under 1.2x
    store.set("fundamentals", "ALPHA", {"price": 270}, merge=True)
    h = _signal(store)
    assert h["signal"] == "TRIM" and "1.11x" in h["reasons"][0]
    # a new hard flag: EXIT, and the history records each change
    store.set("alerts", "ALPHA-pledge", {"symbol": "ALPHA", "rule": "pledge_rising", "severity": "hard",
                                         "status": "open", "created": _days_ago(1)})
    h = _signal(store)
    assert h["signal"] == "EXIT" and "pledge rising" in h["reasons"][0]
    assert [e["signal"] for e in h["signal_history"]] == ["HOLD", "ADD", "TRIM", "EXIT"]
    # score down 10+: EXIT on its own
    store.delete("alerts", "ALPHA-pledge")
    store.set("fundamentals", "ALPHA", {"price": 100}, merge=True)
    store.set("scores", "ALPHA", {"score": 49}, merge=True)
    assert "below 50" in _signal(store)["reasons"][0]
    # stale analysis: REVIEW, and the analyst is asked once
    store.set("scores", "ALPHA", {"score": 60, "analysed": _days_ago(120)}, merge=True)
    h = _signal(store)
    assert h["signal"] == "REVIEW" and store.get("requests", "analyst-ALPHA")["status"] == "queued"


def test_size_rules_use_capital(env):
    from mb import holdings
    store, _ = env
    _seed(store, tier="C")  # tier C maximum 2%
    holdings.record(store, "ALPHA", "buy", 40, 100, _days_ago(10)[:10])  # ₹4,000
    store.set("control", "portfolio", {"capital": 100000})
    h = _signal(store)
    assert h["weight"] == 4.0 and h["signal"] == "TRIM" and "over 1.5x the tier C maximum" in h["reasons"][0]


def test_portfolio_agent_tickets_follow_signals(env):
    from mb import holdings
    from mb.agents import portfolio
    store, _ = env
    _seed(store, price=100, base=110)  # 1.1x: TRIM
    holdings.record(store, "ALPHA", "buy", 10, 100, _days_ago(10)[:10])
    out = portfolio.run(store, LOG)
    assert out["signals"]["TRIM"] == 1
    tick = [p for p in store.list("proposals") if p.get("action") == "trim"]
    assert len(tick) == 1 and tick[0]["status"] == "pending" and "1.1x" in tick[0]["reason"]
    store.set("memos", "ALPHA", {"valuation": {"base_3y": 160}}, merge=True)  # 1.6x now: HOLD
    portfolio.run(store, LOG)
    assert store.get("proposals", tick[0]["id"])["status"] == "withdrawn"


def test_held_stock_always_gets_full_analysis(env):
    from mb.agents._context import analyst_bands
    store, _ = env
    store.set("holdings", "OLDIE", {"symbol": "OLDIE", "lots": []})
    assert analyst_bands(store, [], {})["OLDIE"] == {"band": "deep", "why": "you hold it"}


def test_portfolio_pages_private_and_record_from_stock_page(portal):
    pa, client, _ = portal
    store = pa.get_store()
    _seed(store)
    a = client(ADMIN)
    r = a.post("/portfolio/trade", data={"symbol": "alpha", "qty": "10", "price": "100", "when": "2026-12-01",
                                         "to": "stock"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/stock/ALPHA?msg=") \
        and r.headers["location"].endswith("#holding")
    page = a.get("/portfolio").text
    assert "Alpha Ltd" in page and 'class="sig' in page and "Record a trade" in page
    stock = a.get("/stock/ALPHA").text
    assert "Your holding" in stock and "What would break it" in stock and "promoter pledge" in stock
    assert "holding" in a.get("/overview").text.lower()
    v = client(VIEWER)
    assert v.get("/portfolio").status_code == 403
    vs = v.get("/stock/ALPHA").text
    assert "Your holding" not in vs and "I bought this" not in vs
    assert ">Portfolio<" not in v.get("/").text
    assert "Unknown stock NOPE" in a.post("/portfolio/trade", data={"symbol": "NOPE", "qty": "1", "price": "1"}).text
    lot = store.get("holdings", "ALPHA")["lots"][0]["id"]
    a.post(f"/portfolio/ALPHA/lot/{lot}/delete", data={"to": "stock"})
    assert store.get("holdings", "ALPHA")["lots"] == []


def test_approve_with_quantity_records_the_trade(portal):
    pa, client, _ = portal
    store = pa.get_store()
    _seed(store)
    store.set("proposals", "p1", {"symbol": "ALPHA", "action": "buy starter", "tier": "C", "size_pct": 1,
                                  "status": "pending"})
    client(ADMIN).post("/approvals/p1", data={"decision": "approved", "qty": "5", "price": "98", "when": "2026-12-10"})
    h = store.get("holdings", "ALPHA")
    assert h["qty"] == 5 and h["lots"][0]["date"] == "2026-12-10" and h["signal"]


def test_pages_render_holdings_from_before_the_tracker(portal):
    pa, client, _ = portal
    store = pa.get_store()
    store.set("holdings", "OLD", {"symbol": "OLD", "tier": "B", "size_pct": 2.5, "since": "2026-11-20T10:00:00+00:00"})
    store.set("fundamentals", "OLD", {"name": "Old Ltd", "price": 10})
    a = client(ADMIN)
    assert a.get("/portfolio").status_code == 200  # no thesis, no lots, no signal yet
    assert a.get("/stock/OLD").status_code == 200
    from mb import holdings
    holdings.refresh(store)
    page = a.get("/portfolio")
    assert page.status_code == 200 and "Record what you bought" in page.text
