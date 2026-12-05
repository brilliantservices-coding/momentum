"""Portal: agents, their outputs, the approval queue, costs, and the controls.

Runs on Cloud Run behind IAP (Google sign-in). MB_ROLE=guard serves only the budget webhook,
deployed as a separate private service that Pub/Sub calls.
"""
from __future__ import annotations

import base64
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from mb import control, llm
from mb.blob import get_blob
from mb.config import load_agents, settings
from mb.announcements import parse as parse_announcements
from mb.fundamentals import INBOX as FUND_INBOX, import_file
from mb.agents.ingestion import rebuild_coverage
from mb.rules import EARLY_REJECTS, GATE_LABELS, RULE_LABELS, WEIGHTS, pass1_reasons
from mb.timefmt import age_days, ist
from mb.store import get_store, now_iso

HERE = Path(__file__).parent
ROLE = os.getenv("MB_ROLE", "portal")
app = FastAPI(title="Multibagger control plane", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["ist"] = ist


_NAME_WORDS = re.compile(r"\b(limited|ltd|the|india|co|company|corporation|corp|inc)\b")
_nse_cache: dict = {"at": 0.0, "map": {}}


def _name_key(name) -> str:
    return " ".join(_NAME_WORDS.sub(" ", re.sub(r"[^a-z0-9 ]+", " ", str(name or "").lower())).split())


def _nse_by_name() -> dict:
    """Company name -> NSE symbol from the universe list (cached 1 h), to link BSE-coded stocks to their NSE quote."""
    import time
    if time.time() - _nse_cache["at"] > 3600:
        try:
            m = {}
            for u in get_store().list("universe"):
                k = _name_key(u.get("name"))
                if k and not str(u["id"]).isdigit():
                    m.setdefault(k, u["id"])
            _nse_cache.update(at=time.time(), map=m)
        except Exception:
            _nse_cache.update(at=time.time(), map={})
    return _nse_cache["map"]


def stock_link(symbol, name=None):
    """A company's name (or symbol) linking to its Yahoo Finance page. NSE symbols open the quote (.NS); a BSE-only
    stock is keyed by its numeric scrip code, which Yahoo doesn't use: it links to the NSE quote when the company
    name matches an NSE listing, otherwise to Yahoo's search for the name."""
    from markupsafe import Markup, escape
    sym = str(symbol or "").strip().upper()
    if not sym:
        return escape(name or "")
    if sym.isdigit():  # a BSE scrip code: Yahoo doesn't use these (it lists KENNAMET.BO, not 505890.BO)
        nse = _nse_by_name().get(_name_key(name))
        url = (f"https://finance.yahoo.com/quote/{quote(nse)}.NS/" if nse
               else f"https://finance.yahoo.com/lookup/?s={quote(str(name or sym))}")
    else:
        url = f"https://finance.yahoo.com/quote/{quote(sym)}.NS/"
    return Markup(f'<a class="ext" href="{url}" target="_blank" rel="noopener" title="Open on Yahoo Finance">'
                  f'{escape(name or sym)} ↗</a>')


templates.env.globals["stock_link"] = stock_link


def info(key: str, text: str | None = None):
    """Hover/focus info icon explaining a term (see mb/glossary.py)."""
    from markupsafe import Markup, escape

    from mb.glossary import GLOSSARY
    tip = text or GLOSSARY.get(key or "")
    if not tip:
        return ""
    return Markup(f'<span class="info" tabindex="0" role="img" aria-label="{escape(tip)}" data-tip="{escape(tip)}">'
                  '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="8" cy="8" r="7" '
                  'fill="none" stroke="currentColor" stroke-width="1.4"/><rect x="7.25" y="7" width="1.5" height="4.5" '
                  'rx=".75" fill="currentColor"/><circle cx="8" cy="4.9" r=".95" fill="currentColor"/></svg></span>')


def _asset_version() -> str:
    """Changes whenever style.css changes, so browsers fetch the new stylesheet after a deploy."""
    import hashlib
    try:
        return hashlib.md5((HERE / "static" / "style.css").read_bytes()).hexdigest()[:10]
    except OSError:
        return "0"


templates.env.globals["asset_v"] = _asset_version()


templates.env.globals["info"] = info
OPEN_PATHS = {"/healthz", "/hooks/budget"}


def current_user(request: Request) -> str:
    raw = request.headers.get("x-goog-authenticated-user-email", "")
    return raw.split(":", 1)[-1].lower() if raw else ("local" if settings.backend != "gcp" else "")


NOT_ALLOWED = "Sorry, you are not authorized to run the stage."
NOT_ALLOWED_CHANGE = "Sorry, you are not authorized to make changes in this portal."


def role_of(user: str) -> str | None:
    """'admin' (can run and change things), 'viewer' (read-only) or None (not let in)."""
    s = settings
    if not (s.allowed_users or s.admin_users or s.viewer_users):
        return "admin"  # no lists configured (local use)
    admins = s.admin_users or s.allowed_users
    if user in admins:
        return "admin"
    if user and ("*" in s.viewer_users or user in s.viewer_users or user in s.allowed_users):
        return "viewer"
    return None


# The only actions open to read-only viewers: sharing their view on a stock, and removing their own comment.
VIEWER_POSTS = re.compile(r"^/research/[^/]+/comment(/[^/]+/hide)?$")
VIEWER_CAP_DEFAULT = int(os.getenv("MB_VIEWER_CAP", "40"))


def _viewer_cap(store) -> int:
    return int((store.get("control", "viewers") or {}).get("cap") or VIEWER_CAP_DEFAULT)


def admit_viewer(user: str) -> str | None:
    """Open sign-up ("*" in the viewer list): records each viewer in viewers/. Returns None when the viewer may
    come in, otherwise the reason they are refused (blocked by an admin, or the sign-up cap is reached).
    Viewers named in the lists are not counted against the cap but can still be blocked."""
    store = get_store()
    rec = store.get("viewers", user)
    now = now_iso()
    if rec and rec.get("status") == "blocked":
        return "Your access to this portal has been removed by its owner."
    named = user in settings.viewer_users or user in settings.allowed_users
    if not rec:
        if not named:
            active = [v for v in store.list("viewers") if v.get("status") != "blocked" and not v.get("named")]
            if len(active) >= _viewer_cap(store):
                return "Sorry, this portal has reached its limit of viewers. Ask its owner for access."
        store.set("viewers", user, {"email": user, "status": "active", "first_seen": now, "last_seen": now,
                                    "visits": 1, "named": named})
    elif (age_days(rec.get("last_seen")) or 0) * 24 * 60 >= 10 or not rec.get("last_seen"):  # at most every 10 min
        store.set("viewers", user, {"last_seen": now, "visits": int(rec.get("visits") or 0) + 1}, merge=True)
    return None


def can_act(request: Request) -> bool:
    return getattr(request.state, "role", None) == "admin"


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if ROLE == "guard" and path not in OPEN_PATHS:
        return JSONResponse({"error": "not found"}, status_code=404)
    if path not in OPEN_PATHS and not path.startswith("/static"):
        user = current_user(request)
        role = role_of(user)
        if role is None:
            return HTMLResponse("Not authorised for this portal.", status_code=403)
        if role == "viewer":
            refused = admit_viewer(user)
            if refused:
                return HTMLResponse(refused, status_code=403)
        request.state.role = role
        if role != "admin" and request.method not in ("GET", "HEAD", "OPTIONS") and not VIEWER_POSTS.match(path):
            # read-only viewers: every action is refused here, whatever page or script sent it
            text = NOT_ALLOWED if path.startswith(("/agents/", "/pipeline/", "/stock/")) else NOT_ALLOWED_CHANGE
            if request.headers.get("x-requested-with") == "fetch" or "json" in request.headers.get("accept", ""):
                return JSONResponse({"ok": False, "msg": text}, status_code=403)
            return HTMLResponse(text, status_code=403)
        if request.method == "POST":  # same-origin check against cross-site form posts
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            if origin and urlparse(origin).netloc != request.url.netloc:
                return HTMLResponse("Cross-site request blocked.", status_code=403)
    return await call_next(request)


def render(request: Request, name: str, **ctx):
    store = get_store()
    from mb.playbooks import PLAYBOOKS
    from mb.scoring import BIS_WEIGHTS
    ctx.setdefault("nav", request.url.path)
    ctx.update(request=request, user=current_user(request), kill=store.get("control", "global") or {},
               settings=settings, playbooks=PLAYBOOKS, bis_weights=BIS_WEIGHTS,
               can_act=can_act(request), not_allowed=NOT_ALLOWED, not_allowed_change=NOT_ALLOWED_CHANGE)
    return templates.TemplateResponse(request, name, ctx)


def back(path: str, msg: str = ""):
    return RedirectResponse(f"{path}{'?msg=' + quote(msg) if msg else ''}", status_code=303)


_stale = control.is_stale


def _agents_with_state():
    store = get_store()
    out = []
    for a in load_agents():
        st = store.get("agents", a["id"]) or {}
        row = {**a, **st, "enabled": st.get("enabled", a.get("default_enabled", True))}
        if row.get("last_status") == "running" and _stale(row.get("last_started"), a.get("timeout")):
            row["last_status"] = "stopped"
        elif row.get("last_status") == "starting" and _stale(row.get("last_started"), 0):
            row["last_status"] = "failed to start"  # the job never reached the runner (10+ minutes)
        out.append(row)
    return out


def _freshness():
    """What data the agents have, and how current it is (overview and Data page)."""
    store = get_store()
    cov = store.get("control", "filings_coverage")
    if not cov and store.list("filings", limit=1):
        cov = rebuild_coverage(store)  # one-off for filings loaded before coverage was tracked
    fund = store.get("control", "fundamentals")
    upload = store.get("control", "fundamentals_upload")
    ann_age = age_days((cov or {}).get("last"))
    fund_age = age_days((fund or {}).get("imported"))
    return {"ann": cov, "ann_age": ann_age, "upload": upload, "ann_stale": ann_age is None or ann_age > 5,
            "fund": fund, "fund_age": fund_age,
            "fund_stale": fund_age is None or fund_age > (9 if (fund or {}).get("source") == "yahoo" else 30)}


def _funnel():
    """Every screened company, the furthest stage it reached and why it stopped there."""
    store = get_store()
    universe = len(store.list("universe"))
    cands = store.list("candidates")
    scores = {s["id"]: s for s in store.list("scores")}
    proposals = {}
    for p in store.list("proposals"):
        if p.get("action") == "buy starter":
            proposals.setdefault(p.get("symbol"), p)
    held = {h["id"] for h in store.list("holdings")}
    from mb.agents._context import analyst_bands
    bands = analyst_bands(store, scores=scores)
    stage_names = ["Screened (fundamentals loaded)", "Gates: market cap, liquidity, early rejects", "Enough data (4+ rules known, or an inflection)",
                   "Pass 1: Compounder or Inflection lane", "No open hard red flag: watchlist", "Full analysis by the AI analyst",
                   "Conviction 52+ (tier A, B or C after the v2 gates)", "Cleared the red team", "Proposed for purchase",
                   "Approved by you / held"]
    rows = []
    for c in cands:
        sym, gates = c["id"], c.get("gates") or {}
        known = c.get("known") or 0
        lanes = c.get("lanes") or {}
        inflection = bool(lanes.get("inflection"))
        p1 = c.get("pass1_passed", c.get("passed") or bool(c.get("blocked_by")))
        checks = [True, all(v is not False for v in gates.values()), known >= 4 or inflection,
                  bool(p1), c.get("passed") and not c.get("blocked_by")]
        s = scores.get(sym)
        full = bool(s) and s.get("depth") != "triage"
        checks += [full, full and s.get("tier") in ("A", "B", "C"),
                   bool(s) and s.get("tier") in ("A", "B", "C") and not s.get("redteam_needed"),
                   sym in proposals or sym in held, sym in held]
        reached = 0
        for ok in checks:
            if not ok:
                break
            reached += 1
        if reached == len(checks):
            why = "held"
        elif reached < 5:
            why = "; ".join(pass1_reasons(c)) or "did not pass"
        else:
            band = (bands.get(sym) or {}).get("band")
            not_yet = ("quick triage only" + (f" (scored {s.get('triage_score')})" if s else " (not yet)") if band == "light"
                       else "not analysed: below the analyst's deep and triage counts" if band == "tail"
                       else "not health-qualified for the analyst" if band is None
                       else "in the analyst's deep band, not analysed yet")
            why = [not_yet, f"score {s and s.get('score')} below 52",
                   "waiting for the red team", "no ticket yet (portfolio agent)", "ticket awaiting your decision"][reached - 5]
        early = [gates.get(k) for k in EARLY_REJECTS]
        early_ok = False if False in early else (True if True in early else None)
        rows.append({**c, "reached": reached, "early_ok": early_ok, "stage": stage_names[reached - 1], "why": why,
                     "score": s and s.get("score"), "tier": s and s.get("tier"),
                     "band": (bands.get(sym) or {}).get("band")})
    counts = [sum(1 for r in rows if r["reached"] > i) for i in range(len(stage_names))]
    stages = [{"name": "NSE universe", "n": universe}] + [{"name": n, "n": counts[i], "idx": i + 1}
                                                          for i, n in enumerate(stage_names)]
    factors = []
    for k, label in {**GATE_LABELS, **RULE_LABELS}.items():
        vals = [(c.get("gates") or {}).get(k) if k in GATE_LABELS else (c.get("rules") or {}).get(k) for c in cands]
        factors.append({"key": k, "label": label, "pass": sum(v is True for v in vals),
                        "fail": sum(v is False for v in vals), "unknown": sum(v is None for v in vals)})
    rows.sort(key=lambda r: (-r["reached"], -(r.get("met") or 0), r["id"]))
    return stages, factors, rows


def _month_cost():
    store = get_store()
    month = now_iso()[:7]
    c = store.get("costs", month) or {}
    budget = c.get("budget") or settings.monthly_budget_inr
    cost = c.get("cost")
    return {"month": month, "cost": cost, "budget": budget, "currency": c.get("currency") or "INR",
            "pct": (100 * cost / budget) if cost is not None and budget else None, "updated": c.get("updated")}


@app.get("/healthz")
def healthz():
    return {"ok": True, "role": ROLE}


@app.get("/", response_class=HTMLResponse)
def home(request: Request, msg: str = ""):
    """Admins land on the overview; read-only viewers on the ideas page."""
    if not can_act(request):
        return ideas(request)
    return overview(request, msg)


TIER_ORDER = {"A": 0, "B": 1, "C": 2}


def _ideas(store) -> dict:
    """The short version of everything: the analysed ideas worth reading, what changed lately, and the funnel."""
    scores = {s["id"]: s for s in store.list("scores")}
    memos = {m["id"]: m for m in store.list("memos")}
    cands = {c["id"]: c for c in store.list("candidates")}
    held = {h["id"] for h in store.list("holdings")}
    rows = []
    for sym, sc in scores.items():
        if sc.get("tier") not in TIER_ORDER or sc.get("depth") == "triage":
            continue
        m, c = memos.get(sym) or {}, cands.get(sym) or {}
        rows.append({"id": sym, "name": sc.get("name") or c.get("name"), "tier": sc.get("tier"), "score": sc.get("score"),
                     "previous": sc.get("previous_score"), "bis": sc.get("bis"),
                     "evidence": sc.get("evidence_confidence"), "lane": c.get("lane"), "held": sym in held,
                     "industry": c.get("industry"), "mcap": c.get("mcap"),
                     "about": m.get("company_primer"), "case": m.get("multibagger_case") or m.get("one_sentence_thesis"),
                     "risk": (m.get("key_risks") or [None])[0], "redteam": "waiting" if sc.get("redteam_needed") else
                     ("done" if store.get("redteam", sym) else None), "written": m.get("written") or sc.get("analysed")})
    rows.sort(key=lambda r: (TIER_ORDER[r["tier"]], -(r["score"] or 0)))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=21)).isoformat(timespec="seconds")
    changes = []
    for h in store.list("memo_history"):
        if (h.get("written") or "") < cutoff:
            continue
        sc = h.get("score") or {}
        changes.append({"at": h.get("written"), "symbol": h.get("symbol"), "what": "analysed",
                        "text": f"scored {sc.get('score')} (tier {sc.get('tier')})"})
    screens = sorted(store.list("screens"), key=lambda x: x.get("date") or "", reverse=True)
    if screens:
        sc = screens[0]
        if sc.get("added"):
            changes.append({"at": sc.get("date"), "what": "screen", "text": f"{len(sc['added'])} new on the watchlist: "
                            + ", ".join(sc["added"][:8]) + ("…" if len(sc["added"]) > 8 else "")})
        if sc.get("dropped"):
            changes.append({"at": sc.get("date"), "what": "screen", "text": f"{len(sc['dropped'])} left the watchlist: "
                            + ", ".join(sc["dropped"][:8]) + ("…" if len(sc["dropped"]) > 8 else "")})
    for a in store.list("alerts", where=[("severity", "==", "hard")]):
        if a.get("status") == "open" and (a.get("created") or "") >= cutoff:
            changes.append({"at": a.get("created"), "symbol": a.get("symbol"), "what": "flag",
                            "text": f"hard red flag: {a.get('detail') or a.get('rule')}"})
    changes.sort(key=lambda x: x.get("at") or "", reverse=True)
    n_universe = len(store.list("universe"))
    funnel_line = [("NSE universe", n_universe), ("screened", len(cands)),
                   ("on the watchlist", sum(1 for c in cands.values() if c.get("passed"))),
                   ("analysed in depth", sum(1 for s in scores.values() if s.get("depth") != "triage")),
                   ("ideas (tier A-C)", len(rows))]
    return {"ideas": rows, "changes": changes[:12], "funnel_line": funnel_line,
            "screen": screens[0] if screens else None}


