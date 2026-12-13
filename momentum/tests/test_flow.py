"""End to end in local mode: the Friday ranking run and the portal pages."""
from datetime import date

from fastapi.testclient import TestClient

from mom import weekly
from mom.book import get_book
from mom.store import get_store
from synth import market, sectors


def test_weekly_run_ranks_without_touching_holdings():
    px = market()
    store = get_store()
    store.set("mom_settings", "current", {"min_turnover_cr": 1.0})
    book_before = get_book(store)
    out = weekly.run(px=px, sectors=sectors(px), today=date(2026, 11, 6))  # Friday evening
    assert out["status"] == "succeeded", out
    wid = out["week"]
    assert wid == "2026-11-06"
    w = store.get("mom_weeks", wid)
    assert w["status"] == "ranked" and w["ranking"] and w["changes"] == []
    t = w["targets"]
    assert t["rows"] and all(r["stop"] < r["close"] and 0 < r["weight_pct"] <= 10 for r in t["rows"])
    assert [r["rank"] for r in t["rows"]] == sorted(r["rank"] for r in t["rows"])
    assert t["allocation"] and t["allocated_pct"] <= t["exposure_cap_pct"]
    assert all(r["status"] == "keep" for r in t["rows"] if r["rank"] > t["top_n"])
    assert get_book(store) == book_before  # the run never changes the book

    from portal.app import app
    client = TestClient(app)
    sc = store.get("mom_screens", wid)
    assert len(sc["rows"]) == 60 and all(len(r["f"]) == len(sc["factors"]) for r in sc["rows"])
    f = w["funnel"]
    assert f[0]["left"] == 60 and all(a["left"] >= b["left"] for a, b in zip(f, f[1:]))
    assert f[-1]["left"] == len(t["allocation"])
    assert f[len(sc["factors"])]["left"] == w["counts"]["passing"]
    for path in ("/", "/weeks", f"/weeks/{wid}", f"/weeks/{wid}/screen", "/book", "/runs", "/settings", "/healthz",
                 "/rebalance"):
        r = client.get(path)
        assert r.status_code == 200, (path, r.text[:500])
    page = client.get(f"/weeks/{wid}").text
    assert "Target list" in page and "Sign off" not in page and "Rebalance my Zerodha" in page
    home = client.get("/").text
    assert "IST" in home and "UTC" not in home and "Next scheduled run" in home and "Fri" in home
    assert "Failed: Weekly RSI above 60" in client.get(f"/weeks/{wid}/screen").text
    assert w["summary"] and any(x["title"] == "Target portfolio" for x in w["summary"])
    assert "No money to manage" in client.get("/rebalance").text  # nothing read from Zerodha yet
    assert weekly.run(px=px, sectors=sectors(px), today=date(2026, 11, 7))["status"] == "succeeded"  # rerun same week


def test_legacy_week_signoff_still_works():
    store = get_store()
    wid = "2026-10-30"
    store.set("mom_weeks", wid, {"week": wid, "status": "pending", "regime": {"regime": "green"}, "counts": {"passing": 1}, "book": {"value": 1e6, "exposure_after_pct": 0, "heat_after_pct": 0, "cash_after": 1e6},
                                 "changes": [{"id": "c1", "type": "buy", "symbol": "S058", "qty": 5, "price": 100.0,
                                              "stop": 92.0, "sector": "IT", "reasons": ["test"]}]})
    from portal.app import app
    client = TestClient(app)
    cash = get_book(store)["cash"]
    form = {"ok_c1": "on", "qty_c1": "7", "price_c1": "101", "note": "test", "action": "signoff"}
    assert client.post(f"/weeks/{wid}/signoff", data=form, follow_redirects=False).status_code == 303
    book = get_book(store)
    assert book["positions"]["S058"]["qty"] == 7 and abs(book["cash"] - (cash - 707)) < 0.01
    assert "not pending" in client.post(f"/weeks/{wid}/signoff", data=form, follow_redirects=True).text
    store.delete("mom_weeks", wid)


def test_settings_and_auth(monkeypatch):
    from portal import app as appmod
    client = TestClient(appmod.app)
    r = client.post("/settings", data={"risk_pct": "0.75", "exclude": "abc, xyz"}, follow_redirects=True)
    assert r.status_code == 200
    s = get_store().get("mom_settings", "current")
    assert s["risk_pct"] == 0.75 and s["exclude"] == "ABC, XYZ"
    assert client.post("/settings", data={"risk_pct": "x"}, follow_redirects=True).text.count("must be a number")
    # cross-site posts and unknown users are blocked
    assert client.post("/settings", data={}, headers={"origin": "https://evil.example"}).status_code == 403
    import dataclasses
    monkeypatch.setattr(appmod, "settings", dataclasses.replace(appmod.settings, allowed_users=("me@x.com",)))
    assert client.get("/", headers={"x-goog-authenticated-user-email": "accounts.google.com:other@x.com"}).status_code == 403
    assert client.get("/", headers={"x-goog-authenticated-user-email": "accounts.google.com:me@x.com"}).status_code == 200
