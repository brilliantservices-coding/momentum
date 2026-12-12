"""Scoring v3 beside v2: model and stage from data, modest stage tilts, liquidity gate by market cap, pages."""
from mb import v3
from mb.rules import liquidity_bands, liquidity_min_cr, pass1


def test_business_model_from_playbook_and_industry():
    assert v3.business_model({"industry": "Specialty Chemicals"}, "chemicals") == "capacity"
    assert v3.business_model({"industry": "Aerospace & Defence"}, "capital_goods") == "order_book"
    assert v3.business_model({"industry": "Power Transmission"}, "power") == "regulated"
    assert v3.business_model({"industry": "Housing Finance"}, "lender") == "balance_sheet"


def test_stages():
    inv = {"capex_to_depreciation": 3.0, "roce_3y_avg": 16}
    assert v3.stage("capacity", inv)["stage"] == "investing"
    ob = v3.stage("order_book", {"revenue": 1000, "roce_3y_avg": 14},
                  [{"type": "order_book", "value": "4,200", "unit": "Rs crore"}])
    assert ob["stage"] == "investing" and "4.2x" in ob["why"]
    assert v3.stage("capacity", {"revenue_acceleration": 8, "qtr_acceleration": 3, "margin_delta": 1.5})["stage"] == "inflecting"
    assert v3.stage("asset_light", {"sales_cagr_3y": 22, "roce_3y_avg": 30, "cfo_3y": 500})["stage"] == "compounding"
    assert v3.stage("brand", {"sales_cagr_3y": 6, "revenue_growth_1y": 5, "reinvestment_rate": 10})["stage"] == "mature"
    assert v3.stage("commodity", {"roce": 32, "roce_3y_avg": 18})["stage"] == "cyclical_peak"
    assert v3.stage("capacity", {"roce_3y_avg": 4, "qtr_margin_delta": 2})["stage"] == "turnaround"
    assert v3.stage("capacity", {})["stage"] == "unclear"


def test_tilts_are_modest_and_keep_total():
    w = {"theme": 15, "financial": 20, "management": 15, "visibility": 20, "ecosystem": 10, "valuation": 10,
         "governance": 10}
    for st in v3.TILTS:
        t = v3.tilted(w, st)
        assert abs(sum(t.values()) - 100) < 0.01
        assert all(abs(t[k] - w[k]) <= 5 for k in w) and t["governance"] >= w["governance"]
    assert v3.tilted(w, "investing")["visibility"] == 25 and v3.tilted(w, "unclear") == w


def test_shadow_score_softens_model_normal_flags_and_guards_hype():
    w = {"theme": 15, "financial": 20, "management": 15, "visibility": 20, "ecosystem": 10, "valuation": 10,
         "governance": 10}
    score = {"weights": w, "families": {k: 0.8 * v for k, v in w.items()}, "unverified": [],
             "evidence_confidence": "Moderate", "convergence_passed": False, "base_multiple": 2.0}
    fund = {"industry": "Civil Construction", "revenue": 1000, "roce_3y_avg": 15, "interest_coverage": 5}
    facts = [{"type": "order_book", "value": "3000", "unit": "cr"}]
    alerts = [{"rule": "profit_without_cash", "severity": "hard", "status": "open"}]
    out = v3.shadow(score, {}, fund, "capital_goods", alerts, facts)
    assert out["model"] == "order_book" and out["stage"] == "investing"
    assert out["score_v3"] > 0 and any("counted soft" in n for n in out["notes_v3"])
    no_demand = v3.shadow(score, {}, {**fund, "interest_coverage": 2}, "capital_goods", [],
                          [{"type": "order_book", "value": "3000", "unit": "cr"}])
    assert no_demand["tier_v3"] == "C" and any("interest cover" in n for n in no_demand["notes_v3"])
    assert "score_v3" not in v3.shadow({**score, "depth": "triage"}, {}, fund, "capital_goods")


def test_liquidity_gate_scales_with_market_cap():
    assert liquidity_min_cr(800) == 0.25 and liquidity_min_cr(3000) == 0.5 and liquidity_min_cr(20000) == 1.0
    bands = liquidity_bands({"liq_small_cap_cr": 2000, "liq_small_lakh": 10})
    assert liquidity_min_cr(1500, bands) == 0.1
    small = {"mcap": 800, "avg_traded_value_cr": 0.3}
    assert pass1(small)["gates"]["liquidity"] is True
    assert pass1({**small, "mcap": 6000})["gates"]["liquidity"] is False


def test_compare_page_and_ideas_column(env):
    from fastapi.testclient import TestClient

    import portal.app as pa
    store = pa.get_store()
    store.set("scores", "AAA", {"name": "Aaa Ltd", "score": 55, "tier": "C", "score_v3": 63, "tier_v3": "B",
                                "stage": "investing", "model": "capacity", "base_multiple": 2.0})
    c = TestClient(pa.app)
    page = c.get("/compare").text
    assert "v2 vs v3 scores" in page and "Investing" in page and "+8.0" in page
    assert "v3 column" in c.get("/ideas").text
    assert ">63<" in c.get("/ideas?v3=1").text.replace(" <span", "<")


def test_stock_page_shows_v3(env):
    from fastapi.testclient import TestClient

    import portal.app as pa
    store = pa.get_store()
    store.set("candidates", "BBB", {"name": "Bbb Ltd", "passed": True})
    store.set("scores", "BBB", {"name": "Bbb Ltd", "score": 55, "tier": "C", "score_v3": 61, "tier_v3": "C",
                                "stage": "inflecting", "model": "brand", "stage_why": "growth accelerating"})
    store.set("memos", "BBB", {"company_primer": "Makes biscuits.", "families": {}})
    page = TestClient(pa.app).get("/stock/BBB").text
    assert "v3: 61" in page and "Brand and distribution" in page and "Inflecting" in page