@app.get("/ideas", response_class=HTMLResponse)
def ideas(request: Request):
    return render(request, "ideas.html", nav="/ideas", **_ideas(get_store()))


@app.get("/overview", response_class=HTMLResponse)
def overview(request: Request, msg: str = ""):
    store = get_store()
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    stats = {
        "candidates": len(store.list("candidates", where=[("passed", "==", True)])),
        "hard_alerts": len(store.list("alerts", where=[("severity", "==", "hard"), ("status", "==", "open")])),
        "soft_alerts": len(store.list("alerts", where=[("severity", "==", "soft"), ("status", "==", "open")])),
        "filings_7d": len(store.list("filings", where=[("ingested", ">=", week_ago)])),
        "pending": len(store.list("proposals", where=[("status", "==", "pending")])),
    }
    stages, _, _ = _funnel()
    return render(request, "overview.html", stats=stats, cost=_month_cost(),
                  fresh=_freshness(), stages=stages, msg=msg, nav="/overview" if not can_act(request) else "/",
                  **_pipeline_ctx())


def _pipeline_ctx(with_ready: bool = True) -> dict:
    """The stages in pipeline order with their state and (with_ready) what each has waiting."""
    from mb import pipeline
    store = get_store()
    agents = {a["id"]: a for a in _agents_with_state()}
    try:
        info = pipeline.ready(store) if with_ready else {}
    except Exception as exc:  # the view still works without the counts
        info = {a: {"due": False, "why": f"could not check: {type(exc).__name__}"} for a in agents}
    run = pipeline.state(store)
    done = {s["agent"]: s for s in run.get("steps") or []} if run.get("status") == "running" else {}
    order = [a for a in pipeline.ORDER if a in agents]
    stages = [{**agents[a], "ready": info.get(a) or {}, "step": done.get(a), "n_order": i + 1,
               "current": run.get("status") == "running" and run.get("current") == a} for i, a in enumerate(order)]
    side = [{**agents[a], "ready": info.get(a) or {}} for a in pipeline.SIDE if a in agents]
    return {"pipe": stages, "pipe_side": side, "pipe_run": run}


