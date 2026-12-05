import logging

import pandas as pd
import pytest

LOG = logging.getLogger("t")
YEARS = pd.to_datetime(["2026-03-31", "2025-03-31", "2024-03-31", "2023-03-31"])
CR = 1e7


def frame(rows):
    return pd.DataFrame({k: [v * CR if v is not None else float("nan") for v in vals] for k, vals in rows.items()},
                        index=YEARS).T


INCOME = frame({"Total Revenue": [1000, 800, 650, 500], "Net Income": [120, 90, 70, 50],
                "EBITDA": [200, 160, 130, 100], "EBIT": [170, 135, 110, 85], "Cost Of Revenue": [600, 500, 400, 300]})
BALANCE = frame({"Total Assets": [1200, 1000, 900, 800], "Current Liabilities": [300, 250, 250, 200],
                 "Total Debt": [100, 120, 130, 150], "Cash And Cash Equivalents": [50, 40, 30, 20],
                 "Stockholders Equity": [700, 600, 500, 450], "Accounts Receivable": [160, 140, 120, 100],
                 "Inventory": [90, 80, 70, 60], "Construction In Progress": [30, 10, 5, 5]})
BALANCE.loc["Ordinary Shares Number"] = [10e7, 10e7, 9.8e7, 9.5e7]
CASH = frame({"Operating Cash Flow": [150, 120, 100, 80]})
INFO = {"longName": "Alpha Precision Ltd", "currentPrice": 500.0, "marketCap": 3200 * CR, "trailingPE": 24.0,
        "heldPercentInsiders": 0.58, "averageVolume": 200000}


def test_metrics_match_screener_shape():
    from mb.rules import pass1
    from mb.yahoo import metrics
    m = metrics(INFO, INCOME, BALANCE, CASH)
    assert m["mcap"] == 3200 and m["pe"] == 24 and m["promoter"] == pytest.approx(58)
    assert m["sales_cagr_3y"] == pytest.approx(25.99, abs=0.01)
    assert m["roce"] == pytest.approx(100 * 170 / 900, abs=0.01)
    assert m["cfo_3y"] == 370 and m["ebitda_3y"] == 490 and m["profit_3y"] == 280
    assert m["debt"] == 100 and m["cash"] == 50 and m["net_worth"] == 700
    assert m["debtor_days"] == pytest.approx(58.4) and m["shares_3y_back"] == 9.5e7
    assert m["avg_traded_value_cr"] == pytest.approx(10.0)
    res = pass1(m)
    assert res["known"] == 7 and res["passed"]


def test_metrics_tolerate_missing_statements():
    from mb.yahoo import metrics
    m = metrics({"marketCap": 900 * CR}, None, pd.DataFrame(), None)
    assert m["mcap"] == 900 and m["sales_cagr_3y"] is None and m["debt"] is None


def test_fundamentals_agent(env):
    from mb.agents import fundamentals
    from mb.yahoo import metrics
    store, _ = env
    for s in ["ALPHA", "BIGCO", "GONE", "BROKEN"]:
        store.set("universe", s, {"name": s})

    def fake(sym, lo, hi, light=False):
        if sym == "GONE":
            return None
        if sym == "BROKEN":
            raise ValueError("boom")
        if sym == "BIGCO":
            return {"mcap": 90000.0, "name": "Big", "out_of_range": True}
        return metrics(INFO, INCOME, BALANCE, CASH)
    out = fundamentals.run(store=store, log=LOG, fetch=fake)
    assert out["symbols"] == 4 and out["with_statements"] == 1 and out["not_found"] == 2 and out["errors"] == 1
    assert store.get("fundamentals", "ALPHA")["source"] == "yahoo"
    ctl = store.get("control", "fundamentals")
    assert ctl["source"] == "yahoo" and ctl["rows"] == 2 and ctl["complete"]

    from mb.agents import screener
    assert screener.run(store=store, log=LOG)["passed"] == 1  # ALPHA passes, BIGCO fails the mcap gate

    from fastapi.testclient import TestClient
    from portal.app import app
    page = TestClient(app).get("/").text
    assert "Fundamentals</strong> updated" in page and "Yahoo Finance (weekly agent)" in page


TL = b'''"Sl No","Stock","LTP","NSE Code","BSE Code","ISIN","LT Debt To Equity Ann ","Promoter holding pledge percentage % Qtr","ROCE Ann  3Y Avg %"
"1","Alpha Precision Ltd.","510.5","ALPHA","500001","INE000A01011","0.12","25.5","19.2"
'''


