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
        def build():
            m = {}
            for u in get_store().list("universe", fields=("name",)):
                k = _name_key(u.get("name"))
                if k and not str(u["id"]).isdigit():
                    m.setdefault(k, u["id"])
            return m
        try:
            _nse_cache.update(at=time.time(), map=cached("nse_map", build, 3600))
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


def ext_links(symbol, name=None) -> dict:
    """Yahoo Finance, TradingView and Screener.in pages for a stock (as in the momentum portal). A BSE-only stock
    (numeric scrip code) uses its NSE symbol when the name matches one; TradingView is left out without one."""
    sym = str(symbol or "").strip().upper()
    nse = sym if sym and not sym.isdigit() else _nse_by_name().get(_name_key(name))
    yahoo = (f"https://finance.yahoo.com/quote/{quote(nse)}.NS/" if nse
             else f"https://finance.yahoo.com/lookup/?s={quote(str(name or sym))}")
    out = {"yahoo": yahoo, "screener": f"https://www.screener.in/company/{quote(nse or sym)}/"}
    if nse:
        out["tradingview"] = f"https://in.tradingview.com/chart/?symbol=NSE%3A{quote(nse)}"
    return out


def stock_name(symbol, name=None, sub: str | None = None, links: bool = True):
    """A stock's name linking to its own page, with small Yahoo · TradingView · Screener links under it."""
    from markupsafe import Markup, escape
    sym = str(symbol or "").strip().upper()
    if not sym:
        return escape(name or "")
    label = escape(name or sym)
    extra = f'<span class="sym">{escape(sym)}</span>' if name and name != sym else ""
    html = f'<a class="stk" href="/stock/{quote(sym)}">{label}</a>{extra}'
    if sub:
        html += f'<span class="ssub">{escape(sub)}</span>'
    if links:
        x = ext_links(sym, name)
        parts = [f'<a href="{x["yahoo"]}" target="_blank" rel="noopener" title="Yahoo Finance">Yahoo</a>']
        if x.get("tradingview"):
            parts.append(f'<a href="{x["tradingview"]}" target="_blank" rel="noopener" title="TradingView chart">TradingView</a>')
        parts.append(f'<a href="{x["screener"]}" target="_blank" rel="noopener" title="Screener.in">Screener</a>')
        html += '<span class="xl">' + " · ".join(parts) + "</span>"
    return Markup(f'<span class="sname">{html}</span>')


templates.env.globals["stock_name"] = stock_name


def price_spark(h: dict, w: int = 640, hgt: int = 120) -> dict | None:
    """SVG points for a holding's recorded prices, with its buys and sells marked on the same scale."""
    pts = [(d, float(p)) for d, p in (h.get("prices") or []) if p]
    lots = [x for x in h.get("lots") or [] if x.get("price")]
    days = sorted({d for d, _ in pts} | {x["date"] for x in lots})
    if len(days) < 2:
        return None
    vals = [p for _, p in pts] + [float(x["price"]) for x in lots]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    from datetime import date as _d
    t0, t1 = _d.fromisoformat(days[0]), _d.fromisoformat(days[-1])
    width = max((t1 - t0).days, 1)

    def xy(d, p):
        return (round(8 + (w - 16) * (_d.fromisoformat(d) - t0).days / width, 1),
                round(8 + (hgt - 16) * (1 - (p - lo) / span), 1))
    return {"line": " ".join(f"{x},{y}" for x, y in (xy(d, p) for d, p in pts)),
            "marks": [{"x": xy(x["date"], float(x["price"]))[0], "y": xy(x["date"], float(x["price"]))[1],
                       "side": x.get("side"), "tip": f"{x.get('side')} {x.get('qty'):g} at ₹{x.get('price'):g} on {x['date']}"}
                      for x in lots],
            "lo": lo, "hi": hi, "first": days[0], "last": days[-1], "w": w, "h": hgt}


templates.env.globals["price_spark"] = price_spark
templates.env.globals["ext_links"] = ext_links

FLAG_LABELS = {
    "pledge_above_20": "Promoter pledge above 20%", "pledge_rising": "Promoter pledge rising",
    "profit_without_cash": "Profit not turning into cash", "contingent_liabilities": "Large contingent liabilities",
    "receivables_rising": "Customers paying slower", "cwip_jump": "Unfinished capex jumped",
    "equity_dilution": "New shares issued", "promoter_selling": "Promoter selling",
    "auditor_resignation": "Auditor resigned", "qualified_opinion": "Auditor qualified the accounts",
    "regulatory_action": "Regulator action", "default": "Default or insolvency", "rating_downgrade": "Credit rating cut",
    "preferential_issue": "Preferential share issue", "cfo_cs_change": "CFO or company secretary left",
    "name_change": "Company name change"}


def flag_label(rule) -> str:
    return FLAG_LABELS.get(str(rule or ""), str(rule or "").replace("_", " ").capitalize())


templates.env.filters["flag"] = flag_label

DOC_LABELS = {"annual-report": "Annual report", "results": "Results", "presentation": "Investor presentation",
              "concall": "Concall transcript", "rating": "Credit rating"}
_REF = re.compile(r"\b(fact|fund|filing|theme):([A-Za-z0-9_.\-]+)")


def source_label(ref: str) -> str:
    """A short readable name for a citation such as fact:doc-POWERINDIA-presentation-Q2FY27-0 or
    fund:incremental_roce."""
    kind, _, key = str(ref).partition(":")
    if kind == "fund":
        return "the numbers (" + key.replace("_", " ") + ")"
    if kind == "theme":
        return "sector theme"
    m = re.match(r"(?:doc-)?[A-Z0-9&]+-(annual-report|results|presentation|concall|rating)-?([A-Za-z0-9]*)", key)
    if kind == "fact" and m:
        period = re.sub(r"^(Q[1-4])(FY\d+)$", r"\1 \2", m.group(2) or "")
        return f"{DOC_LABELS[m.group(1)]}{' ' + period if period else ''}"
    return "exchange filing" if kind in ("filing", "fact") else ref


def cite(text) -> str:
    """Replaces raw citation ids in analyst text with short source names."""
    return _REF.sub(lambda m: source_label(m.group(0)), str(text or ""))


templates.env.filters["cite"] = cite

_cache: dict = {}
_refreshing: set = set()
CACHE_SECONDS = int(os.getenv("MB_PAGE_CACHE_SECONDS", "300"))
# Small page summaries also kept in Firestore, so a fresh Cloud Run instance (the portal scales to zero) shows
# the last copy at once instead of re-reading whole collections while the visitor waits.
PERSISTED = ("ideas", "changes", "funnel_summary", "nse_map", "ready")
# Built from the clock as well as the data (stages fall due), so these are rebuilt on their TTL regardless.
TIME_BOUND = ("ready",)
SYNC_WHEN_CHANGED = ("ready",)  # stage readiness: rebuilt in the request after any stage ran, not served stale
SNAPSHOT_COLL = "page_cache"
DIRTY_DOC = "_dirty"
_stamp: dict = {"checked": 0.0, "value": ""}


def _snapshot_load(key: str):
    try:
        doc = get_store().get(SNAPSHOT_COLL, key) or {}
        if doc.get("json"):
            return [float(doc.get("ts") or 0), json.loads(doc["json"]), doc.get("at") or ""]
    except Exception:
        pass
    return None


def _snapshot_save(key: str, ts: float, val, at: str) -> None:
    try:
        raw = json.dumps(val, default=str)
        if len(raw) < 900_000:  # Firestore documents are capped at 1 MiB
            get_store().set(SNAPSHOT_COLL, key, {"ts": ts, "json": raw, "at": at})
    except Exception:
        pass


def _data_stamp() -> str:
    """When the data behind the pages last changed: the latest stage start or finish, or owner action. Read at
    most once a minute (two small reads)."""
    import time
    if time.time() - _stamp["checked"] < 60:
        return _stamp["value"]
    try:
        store = get_store()
        marks = [(store.get(SNAPSHOT_COLL, DIRTY_DOC) or {}).get("at") or ""]
        for a in store.get_many("agents", [a["id"] for a in load_agents()]).values():
            marks += [a.get("last_finished") or "", a.get("last_started") or ""]
        _stamp.update(checked=time.time(), value=max(str(m) for m in marks))
    except Exception:
        _stamp["checked"] = time.time()
    return _stamp["value"]