def _wants_json(request: Request) -> bool:
    return request.headers.get("x-requested-with") == "fetch"


@app.get("/pipeline/view", response_class=HTMLResponse)
def pipeline_view(request: Request):
    """The pipeline block alone, re-rendered in place by the overview page."""
    return render(request, "_pipeline.html", **_pipeline_ctx())


@app.get("/pipeline/status")
def pipeline_status():
    """Cheap poll for the overview: each stage's run state and the pipeline run (no readiness counts)."""
    from mb import pipeline
    agents = {a["id"]: {"status": a.get("last_status"), "started": a.get("last_started"),
                        "finished": a.get("last_finished")} for a in _agents_with_state()}
    run = pipeline.state(get_store())
    return {"agents": agents, "pipeline": {k: run.get(k) for k in ("id", "status", "current", "note")}}


@app.post("/pipeline/run")
def pipeline_run(request: Request, start: str = Form("")):
    from mb import pipeline
    store = get_store()
    user = current_user(request)
    if (store.get("control", "global") or {}).get("killed"):
        msg, ok = "Kill switch is on: release it first", False
    elif pipeline.state(store).get("status") == "running":
        msg, ok = "A pipeline run is already going: stop it first", False
    else:
        doc = pipeline.start(store, first=start or None, by=user)
        ok = bool(doc.get("current"))
        msg = (f"Pipeline started at {doc['current']}" if ok else "Nothing to run: no stage has work ready")
        if ok:
            store.set("agents", doc["current"], {"last_status": "starting", "last_started": now_iso()}, merge=True)
        store.set("audit", f"{now_iso()}-pipeline-run", {"at": now_iso(), "user": user, "action": "pipeline run",
                                                         "from": start or "first ready"})
    return JSONResponse({"ok": ok, "msg": msg}) if _wants_json(request) else back("/", msg)


