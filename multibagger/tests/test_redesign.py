"""Portal redesign: ticket floor and withdrawal, the idea log, viewer preview, stock-name links, citations and
the softer profit-without-cash flag for cash-lag businesses."""
import dataclasses
import logging

import pytest

ADMIN, VIEWER = "shreyas.bhatewara@gmail.com", "viewer@example.com"
LOG = logging.getLogger("test")


def _score(store, sym, tier="A", score=80, bm=2.0, **kw):
    store.set("scores", sym, {"symbol": sym, "name": f"{sym} Ltd", "tier": tier, "score": score,
                              "base_multiple": bm, "redteam_needed": False, **kw})


def test_ticket_floor_and_withdrawal(env):
    from mb.agents import portfolio
    store, _ = env
    _score(store, "CHEAP", bm=2.4)
    _score(store, "AHEAD", bm=0.93)
    _score(store, "NOBASE", bm=None, tier="B", score=70)
    out = portfolio.run(store, LOG)
    pend = {p["symbol"]: p for p in store.list("proposals") if p["status"] == "pending"}
    assert set(pend) == {"CHEAP", "NOBASE"} and out["new_proposals"] == 2  # unknown base case doesn't block
    assert pend["CHEAP"]["memo_link"] == "/stock/CHEAP" and "2.4x" in pend["CHEAP"]["reason"]
    # a duplicate older ticket and a ticket whose stock fell below the floor are withdrawn; a score move refreshes
    store.set("proposals", "CHEAP-old", {"symbol": "CHEAP", "action": "buy starter", "status": "pending",
                                         "tier": "A", "score": 80, "base_multiple": 2.4, "created": "2026-01-01"})
    _score(store, "NOBASE", bm=1.2, tier="B", score=70)
    _score(store, "CHEAP", bm=2.4, score=84)
    out = portfolio.run(store, LOG)
    rows = {p["id"]: p for p in store.list("proposals")}
    assert rows["CHEAP-old"]["status"] == "withdrawn" and "newer ticket" in rows["CHEAP-old"]["withdrawn_why"]
    nob = next(p for p in rows.values() if p["symbol"] == "NOBASE")
    assert nob["status"] == "withdrawn" and "below 1.5x" in nob["withdrawn_why"]
    cheap = next(p for p in rows.values() if p["symbol"] == "CHEAP" and p["status"] == "pending")
    assert cheap["score"] == 84 and cheap.get("refreshed")
    assert out["withdrawn"] == 2 and out["refreshed"] == 1


def test_idea_log_opens_and_closes(env):
    from mb import idealog
    store, _ = env
    store.set("fundamentals", "IDA", {"price": 120.0})
    _score(store, "IDA", tier="B")
    _score(store, "TRI", tier="A", depth="triage")
    assert idealog.update(store) == {"ideas_opened": 1, "ideas_closed": 0}
    assert idealog.update(store) == {"ideas_opened": 0, "ideas_closed": 0}  # never duplicated
    (row,) = store.list("idea_log")
    assert row["symbol"] == "IDA" and row["price"] == 120.0 and row["tier"] == "B" and not row.get("dropped")
    store.set("fundamentals", "IDA", {"price": 150.0})
    _score(store, "IDA", tier="Research", score=55)
    assert idealog.update(store) == {"ideas_opened": 0, "ideas_closed": 1}
    (row,) = store.list("idea_log")
    assert row["drop_price"] == 150.0 and row["drop_tier"] == "Research" and row["price"] == 120.0


def test_cash_lag_businesses_get_a_soft_flag(env):
    from mb.agents import forensic
    from mb.rules import structured_flags
    base = {"cfo_3y": 5, "profit_3y": 400}
    ship = structured_flags({**base, "industry": "Shipbuilding"})
    mfg = structured_flags({**base, "industry": "Auto Parts"})
    shipping = structured_flags({**base, "industry": "Marine Shipping"})
    assert [f["severity"] for f in ship if f["rule"] == "profit_without_cash"] == ["soft"]
    assert [f["severity"] for f in mfg if f["rule"] == "profit_without_cash"] == ["hard"]
    assert [f["severity"] for f in shipping if f["rule"] == "profit_without_cash"] == ["hard"]
    store, _ = env
    store.set("fundamentals", "YARD", {**base, "industry": "Real Estate - Development"})
    store.set("alerts", "YARD-profit_without_cash", {"symbol": "YARD", "rule": "profit_without_cash", "severity": "hard",
                                                    "source": "fundamentals", "status": "open", "detail": "x"})
    forensic.run(store, LOG)
    a = store.get("alerts", "YARD-profit_without_cash")
    assert a["severity"] == "soft" and a.get("regraded") and "soft" in a["detail"]


def test_citations_and_stock_links():
    from portal.app import cite, source_label, stock_name
    assert source_label("fact:doc-X-presentation-Q2FY27-0") == "Investor presentation Q2 FY27"
    assert "fund:" not in cite("Margins rose [fund:financial]")
    html = str(stock_name("ABC", "Abc Industries"))
    assert 'href="/stock/ABC"' in html and "Abc Industries" in html
    assert "finance.yahoo.com" in html and "tradingview.com" in html and "screener.in/company/ABC" in html


@pytest.fixture()
def portal(env, monkeypatch):
    from fastapi.testclient import TestClient

    import portal.app as pa
    monkeypatch.setattr(pa, "settings", dataclasses.replace(
        pa.settings, allowed_users=(ADMIN,), admin_users=(ADMIN,), viewer_users=(VIEWER,)))
    monkeypatch.setattr("mb.control.run_now", lambda *a, **k: "started")

    def client(email):
        return TestClient(pa.app, headers={"x-goog-authenticated-user-email": f"accounts.google.com:{email}"})
    return pa, client


def test_owner_can_preview_the_viewer_site(portal):
    pa, client = portal
    store = pa.get_store()
    _score(store, "ABC", tier="A")
    store.set("memos", "ABC", {"summary": "s", "one_sentence_thesis": "Thesis ABC"})
    owner = client(ADMIN)
    assert ">Settings<" in owner.get("/overview").text
    r = owner.get("/view-as/viewer", headers={"referer": "http://testserver/ideas"}, follow_redirects=False)
    assert r.status_code in (302, 303, 307) and r.headers["location"] == "/ideas"
    home = owner.get("/")
    assert "<h1>Ideas" in home.text and "Back to the owner view" in home.text and ">Settings<" not in home.text
    assert owner.post("/settings", data={"provider": "vertex"}).status_code == 403  # read-only while previewing
    for path in ("/ideas", "/ideas?view=cards", "/screens", "/changes", "/stock/ABC", "/alerts", "/filings"):
        assert owner.get(path).status_code == 200, path
    owner.get("/view-as/owner")
    assert "Back to the owner view" not in owner.get("/overview").text
    v = client(VIEWER)
    assert v.get("/view-as/viewer", follow_redirects=False).status_code == 403  # only owners can switch
    assert v.get("/screens?q=ABC").status_code == 200 and v.get("/stock?q=abc", follow_redirects=False).status_code in (302, 303, 307)