def _compute(key: str, fn):
    import time
    at = now_iso()
    val = fn()
    ts = time.time()
    _cache[key] = [ts, val, at]
    if key in PERSISTED:
        _snapshot_save(key, ts, val, at)
    return val


REFRESH_DELAY = 2.0  # seconds: let the current page go out before rebuilding


def _refresh_later(key: str, fn) -> None:
    """Rebuild in a background thread, started after the current page has gone out so it doesn't slow it down;
    visitors keep getting the previous copy until the new one is ready."""
    import threading
    if key in _refreshing:
        return
    _refreshing.add(key)

    def work():
        try:
            _compute(key, fn)
        except Exception:
            pass
        finally:
            _refreshing.discard(key)
    t = threading.Timer(REFRESH_DELAY, work)
    t.daemon = True
    t.start()


def cached(key: str, fn, ttl: int | None = None):
    """Heavy page data (whole-collection reads) is served from memory, or on a fresh instance from its saved
    copy. A copy is rebuilt only when the data changed since it was made (a stage started or finished, or an
    owner acted), and even then the old copy is served while the new one is built in the background, so no
    visitor waits. Off for the local backend and tests, where data changes between requests."""
    import time
    if settings.backend != "gcp" or not CACHE_SECONDS:
        return fn()
    hit = _cache.get(key)
    if hit is None and key in PERSISTED:
        hit = _snapshot_load(key)
        if hit:
            hit[0] = 0.0  # check it against the data once
            _cache[key] = hit
    if hit is None:
        return _compute(key, fn)
    if time.time() - hit[0] >= (ttl or CACHE_SECONDS):
        if key in SYNC_WHEN_CHANGED and hit[2] < _data_stamp():
            return _compute(key, fn)  # a stage ran since: never show counts from before it
        if key in TIME_BOUND or hit[2] < _data_stamp():
            _refresh_later(key, fn)
        else:
            hit[0] = time.time()  # nothing changed since it was built: still good
    return hit[1]


def peek_cache(key: str):
    """The cached value if there is one (fresh or not), without building it."""
    hit = _cache.get(key)
    return hit[1] if hit else None


def mark_stale() -> None:
    """An owner action may change what pages show: rebuild on the next visit (the old copy is served meanwhile),
    on every instance."""
    _cache.pop("ready", None)  # stage readiness drives the Run buttons: rebuild it now
    at = now_iso()
    for v in _cache.values():
        v[0], v[2] = 0.0, ""
    _stamp.update(checked=0.0)
    try:
        get_store().set(SNAPSHOT_COLL, DIRTY_DOC, {"at": at})
    except Exception:
        pass


@app.on_event("startup")
def _warm_on_start() -> None:
    try:
        warm_cache()
    except Exception:
        pass


def warm_cache() -> None:
    """Load the saved copies into memory when an instance starts, before the first visitor arrives."""
    if settings.backend != "gcp" or not CACHE_SECONDS:
        return
    for key in PERSISTED:
        hit = _snapshot_load(key)
        if hit:
            hit[0] = 0.0
            _cache.setdefault(key, hit)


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
OPEN_PATHS = {"/healthz", "/hooks/budget", "/hooks/tick"}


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


VIEW_COOKIE = "mb_view"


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
        request.state.real_role = role
        if role == "admin" and request.cookies.get(VIEW_COOKIE) == "viewer":
            role = "viewer"  # an owner previewing the site exactly as read-only viewers see it
            request.state.as_viewer = True
        request.state.role = role
        if role == "admin" and request.method == "POST":
            mark_stale()  # an owner action may change what pages show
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
               can_act=can_act(request), not_allowed=NOT_ALLOWED, not_allowed_change=NOT_ALLOWED_CHANGE,
               as_viewer=getattr(request.state, "as_viewer", False))
    return templates.TemplateResponse(request, name, ctx)


def back(path: str, msg: str = ""):
    path, _, frag = path.partition("#")
    return RedirectResponse(f"{path}{'?msg=' + quote(msg) if msg else ''}{'#' + frag if frag else ''}", status_code=303)


_stale = control.is_stale


def _agents_with_state():
    store = get_store()
    out = []
    agents = load_agents()
    states = store.get_many("agents", [a["id"] for a in agents])  # one round trip, not one per agent
    for a in agents:
        st = dict(states.get(a["id"]) or {})
        st.pop("id", None)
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
    return cached("funnel", _funnel_build)


STAGE_NAMES = ["Screened (fundamentals loaded)", "Gates: market cap, liquidity, early rejects",
               "Enough data (4+ rules known, or an inflection)", "Pass 1: Compounder or Inflection lane",
               "No open hard red flag: watchlist", "Full analysis by the AI analyst",
               "Conviction 52+ (tier A, B or C after the v2 gates)", "Cleared the red team", "Proposed for purchase",
               "Approved by you / held"]


def _funnel_row(c: dict, s: dict | None, proposed: bool, held: bool, band) -> dict:
    """How far one screened company got and why it stopped there. band "?" means the analyst bands are unknown."""
    gates = c.get("gates") or {}
    known = c.get("known") or 0
    lanes = c.get("lanes") or {}
    inflection = bool(lanes.get("inflection"))
    p1 = c.get("pass1_passed", c.get("passed") or bool(c.get("blocked_by")))
    checks = [True, all(v is not False for v in gates.values()), known >= 4 or inflection,
              bool(p1), c.get("passed") and not c.get("blocked_by")]
    full = bool(s) and s.get("depth") != "triage"
    checks += [full, full and s.get("tier") in ("A", "B", "C"),
               bool(s) and s.get("tier") in ("A", "B", "C") and not s.get("redteam_needed"),
               proposed or held, held]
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
        not_yet = ("quick triage only" + (f" (scored {s.get('triage_score')})" if s else " (not yet)") if band == "light"
                   else "not analysed: below the analyst's deep and triage counts" if band == "tail"
                   else "on the watchlist, waiting for the analyst" if band == "?"
                   else "not health-qualified for the analyst" if band is None
                   else "in the analyst's deep band, not analysed yet")
        why = [not_yet, f"score {s and s.get('score')} below 52",
               "waiting for the red team", "no ticket yet (portfolio agent)", "ticket awaiting your decision"][reached - 5]
    early = [gates.get(k) for k in EARLY_REJECTS]
    early_ok = False if False in early else (True if True in early else None)
    return {**c, "reached": reached, "early_ok": early_ok, "stage": STAGE_NAMES[reached - 1], "why": why,
            "score": s and s.get("score"), "tier": s and s.get("tier"), "band": None if band == "?" else band}


def _funnel_build():
    """Every screened company, the furthest stage it reached and why it stopped there."""
    store = get_store()
    universe = len(store.list("universe", fields=()))
    cands = store.list("candidates")
    scores = {s["id"]: s for s in store.list("scores")}
    proposals = {p.get("symbol") for p in store.list("proposals", fields=("symbol", "action"))
                 if p.get("action") == "buy starter"}
    held = {h["id"] for h in store.list("holdings")}
    from mb.agents._context import analyst_bands
    bands = analyst_bands(store, scores=scores)
    rows = [_funnel_row(c, scores.get(c["id"]), c["id"] in proposals, c["id"] in held,
                        (bands.get(c["id"]) or {}).get("band")) for c in cands]
    counts = [sum(1 for r in rows if r["reached"] > i) for i in range(len(STAGE_NAMES))]
    stages = [{"name": "NSE universe", "n": universe}] + [{"name": n, "n": counts[i], "idx": i + 1}
                                                          for i, n in enumerate(STAGE_NAMES)]
    factors = []
    for k, label in {**GATE_LABELS, **RULE_LABELS}.items():
        vals = [(c.get("gates") or {}).get(k) if k in GATE_LABELS else (c.get("rules") or {}).get(k) for c in cands]
        factors.append({"key": k, "label": label, "pass": sum(v is True for v in vals),
                        "fail": sum(v is False for v in vals), "unknown": sum(v is None for v in vals)})
    rows.sort(key=lambda r: (-r["reached"], -(r.get("met") or 0), r["id"]))
    return stages, factors, rows


def _funnel_summary() -> dict:
    """Stage counts and factor totals only: small enough to keep for cold starts."""
    def build():
        stages, factors, _ = _funnel()
        return {"stages": stages, "factors": factors}
    return cached("funnel_summary", build)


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