@app.post("/pipeline/stop")
def pipeline_stop(request: Request):
    """Ends the pipeline run after the current stage (that stage's run keeps going unless stopped on its card)."""
    from mb import pipeline
    user = current_user(request)
    pipeline.cancel(get_store(), by=user)
    msg = "Pipeline stopped: the stage that is running finishes, nothing after it starts"
    return JSONResponse({"ok": True, "msg": msg}) if _wants_json(request) else back("/", msg)


@app.get("/agents/{agent_id}", response_class=HTMLResponse)
def agent_detail(request: Request, agent_id: str, msg: str = ""):
    agent = next((a for a in _agents_with_state() if a["id"] == agent_id), None)
    if not agent:
        raise HTTPException(404)
    runs = get_store().list("runs", where=[("agent", "==", agent_id)], order_by="started", limit=30)
    for r in runs:
        if r.get("status") == "running" and _stale(r.get("started"), agent.get("timeout")):
            r["status"] = "stopped"  # cancelled outside the portal; Cloud Run has the details
    running = any(r.get("status") == "running" for r in runs)
    return render(request, "agent.html", agent=agent, runs=runs, msg=msg, running=running,
                  redo_agents=("theme", "analyst", "redteam", "fundamentals"))


@app.post("/agents/{agent_id}/{action}")
def agent_action(request: Request, agent_id: str, action: str):
    if agent_id not in {a["id"] for a in load_agents()}:
        raise HTTPException(404)
    user = current_user(request)
    as_json = _wants_json(request)

    def fail(text):
        return JSONResponse({"ok": False, "msg": text}) if as_json else back(f"/agents/{agent_id}", text)

    if action in ("run", "redo"):
        if (get_store().get("control", "global") or {}).get("killed"):
            return fail("Kill switch is on: release it on the overview first")
        try:
            control.run_now(agent_id, redo=action == "redo")
        except control.AlreadyRunning:
            return fail("Already running: wait for that run to finish, or stop it first")
        # shown as "starting" until the job's container is up and the runner marks it running
        get_store().set("agents", agent_id, {"last_status": "starting", "last_started": now_iso()}, merge=True)
        msg = "Run started (redoing every stock, ignoring saved results)" if action == "redo" else "Run started"
    elif action == "stop":
        msg = f"Stopped {control.stop(agent_id)} running execution(s)"
    elif action in ("pause", "resume"):
        control.set_enabled(agent_id, action == "resume", by=user)
        msg = "Schedule resumed" if action == "resume" else "Schedule paused"
    else:
        raise HTTPException(400)
    get_store().set("audit", f"{now_iso()}-{agent_id}-{action}",
                    {"at": now_iso(), "user": user, "agent": agent_id, "action": action})
    return JSONResponse({"ok": True, "msg": msg}) if as_json else back(f"/agents/{agent_id}", msg)


@app.post("/kill")
def kill(request: Request, action: str = Form(...)):
    user = current_user(request)
    if action == "kill":
        control.kill_all("stopped from portal", by=user)
        msg = "All agents stopped and schedules paused"
    else:
        control.release_kill(by=user)
        msg = "Kill switch released, schedules restored"
    get_store().set("audit", f"{now_iso()}-global-{action}", {"at": now_iso(), "user": user, "action": action})
    return back("/", msg)


@app.get("/funnel", response_class=HTMLResponse)
def funnel(request: Request, stage: int = 0, q: str = ""):
    stages, factors, rows = _funnel()
    if stage:
        rows = [r for r in rows if r["reached"] == stage]
    if q:
        rows = [r for r in rows if q.upper() in r["id"] or q.lower() in (r.get("name") or "").lower()]
    store = get_store()
    shown = 500 if (stage or q) else 100  # the full list is long; a stage or a search narrows it
    return render(request, "funnel.html", stages=stages, factors=factors, rows=rows[:shown], total=len(rows),
                  stage=stage, q=q, rule_labels=RULE_LABELS, gate_labels=GATE_LABELS, fresh=_freshness(),
                  screen=(store.list("screens", order_by="date", limit=1) or [None])[0])


@app.get("/candidates", response_class=HTMLResponse)
def candidates(request: Request, all: int = 0):
    store = get_store()
    where = [] if all else [("passed", "==", True)]
    from mb.agents._context import strength
    rows = sorted(store.list("candidates", where=where, order_by="met", limit=3000 if all else 500), key=strength)
    lane = request.query_params.get("lane", "")
    if lane in ("compounder", "inflection"):
        rows = [r for r in rows if (r.get("lanes") or {}).get(lane)]
    rows = rows[:500]
    from mb.agents._context import qualified
    need = int(llm.get_settings(store).get("min_rules_met") or 5)
    for r in rows:
        r["qualified"] = qualified(r, need)
    alerts = {}
    for a in store.list("alerts", where=[("status", "==", "open")]):
        alerts.setdefault(a.get("symbol"), []).append(a)
    return render(request, "candidates.html", rows=rows, alerts=alerts, show_all=all, lane=lane,
                  progress=_progress(store),
                  screen=(store.list("screens", order_by="date", limit=1) or [None])[0])


@app.get("/alerts", response_class=HTMLResponse)
def alerts(request: Request, status: str = "open"):
    rows = get_store().list("alerts", where=[("status", "==", status)], order_by="created", limit=300)
    rows.sort(key=lambda a: a.get("severity") != "hard")
    return render(request, "alerts.html", rows=rows, status=status)


@app.post("/alerts/{alert_id}")
def alert_update(request: Request, alert_id: str, status: str = Form(...), note: str = Form("")):
    if status not in ("open", "dismissed", "confirmed"):
        raise HTTPException(400)
    get_store().set("alerts", alert_id, {"status": status, "note": note, "reviewed_by": current_user(request),
                                         "reviewed": now_iso()}, merge=True)
    return back("/alerts", "Alert updated")


@app.get("/filings", response_class=HTMLResponse)
def filings(request: Request, symbol: str = ""):
    store = get_store()
    where = [("symbol", "==", symbol.upper())] if symbol else []
    rows = store.list("filings", where=where, order_by="ingested", limit=200)
    from mb.timefmt import filing_date
    def when(r):
        d = filing_date(r.get("date"))
        return d.timestamp() if d else 0.0
    rows.sort(key=when, reverse=True)  # newest filing first
    return render(request, "filings.html", rows=rows, symbol=symbol)


