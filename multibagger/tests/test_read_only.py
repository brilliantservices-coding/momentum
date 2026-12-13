"""Read-only viewers: they see every page, the landing page is the funnel, and every action is refused
by the server (not just greyed out)."""
import dataclasses

import pytest

ADMIN, VIEWER = "shreyas.bhatewara@gmail.com", "viewer@example.com"


@pytest.fixture()
def portal(env, monkeypatch):
    from fastapi.testclient import TestClient

    import portal.app as pa
    monkeypatch.setattr(pa, "settings", dataclasses.replace(
        pa.settings, allowed_users=(ADMIN, "services.brilliant@gmail.com", "shreyasbforu@gmail.com"),
        admin_users=(ADMIN, "services.brilliant@gmail.com"), viewer_users=(VIEWER,)))
    started = []
    monkeypatch.setattr("mb.control.run_now", lambda *a, **k: started.append(a) or "started")

    def client(email):
        return TestClient(pa.app, headers={"x-goog-authenticated-user-email": f"accounts.google.com:{email}"})
    return pa, client, started


def test_roles(portal):
    pa, _, _ = portal
    assert pa.role_of(ADMIN) == "admin" and pa.role_of("services.brilliant@gmail.com") == "admin"
    assert pa.role_of("shreyasbforu@gmail.com") == "viewer" and pa.role_of(VIEWER) == "viewer"
    assert pa.role_of("stranger@example.com") is None


def test_viewer_sees_pages_read_only(portal):
    pa, client, _ = portal
    from tests.test_analyst_bands import _cands
    _cands(pa.get_store(), 1)
    v = client(VIEWER)
    home = v.get("/")
    assert home.status_code == 200 and "<h1>Ideas" in home.text and "view only" in home.text
    assert ">Settings<" not in home.text and ">Costs<" not in home.text  # owner-only pages stay out of a viewer's menu
    over = v.get("/overview").text
    assert 'id="pipeline"' in over and "window.mbLock = " in over and pa.NOT_ALLOWED in over
    for path in ("/funnel", "/candidates", "/alerts", "/filings", "/research", "/approvals", "/data", "/costs",
                 "/settings", "/agents/screener", "/stock/S00", "/pipeline/view", "/pipeline/status"):
        assert v.get(path).status_code == 200, path
    assert v.get("/funnel?q=alp").status_code == 200  # search forms (GET) still work
    assert "window.mbLock = " in v.get("/stock/S00").text
    a = client(ADMIN)
    page = a.get("/").text
    assert 'id="pipeline"' in page and "window.mbLock = " not in page and "view only" not in page
    assert client("stranger@example.com").get("/").status_code == 403


def test_viewer_cannot_post_anything(portal):
    pa, client, started = portal
    from fastapi.routing import APIRoute
    v = client(VIEWER)
    posts = [r.path for r in pa.app.routes if isinstance(r, APIRoute) and "POST" in r.methods
             and r.path not in pa.OPEN_PATHS and not pa.VIEWER_POSTS.match(r.path.replace("{symbol}", "S").replace("{cid}", "c"))]
    assert len(posts) >= 12
    fill = {"agent_id": "screener", "action": "run", "alert_id": "x", "pid": "x", "symbol": "ALPHA", "email": "a@x.com", "fid": "x", "lot_id": "x"}
    for path in posts:
        url = path.format(**fill)
        r = v.post(url, data={"action": "kill", "provider": "subscription", "effort": "low", "daily_cap_usd": 50})
        assert r.status_code == 403, url
        r = v.post(url, headers={"X-Requested-With": "fetch"})
        assert r.status_code == 403 and r.json()["ok"] is False, url
    assert v.post("/agents/screener/run").text == pa.NOT_ALLOWED
    assert v.post("/settings").text == pa.NOT_ALLOWED_CHANGE
    assert not started and not (pa.get_store().get("control", "global") or {}).get("killed")
    r = client(ADMIN).post("/agents/screener/run", headers={"X-Requested-With": "fetch"})
    assert r.json()["ok"] and started


