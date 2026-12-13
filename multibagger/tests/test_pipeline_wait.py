"""The pipeline keeps going on its own: AI stages stop at once on a usage limit, the pipeline waits until the
reset (or an hour), and the 10-minute tick resumes the same stage."""
import json
import logging
import subprocess
from datetime import datetime, timedelta, timezone

from test_analyst_bands import _cands

LOG = logging.getLogger("t")
LIMIT = "429 You've hit your 5-hour limit · resets 12:50pm (UTC)"


def _starts(monkeypatch):
    import mb.control
    started = []

    def fake_run_now(agent_id, redo=False, exclude=None, env=None, alongside=False):
        started.append((agent_id, dict(env or {})))
        return "started"
    monkeypatch.setattr(mb.control, "run_now", fake_run_now)
    return started


def test_reset_time_and_classification():
    from mb import llm
    now = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)
    assert llm.reset_time(LIMIT, now) == "2026-12-13T12:50:00+00:00"
    assert llm.reset_time("limit · resets 9am", now) == "2026-12-14T09:00:00+00:00"  # already past today
    assert llm.reset_time("no time here", now) is None
    lim = llm.usage_limited(llm.LLMError(f"claude CLI error: {LIMIT}"))
    assert isinstance(lim, llm.UsageLimited) and lim.resume_at
    assert llm.usage_limited(llm.LLMError("Overloaded")) is not None
    assert llm.usage_limited(llm.LLMError("reply was not valid JSON")) is None
    assert llm.usage_limited(ValueError("429")) is None  # only model errors


def test_analyst_stops_at_the_first_limit(env, monkeypatch):
    from mb import llm
    from mb.agents import analyst
    store, _ = env
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-" + "x" * 90)
    _cands(store, 4)
    store.set("control", "llm", {"analyst_deep_count": 4, "analyst_light_count": 0})
    calls = []

    def limited(cmd, input, capture_output, text, timeout):
        calls.append(cmd)
        out = {"type": "result", "is_error": True, "result": LIMIT, "total_cost_usd": 0}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")
    monkeypatch.setattr(subprocess, "run", limited)
    out = analyst.run(store=store, log=LOG)
    assert len(calls) == 1  # fail fast: no call per stock
    assert out["stopped_by"] == "usage limit" and not out.get("more_to_do")
    assert llm.LAST_LIMIT["resume_at"]


def test_limited_stage_waits_then_tick_resumes_it(env, monkeypatch):
    from mb import pipeline, runner
    store, _ = env
    started = _starts(monkeypatch)
    monkeypatch.setattr("mb.control.active_runs", lambda *a, **k: [])
    store.set("scores", "ALPHA", {"tier": "B", "score": 70, "redteam_needed": False})
    doc = pipeline.start(store, first="redteam")
    monkeypatch.setenv("MB_PIPELINE", doc["id"])

    def boom(store=None, log=None):
        from mb import llm
        raise llm.UsageLimited(LIMIT, "2026-12-13T12:50:00+00:00")
    monkeypatch.setattr("mb.agents.redteam.run", boom)
    out = runner.run("redteam", force=True)  # no SystemExit: limited is not a failure
    assert out["status"] == "limited"
    p = pipeline.state(store)
    assert p["status"] == "waiting" and p["current"] == "redteam" and p["waits"] == 1 and p["resume_at"]
    n = len(started)
    assert pipeline.tick(store).startswith("waiting until")  # not due yet: nothing started
    assert len(started) == n
    p["resume_at"] = "2000-01-01T00:00:00+00:00"
    store.set("control", "pipeline", p)
    assert pipeline.tick(store) == "pipeline resumed: started redteam"
    assert started[-1] == ("redteam", {"MB_PIPELINE": doc["id"]})
    assert pipeline.state(store)["status"] == "running"
    # the stage then finishes: hand-off, and the wait count starts again
    monkeypatch.setattr("mb.agents.redteam.run", lambda store=None, log=None: {"done": 1})
    assert runner.run("redteam", force=True)["summary"]["pipeline"] == "pipeline: started portfolio"
    assert pipeline.state(store)["waits"] == 0