@app.get("/approvals", response_class=HTMLResponse)
def approvals(request: Request, status: str = "pending"):
    rows = get_store().list("proposals", where=[("status", "==", status)], order_by="created", limit=200)
    return render(request, "approvals.html", rows=rows, status=status)


@app.post("/approvals/{pid}")
def approval_decide(request: Request, pid: str, decision: str = Form(...), note: str = Form("")):
    if decision not in ("approved", "rejected", "edited"):
        raise HTTPException(400)
    store = get_store()
    p = store.get("proposals", pid)
    if not p:
        raise HTTPException(404)
    store.set("proposals", pid, {"status": decision, "decision_note": note, "decided_by": current_user(request),
                                 "decided": now_iso()}, merge=True)
    store.set("journal", f"{now_iso()}-{pid}", {"at": now_iso(), "proposal": pid, "symbol": p.get("symbol"),
                                                 "action": p.get("action"), "decision": decision, "note": note})
    # Approval means "I am placing this order myself"; the holdings list drives exit checks and the 25-name cap.
    if decision in ("approved", "edited") and p.get("symbol"):
        if p.get("action") == "exit":
            store.delete("holdings", p["symbol"])
        else:
            store.set("holdings", p["symbol"], {"symbol": p["symbol"], "tier": p.get("tier"), "size_pct": p.get("size_pct"),
                                                "since": now_iso(), "proposal": pid}, merge=True)
    return back("/approvals", f"Proposal {decision}. Place any order yourself with your broker.")


@app.get("/data", response_class=HTMLResponse)
def data_page(request: Request, msg: str = ""):
    store = get_store()
    blob = get_blob()
    return render(request, "data.html", fundamentals=store.get("control", "fundamentals"), fresh=_freshness(),
                  universe=len(store.list("universe")), inbox=blob.list("filings/inbox/"),
                  processed=blob.list("filings/processed/")[-5:], fund_inbox=blob.list(FUND_INBOX),
                  fund_processed=sorted(blob.list("fundamentals/processed/"))[-5:],
                  upload=store.get("control", "fundamentals_upload"), msg=msg)


@app.post("/data/fundamentals/import-inbox")
def import_fundamentals_inbox(request: Request):
    """Starts the screener now: it imports the files waiting in the bucket (the Friday Trendlyne download),
    runs the red-flag checks on them and re-screens, instead of waiting for Saturday 07:00."""
    store = get_store()
    waiting = get_blob().list(FUND_INBOX)
    if not waiting:
        return back("/data", "No files waiting in the bucket")
    if (store.get("control", "global") or {}).get("killed"):
        return back("/data", "Kill switch is on: release it on the overview first")
    try:
        control.run_now("screener")
    except control.AlreadyRunning:
        return back("/data", "The screener is already running and will pick these files up if it hasn't yet; "
                             "otherwise try again when it finishes")
    store.set("audit", f"{now_iso()}-import-inbox", {"at": now_iso(), "user": current_user(request),
                                                    "action": "import fundamentals inbox", "files": len(waiting)})
    return back("/data", f"Importing {len(waiting)} file(s) from the bucket: the screener is loading and "
                         "re-screening now (a few minutes). Refresh this page to see the result.")