@app.get("/view-as/{mode}")
def view_as(request: Request, mode: str):
    """Owners switch between their own view and exactly what read-only viewers see, without signing in again."""
    if getattr(request.state, "real_role", None) != "admin" or mode not in ("viewer", "owner"):
        raise HTTPException(403, NOT_ALLOWED_CHANGE)
    ref = request.headers.get("referer") or "/"
    dest = urlparse(ref).path if urlparse(ref).netloc in ("", request.url.netloc) else "/"
    resp = RedirectResponse(dest or "/", status_code=303)
    if mode == "viewer":
        resp.set_cookie(VIEW_COOKIE, "viewer", max_age=8 * 3600, httponly=True, samesite="lax",
                        secure=settings.backend == "gcp")
    else:
        resp.delete_cookie(VIEW_COOKIE)
    return resp


@app.get("/", response_class=HTMLResponse)
def home(request: Request, msg: str = ""):
    """Admins land on the overview; read-only viewers on the ideas page."""
    if not can_act(request):
        return ideas(request)
    return overview(request, msg)


TIER_ORDER = {"A": 0, "B": 1, "C": 2}
PRICE_AHEAD = 1.5  # an idea whose base case is under this multiple is shown as "great business, price ahead"


def _short(text, n=170) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1].rsplit(" ", 1)[0] + "…"


def _funnel_line(store, cands=None, scores=None, n_ideas=None) -> list:
    """The same five counts everywhere (Ideas, Screens): universe, screened, watchlist, analysed, ideas."""
    cands = cands if cands is not None else {c["id"]: c for c in store.list("candidates", fields=CAND_FIELDS)}
    scores = scores if scores is not None else {s["id"]: s for s in store.list("scores", fields=SCORE_FIELDS)}
    universe = {u["id"] for u in store.list("universe", fields=())}
    nse_screened = sum(1 for k in cands if k in universe) if universe else len(cands)
    from mb import idealog
    return [("NSE companies", len(universe)), ("screened", nse_screened),
            ("on the watchlist", sum(1 for c in cands.values() if c.get("passed") and not c.get("blocked_by"))),
            ("analysed in depth", sum(1 for s in scores.values() if s.get("depth") != "triage" and s.get("score") is not None)),
            ("ideas", n_ideas if n_ideas is not None else sum(1 for s in scores.values() if idealog.is_idea(s)))]


# Only the fields the summary pages use, so whole-collection reads stay small.
CAND_FIELDS = ("name", "passed", "blocked_by", "lane", "industry", "mcap")
SCORE_FIELDS = ("name", "tier", "depth", "score", "previous_score", "bis", "base_multiple", "evidence_confidence",
                "redteam_needed", "analysed", "written", "score_v3", "tier_v3", "stage", "model")


def _ideas_build() -> dict:
    """The short version of everything: the analysed ideas worth reading, what changed lately, and the funnel."""
    store = get_store()
    scores = {s["id"]: s for s in store.list("scores", fields=SCORE_FIELDS)}
    cands = {c["id"]: c for c in store.list("candidates", fields=CAND_FIELDS)}
    held = {h["id"] for h in store.list("holdings")}
    since = {r.get("symbol"): r.get("since") for r in store.list("idea_log", fields=("symbol", "since", "dropped"))
             if not r.get("dropped")}
    picked = [sym for sym, sc in scores.items() if sc.get("tier") in TIER_ORDER and sc.get("depth") != "triage"]
    memos = store.get_many("memos", picked)  # only the ideas' memos, in one round trip
    redteamed = {r["id"] for r in store.list("redteam", fields=())}
    rows = []
    for sym, sc in scores.items():
        if sc.get("tier") not in TIER_ORDER or sc.get("depth") == "triage":
            continue
        m, c = memos.get(sym) or {}, cands.get(sym) or {}
        prev = sc.get("previous_score")
        val = m.get("valuation") or {}
        thesis = m.get("one_sentence_thesis") or m.get("multibagger_case") or m.get("summary")
        watch = next((d.get("proof_metric") for d in (m.get("drivers") or []) if d.get("proof_metric")), None) \
            or (m.get("open_questions") or [None])[0]
        rows.append({"id": sym, "name": sc.get("name") or c.get("name"), "tier": sc.get("tier"), "score": sc.get("score"),
                     "previous": prev if isinstance(prev, (int, float)) else None,
                     "move": round(sc["score"] - prev, 1) if isinstance(prev, (int, float)) and sc.get("score") is not None else None,
                     "bis": sc.get("bis"), "base": sc.get("base_multiple"), "bear": val.get("bear_3y"),
                     "evidence": sc.get("evidence_confidence"), "lane": c.get("lane"), "held": sym in held,
                     "industry": c.get("industry"), "mcap": c.get("mcap"), "thesis": _short(thesis),
                     "about": _short(m.get("company_primer"), 220), "risk": _short((m.get("key_risks") or [None])[0], 140),
                     "watch": _short(watch, 140), "since": since.get(sym),
                     "redteam": "waiting" if sc.get("redteam_needed") else ("done" if sym in redteamed else None),
                     "score_v3": sc.get("score_v3"), "tier_v3": sc.get("tier_v3"), "stage": sc.get("stage"),
                     "written": m.get("written") or sc.get("analysed")})
    rows.sort(key=lambda r: (TIER_ORDER[r["tier"]], -(r["score"] or 0)))
    ideas = [r for r in rows if r["base"] is None or r["base"] >= PRICE_AHEAD]
    ahead = [r for r in rows if r["base"] is not None and r["base"] < PRICE_AHEAD]
    screens = store.list("screens", order_by="date", limit=1)
    return {"ideas": ideas, "ahead": ahead, "funnel_line": _funnel_line(store, cands, scores, len(rows)),
            "screen": {"date": screens[0].get("date")} if screens else None}


CHANGES_MAX = 400  # newest first; older items in the window are dropped


def _changes_build(days: int = 21) -> list:
    """What changed lately, newest first: ideas added or dropped, score moves, material filings and hard red flags
    for watchlist stocks, and the latest screen's additions and removals."""
    store = get_store()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    cands = store.list("candidates", fields=("name", "passed"))
    names = {c["id"]: c.get("name") for c in cands}
    watch = {c["id"] for c in cands if c.get("passed")}
    out = []
    for r in store.list("idea_log"):
        sym = r.get("symbol")
        if (r.get("since") or "") >= cutoff:
            out.append({"at": r["since"], "symbol": sym, "kind": "New idea", "tone": "good",
                        "text": f"became an idea: tier {r.get('tier')}, score {r.get('score')}"})
        if (r.get("dropped") or "") >= cutoff:
            out.append({"at": r["dropped"], "symbol": sym, "kind": "Dropped", "tone": "",
                        "text": f"is no longer an idea (now {r.get('drop_tier') or 'unscored'}"
                                + (f", score {r.get('drop_score')}" if r.get("drop_score") is not None else "") + ")"})
    for sc in store.list("scores", fields=SCORE_FIELDS):
        prev, now = sc.get("previous_score"), sc.get("score")
        when = sc.get("analysed") or sc.get("written") or ""
        if isinstance(prev, (int, float)) and isinstance(now, (int, float)) and abs(now - prev) >= 3 and when >= cutoff:
            out.append({"at": when, "symbol": sc["id"], "kind": "Score up" if now > prev else "Score down",
                        "tone": "good" if now > prev else "bad", "text": f"score {prev:g} → {now:g} (tier {sc.get('tier')})"})
    for a in store.list("alerts", where=[("severity", "==", "hard")]):
        if a.get("status") == "open" and (a.get("created") or "") >= cutoff and a.get("symbol") in watch:
            out.append({"at": a.get("created"), "symbol": a.get("symbol"), "kind": "Red flag", "tone": "bad",
                        "text": f"{flag_label(a.get('rule'))}: {a.get('detail') or ''}"})
    from mb.agents.extraction import routine
    from mb.timefmt import filing_date
    fcut = (datetime.now(timezone.utc) - timedelta(days=min(days, 14))).isoformat(timespec="seconds")
    for f in store.list("filings", where=[("ingested", ">=", fcut)],
                        fields=("symbol", "category", "subject", "date", "ingested", "attachment")):
        if f.get("symbol") in watch and not routine(f):
            d = filing_date(f.get("date"))
            out.append({"at": d.isoformat() if d else f.get("ingested"), "symbol": f.get("symbol"), "kind": "Filing",
                        "tone": "", "text": _short(f.get("subject") or f.get("category"), 160), "link": f.get("attachment")})
    screens = store.list("screens", order_by="date", limit=1)
    if screens and (screens[0].get("date") or "") >= cutoff:
        sc = screens[0]
        for key, verb in (("added", "joined"), ("dropped", "left")):
            if sc.get(key):
                out.append({"at": sc.get("date"), "kind": "Screen", "tone": "",
                            "text": f"{len(sc[key])} {verb} the watchlist: " + ", ".join(sc[key][:8])
                                    + ("…" if len(sc[key]) > 8 else "")})
    for x in out:
        x["name"] = names.get(x.get("symbol"))
    out.sort(key=lambda x: x.get("at") or "", reverse=True)
    return out[:CHANGES_MAX]


