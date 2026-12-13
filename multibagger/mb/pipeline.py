"""The stage pipeline: what each agent has waiting, and running the stages one after another.

`ready(store)` says, per stage, whether it has unprocessed input (new filings, documents, stocks without
an analysis...) using cheap reads only. A pipeline run starts the first stage with MB_PIPELINE set; the
runner calls `advance()` when a stage's run (and its own follow-up runs) end, which starts the next stage
that has work ready and skips the ones that don't. The state lives in control/pipeline.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

from .store import now_iso

# Run order. The theme analyst is quarterly and sits outside the chain (run it from its card).
ORDER = ["universe", "fundamentals", "ingestion", "forensic", "screener", "extraction", "analyst", "redteam", "portfolio"]
SIDE = ["theme"]
UNIVERSE_DAYS, THEME_DAYS = 7, 90


def _age_days(ts) -> float | None:
    try:
        t = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - t).total_seconds() / 86400


def _since(store, agent_id: str) -> str:
    """When the stage last started a successful run ('' if never): input newer than this is unprocessed."""
    st = store.get("agents", agent_id) or {}
    return st.get("last_ok_started") or (st.get("last_started") if st.get("last_status") == "succeeded" else "") or ""


def _later(a, b) -> bool:
    return bool(a) and (not b or str(a) > str(b))


def ready(store) -> dict[str, dict]:
    """{agent_id: {"n": count or None, "due": bool, "why": text}} for every stage."""
    from .blob import get_blob
    out: dict[str, dict] = {}
    blob = get_blob()

    def put(agent, due, why, n=None):
        out[agent] = {"due": bool(due), "why": why, "n": n}

    age = _age_days(_since(store, "universe"))
    put("universe", age is None or age > UNIVERSE_DAYS,
        "never run" if age is None else f"NSE list refreshed {age:.0f} days ago" + (" (weekly refresh due)" if age > UNIVERSE_DAYS else ""))

    fund = store.get("control", "fundamentals") or {}
    fage = _age_days(fund.get("imported"))
    stale = fage is None or fage > 6
    put("fundamentals", stale, "no fundamentals yet" if fage is None else
        f"fundamentals are {fage:.0f} days old" + (" (refresh due)" if stale else ""))

    from .agents.ingestion import DESKTOP_INBOX, INBOX
    files = [p for p in blob.list(INBOX) + blob.list(DESKTOP_INBOX) if not p.endswith("/")]
    put("ingestion", files, f"{len(files)} announcement file(s) waiting" if files else "no new announcement files", len(files))

    since = _since(store, "forensic")
    new_filings = len(store.list("filings", where=[("ingested", ">", since)])) if since else None
    fund_new = _later(fund.get("imported"), since)
    n = new_filings or 0
    put("forensic", (not since) or n or fund_new,
        "never run" if not since else ", ".join(x for x in [f"{n} new filing(s)" if n else "",
                                                           "new fundamentals" if fund_new else ""] if x)
        or "nothing new since the last run", n if since else None)

    since = _since(store, "screener")
    newer = [x for x, ts in (("fundamentals", fund.get("imported")),
                             ("forensic flags", (store.get("agents", "forensic") or {}).get("last_finished")))
             if _later(ts, since)]
    put("screener", (not since) or newer, "never run" if not since else
        ("new " + " and ".join(newer)) if newer else "nothing new since the last screen")

    from .agents._context import analyst_bands
    scores = {s["id"]: s for s in store.list("scores")}
    bands = analyst_bands(store, scores=scores)
    deep = {s for s, b in bands.items() if b.get("band") == "deep"}

    from .agents.extraction import DOC_INBOX, _old, routine
    docs = [p for p in blob.list(DOC_INBOX) if p.count("/") >= 3]
    st = store.get("agents", "extraction") or {}
    since = _since(store, "extraction")
    fresh = [f for f in (store.list("filings", where=[("ingested", ">", since)]) if since else [])
             if f.get("symbol") in deep and not f.get("extracted") and not routine(f) and not _old(f)]
    left = int((st.get("last_summary") or {}).get("filings_still_to_do") or 0)
    n = len(docs) + len(fresh) + left
    parts = [f"{len(docs)} company document(s)" if docs else "", f"{len(fresh) + left} filing(s) of deep-band stocks"
             if fresh or left else ""]
    put("extraction", n or not since, ", ".join(p for p in parts if p) or ("never run" if not since else "nothing new to read"),
        n if since else None)

    since = _since(store, "analyst")
    new_facts = {f.get("symbol") for f in store.list("facts", where=[("extracted", ">", since)])} if since else set()
    no_memo = [s for s in deep if (scores.get(s) or {}).get("depth") == "triage" or s not in scores]
    changed = [s for s in deep & new_facts if s not in no_memo]
    light = [s for s, b in bands.items() if b.get("band") == "light" and
             (s not in scores or (scores[s].get("depth") == "triage" and (_age_days(scores[s].get("analysed")) or 99) >= 30))]
    n = len(no_memo) + len(changed) + len(light)
    put("analyst", n, ", ".join(p for p in [f"{len(no_memo)} deep-band stock(s) without a full memo" if no_memo else "",
                                            f"{len(changed)} with new facts" if changed else "",
                                            f"{len(light)} to triage" if light else ""] if p) or "every stock is up to date", n)

    rt = [s for s in scores.values() if s.get("redteam_needed")]
    put("redteam", rt, f"{len(rt)} tier A/B name(s) awaiting the bear case" if rt else "no names waiting", len(rt))

    from .rules import SIZING
    held = {h["id"] for h in store.list("holdings")}
    pending = {p.get("symbol") for p in store.list("proposals", where=[("status", "==", "pending")])}
    tickets = [s for s in scores.values() if s["id"] not in held and s["id"] not in pending
               and s.get("tier") in SIZING and not s.get("redteam_needed")]
    exits = [s for s in scores.values() if s["id"] in held and s["id"] not in pending and (s.get("score") or 0) < 50]
    n = len(tickets) + len(exits)
    put("portfolio", n, ", ".join(p for p in [f"{len(tickets)} name(s) could get a buy ticket" if tickets else "",
                                              f"{len(exits)} holding(s) below 50" if exits else ""] if p)
        or "no new tickets to write", n)

    tage = _age_days(_since(store, "theme"))
    put("theme", tage is None or tage > THEME_DAYS,
        "never run" if tage is None else f"themes scored {tage:.0f} days ago" + (" (quarterly refresh due)" if tage > THEME_DAYS else ""))
    return out


def state(store) -> dict:
    return store.get("control", "pipeline") or {}


def start(store, first: str | None = None, by: str = "portal", only_ready: bool = True, after: str | None = None) -> dict:
    """Starts a pipeline run at `first` (always run), or at the first stage with work ready from the top or
    from the stage after `after`. Returns the state."""
    from . import control
    begin = ORDER.index(first) if first in ORDER else (ORDER.index(after) + 1 if after in ORDER else 0)
    pid = f"{now_iso()[:16]}-{uuid.uuid4().hex[:4]}"
    doc = {"id": pid, "run_id": pid, "status": "running", "started": now_iso(), "by": by, "from": ORDER[begin],
           "only_ready": only_ready, "steps": [], "current": None}
    nxt = _next(store, doc, begin, force_first=first in ORDER)
    if not nxt:
        doc.update(status="finished", finished=now_iso(), current=None, note="no stage had work ready")
        store.set("control", "pipeline", doc)
        return doc
    # Record the hand-off before starting the stage, so even a run that ends in seconds finds it.
    doc.update(current=nxt)
    store.set("control", "pipeline", doc)
    try:
        control.run_now(nxt, env={"MB_PIPELINE": pid})
    except control.AlreadyRunning:  # already going: the pipeline takes over when it ends
        pass
    reconcile(store)  # in case that run had already ended meanwhile
    return state(store)


def _pid(doc: dict):
    return doc.get("run_id") or doc.get("id")


def _last_run_since(store, agent: str, since: str) -> dict | None:
    runs = [r for r in store.list("runs", where=[("agent", "==", agent)], order_by="started", limit=10)
            if (r.get("finished") or "") >= since and r.get("status") not in ("running", "skipped")
            and not r.get("symbols")]
    return max(runs, key=lambda r: r.get("finished") or "") if runs else None


STUCK_MINUTES = 15


def reconcile(store) -> str | None:
    """Self-check for a pipeline marked running: if the stage it waits for is no longer running and has
    finished since the pipeline started, carry on from it (its run ended before the hand-off was
    recorded); if it never started at all, stop the pipeline. Returns what it did, or None."""
    from . import control
    doc = state(store)
    cur = doc.get("current")
    if doc.get("status") != "running":
        return None
    since = doc.get("started") or ""
    if not cur:
        if since and since < _minutes_ago(STUCK_MINUTES):
            doc.update(status="stopped", finished=now_iso(), note="no stage was started")
            store.set("control", "pipeline", doc)
            return "stopped"
        return None
    try:
        if control.active_runs(cur):
            return None
    except Exception:
        return None
    last = _last_run_since(store, cur, since)
    if last:
        return advance(store, cur, last.get("status") or "failed", last.get("summary") or {}, pid=_pid(doc))
    if since < _minutes_ago(STUCK_MINUTES):
        doc.update(status="stopped", finished=now_iso(), current=None, note=f"{cur} never started")
        store.set("control", "pipeline", doc)
        return "stopped"
    return None


def _minutes_ago(n: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(minutes=n)).isoformat(timespec="seconds")


def _next(store, doc: dict, begin: int, force_first=False) -> str | None:
    """The first stage from `begin` with work ready; stages without are recorded as skipped."""
    info = ready(store) if doc.get("only_ready", True) else {}
    for i, agent in enumerate(ORDER[begin:]):
        r = info.get(agent) or {"due": True}
        if (force_first and i == 0) or r.get("due"):
            return agent
        doc["steps"].append({"agent": agent, "status": "skipped", "why": r.get("why"), "at": now_iso()})
    return None


def advance(store, agent_id: str, status: str, summary: dict | None = None, pid: str | None = None) -> str:
    """Called by the runner when a stage's run ends with no follow-up run of its own."""
    from . import control
    pid = pid or os.getenv("MB_PIPELINE")
    doc = state(store)
    if doc.get("status") != "running" or not (pid == _pid(doc) or (not pid and doc.get("current") == agent_id)):
        return "pipeline not active"  # (no pid: a run that was already going when the pipeline reached its stage)
    doc["steps"].append({"agent": agent_id, "status": status, "at": now_iso(),
                         "why": ", ".join(f"{k} {v}" for k, v in (summary or {}).items()
                                          if isinstance(v, (int, float, str)) and k != "error")[:300]})
    stop = None
    if (store.get("control", "global") or {}).get("killed"):
        stop = "kill switch is on"
    elif status == "limited" or (summary or {}).get("stopped_by") in WAIT_STOPS:
        return wait(store, doc, agent_id, summary or {})
    elif status != "succeeded":
        stop = f"{agent_id} {status}" + (f": {(summary or {}).get('error')}" if (summary or {}).get("error") else "")
    if stop:
        doc.update(status="stopped", finished=now_iso(), current=None, note=stop[:300])
        store.set("control", "pipeline", doc)
        return f"pipeline stopped: {stop}"
    nxt = _next(store, doc, ORDER.index(agent_id) + 1) if agent_id in ORDER and agent_id != ORDER[-1] else None
    if not nxt:
        doc.update(status="finished", finished=now_iso(), current=None)
        store.set("control", "pipeline", doc)
        return "pipeline finished"
    doc.update(current=nxt, waits=0, resume_at=None)  # a stage that finished starts the wait count again
    store.set("control", "pipeline", doc)  # the hand-off first, so a quick run finds it
    try:
        control.run_now(nxt, env={"MB_PIPELINE": pid})
    except control.AlreadyRunning:  # that stage is already going (started by hand): carry on when it ends
        return f"pipeline: waiting for {nxt} (already running)"
    except Exception as exc:
        doc.update(status="stopped", finished=now_iso(), current=None, note=f"could not start {nxt}: {exc}"[:300])
        store.set("control", "pipeline", doc)
        return f"pipeline stopped: could not start {nxt}"
    return f"pipeline: started {nxt}"


