"""Governance floor: computed from data, missing checks at half weight, analyst adjustment capped and cited."""
import pandas as pd

from mb import governance, yahoo
from mb.scoring import score_memo

CLEAN = {"pledge": 0, "pledge_prev": 0, "promoter_change": 0.5, "debtor_days": 60, "debtor_days_3y_back": 58,
         "cfo_3y": 300, "profit_3y": 320, "m_score": -2.6, "z_score": 4.1, "surveillance": "No",
         "contingent_liabilities": 20, "net_worth": 1000, "revenue": 2000, "sector": "Industrials"}


def test_clean_company_with_full_data_scores_10():
    g = governance.floor(CLEAN, documents=[{"kind": "annual report"}],
                         facts=[{"type": "related_party", "value": "40", "unit": "crore"},
                                {"type": "auditor_remark", "statement": "Unmodified opinion on standalone results"}])
    assert g["coverage"] == 1.0 and g["score10"] == 10 and not g["deductions"]


def test_deductions_add_up_and_events_cap_at_6():
    f = {**CLEAN, "pledge": 12, "pledge_prev": 6, "m_score": -1.2}
    alerts = [{"rule": "regulatory_action", "severity": "hard"}, {"rule": "default", "severity": "hard"},
              {"rule": "rating_downgrade", "severity": "soft"}, {"rule": "auditor_resignation", "severity": "hard",
                                                                  "status": "dismissed"}]
    g = governance.floor(f, alerts=alerts, documents=[{"kind": "annual report"}])
    c = g["checks"]
    assert c["pledge"]["deduction"] == 3 and c["pledge_rising"]["deduction"] == 1
    assert c["events"]["deduction"] == 6 and c["m_score"]["deduction"] == 2
    assert c["auditor"]["status"] == "ok"  # the dismissed alert doesn't count
    assert g["score10"] == 0  # 3+1+6+2 deducted from 10, floored at 0


def test_missing_data_counts_at_half_not_ten():
    g = governance.floor({"sector": "Industrials"})
    assert g["known"] == 0 and g["score10"] == 5.0
    p = governance.points(g, 10)
    assert p["unverified"] and p["points"] == 5.0
    g2 = governance.floor({"pledge": 0, "pledge_prev": 0, "sector": "Industrials"})
    assert 5 < g2["score10"] < 7 and governance.points(g2, 10)["partly_verified"]


def test_lenders_skip_accounting_checks_and_cash_lag_is_soft():
    g = governance.floor({"m_score": 0, "z_score": 0.5}, playbook="lender")
    assert g["checks"]["m_score"]["status"] == "n/a" and g["applicable"] == 9
    dev = governance.floor({"cfo_3y": 1, "profit_3y": 100, "industry": "Real Estate Development"})
    assert dev["checks"]["cash"]["deduction"] == 0.5


def test_related_party_and_qualified_opinion_from_facts():
    g = governance.floor({"revenue": 500}, facts=[
        {"type": "related_party", "statement": "Sales to promoter group entities", "value": "90", "unit": "Rs crore"},
        {"type": "auditor_remark", "statement": "Auditor issued a qualified opinion on inventory valuation"}])
    assert g["checks"]["related_party"]["deduction"] == 2 and g["checks"]["audit_opinion"]["deduction"] == 3


def test_analyst_adjustment_capped_and_needs_reason():
    g = governance.floor(CLEAN, documents=[{"kind": "annual report"}])
    assert governance.points(g, 10, {"adjustment": 5})["adjustment"] == 0
    p = governance.points(g, 20, {"adjustment": -9, "adjustment_reason": "AR FY26 p.80: promoter loan"})
    assert p["adjustment"] == -4 and p["points"] == round(g["score10"] * 2 - 4, 2)


def test_score_memo_replaces_analyst_governance():
    out = {"families": {k: {"points": 7, "evidence": ["x: y"]} for k in
                        ("theme", "financial", "management", "visibility", "ecosystem", "valuation")}
           | {"governance": {"points": 6, "evidence": []}}}
    g = governance.floor({**CLEAN, "pledge": 15}, documents=[{"kind": "annual report"}])
    v2 = score_memo(out, [], governance=g)
    assert v2["score"]["families"]["governance"] == g["score10"] < 7.1
    assert v2["governance"]["floor_points"] == g["score10"]
    assert "governance" not in v2["score"]["unverified"]


def _df(rows):
    return pd.DataFrame({c: [r[i] for r in rows.values()] for i, c in enumerate(["2026", "2025"])},
                        index=list(rows.keys()))


def test_m_and_z_scores_from_statements():
    inc = _df({"Total Revenue": [1200e7, 1000e7], "Cost Of Revenue": [800e7, 650e7], "EBIT": [150e7, 120e7],
               "Net Income": [100e7, 80e7]})
    bal = _df({"Total Assets": [1500e7, 1300e7], "Current Liabilities": [300e7, 280e7],
               "Accounts Receivable": [200e7, 160e7], "Current Assets": [700e7, 600e7], "Net PPE": [600e7, 550e7],
               "Retained Earnings": [500e7, 420e7], "Total Liabilities Net Minority Interest": [600e7, 560e7],
               "Stockholders Equity": [900e7, 740e7], "Total Debt": [200e7, 190e7]})
    cf = _df({"Operating Cash Flow": [110e7, 90e7], "Depreciation And Amortization": [50e7, 45e7]})
    m = yahoo.metrics({"marketCap": 3000e7}, inc, bal, cf)
    assert m["revenue"] == 1200 and -3.0 < m["m_score"] < -1.78 and 3.0 < m["z_score"] < 6.0


def test_stock_page_shows_governance_checks(env):
    from fastapi.testclient import TestClient

    import portal.app as pa
    store = pa.get_store()
    store.set("candidates", "GOV", {"name": "Gov Ltd", "passed": True, "known": 7, "met": 6})
    store.set("fundamentals", "GOV", {**CLEAN, "pledge": 12})
    g = governance.floor({**CLEAN, "pledge": 12})
    store.set("scores", "GOV", {"score": 55, "tier": "C", "families": {"governance": g["score10"]}})
    store.set("memos", "GOV", {"families": {"governance": {"evidence": []}},
                               "governance_scored": {**g, **governance.points(g, 10)}})
    page = TestClient(pa.app).get("/stock/GOV").text
    assert "Computed from data" in page and "Promoter pledge" in page and "−3" in page
    assert ">unverified</sup>" not in page