@app.post("/data/fundamentals")
async def upload_fundamentals(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 20_000_000:
        return back("/data", "File too large (20 MB max)")
    try:
        report = import_file(get_store(), get_blob(), data, file.filename or "export.csv")
    except Exception as exc:
        return back("/data", f"Import failed: {exc}")
    return back("/data", f"Imported {report['rows']} companies")


@app.post("/data/announcements")
async def upload_announcements(file: UploadFile = File(...)):
    data = await file.read()
    name = (file.filename or "announcements.csv").replace("/", "_")
    if len(data) > 20_000_000:
        return back("/data", "File too large (20 MB max)")
    try:
        _, report = parse_announcements(data, name)  # validate before queueing
    except Exception as exc:
        return back("/data", f"Import failed: {exc}")
    get_blob().put(f"filings/inbox/{now_iso().replace(':', '')}-{name}", data, "text/csv")
    try:
        control.run_now("ingestion")
    except control.AlreadyRunning:
        return back("/data", f"Queued {report['rows']} {report['exchange']} announcements; the ingestion agent is "
                             "already running, and the next run loads them if this one started before the upload")
    return back("/data", f"Queued {report['rows']} {report['exchange']} announcements; the ingestion agent is loading them now")


@app.get("/research", response_class=HTMLResponse)
def research(request: Request, msg: str = ""):
    store = get_store()
    scores = sorted(store.list("scores"), key=lambda s: -(s.get("score") or 0))
    themes = sorted(store.list("themes"), key=lambda t: (not t.get("active"), -(t.get("total") or 0)))
    held = {h["id"] for h in store.list("holdings")}
    return render(request, "research.html", scores=scores, themes=themes, held=held,
                  facts=len(store.list("facts")), rescore=store.get("control", "rescore"), msg=msg)


@app.post("/research/rescore")
def research_rescore(request: Request):
    """Recomputes every analysed stock's score under the current rules from its saved memo (no LLM calls)."""
    from mb import rescore
    out = rescore.run(get_store())
    get_store().set("audit", f"{now_iso()}-rescore", {"at": now_iso(), "user": current_user(request),
                                                     "action": "rescore", "rescored": out["rescored"]})
    return back("/research", f"Recalculated {out['rescored']} scores with the current rules (no LLM calls); "
                             f"{out['unchanged_inputs']} keep their analysis until their data changes")


@app.get("/research/{symbol}", response_class=HTMLResponse)
def research_company(request: Request, symbol: str):
    store = get_store()
    sym = symbol.upper()
    memo, score = store.get("memos", sym), store.get("scores", sym)
    if not memo and not score:
        raise HTTPException(404, "No research on this company yet")
    facts = store.list("facts", where=[("symbol", "==", sym)], order_by="extracted", limit=100)
    history = store.list("memo_history", where=[("symbol", "==", sym)], order_by="written", limit=10)
    comments = sorted((c for c in store.list("comments", where=[("symbol", "==", sym)]) if not c.get("hidden")),
                      key=lambda c: c.get("at") or "", reverse=True)
    fund = store.get("fundamentals", sym) or {}
    return render(request, "research_company.html", sym=sym, memo=memo or {}, score=score or {},
                  redteam=store.get("redteam", sym), facts=facts, history=history,
                  fundamentals=fund, weights=WEIGHTS,
                  cand=store.get("candidates", sym) or {}, comments=comments, me=current_user(request),
                  msg=request.query_params.get("msg", ""))


CONCALL_WORDS = ("transcript", "concall", "con call", "conference call", "earnings call")
DOC_KINDS = [("annual-report", "Annual report"), ("results", "Results"), ("presentation", "Investor presentation"),
             ("concall", "Concall transcript"), ("rating", "Credit rating")]


def _sources(store, sym: str) -> dict:
    """What the research rests on, and for anything missing whether it was never fetched or isn't available:
    filings on file and read, company documents read / waiting / requested, and the PC task's last report."""
    from mb.agents.extraction import _old, routine
    filings = store.list("filings", where=[("symbol", "==", sym)])
    read = [f for f in filings if f.get("extracted")]
    skipped = [f for f in filings if not f.get("extracted") and (routine(f) or _old(f))]
    concall_filings = [f for f in filings if any(w in (f.get("subject") or "").lower() for w in CONCALL_WORDS)]
    docs = store.list("documents", where=[("symbol", "==", sym)])
    waiting = [p.rsplit("/", 1)[-1] for p in get_blob().list(f"inbox/docs/{sym}/") if not p.endswith("/")]
    wanted = (store.get("control", "docs_wanted") or {})
    report = {}
    try:
        raw = get_blob().get("docs/fetch_report.json")
        report = (json.loads(raw) if raw else {}) or {}
    except Exception:
        report = {}
    rep = (report.get("stocks") or {}).get(sym) or {}
    kinds = []
    for kind, label in DOC_KINDS:
        got = [d for d in docs if d.get("kind") == kind or (d.get("file") or "").rsplit("/", 1)[-1].startswith(kind)]
        wait = [w for w in waiting if w.startswith(kind)]
        missing = [m for m in rep.get("not_found") or [] if str(m.get("type") if isinstance(m, dict) else m).startswith(kind)]
        if got:
            state, detail = "read", ", ".join(sorted((d.get("file") or "").rsplit("/", 1)[-1] for d in got))
        elif wait:
            state, detail = "waiting", "downloaded, waiting for fact extraction: " + ", ".join(wait)
        elif missing:
            m = missing[0]
            state, detail = "unavailable", "the PC task looked but found none" + (
                f": {m.get('note')}" if isinstance(m, dict) and m.get("note") else "") + (
                f" ({report.get('updated', '')[:10]})" if report.get("updated") else "")
        elif kind == "concall" and concall_filings:
            n = sum(1 for f in concall_filings if f.get("extracted"))
            state, detail = ("read" if n else "filing"), (f"{len(concall_filings)} concall filing(s) on the exchange, "
                                                         f"{n} read")
        else:
            state, detail = "not_fetched", ""
        kinds.append({"kind": kind, "label": label, "state": state, "detail": detail})
    from mb import requests
    req = requests.for_symbol(store, sym).get("documents")
    on_list = sym in (wanted.get("symbols") or [])
    return {"filings": len(filings), "filings_read": len(read), "filings_skipped": len(skipped),
            "filings_unread": len(filings) - len(read) - len(skipped),
            "latest_filing": max((f.get("date") or f.get("ingested") or "" for f in filings), default=""),
            "docs": kinds, "docs_read": len(docs), "on_list": on_list, "list_updated": wanted.get("updated"),
            "request": req, "report_updated": report.get("updated"), "reported": bool(rep)}


def _stock_stages(store, sym: str) -> dict:
    """Per-stock pipeline view: each stage, whether it is done for this stock, and what is left."""
    from mb import requests
    from mb.agents._context import qualified
    from mb.agents.fundamentals import STMT_FIELDS
    from mb.playbooks import critical_missing
    f = store.get("fundamentals", sym) or {}
    c = store.get("candidates", sym) or {}
    score, memo, rt = store.get("scores", sym) or {}, store.get("memos", sym) or {}, store.get("redteam", sym)
    filings = store.list("filings", where=[("symbol", "==", sym)])
    facts = store.list("facts", where=[("symbol", "==", sym)])
    docs_done = store.list("documents", where=[("symbol", "==", sym)])
    docs_waiting = get_blob().list(f"inbox/docs/{sym}/")
    alerts = [a for a in store.list("alerts", where=[("symbol", "==", sym)]) if a.get("status") == "open"]
    triggers = sorted(store.list("triggers", where=[("symbol", "==", sym)]), key=lambda t: t.get("created") or "",
                      reverse=True)
    proposals = [x for x in store.list("proposals", where=[("symbol", "==", sym)])]
    held = bool(store.get("holdings", sym))
    reqs = requests.for_symbol(store, sym)
    need = int(llm.get_settings(store).get("min_rules_met") or 5)
    ok = qualified(c, need)
    unextracted = [x for x in filings if not x.get("extracted")]
    wanted = sym in ((store.get("control", "docs_wanted") or {}).get("symbols") or [])

    def st(agent, label, state, detail, when=None, llm_stage=False, can_run=True):
        return {"agent": agent, "label": label, "state": state, "detail": detail, "when": when, "llm": llm_stage,
                "can_run": can_run and agent in requests.STAGE_IDS, "request": reqs.get(agent)}
    stages = []
    if not f:
        stages.append(st("fundamentals", "Fundamentals", "todo", "no numbers on file yet"))
    else:
        has_change = f.get("revenue_acceleration") is not None or f.get("qtr_margin_delta") is not None
        stages.append(st("fundamentals", "Fundamentals", "done" if f.get("stmt_fields") == STMT_FIELDS or has_change
                         else "partial", ("statements and change variables on file" if has_change else
                                          "ratios only: no change variables yet (refresh fetches them)") +
                         (" · Trendlyne overlay" if f.get("overlay_as_of") else ""), f.get("as_of")))
    if not c:
        stages.append(st("screener", "Screen (Pass 1)", "todo", "not screened yet"))
    else:
        lane = c.get("lane")
        why = "; ".join(pass1_reasons(c)) if not c.get("passed") else ""
        stages.append(st("screener", "Screen (Pass 1)", "done" if c.get("passed") else "failed",
                         (f"passed: {lane} lane" if c.get("passed") else f"did not pass: {why or c.get('blocked_by') or ''}")
                         + f" · {c.get('met')}/{c.get('known')} rules", c.get("screened")))
    stages.append(st("forensic", "Red-flag checks", "failed" if any(a.get("severity") == "hard" for a in alerts)
                     else "done", f"{len(alerts)} open flag(s)" if alerts else "no open flags", can_run=False))
    stages.append(st("documents", "Company documents", "done" if docs_done else "waiting" if docs_waiting else "todo",
                     f"{len(docs_done)} read, {len(docs_waiting)} waiting in the bucket" +
                     ("" if docs_done or docs_waiting else (" · on the PC download list" if wanted else
                                                           " · not on the PC download list (top 50 only): "
                                                           "Fetch puts it first")),
                     can_run=False))
    stages[-1]["request"] = reqs.get("documents")
    unavailable = [d["label"].lower() for d in _sources(store, sym)["docs"] if d["state"] == "unavailable"]
    if unavailable:
        stages[-1]["detail"] += " · not available from the company: " + ", ".join(unavailable)
    ext_state = "done" if (filings or docs_done) and not unextracted and not docs_waiting else (
        "partial" if facts else "todo")
    stages.append(st("extraction", "Fact extraction", ext_state,
                     f"{len(facts)} facts; {len(unextracted)} of {len(filings)} filings and {len(docs_waiting)} "
                     "documents still to read", max((x.get("extracted") or "" for x in facts), default=None),
                     llm_stage=True))
    if memo:
        stale = (score.get("rules_version") or "") < "v2" or not memo.get("bis_scored")
        stages.append(st("analyst", "Company analyst", "partial" if stale else "done",
                         f"score {score.get('score')} · tier {score.get('tier')} · evidence "
                         f"{score.get('evidence_confidence') or '?'}" + (" · memo predates strategy v2" if stale else ""),
                         memo.get("written"), llm_stage=True))
    elif score.get("depth") == "triage":
        stages.append(st("analyst", "Company analyst", "partial",
                         f"quick triage only: {score.get('triage_score')} on the numbers · "
                         f"{(score.get('triage') or {}).get('summary') or ''}", score.get("analysed"), llm_stage=True))
    else:
        stages.append(st("analyst", "Company analyst", "todo", "not analysed yet", llm_stage=True))
    from mb.agents._context import BAND_LABELS, analyst_bands
    band = analyst_bands(store).get(sym)
    stages[-1]["detail"] += (f" · analyst band: {BAND_LABELS[band['band']]} ({band['why']})" if band
                             else " · not health-qualified: scheduled runs skip it")
    if rt:
        stages.append(st("redteam", "Red team", "done", f"{rt.get('verdict')} · {rt.get('score_before')} → "
                         f"{rt.get('score_after')}", rt.get("written"), llm_stage=True, can_run=bool(memo)))
    else:
        stages.append(st("redteam", "Red team", "todo" if score.get("redteam_needed") else "na",
                         "waiting (tier A/B)" if score.get("redteam_needed") else "only needed for tier A and B",
                         llm_stage=True, can_run=bool(memo)))
    prop = next((x for x in sorted(proposals, key=lambda x: x.get("created") or "", reverse=True)), None)
    stages.append(st("portfolio", "Proposal / holding", "done" if held or prop else "na",
                     "held" if held else f"{prop.get('action')} · {prop.get('status')}" if prop else "no ticket",
                     can_run=False))
    fact_types = [x.get("type") for x in facts]
    return {"stages": stages, "fund": f, "cand": c, "score": score, "memo": memo, "qualified": ok,
            "facts": facts, "docs": docs_done, "docs_waiting": docs_waiting, "alerts": alerts,
            "triggers": triggers[:15], "filings": len(filings),
            "missing_sector_data": critical_missing(c.get("playbook"), f, fact_types) if c else []}


def _progress(store) -> dict:
    """Compact per-stock progress for the watchlist: {symbol: {extraction, analyst, redteam}}."""
    facts = {}
    for x in store.list("facts"):
        facts[x.get("symbol")] = facts.get(x.get("symbol"), 0) + 1
    scores = {x["id"]: x for x in store.list("scores")}
    rts = {x["id"] for x in store.list("redteam")}
    out = {}
    for sym in set(facts) | set(scores):
        sc = scores.get(sym) or {}
        out[sym] = {"facts": facts.get(sym, 0), "analysed": bool(sc) and sc.get("depth") != "triage",
                    "triage": sc.get("triage_score") if sc.get("depth") == "triage" else None,
                    "tier": sc.get("tier"), "redteam": sym in rts}
    from mb.agents._context import analyst_bands
    for sym, b in analyst_bands(store, scores=scores).items():
        out.setdefault(sym, {"facts": 0})["band"] = b["band"]
    return out


@app.get("/stock", response_class=HTMLResponse)
def stock_lookup(symbol: str = ""):
    return RedirectResponse(f"/stock/{quote(symbol.strip().upper())}" if symbol.strip() else "/candidates",
                            status_code=303)


@app.get("/stock/{symbol}", response_class=HTMLResponse)
def stock_page(request: Request, symbol: str, msg: str = ""):
    from mb.requests import STAGES
    store = get_store()
    sym = symbol.upper()
    data = _stock_stages(store, sym)
    if not data["fund"] and not data["cand"] and not data["memo"]:
        raise HTTPException(404, "Unknown stock (no fundamentals, screen or research for it)")
    return render(request, "stock.html", sym=sym, **data, stage_labels={a: lbl for a, lbl, _ in STAGES},
                  rule_labels=RULE_LABELS, msg=msg)


@app.post("/stock/{symbol}/run/{agent_id}")
def stock_run(request: Request, symbol: str, agent_id: str):
    """Runs one stage for one stock. If that agent is busy, the request waits and is taken first by its
    next run (a run in progress starts one for the waiting stocks when it ends)."""
    from mb import requests
    sym = symbol.upper()
    if agent_id not in requests.STAGE_IDS:
        raise HTTPException(400)
    store = get_store()
    if (store.get("control", "global") or {}).get("killed"):
        return back(f"/stock/{sym}", "Kill switch is on: release it on the overview first")
    user = current_user(request)
    requests.add(store, agent_id, sym, user)
    store.set("audit", f"{now_iso()}-{agent_id}-{sym}", {"at": now_iso(), "user": user, "agent": agent_id,
                                                        "symbol": sym, "action": "run for stock"})
    try:
        control.run_now(agent_id, env={"MB_SYMBOLS": sym})
    except control.AlreadyRunning:
        return back(f"/stock/{sym}", f"{agent_id} is busy with another run: {sym} is queued and goes first "
                                     "in its next run (started automatically when the current one ends)")
    return back(f"/stock/{sym}", f"Started {agent_id} for {sym}. Refresh in a minute or two to see the result.")


@app.post("/stock/{symbol}/documents")
def stock_documents(request: Request, symbol: str):
    """Asks the PC documents task to fetch this stock's annual report, presentation and concall transcript on its
    next run: the stock goes to the top of docs/wanted.json (marked requested) right away."""
    from mb import requests
    from mb.agents.screener import publish_docs_wanted
    sym = symbol.upper()
    store = get_store()
    user = current_user(request)
    requests.add(store, "documents", sym, user)
    store.set("audit", f"{now_iso()}-documents-{sym}", {"at": now_iso(), "user": user, "symbol": sym,
                                                       "action": "request documents"})
    publish_docs_wanted(store)
    dest = request.headers.get("referer") or f"/stock/{sym}"
    path = urlparse(dest).path if urlparse(dest).netloc in ("", request.url.netloc) else f"/stock/{sym}"
    return back(path, f"Requested documents for {sym}: it is now first on the PC download list. The PC task "
                      "fetches them on its next run; then run Fact extraction and the Company analyst for it.")


COMMENT_MAX, COMMENTS_PER_DAY = 2000, 20


@app.post("/research/{symbol}/comment")
async def research_comment(request: Request, symbol: str):
    """Any signed-in person, viewers included, can say what they think of the stock or the analysis."""
    store = get_store()
    sym = symbol.upper()
    form = await request.form()
    text = str(form.get("text") or "").strip()[:COMMENT_MAX]
    user = current_user(request)
    if not text:
        return back(f"/research/{sym}#views", "Write something first")
    today = now_iso()[:10]
    mine = [c for c in store.list("comments", where=[("user", "==", user)]) if (c.get("at") or "")[:10] == today]
    if len(mine) >= COMMENTS_PER_DAY:
        return back(f"/research/{sym}#views", f"Daily limit of {COMMENTS_PER_DAY} comments reached")
    stamp = now_iso()
    cid = f"{sym}-{stamp}-{uuid.uuid4().hex[:6]}"
    store.set("comments", cid, {"symbol": sym, "user": user, "text": text, "at": stamp,
                                "role": getattr(request.state, "role", None) or "admin"})
    return back(f"/research/{sym}#views", "Thanks, your view is saved")


@app.post("/research/{symbol}/comment/{cid}/hide")
def research_comment_hide(request: Request, symbol: str, cid: str):
    """Owners can hide a comment; its author can remove their own."""
    store = get_store()
    c = store.get("comments", cid)
    user = current_user(request)
    if not c or not (can_act(request) or c.get("user") == user):
        raise HTTPException(403, NOT_ALLOWED_CHANGE)
    store.set("comments", cid, {"hidden": True, "hidden_by": user, "hidden_at": now_iso()}, merge=True)
    return back(f"/research/{symbol.upper()}#views", "Comment removed")


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str = ""):
    store = get_store()
    cfg = llm.get_settings(store)
    calls = store.list("llm_calls", order_by="at", limit=20)
    spend = llm.spend_today(store)
    cap = float(cfg["daily_cap_usd"])
    ready = {"subscription": bool(os.getenv("MB_CLAUDE_TOKEN_SET") or os.getenv("CLAUDE_CODE_OAUTH_TOKEN")),
             "vertex": True,
             "openai": bool(os.getenv("MB_OPENAI_KEY_SET") or os.getenv("OPENAI_API_KEY"))}
    return render(request, "settings.html", llm=cfg, providers=llm.PROVIDERS, models=llm.MODELS, prices=llm.PRICES,
                  openai_models=llm.openai_models(), efforts=llm.EFFORTS, spend=spend, cap=cap,
                  left=max(0.0, cap - float(spend.get("usd") or 0)), month=llm.month_usage(store),
                  limits=llm.limits(store), calls=calls, ready=ready, msg=msg, band_counts=_band_counts(store))