def test_resume_at_uses_reset_plus_margin_or_an_hour(monkeypatch):
    from mb import llm, pipeline
    monkeypatch.setattr(llm, "LAST_LIMIT", {})
    later = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
    at, _ = pipeline._resume_at({"stopped_by": "usage limit", "resume_at": later.isoformat()})
    assert datetime.fromisoformat(at) == later + timedelta(minutes=5)
    at, _ = pipeline._resume_at({"stopped_by": "model unavailable"})
    gap = datetime.fromisoformat(at) - datetime.now(timezone.utc)
    assert timedelta(minutes=58) < gap <= timedelta(minutes=60)
    at, why = pipeline._resume_at({"stopped_by": "daily cap"})
    ist = datetime.fromisoformat(at).astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert (ist.hour, ist.minute) == (0, 5) and "cap" in why


def test_gives_up_after_max_waits_and_stop_cancels(env, monkeypatch):
    from mb import pipeline
    store, _ = env
    _starts(monkeypatch)
    doc = pipeline.start(store, first="analyst")
    monkeypatch.setenv("MB_PIPELINE", doc["id"])
    assert pipeline.advance(store, "analyst", "succeeded", {"stopped_by": "usage limit"}).startswith("pipeline waiting")
    assert pipeline.cancel(store)["status"] == "stopped"
    doc = pipeline.start(store, first="analyst")
    monkeypatch.setenv("MB_PIPELINE", doc["id"])
    doc = pipeline.state(store)
    doc["waits"] = pipeline.MAX_WAITS
    store.set("control", "pipeline", doc)
    out = pipeline.advance(store, "analyst", "limited", {"stopped_by": "usage limit"})
    assert out.startswith("pipeline stopped: gave up") and pipeline.state(store)["status"] == "stopped"


def test_scheduled_run_that_hits_the_limit_starts_a_waiting_pipeline(env, monkeypatch):
    from mb import runner
    store, _ = env
    _starts(monkeypatch)
    monkeypatch.setattr("mb.control.active_runs", lambda *a, **k: [])
    monkeypatch.delenv("MB_PIPELINE", raising=False)
    store.set("agents", "redteam", {"enabled": True})
    monkeypatch.setattr("mb.agents.redteam.run", lambda store=None, log=None: {"stopped_by": "usage limit"})
    assert runner.run("redteam")["summary"]["pipeline"] == "pipeline not active"  # pipeline_auto off
    store.set("control", "llm", {"pipeline_auto": True})
    assert runner.run("redteam")["summary"]["pipeline"].startswith("pipeline waiting: redteam")


def test_tick_hook_and_overview_waiting_state(env, monkeypatch):
    from fastapi.testclient import TestClient

    from mb import pipeline
    from portal.app import app
    store, _ = env
    started = _starts(monkeypatch)
    doc = pipeline.start(store, first="analyst")
    monkeypatch.setenv("MB_PIPELINE", doc["id"])
    pipeline.advance(store, "analyst", "limited", {"stopped_by": "usage limit"})
    c = TestClient(app)
    view = c.get("/pipeline/view").text
    assert "pipeline waiting" in view and "Resume now" in view and "wait 1 of 12" in view
    assert not c.post("/pipeline/run", headers={"X-Requested-With": "fetch"}).json()["ok"]  # still one at a time
    assert c.post("/hooks/tick").json() == {"tick": f"waiting until {pipeline.state(store)['resume_at']}"}
    r = c.post("/pipeline/resume", headers={"X-Requested-With": "fetch"})
    assert r.json()["ok"] and started[-1][0] == "analyst" and pipeline.state(store)["status"] == "running"