def cancel(store, by: str = "portal") -> dict:
    doc = state(store)
    if doc.get("status") in ("running", "waiting"):
        doc.update(status="stopped", finished=now_iso(), current=None, note=f"stopped by {by}")
        store.set("control", "pipeline", doc)
    return doc


def auto_after_schedule(store) -> bool:
    """Settings: after a scheduled stage run, carry on with the later stages that have work ready."""
    from . import llm
    return bool(llm.get_settings(store).get("pipeline_auto"))


# ---- Waiting out AI limits, and the 10-minute tick that keeps the pipeline going without anyone watching.
WAIT_STOPS = ("usage limit", "model unavailable", "daily cap")
MAX_WAITS = 12          # about a day of hourly waits, then the pipeline gives up and says why
WAIT_MINUTES = 60       # when the provider gives no reset time
RESET_MARGIN_MINUTES = 5


def _resume_at(summary: dict) -> tuple[str, str]:
    """When to try again, and why: the provider's reset time (+5 min), the next IST day for the daily cap,
    else an hour from now."""
    from datetime import datetime, timedelta, timezone
    from . import llm
    now = datetime.now(timezone.utc)
    stop = (summary or {}).get("stopped_by") or "usage limit"
    if stop == "daily cap":
        ist = timezone(timedelta(hours=5, minutes=30))
        tomorrow = (now.astimezone(ist) + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
        return tomorrow.astimezone(timezone.utc).isoformat(timespec="seconds"), "daily AI spending cap reached"
    reset = (summary or {}).get("resume_at") or llm.LAST_LIMIT.get("resume_at")
    if reset:
        try:
            at = datetime.fromisoformat(reset) + timedelta(minutes=RESET_MARGIN_MINUTES)
            if at > now:
                return at.isoformat(timespec="seconds"), "AI usage limit (resets at the time the provider gave)"
        except ValueError:
            pass
    return (now + timedelta(minutes=WAIT_MINUTES)).isoformat(timespec="seconds"), \
        "AI usage limit or model unavailable"


def wait(store, doc: dict, agent_id: str, summary: dict) -> str:
    """The stage stopped because the AI can't be used right now: the pipeline waits and resumes this same
    stage later (the 10-minute tick starts it), instead of handing over or stopping."""
    attempts = int(doc.get("waits") or 0) + 1
    doc["steps"] = list(doc.get("steps") or []) + [{"agent": agent_id, "status": "waiting", "at": now_iso(),
                                                     "why": str((summary or {}).get("stopped_by") or "usage limit")}]
    if attempts > MAX_WAITS:
        doc.update(status="stopped", finished=now_iso(), current=None,
                   note=f"gave up after {MAX_WAITS} waits for the AI limit at {agent_id}")
        store.set("control", "pipeline", doc)
        return f"pipeline stopped: {doc['note']}"
    at, why = _resume_at(summary)
    doc.update(status="waiting", current=agent_id, resume_at=at, waits=attempts, note=f"{why}; resumes {agent_id}")
    store.set("control", "pipeline", doc)
    return f"pipeline waiting: {agent_id} resumes at {at}"


def wait_new(store, agent_id: str, summary: dict, by: str) -> str:
    """A scheduled stage hit the AI limit with "run the later stages" on: a pipeline that waits for it."""
    pid = f"{now_iso()[:16]}-{uuid.uuid4().hex[:4]}"
    doc = {"id": pid, "run_id": pid, "status": "running", "started": now_iso(), "by": by, "from": agent_id,
           "only_ready": True, "steps": [], "current": agent_id}
    return wait(store, doc, agent_id, summary)


def resume(store, by: str = "tick") -> str:
    """Starts the waiting stage again (the tick when resume_at has passed, or Resume now on the overview)."""
    from . import control
    doc = state(store)
    if doc.get("status") != "waiting":
        return "not waiting"
    if (store.get("control", "global") or {}).get("killed"):
        doc.update(status="stopped", finished=now_iso(), current=None, note="kill switch is on")
        store.set("control", "pipeline", doc)
        return "pipeline stopped: kill switch is on"
    cur = doc.get("current")
    doc.update(status="running", resumed=now_iso(), resumed_by=by)
    store.set("control", "pipeline", doc)
    try:
        control.run_now(cur, env={"MB_PIPELINE": _pid(doc)})
    except control.AlreadyRunning:
        return f"pipeline: {cur} already running, waiting for it"
    except Exception as exc:
        doc.update(status="stopped", finished=now_iso(), current=None, note=f"could not start {cur}: {exc}"[:300])
        store.set("control", "pipeline", doc)
        return f"pipeline stopped: could not start {cur}"
    return f"pipeline resumed: started {cur}"


def tick(store) -> str:
    """Every 10 minutes (Cloud Scheduler -> mb-guard /hooks/tick): resume a waiting pipeline whose time has
    come, and recover a running one whose stage ended unnoticed. Does nothing when the pipeline is idle."""
    doc = state(store)
    if doc.get("status") == "waiting":
        if (doc.get("resume_at") or "") <= now_iso():
            return resume(store, by="tick")
        return f"waiting until {doc.get('resume_at')}"
    if doc.get("status") == "running":
        return reconcile(store) or "running"
    return "idle"