def _ideas(store=None) -> dict:
    return cached("ideas", _ideas_build)


@app.get("/ideas", response_class=HTMLResponse)
def ideas(request: Request, view: str = "", lane: str = "", v3: str = ""):
    data = dict(_ideas())
    if lane in ("compounder", "inflection"):  # a stock in both lanes shows under each
        data["ideas"] = [r for r in data["ideas"] if (r.get("lane") or "") in (lane, "both")]
    else:
        lane = ""
    changes = cached("changes", _changes_build)
    return render(request, "ideas.html", nav="/ideas", view="cards" if view == "cards" else "table", lane=lane,
                  changes=changes[:6], n_changes=len(changes), show_v3=bool(v3), **data)


@app.get("/changes", response_class=HTMLResponse)
def changes_page(request: Request, kind: str = "", page: int = 1):
    rows = cached("changes", _changes_build)
    kinds = sorted({r["kind"] for r in rows})
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    total = len(rows)
    rows, page, pages = _page(rows, page)
    return render(request, "changes.html", rows=rows, kinds=kinds, kind=kind, total=total, page=page, pages=pages,
                  page_size=PAGE_SIZE)


@app.get("/overview", response_class=HTMLResponse)
def overview(request: Request, msg: str = ""):
    store = get_store()
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    stats = {  # server-side counts: nothing is downloaded
        "candidates": store.count("candidates", where=[("passed", "==", True)]),
        "hard_alerts": store.count("alerts", where=[("severity", "==", "hard"), ("status", "==", "open")]),
        "soft_alerts": store.count("alerts", where=[("severity", "==", "soft"), ("status", "==", "open")]),
        "filings_7d": store.count("filings", where=[("ingested", ">=", week_ago)]),
        "pending": store.count("proposals", where=[("status", "==", "pending")]),
    }
    stages = _funnel_summary()["stages"]
    fresh = _freshness()
    needs = []
    if stats["pending"]:
        needs.append(("/approvals", f"{stats['pending']} buy or exit ticket{'s' if stats['pending'] != 1 else ''} to decide"))
    from mb import holdings as _h
    need_h = _h.needs_you(store.list("holdings"))
    if need_h:
        n = len(need_h)
        needs.append(("/portfolio", f"{n} holding{'s' if n != 1 else ''} need{'s' if n == 1 else ''} a decision or a "
                                    "purchase recorded: " + ", ".join(f"{h['id']} {h.get('signal') or 'record buy'}"
                                                                     for h in need_h[:4])))
    if fresh.get("ann_stale"):
        needs.append(("/data", "Announcements are " + (f"{fresh['ann_age']:.0f} days old" if fresh.get("ann_age") is not None
                                                        else "not loaded") + ": check the PC download task"))
    try:
        waiting = [p for p in get_blob().list(FUND_INBOX) if not p.endswith("/")]
    except Exception:
        waiting = []
    if waiting:
        needs.append(("/data", f"{len(waiting)} fundamentals file{'s' if len(waiting) != 1 else ''} waiting to import"))
    from mb.agents.extraction import FAILS
    aside = sum(1 for r in store.list(FAILS, fields=("set_aside",)) if r.get("set_aside"))
    if aside:
        needs.append(("/data#set-aside", f"{aside} document{'s' if aside != 1 else ''} set aside after failing "
                                         "extraction twice: open or retry them"))
    if stats["hard_alerts"]:
        needs.append(("/alerts", f"{stats['hard_alerts']} open hard red flags to review"))
    return render(request, "overview.html", stats=stats, cost=_month_cost(), needs=needs,
                  fresh=fresh, stages=stages, msg=msg, nav="/overview",
                  **_pipeline_ctx())


def _pipeline_ctx(with_ready: bool = True) -> dict:
    """The stages in pipeline order with their state and (with_ready) what each has waiting."""
    from mb import pipeline
    store = get_store()
    agents = {a["id"]: a for a in _agents_with_state()}
    try:
        info = cached("ready", lambda: pipeline.ready(store), 120) if with_ready else {}
    except Exception as exc:  # the view still works without the counts
        info = {a: {"due": False, "why": f"could not check: {type(exc).__name__}"} for a in agents}
    try:
        if pipeline.reconcile(store):  # a stage ended unnoticed: the pipeline carries on (or stops) now
            agents = {a["id"]: a for a in _agents_with_state()}
    except Exception:
        pass
    run = pipeline.state(store)
    active = run.get("status") in ("running", "waiting")
    done = {s["agent"]: s for s in run.get("steps") or []} if active else {}
    order = [a for a in pipeline.ORDER if a in agents]
    stages = [{**agents[a], "ready": info.get(a) or {}, "step": done.get(a), "n_order": i + 1,
               "current": active and run.get("current") == a} for i, a in enumerate(order)]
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


def _pipeline_running(store) -> bool:
    from mb import pipeline
    try:
        pipeline.reconcile(store)  # a pipeline left "running" with nothing running carries on or stops first
    except Exception:
        pass
    return pipeline.state(store).get("status") in ("running", "waiting")


@app.post("/pipeline/run")
def pipeline_run(request: Request, start: str = Form("")):
    from mb import pipeline
    store = get_store()
    user = current_user(request)
    if (store.get("control", "global") or {}).get("killed"):
        msg, ok = "Kill switch is on: release it first", False
    elif _pipeline_running(store):
        msg, ok = "A pipeline run is already going (or waiting for the AI limit): stop it first", False
    else:
        doc = pipeline.start(store, first=start or None, by=user)
        ok = bool(doc.get("current")) and doc.get("status") == "running"
        msg = (f"Pipeline started at {doc['current']}" if ok else f"Pipeline {doc.get('status')}: {doc.get('note') or 'no stage has work ready'}")
        if ok and (store.get("agents", doc["current"]) or {}).get("last_status") != "running":
            store.set("agents", doc["current"], {"last_status": "starting", "last_started": now_iso()}, merge=True)
        store.set("audit", f"{now_iso()}-pipeline-run", {"at": now_iso(), "user": user, "action": "pipeline run",
                                                         "from": start or "first ready"})
    return JSONResponse({"ok": ok, "msg": msg}) if _wants_json(request) else back("/", msg)


@app.post("/pipeline/resume")
def pipeline_resume(request: Request):
    """Resume now: start the stage a pipeline is waiting on without waiting for its resume time."""
    from mb import pipeline
    out = pipeline.resume(get_store(), by=current_user(request))
    msg = {"not waiting": "The pipeline isn't waiting"}.get(out, out.replace("pipeline resumed: started", "Resumed:"))
    return JSONResponse({"ok": True, "msg": msg}) if _wants_json(request) else back("/", msg)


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


STAGE_SHORT = ["screened", "passed early checks", "enough data", "passed the rules", "watchlist", "analysed",
               "idea", "cleared red team", "proposed", "held"]


def stage_short(reached) -> str:
    try:
        return STAGE_SHORT[int(reached) - 1]
    except (TypeError, ValueError, IndexError):
        return "–"


templates.env.globals["stage_short"] = stage_short
SCREENS_PAGE = 50
WATCHLIST_STAGE = 5  # rows that reached the watchlist (no hard red flag) or further


