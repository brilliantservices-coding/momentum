"""Catching early multibaggers (14 Dec 2026): the inflection lane blocks only on real health failures, a
near-breakeven path past the interest-cover gate, triage on rotation, and the missed-winners check."""
from datetime import datetime, timedelta, timezone

from test_read_only import ADMIN, VIEWER
import test_read_only

portal = test_read_only.portal


def _m(**kw):
    """An inflecting mid-cap: demand and margin change signals, healthy unless told otherwise."""
    base = {"mcap": 5000, "avg_traded_value_cr": 50, "revenue_acceleration": 20, "margin_delta": 4,
            "sales_cagr_3y": 22, "revenue_growth_1y": 30, "roce": 12, "ebitda_margin": 15, "opm_qtr": 16,
            "debt": 100, "cash": 50, "ebitda": 400, "promoter": 55, "pledge": 0, "promoter_change": 0,
            "interest_coverage": 8, "piotroski": 6, "cfo_negative_3y": False, "cfo_3y": 600, "pe": 60,
            "sector": "Healthcare", "industry": "Drug Manufacturers"}
    base.update(kw)
    return base


def test_low_promoter_holding_pledge_and_ofs_are_warnings_not_blocks():
    from mb.rules import pass1
    r = pass1(_m(promoter=27.5))  # Laurus-like: professionally run
    assert r["lanes"]["inflection"] and any("promoter holding 28%" in w for w in r["warnings"])
    r = pass1(_m(pledge=7.6))  # Cupid-like
    assert r["lanes"]["inflection"] and any("pledge 7.6%" in w for w in r["warnings"])
    r = pass1(_m(promoter_change=-6.3))  # an offer for sale
    assert r["lanes"]["inflection"] and any("down 6.3 pts" in w for w in r["warnings"])
    assert not pass1(_m(pledge=25))["lanes"]["inflection"]  # over 20% still rejects


def test_debt_for_growth_capex_is_allowed_other_debt_is_not():
    from mb.rules import pass1
    levered = dict(debt=1200, cash=60, ebitda=400)  # net debt 2.85x EBITDA
    assert not pass1(_m(**levered))["lanes"]["inflection"]
    r = pass1(_m(**levered, cwip=300, cwip_prev=120))  # Craftsman-like: building capacity, sales +22%
    assert r["lanes"]["inflection"] and "borrowing to fund growth capex" in r["warnings"]
    assert not pass1(_m(debt=2500, cash=60, ebitda=400, cwip=300, cwip_prev=120))["lanes"]["inflection"]  # 6x


def test_near_breakeven_turnaround_skips_the_loss_gates():
    from mb.rules import early_rejects, near_breakeven, pass1
    ather = _m(ebitda_margin=-10, opm_qtr=-2, qtr_margin_delta=16, margin_delta=12, revenue_growth_1y=35,
               ebitda=-250, interest_coverage=-5, piotroski=2, cfo_negative_3y=True, cfo_3y=-900, cash=2000,
               debt=300)
    assert near_breakeven(ather)
    g = early_rejects(ather)
    assert g["interest_coverage"] is None and g["cfo_positive_recently"] is None and g["piotroski"] is None
    r = pass1(ather)
    assert r["gates"]["interest_coverage"] is None and r["lanes"]["inflection"]
    assert any("near breakeven" in w for w in r["warnings"])
    burning = dict(ather, cash=500, debt=800)  # under two years of burn covered, net debt: still rejected
    assert not near_breakeven(burning) and pass1(burning)["gates"]["interest_coverage"] is False


def test_net_cash_company_is_not_judged_on_interest_cover():
    from mb.rules import early_rejects
    assert early_rejects(_m(interest_coverage=1.2, debt=10, cash=500))["interest_coverage"] is None
    assert early_rejects(_m(interest_coverage=1.2, debt=500, cash=10))["interest_coverage"] is False


def test_triage_rotation_reaches_never_analysed_stocks(env):
    from mb.agents._context import analyst_bands
    store, _ = env
    cands = [{"id": f"S{i:02d}", "research_priority": 100 - i, "passed": True} for i in range(8)]
    store.set("control", "llm", {"analyst_deep_count": 1, "analyst_light_count": 2})
    fresh = datetime.now(timezone.utc).isoformat(timespec="seconds")
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
    scores = {"S01": {"depth": "triage", "analysed": fresh}, "S02": {"depth": "triage", "analysed": fresh},
              "S03": {"depth": "deep", "tier": "Reject", "analysed": fresh}, "S04": {"depth": "triage", "analysed": old}}
    b = analyst_bands(store, cands, scores)
    assert b["S00"]["band"] == "deep"
    assert b["S01"]["why"] == "quick triage on file" and b["S03"]["why"] == "earlier full analysis on file"
    new = sorted(k for k, v in b.items() if v["why"].startswith("next for a quick triage"))
    assert new == ["S05", "S06"]  # never analysed first, by priority, up to 2 per run
    assert b["S04"]["band"] == "tail" and b["S07"]["band"] == "tail"


def test_missed_winners_check(portal):
    pa, client, _ = portal
    store = pa.get_store()
    store.set("candidates", "CUPID", {"name": "Cupid", "passed": False, "met": 3, "known": 7, "lanes":
                                      {"compounder": False, "inflection": False}, "inflection_candidate": True,
                                      "health": {"promoter": False}, "gates": {}, "signal_groups": ["demand"]})
    store.set("candidates", "LALPATHLAB", {"name": "Dr Lal", "passed": True, "met": 6, "known": 7})
    a = client(ADMIN)
    page = a.get("/screens").text
    assert "Missed-winners check" in page and "inflection lane blocked by health check: promoter" in page
    assert "passed, not analysed yet" in page and "not screened" in page
    a.post("/screens/missed", data={"add": "kaynes, aparinds"})
    a.post("/screens/missed", data={"remove": "CUPID"})
    syms = store.get("control", "missed_winners")["symbols"]
    assert "KAYNES" in syms and "APARINDS" in syms and "CUPID" not in syms
    v = client(VIEWER).get("/screens").text
    assert "Missed-winners check" in v and 'action="/screens/missed"' not in v