def _band_counts(store) -> dict:
    from mb.agents._context import analyst_bands
    bands = analyst_bands(store)
    return {b: sum(1 for v in bands.values() if v["band"] == b) for b in ("deep", "light", "tail")}


@app.post("/settings")
def settings_save(request: Request, provider: str = Form(...), model: str = Form(""), openai_model: str = Form(""),
                  openai_model_custom: str = Form(""), effort: str = Form(...), daily_cap_usd: float = Form(...),
                  openai_price_in: float = Form(2.5), openai_price_out: float = Form(15.0),
                  analyst_per_run: int = Form(50), extraction_per_run: int = Form(50),
                  redteam_per_run: int = Form(50), min_rules_met: int = Form(5),
                  analyst_deep_count: int = Form(40), analyst_light_count: int = Form(80),
                  analyst_redo_days: int = Form(14), triage_model: str = Form("claude-sonnet-5-5"),
                  extraction_model: str = Form("claude-sonnet-5-5"), pipeline_auto: str = Form("")):
    if provider == "openai":
        model = (openai_model_custom or openai_model).strip()
    if provider not in llm.PROVIDERS or not llm.valid_model(provider, model) or effort not in llm.EFFORTS or \
            not 0 <= daily_cap_usd <= 50 or not (0 <= openai_price_in <= 500 and 0 <= openai_price_out <= 2000) or \
            not all(1 <= n <= 200 for n in (analyst_per_run, extraction_per_run, redteam_per_run)) or \
            not 1 <= min_rules_met <= 7 or not 0 <= analyst_deep_count <= 300 or \
            not 0 <= analyst_light_count <= 500 or not 1 <= analyst_redo_days <= 90 or triage_model not in llm.MODELS or \
            extraction_model not in llm.MODELS:
        raise HTTPException(400)
    user = current_user(request)
    get_store().set("control", "llm", {"provider": provider, "model": model, "effort": effort,
                                       "daily_cap_usd": daily_cap_usd, "openai_price_in": openai_price_in,
                                       "openai_price_out": openai_price_out, "analyst_per_run": analyst_per_run,
                                       "extraction_per_run": extraction_per_run, "redteam_per_run": redteam_per_run,
                                       "min_rules_met": min_rules_met, "analyst_deep_count": analyst_deep_count,
                                       "analyst_light_count": analyst_light_count,
                                       "analyst_redo_days": analyst_redo_days, "triage_model": triage_model,
                                       "extraction_model": extraction_model, "pipeline_auto": bool(pipeline_auto),
                                       "updated": now_iso(), "by": user},
                    merge=True)
    get_store().set("audit", f"{now_iso()}-llm-settings", {"at": now_iso(), "user": user, "action": "llm settings",
                                                          "provider": provider, "model": model})
    return back("/settings", "Saved. Agents use the new settings from their next run.")