def test_trendlyne_overlay_wins_both_orders(env):
    import logging

    from mb.agents import fundamentals, screener
    from mb.yahoo import metrics
    store, blob = env
    store.set("universe", "ALPHA", {"name": "A"})
    fake = lambda sym, lo, hi, light=False: metrics(INFO, INCOME, BALANCE, CASH)  # noqa: E731
    fundamentals.run(store=store, log=LOG, fetch=fake)
    assert store.get("fundamentals", "ALPHA").get("pledge") is None
    blob.put("inbox/fundamentals/trendlyne-20261107.csv", TL)  # the Friday desktop task's upload
    screener.run(store=store, log=logging.getLogger("t"))
    f = store.get("fundamentals", "ALPHA")
    assert f["pledge"] == 25.5 and f["price"] == 510.5 and f["sales_cagr_3y"] is not None  # merged, not replaced
    assert store.get("alerts", "ALPHA-pledge_above_20")["severity"] == "hard"  # forensic ran after the import
    assert not store.get("candidates", "ALPHA")["passed"]
    assert blob.list("inbox/fundamentals/") == []
    fundamentals.run(store=store, log=LOG, fetch=fake)  # next Yahoo refresh keeps Trendlyne's fields
    assert store.get("fundamentals", "ALPHA")["pledge"] == 25.5
    assert store.get("control", "fundamentals_upload")["file"].startswith("trendlyne")


def test_trendlyne_data_downloader_xlsx():
    import io

    from mb.fundamentals import parse
    from mb.rules import pass1
    cols = ["Stock Name", "NSE Code", "BSE Code", "Stock Code", "ISIN", "Industry Name", "sector_name", "Current Price",
            "Market Capitalization", "Market Capitalization", "PE TTM Price to Earnings", "ROCE Annual %", "ROCE Annual 3Yr Avg %",
            "Revenue Annual 3Yr Growth %", "Net Profit 3Yr Growth %", "Revenue Growth Qtr YoY %",
            "Cash from Operating Activity Annual", "Operating Cash Flow 3Yr Growth %", "EBITDA Annual",
            "Net Profit Annual", "Operating Revenue Annual", "Total Debt Annual", "Cash Plus Cash Equivalents Annual",
            "Total Debt to Total Equity Annual", "Total ShareHolders Funds Annual",
            "Contingent Liabilities plus Commitments Annual", "Capital Work In Progress Annual",
            "Trade Receivables Annual", "Inventory Turnover Ratio Annual", "Number Of Shares Qtr End",
            "Month Volume Avg", "Promoter holding latest %", "Promoter holding change 4Qtr %",
            "Promoter holding pledge percentage % Qtr", "Promoter pledge change QoQ %"]
    row = ["Alpha Precision Ltd.", "ALPHA", 500001, "A1", "INE000A01011", "Auto Parts", "Auto", 510.5, 3200, 3200, 24,
           21, 19.5, 22, 28, 30, 6, 150, 18, 1000, 900, 100, 50, 0.14, 700, 40, 30, 160, 8, 6.3, 200000, 58, 0.5, 6,
           2]
    buf = io.BytesIO()
    pd.DataFrame([row], columns=cols).to_excel(buf, index=False)
    recs, rep = parse(buf.getvalue(), "trendlyne.xlsx")
    a = recs["ALPHA"]
    assert a["pe"] == 24 and a["roce"] == 21 and a["roce_3y_avg"] == 19.5 and a["sales_cagr_3y"] == 22
    assert a["debtor_days"] == pytest.approx(64.9) and a["inventory_days"] == pytest.approx(45.6)
    assert a["pledge"] == 6 and a["pledge_prev"] == 4 and a["promoter"] == 58 and a["promoter_change"] == 0.5
    assert a["debt"] == 100 and a["net_worth"] == 700 and a["mcap"] == 3200
    assert "receivables" not in a and "cfo_3y" not in a  # annual CFO is not a 3-year sum, so it isn't mapped
    assert "revenue_annual" not in rep["recognised"] and "pledge" in rep["recognised"]
    assert {"debtor_days", "inventory_days", "avg_traded_value_cr", "pe"} <= set(rep["recognised"])
    assert a["shares_now"] == 6.3 and "debtor_days" not in rep["missing"] and a["bse_code"] == "500001"
    assert pass1(a)["known"] >= 4
    # A title row above the header (some exports) is skipped.
    buf2 = io.BytesIO()
    pd.DataFrame([["Trendlyne Data Downloader"] + [None] * 2, ["NSE Code", "Stock Name", "PE TTM"], ["BETA", "Beta", 12]]
                 ).to_excel(buf2, index=False, header=False)
    assert parse(buf2.getvalue(), "t.xlsx")[0]["BETA"]["pe"] == 12