def test_open_signup_cap_and_block(env, monkeypatch):
    from fastapi.testclient import TestClient

    import portal.app as pa
    monkeypatch.setattr(pa, "settings", dataclasses.replace(
        pa.settings, allowed_users=(ADMIN, "shreyasbforu@gmail.com"), admin_users=(ADMIN,), viewer_users=("*",)))
    store = pa.get_store()
    store.set("control", "viewers", {"cap": 2})

    def get(email, path="/"):
        return TestClient(pa.app, headers={"x-goog-authenticated-user-email": f"accounts.google.com:{email}"}).get(path)
    assert get("a@x.com").status_code == 200 and get("b@x.com").status_code == 200
    assert get("shreyasbforu@gmail.com").status_code == 200  # named: not counted
    full = get("c@x.com")
    assert full.status_code == 403 and "limit of viewers" in full.text
    assert get("a@x.com").status_code == 200  # already in: still fine
    assert store.get("viewers", "a@x.com")["first_seen"] and store.get("viewers", "shreyasbforu@gmail.com")["named"]
    assert get("a@x.com", "/viewers").status_code == 403  # viewers can't see the list
    admin = TestClient(pa.app, headers={"x-goog-authenticated-user-email": f"accounts.google.com:{ADMIN}"})
    page = admin.get("/viewers").text
    assert "a@x.com" in page and "2 of 2" in page
    admin.post("/viewers/a@x.com/block")
    blocked = get("a@x.com")
    assert blocked.status_code == 403 and "removed" in blocked.text
    assert get("c@x.com").status_code == 200  # blocking frees the place
    assert get("d@x.com").status_code == 403
    admin.post("/viewers/b@x.com/remove")
    assert get("d@x.com").status_code == 200  # so does removing
    assert get("a@x.com").status_code == 403  # still blocked
    admin.post("/viewers/a@x.com/unblock")
    assert get("a@x.com").status_code == 200
    v = TestClient(pa.app, headers={"x-goog-authenticated-user-email": "accounts.google.com:c@x.com"})
    assert v.post("/viewers/a@x.com/block").status_code == 403 and v.post("/viewers/cap", data={"cap": 99}).status_code == 403


def test_viewers_can_share_views_on_research(portal):
    pa, client, _ = portal
    store = pa.get_store()
    store.set("scores", "ALPHA", {"symbol": "ALPHA", "score": 70, "tier": "B", "evidence_confidence": "Low"})
    store.set("memos", "ALPHA", {"symbol": "ALPHA", "summary": "Latest quarter beat.", "key_risks": ["r1"],
                                 "kill_criteria": ["k1"], "open_questions": ["q1"],
                                 "company_primer": "Alpha makes cutting tools for carmakers."})
    v = client(VIEWER)
    page = v.get("/research/ALPHA").text
    assert 'class="grid2"' in page and 'class="info"' in page and "Alpha makes cutting tools" in page
    assert "What do you think about this stock" in page and "What this research is based on" not in page
    r = v.post("/research/ALPHA/comment", data={"text": "Margins look cyclical to me."}, follow_redirects=False)
    assert r.status_code == 303
    [c] = store.list("comments")
    assert c["user"] == VIEWER and c["text"].startswith("Margins") and c["role"] == "viewer"
    assert "Margins look cyclical" in v.get("/research/ALPHA").text
    other = client("shreyasbforu@gmail.com")  # another viewer can't remove it
    assert other.post(f"/research/ALPHA/comment/{c['id']}/hide").status_code == 403
    assert v.post(f"/research/ALPHA/comment/{c['id']}/hide", follow_redirects=False).status_code == 303
    assert "Margins look cyclical" not in v.get("/research/ALPHA").text
    assert v.post("/stock/ALPHA/documents").status_code == 403  # requesting downloads stays admin-only


def test_document_request_puts_stock_first_on_download_list(portal):
    import json
    pa, client, _ = portal
    from tests.test_analyst_bands import _cands
    store = pa.get_store()
    _cands(store, 3)
    r = client(ADMIN).post("/stock/ZETA/documents", follow_redirects=False)
    assert r.status_code == 303
    wanted = json.loads(pa.get_blob().get("docs/wanted.json"))
    assert wanted["stocks"][0]["symbol"] == "ZETA" and wanted["stocks"][0]["requested"] is True
    assert not any(s["requested"] for s in wanted["stocks"][1:])
    src = pa._sources(store, "ZETA")
    assert src["request"]["status"] == "queued" and all(d["state"] == "not_fetched" for d in src["docs"])
    pa.get_blob().put("docs/fetch_report.json", json.dumps({"updated": "2026-12-06T08:30:00", "stocks": {
        "ZETA": {"found": [], "not_found": [{"type": "concall", "note": "company does not publish transcripts"}]}}}).encode())
    kinds = {d["kind"]: d for d in pa._sources(store, "ZETA")["docs"]}
    assert kinds["concall"]["state"] == "unavailable" and "transcripts" in kinds["concall"]["detail"]
    store.set("fundamentals", "ZETA", {"name": "Zeta", "mcap": 900})
    assert "not available from the company: concall transcript" in client(ADMIN).get("/stock/ZETA").text


def test_yahoo_links_and_info_icons(env):
    import portal.app as pa
    store, _ = env
    pa._nse_cache["at"] = 0
    store.set("universe", "KENNAMET", {"name": "Kennametal India Limited"})
    assert "quote/ALPHA.NS/" in pa.stock_link("ALPHA", "Alpha Ltd")
    assert "quote/KENNAMET.NS/" in pa.stock_link("505890", "Kennametal India Ltd.")
    link = pa.stock_link("522101", "Obscure Bse Only Ltd")
    assert ".BO" not in link and "lookup/?s=Obscure%20Bse%20Only%20Ltd" in link
    pa._nse_cache["at"] = 0
    icon = pa.info("bis")
    assert "<svg" in icon and "data-tip=" in icon and ">i<" not in icon
