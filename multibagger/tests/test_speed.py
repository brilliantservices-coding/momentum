"""Faster pages: projected reads, batched gets, server-side counts, stale-while-revalidate cache with Firestore
snapshots for cold starts, and paged long lists."""
import dataclasses
import time


def test_store_projection_get_many_and_count(env):
    store, _ = env
    store.set("t", "a", {"x": 1, "y": 2, "big": "z" * 100})
    store.set("t", "b", {"x": 2, "y": 3})
    assert store.list("t", fields=("x",)) == [{"id": "a", "x": 1}, {"id": "b", "x": 2}]
    assert store.list("t", fields=()) == [{"id": "a"}, {"id": "b"}]
    assert set(store.get_many("t", ["a", "nope"])) == {"a"} and store.get_many("t", ["b"])["b"]["y"] == 3
    assert store.count("t") == 2 and store.count("t", where=[("x", ">=", 2)]) == 1


def test_cache_serves_old_copy_while_rebuilding(env, monkeypatch):
    import portal.app as pa
    monkeypatch.setattr(pa, "settings", dataclasses.replace(pa.settings, backend="gcp"))
    monkeypatch.setattr(pa, "_cache", {})
    monkeypatch.setattr(pa, "REFRESH_DELAY", 0)
    monkeypatch.setattr(pa, "_stamp", {"checked": 0.0, "value": ""})
    calls = []

    def build():
        calls.append(1)
        return {"n": len(calls)}
    assert pa.cached("ideas", build) == {"n": 1}
    assert pa.cached("ideas", build) == {"n": 1} and len(calls) == 1  # fresh: no rebuild
    # a new instance (empty memory) starts from the Firestore snapshot without rebuilding
    monkeypatch.setattr(pa, "_cache", {})
    assert pa.cached("ideas", build) == {"n": 1} and len(calls) == 1
    # after an owner action the old copy is served at once and rebuilt in the background
    pa.mark_stale()
    assert pa.cached("ideas", build) == {"n": 1}
    for _ in range(50):
        if pa.peek_cache("ideas") == {"n": 2}:
            break
        time.sleep(0.02)
    assert pa.peek_cache("ideas") == {"n": 2} and pa.cached("ideas", build) == {"n": 2}
    # past the TTL with no new data: kept, not rebuilt
    pa._cache["ideas"][0] = 0.0
    pa._stamp["checked"] = 0.0
    assert pa.cached("ideas", build) == {"n": 2}
    time.sleep(0.1)
    assert len(calls) == 2
    # a stage finished since: rebuilt in the background
    store, _ = env
    store.set("agents", "analyst", {"last_finished": "2999-01-01T00:00:00+00:00"})
    pa._cache["ideas"][0] = 0.0
    pa._stamp["checked"] = 0.0
    pa.cached("ideas", build)
    for _ in range(50):
        if len(calls) == 3:
            break
        time.sleep(0.02)
    assert len(calls) == 3


def test_long_lists_are_paged(env):
    from fastapi.testclient import TestClient

    import portal.app as pa
    store = pa.get_store()
    for i in range(120):
        store.set("scores", f"S{i:03d}", {"symbol": f"S{i:03d}", "name": f"Co {i}", "score": i, "tier": "Research",
                                         "analysed": "2026-12-01T00:00:00+00:00"})
    c = TestClient(pa.app)
    page1, page3 = c.get("/research").text, c.get("/research?page=3").text
    assert "1–50 of 120" in page1 and "Next →" in page1 and "S119" in page1 and "S000" not in page1
    assert "101–120 of 120" in page3 and "S000" in page3
    assert c.get("/changes?page=9").status_code == 200


def test_stock_page_on_a_cold_instance_skips_the_whole_funnel(env, monkeypatch):
    from fastapi.testclient import TestClient

    import portal.app as pa
    store = pa.get_store()
    store.set("candidates", "ABC", {"name": "Abc", "passed": True, "known": 6, "gates": {}, "lanes": {"compounder": True}})
    monkeypatch.setattr(pa, "settings", dataclasses.replace(pa.settings, backend="gcp"))
    monkeypatch.setattr(pa, "_cache", {})
    monkeypatch.setattr(pa, "_funnel_build", lambda: (_ for _ in ()).throw(AssertionError("whole funnel built")))
    page = TestClient(pa.app).get("/stock/ABC")
    assert page.status_code == 200 and "waiting for the analyst" in page.text


def test_pages_carry_click_feedback(env):
    from fastapi.testclient import TestClient

    import portal.app as pa
    html = TestClient(pa.app).get("/ideas").text
    assert 'id="loadbar"' in html and "Working…" in html
