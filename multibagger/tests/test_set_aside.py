"""Documents and filings that fail extraction twice are set aside for a manual look instead of being retried
every run; the owner can open them, put them back in the queue, or take them off the list."""
import dataclasses
import logging

from tests.test_round2 import _seed_watchlist

LOG = logging.getLogger("test")


def _boom(monkeypatch, fail_on):
    """The model call fails whenever the prompt mentions fail_on."""
    from mb import llm
    real = llm.complete_json

    def fake(system, prompt, **kw):
        if fail_on in prompt:
            raise ValueError("model returned no JSON")
        return real(system, prompt, **kw)
    monkeypatch.setattr(llm, "complete_json", fake)


def test_document_failing_twice_is_set_aside(env, cli, monkeypatch):
    from mb.agents import extraction
    store, blob = env
    _seed_watchlist(store, blob)
    blob.put("inbox/docs/ALPHA/annual-report-FY26.txt", b"BROKEN DOCUMENT")
    blob.put("inbox/docs/ALPHA/concall-Q2FY27.txt", b"Guided 25% volume growth.")
    cli([{"facts": [{"type": "volume_growth", "statement": "25% volume growth"}]}, {"facts": []}])
    _boom(monkeypatch, "BROKEN DOCUMENT")
    out = extraction.run(store=store, log=LOG)
    assert out["documents"] == 1 and out["documents_set_aside"] == 0
    assert blob.list("inbox/docs/") == ["inbox/docs/ALPHA/annual-report-FY26.txt"]  # one failure: tried again next run
    out = extraction.run(store=store, log=LOG)
    assert out["documents_set_aside"] == 1 and blob.list("inbox/docs/") == []
    assert blob.list("set-aside/docs/") == ["set-aside/docs/ALPHA/annual-report-FY26.txt"]
    (rec,) = store.list(extraction.FAILS)
    assert rec["fails"] == 2 and rec["set_aside"] and "no JSON" in rec["last_error"] and rec["symbol"] == "ALPHA"
    # the PC task uploads the same file again: moved straight back, no model call
    blob.put("inbox/docs/ALPHA/annual-report-FY26.txt", b"BROKEN DOCUMENT")
    monkeypatch.setattr("mb.llm.complete_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("model called")))
    out = extraction.run(store=store, log=LOG)
    assert out["documents_set_aside"] == 1 and blob.list("inbox/docs/") == []


def test_bad_filing_is_isolated_and_set_aside(env, cli, monkeypatch):
    from mb.agents import extraction
    store, blob = env
    _seed_watchlist(store, blob)
    for i, subj in enumerate(["Receipt of order worth Rs 50 cr", "BAD FILING capacity expansion"]):
        store.set("filings", f"f{i}", {"symbol": "ALPHA", "subject": subj, "date": "20-Nov-2026",
                                       "ingested": "2026-11-20T10:00:00+00:00"})
    cli([{"facts": [{"filing_id": "f0", "type": "order_win", "statement": "Rs 50 cr order"}]}])
    _boom(monkeypatch, "BAD FILING")
    out = extraction.run(store=store, log=LOG)  # the batch fails, then each filing on its own
    assert store.get("filings", "f0").get("extracted") and not store.get("filings", "f1").get("extracted")
    assert out["filings_set_aside"] == 0
    out = extraction.run(store=store, log=LOG)
    f1 = store.get("filings", "f1")
    assert out["filings_set_aside"] == 1 and f1["set_aside"] and "set aside" in f1["skipped"]
    assert extraction.run(store=store, log=LOG)["filings"] == 0  # not tried again


def test_owner_sees_opens_and_retries_set_aside_items(env, monkeypatch):
    from fastapi.testclient import TestClient

    import portal.app as pa
    from mb.agents import extraction
    store, blob = pa.get_store(), pa.get_blob()
    blob.put("set-aside/docs/ALPHA/annual-report-FY26.pdf", b"%PDF-1.4 x")
    extraction.note_failure(store, "document", "inbox/docs/ALPHA/annual-report-FY26.pdf",
                            {"symbol": "ALPHA", "name": "annual-report-FY26.pdf",
                             "file": "set-aside/docs/ALPHA/annual-report-FY26.pdf", "sha256": "x"}, ValueError("a"))
    extraction.note_failure(store, "document", "inbox/docs/ALPHA/annual-report-FY26.pdf", {}, ValueError("b"))
    store.set("filings", "f9", {"symbol": "ALPHA", "extracted": "x", "skipped": "set aside", "set_aside": "x"})
    for _ in range(2):
        extraction.note_failure(store, "filing", "f9", {"symbol": "ALPHA", "name": "Odd filing", "filing_id": "f9",
                                                       "link": "https://example.com/f9.pdf"}, ValueError("c"))
    c = TestClient(pa.app)
    page = c.get("/data").text
    assert "annual-report-FY26.pdf" in page and "Odd filing" in page and "failed 2×" in page
    assert "2 documents set aside" in c.get("/overview").text
    doc = next(r for r in store.list(extraction.FAILS) if r["kind"] == "document")
    f = c.get(f"/data/set-aside/{doc['id']}/file")
    assert f.status_code == 200 and f.content.startswith(b"%PDF")
    c.post(f"/data/set-aside/{doc['id']}", data={"action": "retry"})
    assert blob.list("inbox/docs/") == ["inbox/docs/ALPHA/annual-report-FY26.pdf"]
    fil = next(r for r in store.list(extraction.FAILS) if r["kind"] == "filing")
    c.post(f"/data/set-aside/{fil['id']}", data={"action": "retry"})
    assert not store.get("filings", "f9").get("extracted") and store.list(extraction.FAILS) == []
    # viewers can't act on it
    monkeypatch.setattr(pa, "settings", dataclasses.replace(pa.settings, allowed_users=("a@x.com",),
                                                            admin_users=("a@x.com",), viewer_users=("v@x.com",)))
    v = TestClient(pa.app, headers={"x-goog-authenticated-user-email": "accounts.google.com:v@x.com"})
    assert v.post(f"/data/set-aside/{fil['id']}", data={"action": "remove"}).status_code == 403


def test_usage_limit_is_not_a_strike(env, cli, monkeypatch):
    from mb import llm
    from mb.agents import extraction
    store, blob = env
    _seed_watchlist(store, blob)
    blob.put("inbox/docs/ALPHA/annual-report-FY26.txt", b"fine document")
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: (_ for _ in ()).throw(
        llm.LLMError("claude CLI error: 429 You've hit your usage limit")))
    for _ in range(3):
        out = extraction.run(store=store, log=LOG)
        assert out["stopped_by"] == "model unavailable" and out["documents_set_aside"] == 0
    assert store.list(extraction.FAILS) == [] and blob.list("inbox/docs/") == ["inbox/docs/ALPHA/annual-report-FY26.txt"]
    assert extraction.transient(llm.LLMError("claude CLI exited 1: overloaded"))
    assert not extraction.transient(ValueError("Invalid object in /Pages"))