@app.get("/viewers", response_class=HTMLResponse)
def viewers_page(request: Request, msg: str = ""):
    """Who has signed in read-only, when, and the controls to block or let them back in (admins only)."""
    if not can_act(request):
        raise HTTPException(403, NOT_ALLOWED_CHANGE)
    store = get_store()
    rows = sorted(store.list("viewers"), key=lambda v: v.get("last_seen") or "", reverse=True)
    active = sum(1 for v in rows if v.get("status") != "blocked" and not v.get("named"))
    return render(request, "viewers.html", rows=rows, cap=_viewer_cap(store), active=active, msg=msg,
                  open_signup="*" in settings.viewer_users)


@app.post("/viewers/cap")
def viewers_cap(request: Request, cap: int = Form(...)):
    if not 0 <= cap <= 1000:
        raise HTTPException(400)
    get_store().set("control", "viewers", {"cap": cap, "updated": now_iso(), "by": current_user(request)}, merge=True)
    return back("/viewers", f"Viewer limit set to {cap}")


@app.post("/viewers/{email}/{action}")
def viewers_action(request: Request, email: str, action: str):
    store = get_store()
    email = email.lower()
    if action not in ("block", "unblock", "remove") or not store.get("viewers", email):
        raise HTTPException(400)
    if action == "remove":  # frees the slot; they can sign up again while there is room
        store.delete("viewers", email)
        msg = f"Removed {email}: they can sign up again while there is room (block them to stop that)"
    else:
        store.set("viewers", email, {"status": "blocked" if action == "block" else "active",
                                     "changed": now_iso(), "by": current_user(request)}, merge=True)
        msg = f"Blocked {email}: they can no longer open the portal" if action == "block" else f"{email} can view again"
    store.set("audit", f"{now_iso()}-viewer-{action}", {"at": now_iso(), "user": current_user(request),
                                                       "action": f"viewer {action}", "viewer": email})
    return back("/viewers", msg)


@app.get("/costs", response_class=HTMLResponse)
def costs(request: Request):
    months = get_store().list("costs", order_by="month", limit=12)
    return render(request, "costs.html", cost=_month_cost(), months=months)


@app.post("/hooks/budget")
async def budget_hook(request: Request):
    """Pub/Sub push from the billing budget. Only the guard service exposes this to Pub/Sub."""
    if ROLE != "guard" and settings.backend == "gcp":
        raise HTTPException(404)
    body = await request.json()
    data = body.get("message", {}).get("data")
    if not data:
        return {"ignored": True}
    return control.record_budget_notification(json.loads(base64.b64decode(data)))