def test_refresh_plan_skips_and_light_refreshes(env, monkeypatch):
    from mb.agents import fundamentals
    monkeypatch.setattr(fundamentals, "FRESH_HOURS", 0)  # this test is about the weekly plan
    from mb.yahoo import info_fields, metrics
    store, _ = env
    for s in ["ALPHA", "BIGCO", "TINY", "RESULTS"]:
        store.set("universe", s, {"name": s})
    calls = []

    def fake(sym, lo, hi, light=False):
        calls.append((sym, light))
        if sym == "TINY":
            return {"mcap": 50.0, "out_of_range": True}
        if light:
            return {**info_fields({**INFO, "currentPrice": 600.0}), "light": True}
        return metrics(INFO, INCOME, BALANCE, CASH)
    first = fundamentals.run(store=store, log=LOG, fetch=fake)
    assert first["planned"] == {"full": 4, "light": 0, "skip": 0, "fresh": 0} and first["with_statements"] == 3  # big caps too
    store.set("filings", "f1", {"symbol": "RESULTS", "category": "Outcome of Board Meeting",
                                "subject": "Unaudited Financial Results for Q2", "ingested": "2099-01-01T00:00:00+00:00"})
    calls.clear()
    second = fundamentals.run(store=store, log=LOG, fetch=fake)
    assert second["planned"] == {"full": 1, "light": 2, "skip": 1, "fresh": 0}
    assert sorted(calls) == [("ALPHA", True), ("BIGCO", True), ("RESULTS", False)]
    a = store.get("fundamentals", "ALPHA")
    assert a["price"] == 600.0 and a["roce"] is not None  # light refresh kept the statement fields


def test_yahoo_run_stops_when_refused(env, monkeypatch):
    from mb.agents import fundamentals as agent
    store, _ = env
    monkeypatch.setattr(agent, "PAUSE_S", 0)
    for i in range(40):
        store.set("universe", f"S{i}", {"symbol": f"S{i}"})
    calls = []

    def refuse(sym, lo, hi, light=False):
        calls.append(sym)
        raise RuntimeError("HTTP Error 401: Unauthorized Invalid Crumb")
    out = agent.run(store=store, log=logging.getLogger("t"), fetch=refuse)
    assert out["yahoo_cut_off"] and not out["complete"] and len(calls) < 40


def test_rerun_same_week_only_fetches_pending(env, monkeypatch):
    from mb.agents import fundamentals as agent
    from mb.yahoo import metrics
    store, _ = env
    for s in ["A", "B", "C"]:
        store.set("universe", s, {"symbol": s})
    calls = []

    def fake(sym, lo, hi, light=False):
        calls.append(sym)
        if sym == "C" and len(calls) <= 3:
            raise RuntimeError("timeout")
        return metrics(INFO, INCOME, BALANCE, CASH)
    agent.run(store=store, log=LOG, fetch=fake)
    calls.clear()
    out = agent.run(store=store, log=LOG, fetch=fake)
    assert calls == ["C"] and out["planned"]["fresh"] == 2
    monkeypatch.setenv("MB_REDO", "1")
    calls.clear()
    agent.run(store=store, log=LOG, fetch=fake)
    assert sorted(calls) == ["A", "B", "C"]


def test_interest_coverage_and_negative_cash_years():
    from mb.yahoo import metrics
    inc = INCOME.copy()
    inc.loc["Interest Expense"] = [100 * CR, 90 * CR, 80 * CR, 70 * CR]
    neg = frame({"Operating Cash Flow": [-10, -5, -1, 40]})
    m = metrics(INFO, inc, BALANCE, neg)
    assert m["interest_coverage"] == pytest.approx(1.7) and m["cfo_negative_3y"] is True
    m = metrics(INFO, INCOME, BALANCE, CASH)
    assert m["interest_coverage"] is None and m["cfo_negative_3y"] is False


def test_trendlyne_early_reject_columns():
    from mb.fundamentals import parse
    csv = ("NSE Code,Stock Name,Piotroski Score,Interest Coverage Ratio Annual,ASM/GSM,"
           "Cash from Operating Activity Annual,Cash from Operating Activity Annual 1Yr Ago,"
           "Cash from Operating Activity Annual 2Yr Ago\n"
           "AAA,Aaa,2,1.4,ASM Stage 2,-5,-3,-1\nBBB,Bbb,7,9,,10,-3,4\n").encode()
    out, rep = parse(csv, "t.csv")
    assert out["AAA"]["piotroski"] == 2 and out["AAA"]["interest_coverage"] == 1.4
    assert out["AAA"]["surveillance"] == "ASM Stage 2" and out["AAA"]["cfo_negative_3y"] is True
    assert out["BBB"]["cfo_negative_3y"] is False and out["BBB"]["surveillance"] is None
    assert {"piotroski", "interest_coverage", "surveillance", "cfo_negative_3y"} <= set(rep["recognised"])


def test_trendlyne_asm_gsm_stage_columns():
    from mb.fundamentals import parse
    from mb.rules import pass1
    csv = ("NSE Code,Stock Name,ASM Long term stage,ASM Short term stage,GSM stage\n"
           "AAA,Aaa,-1,1,-1\nBBB,Bbb,-1,-1,-1\n").encode()
    out, rep = parse(csv, "t.csv")
    assert out["AAA"]["surveillance"] == "ASM short term stage 1" and out["BBB"]["surveillance"] == "No"
    assert pass1(out["AAA"])["gates"]["no_surveillance"] is False
    assert pass1(out["BBB"])["gates"]["no_surveillance"] is True
    assert "surveillance" in rep["recognised"]
