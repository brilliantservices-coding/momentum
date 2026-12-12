"""Document evidence: the download list goes to the stocks where documents change decisions, asks only for what is
missing, offers exchange transcript links; extraction reads in the same order; the stock page lists and serves
each document read."""
import json
import logging

LOG = logging.getLogger("test")


def _cand(store, sym, rank_mcap=1000, **kw):
    store.set("candidates", sym, {"name": f"{sym} Ltd", "passed": True, "known": 7, "met": 6, "rules_met": 6,
                                  "health_ok": True, "mcap": rank_mcap, "lane": "compounder", **kw})


def test_download_list_priorities_and_needs(env, monkeypatch):
    from mb.agents import screener
    store, blob = env
    import mb.agents._context as ctx
    syms = ["IDEA", "FIFTY", "PLAIN", "FLAGGED", "DONE"]
    for s in syms:
        _cand(store, s)
    monkeypatch.setattr(ctx, "eligible", lambda store: [{"id": s, "name": f"{s} Ltd"} for s in syms])
    store.set("scores", "IDEA", {"tier": "B", "score": 66})
    store.set("scores", "FIFTY", {"tier": "Research", "score": 51})
    store.set("scores", "DONE", {"tier": "Research", "score": 55})
    store.set("alerts", "FLAGGED-x", {"symbol": "FLAGGED", "severity": "hard", "status": "open"})
    now = "2026-12-10T00:00:00+00:00"
    for k in ("annual-report-FY26", "concall-Q2FY27", "rating-2026"):
        store.set("documents", f"doc-DONE-{k}", {"symbol": "DONE", "file": f"docs/DONE/{k}.pdf", "extracted": now})
    store.set("filings", "t1", {"symbol": "IDEA", "subject": "Transcript of earnings call Q2 FY27", "date": "20-Nov-2026",
                                "attachment": "https://nsearchives.nseindia.com/x.pdf", "ingested": now})
    rows = screener.publish_docs_wanted(store)
    got = {r["symbol"]: r for r in rows}
    assert [r["symbol"] for r in rows][:2] == ["IDEA", "FIFTY"] and "FLAGGED" not in got and "DONE" not in got
    assert got["IDEA"]["priority"] == "idea" and set(got["IDEA"]["need"]) == {"annual-report", "concall", "presentation", "rating"}
    assert got["FIFTY"]["need"] == ["annual-report", "concall", "rating"]
    assert got["IDEA"]["transcript_urls"][0]["url"].endswith("x.pdf")
    assert json.loads(blob.get("docs/wanted.json"))["stocks"][0]["symbol"] == "IDEA"


def test_extraction_reads_in_priority_order(env):
    from mb.agents.extraction import _doc_order
    store, _ = env
    store.set("control", "docs_wanted", {"symbols": ["BBB", "AAA"]})
    docs = ["inbox/docs/AAA/concall-Q2FY27.pdf", "inbox/docs/BBB/annual-report-FY26.pdf",
            "inbox/docs/BBB/concall-Q1FY27.pdf", "inbox/docs/BBB/concall-Q2FY27.pdf", "inbox/docs/ZZZ/rating.pdf"]
    assert _doc_order(store, docs) == ["inbox/docs/BBB/concall-Q2FY27.pdf", "inbox/docs/BBB/concall-Q1FY27.pdf",
                                       "inbox/docs/BBB/annual-report-FY26.pdf", "inbox/docs/AAA/concall-Q2FY27.pdf",
                                       "inbox/docs/ZZZ/rating.pdf"]


def test_stock_page_lists_and_serves_documents(env):
    from fastapi.testclient import TestClient

    import portal.app as pa
    store, blob = pa.get_store(), pa.get_blob()
    _cand(store, "ABC")
    blob.put("docs/ABC/concall-Q2FY27.pdf", b"%PDF-1.4 abc")
    store.set("documents", "doc-ABC-concall-Q2FY27", {"symbol": "ABC", "file": "docs/ABC/concall-Q2FY27.pdf",
                                                      "kind": "concall transcript", "facts": 12,
                                                      "extracted": "2026-12-01T00:00:00+00:00"})
    c = TestClient(pa.app)
    page = c.get("/stock/ABC").text
    assert "concall-Q2FY27.pdf" in page and "12 facts" in page and 'href="#sources"' in page
    r = c.get("/stock/ABC/docs/concall-Q2FY27.pdf")
    assert r.status_code == 200 and r.content.startswith(b"%PDF") and "inline" in r.headers["content-disposition"]
    assert "attachment" in c.get("/stock/ABC/docs/concall-Q2FY27.pdf?download=1").headers["content-disposition"]
    assert c.get("/stock/ABC/docs/..%2F..%2Fsecret").status_code == 404
    assert c.get("/stock/ABC/docs/nope.pdf").status_code == 404
