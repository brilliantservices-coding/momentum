"""Stop-loss GTTs: relay endpoints (Kite mocked), the book-vs-Kite comparison, and LIQUIDBEES funding."""
import json

from mom import orders, stops
from mom.config import DEFAULTS
from tests.test_kite import FakeResp, relay  # noqa: F401  (fixture)


def test_relay_gtt_place_modify_list_delete(relay, monkeypatch):  # noqa: F811
    mod, c, calls = relay
    h = {"x-relay-token": "t0k"}
    c.post("/session", headers=h, json={"request_token": "RT"})
    orig = mod.requests.request

    def fake(method, url, headers=None, timeout=None, **kw):
        if "/gtt/triggers" in url:
            calls.append((method, url, kw.get("data"), headers))
            oco = {"id": 12, "status": "active", "type": "two-leg",
                   "condition": {"tradingsymbol": "MCX", "trigger_values": [3300.0, 5000.0]},
                   "orders": [{"transaction_type": "SELL", "quantity": 10, "price": 3267.0, "product": "CNC"},
                              {"transaction_type": "SELL", "quantity": 10, "price": 5000.0, "product": "CNC"}]}
            if method == "GET" and url.endswith("/gtt/triggers/12"):
                return FakeResp({"data": oco})
            if method == "GET" and url.endswith("/gtt/triggers/7"):
                return FakeResp({"data": {"id": 7, "type": "single", "condition": {"tradingsymbol": "MCX"}}})
            if method == "GET":
                return FakeResp({"data": [
                    {"id": 7, "status": "active", "type": "single",
                     "condition": {"tradingsymbol": "MCX", "trigger_values": [3295.05]},
                     "orders": [{"transaction_type": "SELL", "quantity": 10, "price": 3262.1, "product": "CNC"}]},
                    {"id": 8, "status": "triggered", "condition": {"tradingsymbol": "X", "trigger_values": [1]}, "orders": [{}]}]})
            return FakeResp({"data": {"trigger_id": 7 if method == "PUT" else 9}})
        return orig(method, url, headers=headers, timeout=timeout, **kw)

    monkeypatch.setattr(mod.requests, "request", fake)
    csv_resp = FakeResp(None)
    csv_resp.text = ("instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,"
                     "instrument_type,segment,exchange\n1,1,MCX,MCX,0,,0,0.1,1,EQ,NSE,NSE\n"
                     "2,2,CHEAP,CHEAP,0,,0,0.01,1,EQ,NSE,NSE\n")
    mod._tick_cache.clear()
    monkeypatch.setattr(mod.requests, "get", lambda *a, **k: csv_resp)
    lst = c.post("/gtt-list", headers=h).json()["triggers"]
    assert lst == [{"gtt_id": 7, "symbol": "MCX", "status": "active", "type": "single", "trigger": 3295.05,
                    "side": "SELL", "qty": 10, "price": 3262.1, "product": "CNC", "target": None}]
    r = c.post("/gtt", headers=h, json={"symbol": "mcx", "qty": 10, "trigger": 3539.0, "last_price": 4112.3}).json()
    post = calls[-1]
    # MCX trades in 0.10 ticks: 1% under 3539 = 3503.61, rounded down to 3503.6
    assert post[0] == "POST" and r["gtt_id"] == 9 and r["price"] == 3503.6 and r["tick"] == 0.1
    cond, order = json.loads(post[2]["condition"]), json.loads(post[2]["orders"])[0]
    assert cond["trigger_values"] == [3539.0] and cond["tradingsymbol"] == "MCX"
    assert order["transaction_type"] == "SELL" and order["product"] == "CNC" and order["quantity"] == 10
    r = c.post("/gtt", headers=h, json={"symbol": "MCX", "qty": 10, "trigger": 3600, "last_price": 4112.3, "gtt_id": 7}).json()
    assert calls[-1][0] == "PUT" and calls[-1][1].endswith("/gtt/triggers/7") and r["modified"]
    assert calls[-1][2]["type"] == "single" and r["type"] == "single"
    # a two-leg (OCO) GTT stays two-leg: new stop and qty, target leg kept
    r = c.post("/gtt", headers=h, json={"symbol": "MCX", "qty": 8, "trigger": 3600, "last_price": 4112.3, "gtt_id": 12}).json()
    put = calls[-1]
    assert put[0] == "PUT" and put[1].endswith("/gtt/triggers/12") and put[2]["type"] == "two-leg"
    assert json.loads(put[2]["condition"])["trigger_values"] == [3600.0, 5000.0]
    legs = json.loads(put[2]["orders"])
    assert [(o["quantity"], o["price"]) for o in legs] == [(8, 3564.0), (8, 5000.0)]
    assert r["type"] == "two-leg" and r["target"] == 5000.0
    # price already above the target: refused rather than sent
    assert c.post("/gtt", headers=h, json={"symbol": "MCX", "qty": 8, "trigger": 3600, "last_price": 5100,
                                           "gtt_id": 12}).status_code == 400
    assert c.post("/gtt", headers=h, json={"symbol": "TCS", "qty": 8, "trigger": 3600, "last_price": 4100,
                                           "gtt_id": 12}).status_code == 400  # GTT for another stock
    assert c.post("/gtt", headers=h, json={"symbol": "MCX", "qty": 10, "trigger": 4200, "last_price": 4112.3}).status_code == 400
    # a trigger off the tick is aligned down, and the limit too
    r = c.post("/gtt", headers=h, json={"symbol": "MCX", "qty": 10, "trigger": 3539.07, "last_price": 4112.3}).json()
    assert r["trigger"] == 3539.0 and r["price"] == 3503.6
    r = c.post("/gtt", headers=h, json={"symbol": "CHEAP", "qty": 10, "trigger": 101.37, "last_price": 120}).json()
    assert r["trigger"] == 101.37 and r["price"] == 100.35 and r["tick"] == 0.01
    # instrument list unavailable: a safe coarser tick (0.50 between 1,000 and 5,000) is used
    mod._tick_cache.clear()
    monkeypatch.setattr(mod.requests, "get", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    r = c.post("/gtt", headers=h, json={"symbol": "MCX", "qty": 10, "trigger": 3539.07, "last_price": 4112.3}).json()
    assert r["trigger"] == 3539.0 and r["price"] == 3503.5 and r["tick"] == 0.5
    assert c.post("/gtt", json={"symbol": "MCX", "qty": 1, "trigger": 1, "last_price": 2}).status_code == 401
    assert c.post("/gtt-delete", headers=h, json={"gtt_id": 7}).json()["deleted"]
    assert calls[-1][0] == "DELETE"


def test_stops_build():
    book = {"positions": {"MCX": {"qty": 10, "entry": 3539.0, "stop": 3539.0},
                          "NEWBUY": {"qty": 5, "entry": 100.0, "stop": 92.0},
                          "SAME": {"qty": 4, "entry": 50.0, "stop": 45.0},
                          "PENDING": {"qty": 3, "entry": 10.0, "stop": 9.0},
                          "LIQUIDBEES": {"qty": 500, "entry": 1000.0, "stop": 0, "liquid": True}}}
    holdings = [{"symbol": "MCX", "qty": 10, "last": 4112.3}, {"symbol": "NEWBUY", "qty": 5, "last": 101},
                {"symbol": "SAME", "qty": 4, "last": 52}, {"symbol": "OLD", "qty": 0, "last": 1}]
    gtts = [{"gtt_id": 7, "symbol": "MCX", "side": "SELL", "qty": 10, "trigger": 3295.05},
            {"gtt_id": 8, "symbol": "SAME", "side": "SELL", "qty": 4, "trigger": 45.0},
            {"gtt_id": 9, "symbol": "OLD", "side": "SELL", "qty": 3, "trigger": 1.0}]
    out = stops.build(book, {}, holdings, gtts)
    by = {r["symbol"]: r for r in out["rows"]}
    assert "LIQUIDBEES" not in by
    assert by["MCX"]["action"] == "UPDATE" and by["MCX"]["gtt_id"] == 7
    assert by["NEWBUY"]["action"] == "PLACE" and by["SAME"]["action"] == "OK" and by["PENDING"]["action"] == "WAIT"
    assert [g["gtt_id"] for g in out["orphans"]] == [9] and out["todo"] == 2
    picked = stops.parse({"gtt_MCX": "on", "gtt_SAME": "on", "gttdel_9": "on"}, out)
    assert [(p["op"], p["symbol"]) for p in picked] == [("UPDATE", "MCX"), ("DELETE", "OLD")]
    assert picked[0]["trigger"] == 3539.0 and picked[0]["last_price"] == 4112.3
    assert stops.build(book, {}, holdings, None)["rows"][0]["action"] == "UNKNOWN"


def test_stops_follow_zerodha_holdings():
    from mom.config import DEFAULTS as D
    holdings = [{"symbol": "MCX", "qty": 10, "avg": 3539.0, "last": 4112.3},     # +16%: trails to max(avg, 3-week low)
                {"symbol": "NEWBUY", "qty": 5, "avg": 100.0, "last": 101},        # stop from the portal buy order
                {"symbol": "RANKED", "qty": 7, "avg": 200.0, "last": 210},         # no history: ranking's initial stop
                {"symbol": "OWN", "qty": 3, "avg": 50.0, "last": 52},              # no history, not ranked: 8% under avg
                {"symbol": "FAMILY", "qty": 100, "avg": 10.0, "last": 20},         # keep-out: ignored
                {"symbol": "LIQUIDBEES", "qty": 5, "avg": 1000.0, "last": 1000}]
    gtts = [{"gtt_id": 7, "symbol": "MCX", "side": "SELL", "qty": 10, "trigger": 3700.0},
            {"gtt_id": 8, "symbol": "FAMILY", "side": "SELL", "qty": 100, "trigger": 9.0},
            {"gtt_id": 9, "symbol": "GONE", "side": "SELL", "qty": 3, "trigger": 1.0}]
    screen = {"rows": [{"s": "MCX", "lo3": 3850.2}, {"s": "RANKED", "lo3": 190}]}
    week = {"targets": {"rows": [{"symbol": "RANKED", "stop": 193.21}]}}
    orders = [{"symbol": "NEWBUY", "side": "BUY", "stop": 92.0, "status": "COMPLETE"},
              {"symbol": "NEWBUY", "side": "BUY", "stop": 80.0, "status": "COMPLETE"}]
    out = stops.build_from_kite(holdings, gtts, screen, week, orders, {"positions": {}}, dict(D), {"FAMILY"})
    by = {r["symbol"]: r for r in out["rows"]}
    assert set(by) == {"MCX", "NEWBUY", "RANKED", "OWN"}
    assert by["MCX"]["stop"] == 3850.0 and by["MCX"]["action"] == "UPDATE" and "trailing" in by["MCX"]["basis"]
    assert by["NEWBUY"]["stop"] == 92.0 and by["NEWBUY"]["action"] == "PLACE"
    assert by["RANKED"]["stop"] == 193.2 and by["OWN"]["stop"] == 46.0
    assert [g["gtt_id"] for g in out["orphans"]] == [9]
    # stops only move up: a higher existing GTT is kept
    gtts[0]["trigger"] = 3900.0
    out = stops.build_from_kite(holdings, gtts, screen, week, orders, {"positions": {}}, dict(D), {"FAMILY"})
    assert {r["symbol"]: r for r in out["rows"]}["MCX"]["action"] == "OK"


def test_buys_funded_from_liquidbees():
    book = {"cash": 5_000, "positions": {"LIQUIDBEES": {"qty": 790, "entry": 1000.0, "stop": 0, "liquid": True}}}
    cfg = dict(DEFAULTS)
    buys = [{"symbol": "A", "side": "BUY", "qty": 10, "price": 4000.0, "value": 40_000.0}]
    f = orders.fund_from_liquid(buys, book, cfg, 1000.0, 1_000_000)
    assert f["symbol"] == "LIQUIDBEES" and f["side"] == "SELL" and f["qty"] * f["price"] >= 40_000 + 10_000 - 5_000
    sells = buys + [{"symbol": "B", "side": "SELL", "qty": 100, "price": 500.0, "value": 50_000.0}]
    assert orders.fund_from_liquid(sells, book, cfg, 1000.0, 1_000_000) is None