@app.get("/screens", response_class=HTMLResponse)
def screens(request: Request, stage: int = 0, q: str = "", lane: str = "", tier: str = "", page: int = 1,
            watch: int = 0):
    """Funnel and watchlist in one table: every company, how far it got and why it stopped. Read-only viewers see
    the watchlist and beyond; rejected companies show up for them only when searched for."""
    stages, factors, rows = _funnel()
    viewer = not can_act(request)
    if stage:
        rows = [r for r in rows if r["reached"] == stage]
    elif (viewer and not q) or watch:
        rows = [r for r in rows if r["reached"] >= WATCHLIST_STAGE]
    if q:
        rows = [r for r in rows if q.upper() in r["id"] or q.lower() in (r.get("name") or "").lower()]
    if lane in ("compounder", "inflection"):
        rows = [r for r in rows if ((r.get("lanes") or {}).get(lane))]
    if tier:
        rows = [r for r in rows if (r.get("tier") or "") == tier]
    total = len(rows)
    pages = max(1, -(-total // SCREENS_PAGE))
    page = min(max(1, page), pages)
    shown = rows[(page - 1) * SCREENS_PAGE: page * SCREENS_PAGE]
    store = get_store()
    alerts = {}
    for a in store.list("alerts", where=[("status", "==", "open")]):
        alerts.setdefault(a.get("symbol"), []).append(a)
    from urllib.parse import urlencode
    missed = _missed_winners(store)
    params = {k: v for k, v in {"stage": stage or "", "q": q, "lane": lane, "tier": tier, "watch": watch or ""}.items() if v}
    return render(request, "screens.html", nav="/screens", stages=stages, factors=factors, rows=shown, total=total,
                  stage=stage, q=q, lane=lane, tier=tier, watch=watch, page=page, pages=pages, qs=urlencode(params),
                  rule_labels=RULE_LABELS, alerts=alerts, viewer=viewer, fresh=_freshness(), missed=missed,
                  msg=request.query_params.get("msg", ""),
                  screen=(store.list("screens", order_by="date", limit=1) or [None])[0])


MISSED_DEFAULT = ["LALPATHLAB", "CUPID", "ATHERENERG", "LAURUSLABS", "SAILIFE", "CRAFTSMAN"]


def _missed_winners(store) -> list[dict]:
    """Known multibaggers the owner wants the screen to catch, and where each stands now: a check on the rules
    (Shreyas, 14 Dec 2026). Uses the stored screen, bands and scores; no model calls."""
    from mb.rules import pass1_reasons
    syms = (store.get("control", "missed_winners") or {}).get("symbols") or MISSED_DEFAULT
    bands = (store.get("control", "analyst_bands") or {}).get("bands") or {}
    out = []
    for sym in syms:
        c = store.get("candidates", sym) or {}
        sc = store.get("scores", sym) or {}
        f = store.get("fundamentals", sym) or {}
        if not c:
            status, why = "not screened", ["no fundamentals loaded for it" if not f else "not in the latest screen"]
        elif not c.get("passed"):
            status, why = "stopped at the screen", pass1_reasons(c) or [c.get("screen_status") or "did not pass"]
        elif sc.get("tier") in ("A", "B", "C") and sc.get("depth") != "triage":
            status, why = f"idea · tier {sc['tier']}", [f"score {sc.get('score')}"]
        elif sc:
            status = "triaged" if sc.get("depth") == "triage" else f"analysed · {sc.get('tier')}"
            why = [f"score {sc.get('triage_score') if sc.get('depth') == 'triage' else sc.get('score')}"]
        else:
            status, why = "passed, not analysed yet", [f"analyst band: {bands.get(sym) or 'not set'}"]
        out.append({"id": sym, "name": c.get("name") or f.get("name") or sc.get("name"), "status": status,
                    "why": why, "lane": c.get("lane"), "warnings": c.get("warnings") or [],
                    "signals": c.get("signal_groups") or [], "mcap": f.get("mcap")})
    return out


@app.post("/screens/missed")
def screens_missed(request: Request, add: str = Form(""), remove: str = Form("")):
    store = get_store()
    syms = list((store.get("control", "missed_winners") or {}).get("symbols") or MISSED_DEFAULT)
    for x in add.replace(",", " ").upper().split():
        if x not in syms:
            syms.append(x)
    syms = [x for x in syms if x != remove.upper().strip()]
    store.set("control", "missed_winners", {"symbols": syms, "updated": now_iso()})
    return back("/screens#missed", "Missed-winners list updated")


CHECK_LABELS = {"rule:growth": "Growth rule", "rule:roce": "ROCE rule", "rule:cash_conversion": "Cash conversion rule",
                "rule:balance_sheet": "Debt rule", "rule:promoter": "Promoter rule", "rule:valuation": "Valuation (PEG) rule",
                "rule:working_capital": "Working capital rule", "gate:mcap_range": "Gate: market cap ₹500 cr+",
                "gate:liquidity": "Gate: liquidity", "gate:pledge_20_or_less": "Gate: pledge over 20%",
                "gate:interest_coverage": "Gate: interest cover under 2", "gate:cfo_positive_recently":
                "Gate: operating cash flow negative 3 years", "gate:piotroski": "Gate: Piotroski 2 or less",
                "gate:no_surveillance": "Gate: exchange surveillance", "health:balance_sheet": "Early-change health: debt",
                "health:promoter": "Early-change health: promoter", "health:operating_margin_positive":
                "Early-change health: operating margin", "health:pledge_20_or_less": "Early-change health: pledge"}


@app.get("/hindsight", response_class=HTMLResponse)
def hindsight_page(request: Request, msg: str = "", at: str = "24"):
    """Would the screen have caught today's multibaggers 1-3 years ago? Current rules vs the rules before 14 Dec."""
    from mb import hindsight
    _owner_only(request)
    store = get_store()
    res = store.get("control", "hindsight") or {}
    offsets = res.get("offsets") or {}
    if at not in offsets and offsets:
        at = sorted(offsets)[len(offsets) // 2]
    cfg = store.get("control", "hindsight_settings") or {}
    return render(request, "hindsight.html", nav="/hindsight", res=res, cur=offsets.get(at), at=at,
                  offsets=sorted(offsets, key=int), labels=CHECK_LABELS, winner=hindsight.WINNER_MULTIPLE,
                  sample=int(cfg.get("sample") or hindsight.DEFAULT_SAMPLE), agent=store.get("agents", "hindsight") or {},
                  running=bool(control.active_runs("hindsight")), msg=msg or request.query_params.get("msg", ""))


@app.post("/hindsight/run")
def hindsight_run(request: Request, sample: int = Form(0)):
    from mb import hindsight
    _owner_only(request)
    store = get_store()
    if sample:
        store.set("control", "hindsight_settings", {"sample": max(0, min(sample, 3000))}, merge=True)
    try:
        control.run_now("hindsight")
    except control.AlreadyRunning:
        return back("/hindsight", "The hindsight test is already running")
    n = len(hindsight.sample(store, sample or int((store.get("control", "hindsight_settings") or {}).get("sample")
                                                  or hindsight.DEFAULT_SAMPLE)))
    return back("/hindsight", f"Started: rebuilding {n} stocks from Yahoo (about {max(1, n * 6 // 60)} minutes; "
                              "stocks done in the last two weeks are reused)")


@app.post("/hindsight/recheck")
def hindsight_recheck(request: Request):
    """Re-runs both rule sets on the numbers already rebuilt: instant, no Yahoo calls."""
    from mb import hindsight, llm
    from mb.rules import liquidity_bands
    _owner_only(request)
    out = hindsight.report(get_store(), liquidity_bands(llm.get_settings(get_store())))
    return back("/hindsight", f"Re-checked {out['stocks_rebuilt']} rebuilt stocks with today's rules")


@app.get("/funnel", response_class=HTMLResponse)
def funnel(request: Request, stage: int = 0, q: str = ""):
    return screens(request, stage=stage, q=q)


@app.get("/candidates", response_class=HTMLResponse)
def candidates(request: Request, all: int = 0):
    """The old watchlist page: the same table, from the watchlist stage down."""
    lane = request.query_params.get("lane", "")
    return screens(request, watch=0 if all else 1, lane=lane)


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
def filings(request: Request, symbol: str = "", all: int = 0):
    """Newest first. By default only material filings of watchlist stocks (routine notices such as newspaper
    publications or share-certificate losses are hidden); a symbol filter shows all of that company's."""
    store = get_store()
    where = [("symbol", "==", symbol.upper())] if symbol else []
    rows = store.list("filings", where=where, order_by="ingested", limit=200 if (symbol or all) else 600)
    hidden = 0
    if not symbol and not all:
        from mb.agents.extraction import routine
        watch = {c["id"] for c in store.list("candidates", where=[("passed", "==", True)])}
        keep = [r for r in rows if r.get("symbol") in watch and not routine(r)]
        hidden, rows = len(rows) - len(keep), keep[:200]
    from mb.timefmt import filing_date
    def when(r):
        d = filing_date(r.get("date"))
        return d.timestamp() if d else 0.0
    rows.sort(key=when, reverse=True)  # newest filing first
    return render(request, "filings.html", rows=rows, symbol=symbol, show_all=all, hidden=hidden)


@app.get("/approvals", response_class=HTMLResponse)
def approvals(request: Request, status: str = "pending"):
    rows = get_store().list("proposals", where=[("status", "==", status)], order_by="created", limit=200)
    return render(request, "approvals.html", rows=rows, status=status)


@app.post("/approvals/{pid}")
def approval_decide(request: Request, pid: str, decision: str = Form(...), note: str = Form(""),
                    qty: str = Form(""), price: str = Form(""), when: str = Form("")):
    """Approving means "I am placing this order myself". With quantity and price, the trade goes straight into the
    portfolio tracker; without them an approved buy is listed there as "record your purchase"."""
    from mb import holdings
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
    msg = f"Proposal {decision}. Place any order yourself with your broker."
    sym = p.get("symbol")
    if decision in ("approved", "edited") and sym:
        side = "sell" if p.get("action") in ("exit", "trim") else "buy"
        if qty.strip() and price.strip():
            try:
                holdings.record(store, sym, side, qty, price, when or None, note, current_user(request))
                holdings.refresh(store)
                msg = f"Recorded: {side} {qty} {sym} at ₹{price}. It is on the Portfolio page."
            except ValueError as exc:
                msg = f"Approved, but the trade wasn't recorded: {exc}. Add it on the Portfolio page."
        elif side == "sell":
            h = store.get("holdings", sym) or {}
            if h and not h.get("lots"):  # nothing recorded: the approval is the whole record
                store.delete("holdings", sym)
            elif h:
                msg += " Record the sale (quantity and price) on the Portfolio page to update the holding."
        elif side == "buy" and not store.get("holdings", sym):
            s = store.get("scores", sym) or {}
            store.set("holdings", sym, {"symbol": sym, "name": s.get("name"), "tier": p.get("tier"),
                                        "size_pct": p.get("size_pct"), "since": now_iso(), "proposal": pid, "lots": [],
                                        "qty": 0})
            msg += " Record what you bought on the Portfolio page."
    return back("/approvals", msg)


def _owner_only(request: Request):
    if not can_act(request):
        raise HTTPException(403, "The portfolio is private to the portal's owners.")


@app.get("/portfolio", response_class=HTMLResponse)
def portfolio_page(request: Request, msg: str = "", closed: int = 0):
    """The ideas you bought: lots, profit, weight, the thesis then vs now, and what to do (signal + reasons)."""
    from mb import holdings
    _owner_only(request)
    store = get_store()
    hs = store.list("holdings")
    order = {s: i for i, s in enumerate(holdings.SIGNALS)}
    hs.sort(key=lambda h: (order.get(h.get("signal"), 9), -(h.get("value") or 0)))
    for h in hs:
        h["needs"] = h in holdings.needs_you([h])
    shut = sorted(store.list("closed_holdings"), key=lambda h: h.get("closed") or "", reverse=True) if closed else []
    return render(request, "portfolio.html", nav="/portfolio", rows=hs, total=holdings.summary(hs),
                  capital=holdings.capital(store), closed=shut, v3_stages=_v3_labels()[0], show_closed=closed,
                  msg=msg or request.query_params.get("msg", ""), today=now_iso()[:10])


def _ret(sym: str, to: str) -> str:
    return f"/stock/{sym}#holding" if to == "stock" else "/portfolio"


@app.post("/portfolio/trade")
def portfolio_trade(request: Request, symbol: str = Form(...), side: str = Form("buy"), qty: str = Form(...),
                    price: str = Form(...), when: str = Form(""), note: str = Form(""), to: str = Form("")):
    from mb import holdings
    _owner_only(request)
    store = get_store()
    sym = symbol.upper().strip()
    if not (store.get("holdings", sym) or store.get("scores", sym) or store.get("fundamentals", sym)
            or store.get("candidates", sym)):
        return back(_ret(sym, to), f"Unknown stock {sym}: use its NSE symbol")
    try:
        h = holdings.record(store, sym, side, qty, price, when or None, note, current_user(request))
    except ValueError as exc:
        return back(_ret(sym, to), f"Not recorded: {exc}")
    holdings.refresh(store)
    mark_stale()
    done = " The position is closed (moved to closed holdings)." if h.get("closed") else ""
    return back(_ret(sym, to), f"Recorded: {side} {qty} {sym} at ₹{price} on {when or 'today'}.{done}")


@app.post("/portfolio/{symbol}/lot/{lot_id}/delete")
def portfolio_lot_delete(request: Request, symbol: str, lot_id: str, to: str = Form("")):
    from mb import holdings
    _owner_only(request)
    store = get_store()
    sym = symbol.upper()
    if not store.get("holdings", sym):
        raise HTTPException(404)
    holdings.delete_lot(store, sym, lot_id)
    holdings.refresh(store)
    return back(_ret(sym, to), "Trade deleted")


@app.post("/portfolio/{symbol}/remove")
def portfolio_remove(request: Request, symbol: str):
    _owner_only(request)
    get_store().delete("holdings", symbol.upper())
    return back("/portfolio", f"{symbol.upper()} removed from the portfolio")


@app.post("/portfolio/{symbol}/seen")
def portfolio_seen(request: Request, symbol: str, to: str = Form("")):
    _owner_only(request)
    get_store().set("holdings", symbol.upper(), {"seen_at": now_iso()}, merge=True)
    return back(_ret(symbol.upper(), to), "Marked as seen: it leaves Needs you until the signal changes")


@app.post("/portfolio/capital")
def portfolio_capital(request: Request, capital: str = Form("")):
    from mb import holdings
    _owner_only(request)
    store = get_store()
    try:
        val = float(capital) if capital.strip() else None
    except ValueError:
        return back("/portfolio", "Capital must be a number in rupees")
    store.set("control", "portfolio", {"capital": val, "updated": now_iso()}, merge=True)
    holdings.refresh(store)
    return back("/portfolio", "Capital saved: position sizes are now % of it" if val else "Capital cleared")


@app.post("/portfolio/refresh")
def portfolio_refresh(request: Request):
    from mb import holdings
    _owner_only(request)
    out = holdings.refresh(get_store())
    return back("/portfolio", "Signals updated" + (": " + ", ".join(out["signals_changed"]) if out["signals_changed"]
                                                   else ", no changes"))


@app.get("/data", response_class=HTMLResponse)
def data_page(request: Request, msg: str = ""):
    store = get_store()
    blob = get_blob()
    return render(request, "data.html", fundamentals=store.get("control", "fundamentals"), fresh=_freshness(),
                  universe=len(store.list("universe")), inbox=blob.list("filings/inbox/"),
                  processed=blob.list("filings/processed/")[-5:], fund_inbox=blob.list(FUND_INBOX),
                  fund_processed=sorted(blob.list("fundamentals/processed/"))[-5:],
                  upload=store.get("control", "fundamentals_upload"), set_aside=_set_aside(store), msg=msg)


def _set_aside(store) -> list[dict]:
    """Documents and filings that failed extraction FAIL_LIMIT times and are kept for a manual look."""
    from mb.agents.extraction import FAILS
    rows = [r for r in store.list(FAILS) if r.get("set_aside")]
    return sorted(rows, key=lambda r: r.get("set_aside") or "", reverse=True)


@app.get("/data/set-aside/{fid}/file")
def set_aside_file(fid: str):
    """Opens a set-aside company document (a filing opens at the exchange instead)."""
    from fastapi.responses import Response

    from mb.agents.extraction import FAILS, SET_ASIDE
    r = get_store().get(FAILS, fid) or {}
    path = r.get("file") or ""
    if r.get("kind") != "document" or not path.startswith(SET_ASIDE):
        raise HTTPException(404, "No such document")
    data = get_blob().get(path)
    if data is None:
        raise HTTPException(404, "The file is no longer in the set-aside folder")
    name = path.rsplit("/", 1)[-1]
    kind = "application/pdf" if name.lower().endswith(".pdf") else "text/plain; charset=utf-8"
    return Response(data, media_type=kind, headers={"Content-Disposition": f'inline; filename="{quote(name)}"'})


@app.post("/data/set-aside/{fid}")
def set_aside_action(request: Request, fid: str, action: str = Form(...)):
    """retry: back into the next extraction run with its failure count reset; remove: take it off the list
    (the document stays in the set-aside folder; a filing stays marked as skipped)."""
    from mb.agents.extraction import DOC_INBOX, FAILS
    store, blob = get_store(), get_blob()
    r = store.get(FAILS, fid)
    if not r or action not in ("retry", "remove"):
        raise HTTPException(404, "Not on the set-aside list")
    label = r.get("name") or r.get("key")
    if action == "retry":
        if r.get("kind") == "document":
            if blob.get(r.get("file") or ""):
                blob.move(r["file"], f"{DOC_INBOX}{r.get('symbol')}/{r['file'].rsplit('/', 1)[-1]}")
        elif r.get("filing_id"):
            store.set("filings", r["filing_id"], {"extracted": None, "skipped": None, "set_aside": None}, merge=True)
        msg = f"{label}: back in the queue for the next extraction run"
    else:
        msg = f"{label}: removed from the list"
    store.delete(FAILS, fid)
    store.set("audit", f"{now_iso()}-set-aside-{action}", {"at": now_iso(), "user": current_user(request),
                                                          "action": f"set-aside {action}", "item": r.get("key")})
    return back("/data", msg)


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


PAGE_SIZE = 50


def _page(rows: list, page: int) -> tuple[list, int, int]:
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    page = min(max(1, page), pages)
    return rows[(page - 1) * PAGE_SIZE: page * PAGE_SIZE], page, pages


@app.get("/research", response_class=HTMLResponse)
def research(request: Request, msg: str = "", page: int = 1):
    store = get_store()
    scores = sorted(store.list("scores", fields=SCORE_FIELDS + ("playbook", "archetype", "redteamed",
                                                                   "redteam_adjustment")),
                    key=lambda s: -(s.get("score") or 0))
    total = len(scores)
    scores, page, pages = _page(scores, page)
    themes = sorted(store.list("themes"), key=lambda t: (not t.get("active"), -(t.get("total") or 0)))
    held = {h["id"] for h in store.list("holdings")}
    return render(request, "research.html", scores=scores, themes=themes, held=held, total=total, page=page,
                  pages=pages, page_size=PAGE_SIZE,
                  facts=store.count("facts"), rescore=store.get("control", "rescore"), msg=msg)


def _v3_labels():
    from mb import v3
    return v3.STAGES, v3.MODELS


@app.get("/compare", response_class=HTMLResponse)
def compare_v2_v3(request: Request, show: str = "", page: int = 1):
    """Owner view: where scoring v3 (run beside v2) disagrees with v2, to decide when to switch."""
    if not can_act(request):
        raise HTTPException(403)
    from mb import v3
    store = get_store()
    rows = []
    for sc in store.list("scores", fields=SCORE_FIELDS):
        if sc.get("depth") == "triage" or sc.get("score_v3") is None:
            continue
        d = round(float(sc["score_v3"]) - float(sc.get("score") or 0), 1)
        rows.append({"id": sc["id"], "name": sc.get("name"), "score": sc.get("score"), "tier": sc.get("tier"),
                     "score_v3": sc["score_v3"], "tier_v3": sc.get("tier_v3"), "diff": d,
                     "stage": v3.STAGES.get(sc.get("stage"), sc.get("stage") or "–"),
                     "model": v3.MODELS.get(sc.get("model"), sc.get("model") or "–")})
    tiers = ["A", "B", "C", "Research", "Reject"]
    matrix = {a: {b: 0 for b in tiers} for a in tiers}
    stages: dict[str, int] = {}
    for r in rows:
        if r["tier"] in matrix and r["tier_v3"] in matrix:
            matrix[r["tier"]][r["tier_v3"]] += 1
        stages[r["stage"]] = stages.get(r["stage"], 0) + 1
    import statistics
    summary = {"n": len(rows), "tier_changed": sum(r["tier"] != r["tier_v3"] for r in rows),
               "median_v2": statistics.median([float(r["score"] or 0) for r in rows]) if rows else None,
               "median_v3": statistics.median([float(r["score_v3"]) for r in rows]) if rows else None,
               "max_v2": max((float(r["score"] or 0) for r in rows), default=None),
               "max_v3": max((float(r["score_v3"]) for r in rows), default=None)}
    if show == "tier":
        rows = [r for r in rows if r["tier"] != r["tier_v3"]]
    rows.sort(key=lambda r: (-abs(r["diff"]), r["id"]))
    total = len(rows)
    rows, page, pages = _page(rows, page)
    return render(request, "compare.html", nav="/compare", rows=rows, matrix=matrix, tiers=tiers,
                  stages=sorted(stages.items(), key=lambda x: -x[1]), summary=summary, show=show, total=total,
                  page=page, pages=pages, page_size=PAGE_SIZE)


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
    """The research memo now lives on the stock's own page."""
    return stock_page(request, symbol)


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
    from mb.agents.extraction import FAILS
    aside = [r for r in store.list(FAILS, where=[("symbol", "==", sym)]) if r.get("set_aside") and r.get("kind") == "document"]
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
        bad = [r for r in aside if (r.get("name") or "").startswith(kind)]
        missing = [m for m in rep.get("not_found") or [] if str(m.get("type") if isinstance(m, dict) else m).startswith(kind)]
        if got:
            state, detail = "read", ", ".join(sorted((d.get("file") or "").rsplit("/", 1)[-1] for d in got))
        elif bad:
            state, detail = "unreadable", (f"{bad[0].get('name')} couldn't be read ({_short(bad[0].get('last_error'), 90)}): "
                                           "set aside, open it from the Data page")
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
            "read_list": sorted(({"name": (d.get("file") or "").rsplit("/", 1)[-1], "kind": d.get("kind"),
                                  "facts": d.get("facts"), "extracted": d.get("extracted"), "note": d.get("note"),
                                  "grade": d.get("source_grade")} for d in docs if d.get("file")),
                                key=lambda d: d.get("extracted") or "", reverse=True),
            "request": req, "report_updated": report.get("updated"), "reported": bool(rep)}


@app.get("/stock/{symbol}/docs/{name}")
def stock_document(symbol: str, name: str, download: int = 0):
    """A company document the analysis read, from the bucket (docs/<SYMBOL>/). They are public filings, so viewers
    can open them too."""
    from fastapi.responses import Response
    sym = symbol.upper()
    if not re.fullmatch(r"[A-Za-z0-9&._@ ()+-]{1,200}", name) or ".." in name or not re.fullmatch(r"[A-Z0-9&._-]{1,30}", sym):
        raise HTTPException(404, "No such document")
    data = get_blob().get(f"docs/{sym}/{name}")
    if data is None:
        raise HTTPException(404, "No such document")
    low = name.lower()
    kind = ("application/pdf" if low.endswith(".pdf") else "text/plain; charset=utf-8" if low.endswith((".txt", ".md"))
            else "application/octet-stream")
    how = "attachment" if download else "inline"
    return Response(data, media_type=kind, headers={"Content-Disposition": f'{how}; filename="{quote(name)}"',
                                                    "Cache-Control": "private, max-age=3600"})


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
def stock_lookup(symbol: str = "", q: str = ""):
    """The search box on every page: a known symbol opens its page, anything else searches names on Screens."""
    term = (symbol or q).strip()
    if not term:
        return RedirectResponse("/ideas", status_code=303)
    store = get_store()
    sym = term.upper()
    if store.get("candidates", sym) or store.get("fundamentals", sym) or store.get("scores", sym):
        return RedirectResponse(f"/stock/{quote(sym)}", status_code=303)
    return RedirectResponse(f"/screens?q={quote(term)}", status_code=303)


@app.get("/stock/{symbol}", response_class=HTMLResponse)
def stock_page(request: Request, symbol: str, msg: str = ""):
    """One page per stock: the verdict and the case on top, the reasons as bars per signal family, risks and when
    we'd sell, then everything else folded (full memo, red team, facts, screen, pipeline for owners)."""
    from mb.requests import STAGES
    store = get_store()
    sym = symbol.upper()
    data = _stock_stages(store, sym)
    if not data["fund"] and not data["cand"] and not data["memo"] and not data["score"]:
        raise HTTPException(404, "Unknown stock (no fundamentals, screen or research for it)")
    memo, score = data["memo"], data["score"]
    full = peek_cache("funnel")
    if full is not None or settings.backend != "gcp":
        journey = next((r for r in (full or _funnel())[2] if r["id"] == sym), None)
    elif data["cand"]:  # cold instance: work out this one stock instead of the whole funnel
        held = bool(store.get("holdings", sym))
        proposed = any(p.get("action") == "buy starter" for p in store.list("proposals", where=[("symbol", "==", sym)]))
        journey = _funnel_row({"id": sym, **data["cand"]}, score or None, proposed, held, "?")
    else:
        journey = None
    stage_names = STAGE_NAMES
    val = memo.get("valuation") or {}
    price = val.get("current_price") or data["fund"].get("price")

    def mult(v):
        try:
            return round(float(v) / float(price), 2) if v is not None and price else None
        except (TypeError, ValueError):
            return None
    scenarios = {k: mult(val.get(f"{k}_3y")) for k in ("bear", "base", "bull")}
    if scenarios["base"] is None and score.get("base_multiple") is not None:
        scenarios["base"] = score.get("base_multiple")
    facts = store.list("facts", where=[("symbol", "==", sym)], order_by="extracted", limit=100)
    from mb import governance
    gov_scored = memo.get("governance_scored")  # what the score used; else today's floor, for reference
    gov_live = governance.floor(data["fund"], store.list("alerts", where=[("symbol", "==", sym)]), facts,
                                store.list("documents", where=[("symbol", "==", sym)]),
                                score.get("playbook") or data["cand"].get("playbook"))
    families = []
    for k, w in (score.get("weights") or WEIGHTS).items():
        pts = (score.get("families") or {}).get(k)
        fam = (memo.get("families") or {}).get(k) or {}
        share = (pts / w) if isinstance(pts, (int, float)) and w else None
        families.append({"key": k, "weight": w, "points": pts, "share": share,
                         "evidence": [cite(e) for e in fam.get("evidence") or []],
                         "unverified": k in (score.get("unverified") or [])})
    for f in facts:
        f["source_label"] = source_label(f"fact:{f.get('filing_id') or ''}") if f.get("filing_id") else (f.get("source_type") or "")
    history = store.list("memo_history", where=[("symbol", "==", sym)], order_by="written", limit=10)
    comments = sorted((c for c in store.list("comments", where=[("symbol", "==", sym)]) if not c.get("hidden")),
                      key=lambda c: c.get("at") or "", reverse=True)
    idea = next((r for r in store.list("idea_log", where=[("symbol", "==", sym)]) if not r.get("dropped")), None)
    data["facts"] = facts
    holding = store.get("holdings", sym) if can_act(request) else None  # private: owners only
    return render(request, "stock.html", holding=holding, today=now_iso()[:10], nav="/stock", sym=sym, **data, stage_labels={a: lbl for a, lbl, _ in STAGES},
                  rule_labels=RULE_LABELS, msg=msg or request.query_params.get("msg", ""), journey=journey,
                  stage_names=stage_names, scenarios=scenarios, price=price, families=families,
                  gov=gov_scored or gov_live, gov_in_score=bool(gov_scored),
                  v3_stages=_v3_labels()[0], v3_models=_v3_labels()[1],
                  redteam=store.get("redteam", sym), history=history, comments=comments, me=current_user(request),
                  sources=_sources(store, sym), idea=idea, stock_title=score.get("name") or data["cand"].get("name") or data["fund"].get("name"))


@app.post("/stock/{symbol}/run/{agent_id}")
def stock_run(request: Request, symbol: str, agent_id: str):
    """Runs one stage for one stock straight away, in its own run, even while the agent's normal run is
    going (that run isn't blocked by it)."""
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
    busy = bool(control.active_runs(agent_id))
    control.run_now(agent_id, env={"MB_SYMBOLS": sym}, alongside=True)  # at once, even beside a normal run
    requests.started(store, agent_id, sym)  # so a normal run starting meanwhile doesn't take it as well
    return back(f"/stock/{sym}", f"Started {agent_id} for {sym}" + (" alongside the run already in progress" if busy
                                 else "") + ". Refresh in a minute or two to see the result.")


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
        return back(f"/stock/{sym}#views", "Write something first")
    today = now_iso()[:10]
    mine = [c for c in store.list("comments", where=[("user", "==", user)]) if (c.get("at") or "")[:10] == today]
    if len(mine) >= COMMENTS_PER_DAY:
        return back(f"/stock/{sym}#views", f"Daily limit of {COMMENTS_PER_DAY} comments reached")
    stamp = now_iso()
    cid = f"{sym}-{stamp}-{uuid.uuid4().hex[:6]}"
    store.set("comments", cid, {"symbol": sym, "user": user, "text": text, "at": stamp,
                                "role": getattr(request.state, "role", None) or "admin"})
    return back(f"/stock/{sym}#views", "Thanks, your view is saved")


@app.post("/research/{symbol}/comment/{cid}/hide")
def research_comment_hide(request: Request, symbol: str, cid: str):
    """Owners can hide a comment; its author can remove their own."""
    store = get_store()
    c = store.get("comments", cid)
    user = current_user(request)
    if not c or not (can_act(request) or c.get("user") == user):
        raise HTTPException(403, NOT_ALLOWED_CHANGE)
    store.set("comments", cid, {"hidden": True, "hidden_by": user, "hidden_at": now_iso()}, merge=True)
    return back(f"/stock/{symbol.upper()}#views", "Comment removed")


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
                  analyst_deep_count: int = Form(40), analyst_light_count: int = Form(150),
                  analyst_redo_days: int = Form(14), triage_model: str = Form("claude-sonnet-5-5"),
                  extraction_model: str = Form("claude-haiku-5-5"), pipeline_auto: str = Form(""),
                  liq_small_cap_cr: float = Form(1000), liq_small_lakh: float = Form(25),
                  liq_mid_cap_cr: float = Form(5000), liq_mid_lakh: float = Form(50),
                  liq_large_lakh: float = Form(100)):
    if provider == "openai":
        model = (openai_model_custom or openai_model).strip()
    if provider not in llm.PROVIDERS or not llm.valid_model(provider, model) or effort not in llm.EFFORTS or \
            not 0 <= daily_cap_usd <= 50 or not (0 <= openai_price_in <= 500 and 0 <= openai_price_out <= 2000) or \
            not all(1 <= n <= 200 for n in (analyst_per_run, extraction_per_run, redteam_per_run)) or \
            not 1 <= min_rules_met <= 7 or not 0 <= analyst_deep_count <= 300 or \
            not 0 <= analyst_light_count <= 500 or not 1 <= analyst_redo_days <= 90 or triage_model not in llm.MODELS or \
            extraction_model not in llm.MODELS or not 0 < liq_small_cap_cr < liq_mid_cap_cr <= 1e6 or \
            not all(0 <= x <= 10000 for x in (liq_small_lakh, liq_mid_lakh, liq_large_lakh)):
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
                                       "liq_small_cap_cr": liq_small_cap_cr, "liq_small_lakh": liq_small_lakh,
                                       "liq_mid_cap_cr": liq_mid_cap_cr, "liq_mid_lakh": liq_mid_lakh,
                                       "liq_large_lakh": liq_large_lakh,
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


@app.post("/hooks/tick")
def tick_hook():
    """Cloud Scheduler every 10 minutes (OIDC, mb-scheduler): keeps a pipeline going with nobody watching.
    Resumes a pipeline waiting out an AI limit once its time has come, and recovers a stage that ended
    unnoticed. Only the guard service exposes this."""
    if ROLE != "guard" and settings.backend == "gcp":
        raise HTTPException(404)
    from mb import pipeline
    return {"tick": pipeline.tick(get_store())}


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
