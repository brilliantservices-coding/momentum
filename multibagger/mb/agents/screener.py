"""Screener agent: Pass 1 quantitative screen over `fundamentals/`, results in `candidates/`.

Strategy v2: every company is also ranked against its own industry (percentiles), recent positive filing
triggers count as inflection evidence, and a company qualifies through either the Compounder or the
Inflection lane. It also publishes the list of stocks whose annual reports, presentations and concall
transcripts the desktop task should fetch (docs/wanted.json in the bucket).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from .. import inputs
from ..peers import percentiles
from ..rules import pass1
from ..store import now_iso

TRIGGER_DAYS = 180
DOCS_WANTED = int(os.getenv("MB_DOCS_WANTED", "100"))  # stocks on the desktop task's download list
TRANSCRIPT_DAYS = 120  # exchange transcript filings this recent are offered to the desktop task as direct links
TRANSCRIPT_WORDS = ("transcript", "concall", "con call", "con. call", "conference call", "earnings call")


def recent_triggers(store) -> dict[str, list]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=TRIGGER_DAYS)).isoformat(timespec="seconds")
    out: dict[str, list] = {}
    for t in store.list("triggers"):
        if (t.get("created") or "") >= cutoff and t.get("symbol"):
            out.setdefault(t["symbol"], []).append(t)
    for v in out.values():
        v.sort(key=lambda t: t.get("created") or "", reverse=True)
    return out


def run(store, log) -> dict:
    from ..blob import get_blob
    from ..fundamentals import import_inbox
    only = inputs.only_symbols()
    if not only and import_inbox(store, get_blob(), log):  # Trendlyne export from the Friday desktop task
        from . import forensic
        forensic.run(store=store, log=log)
    funds = store.list("fundamentals")
    if not funds:
        raise RuntimeError("no fundamentals loaded yet: upload a Screener export on the portal's Data page")
    hard = {a["symbol"] for a in store.list("alerts", where=[("severity", "==", "hard"), ("status", "==", "open")])}
    pct = percentiles(funds)  # always over everyone, so a one-stock re-screen keeps its peer ranking
    trig = recent_triggers(store)
    from .. import llm
    from ..rules import liquidity_bands
    liq = liquidity_bands(llm.get_settings(store))
    analysed_bis = {x["id"]: x.get("bis") for x in store.list("scores") if x.get("bis")}
    stamp, docs, passed = now_iso(), {}, 0
    previous = {c["id"] for c in store.list("candidates", where=[("passed", "==", True)])}
    for f in funds:
        sym = f["id"]
        if only and sym not in only:
            continue
        res = pass1(f, pct.get(sym), trig.get(sym), liq)
        res["pass1_passed"] = res["passed"]
        if analysed_bis.get(sym):  # the analyst's Business Inflection Score, once it exists, also ranks the queue
            res["research_priority"] = round(res["research_priority"] + 0.3 * float(analysed_bis[sym]), 1)
        if sym in hard:
            res["passed"] = False
            res["blocked_by"] = "open hard red flag"
        passed += res["passed"]
        docs[sym] = {"symbol": sym, "name": f.get("name"), "mcap": f.get("mcap"), "pe": f.get("pe"),
                     "industry": f.get("industry"), "sector": f.get("sector"), "peer_pct": pct.get(sym) or {},
                     **res, "screened": stamp}
    store.set_many("candidates", docs)
    if only:
        from .. import requests as req
        req.finish(store, "screener", only, "re-screened")
        log.info("re-screened %s", ", ".join(sorted(docs)))
        return {"screened": len(docs), "passed": passed, "only": sorted(only)}
    now_passed = {k for k, v in docs.items() if v["passed"]}
    added, dropped = sorted(now_passed - previous), sorted(previous - now_passed)
    lanes = {lane: sum(1 for v in docs.values() if v["passed"] and (v.get("lanes") or {}).get(lane))
             for lane in ("compounder", "inflection")}
    store.set("screens", stamp[:10], {"date": stamp, "screened": len(docs), "passed": passed, "lanes": lanes,
                                      "added": added, "dropped": dropped})
    from .. import requests as req
    req.finish(store, "screener", req.queued(store, "screener"), "re-screened (weekly screen)")
    wanted = publish_docs_wanted(store)
    log.info("screened %d, %d passed (compounder %d, inflection %d; +%d / -%d); %d stocks on the documents list",
             len(docs), passed, lanes["compounder"], lanes["inflection"], len(added), len(dropped), len(wanted))
    return {"screened": len(docs), "passed": passed, "lanes": lanes, "added": added[:50], "dropped": dropped[:50],
            "docs_wanted": len(wanted)}


def _doc_kind(name: str) -> str | None:
    low = name.lower()
    return next((k for k, words in (("annual-report", ("annual",)), ("concall", ("concall", "transcript")),
                                    ("presentation", ("presentation", "investor", "ppt")), ("rating", ("rating",)),
                                    ("results", ("result",))) if any(w in low for w in words)), None)


def _fresh_cutoffs(now: datetime) -> dict[str, str]:
    """A kind counts as current when read since these dates: the annual report for the latest financial year
    (published by September), the concall and presentation for the latest reported quarter, a rating within a year."""
    fy_end_year = now.year if now.month >= 10 else now.year - 1  # last March whose annual report should be out
    q_back = now - timedelta(days=100)
    return {"annual-report": f"{fy_end_year}-06-01", "concall": q_back.date().isoformat(),
            "presentation": q_back.date().isoformat(), "rating": (now - timedelta(days=365)).date().isoformat()}


# What each priority group asks for. Ideas get everything; the next group the three that move the score most.
WANTS = {"requested": ("annual-report", "concall", "presentation", "rating"),
         "idea": ("annual-report", "concall", "presentation", "rating"),
         "score 50+": ("annual-report", "concall", "rating"),
         "research priority": ("concall", "annual-report")}


def publish_docs_wanted(store, n: int = DOCS_WANTED) -> list[dict]:
    """The desktop task's download list (docs/wanted.json), chosen so documents go where they change a decision:
    stocks requested on their page, then current ideas (tier A-C), then stocks scoring 50+, then deep-band stocks by
    research priority; at most n stocks. Stocks that failed the screen, have an open hard red flag or are not in
    the analyst's deep band are left out. Each stock lists only what is missing or stale ("need"), plus direct
    links to recent transcript filings on the exchange, which the cloud can't download but the PC can."""
    from ..blob import get_blob
    from .. import requests as req
    from ._context import analyst_bands, eligible
    now = datetime.now(timezone.utc)
    cut = _fresh_cutoffs(now)
    docs = store.list("documents")
    latest: dict[str, dict[str, str]] = {}
    sums: dict[str, dict] = {}  # file -> sha256, so the desktop task can re-upload a file whose content changed
    have: dict[str, list] = {}
    for d in docs:
        sym, f = d.get("symbol"), (d.get("file") or "").rsplit("/", 1)[-1]
        if not sym or not f:
            continue
        have.setdefault(sym, []).append(f)
        k = _doc_kind(f) or ""
        when = str(d.get("extracted") or "")[:10]
        if when > latest.setdefault(sym, {}).get(k, ""):
            latest[sym][k] = when
        for x in [f] + list(d.get("duplicates") or []):
            if d.get("sha256"):
                sums.setdefault(sym, {})[x] = d["sha256"]
    for path in get_blob().list("inbox/docs/"):  # already downloaded, waiting to be read: counts as had
        parts = path.split("/")
        if len(parts) >= 4:
            k = _doc_kind(parts[-1])
            have.setdefault(parts[-2], []).append(parts[-1])
            if k:
                latest.setdefault(parts[-2], {})[k] = now.date().isoformat()
    asked = list(req.queued(store, "documents"))
    cands = eligible(store)
    by_id = {c["id"]: c for c in cands}
    scores = {s["id"]: s for s in store.list("scores")}
    bands = analyst_bands(store, cands=cands, scores=scores)
    hard = {a.get("symbol") for a in store.list("alerts", where=[("severity", "==", "hard")]) if a.get("status") == "open"}

    def ok(sym):
        return sym in by_id and sym not in hard and (bands.get(sym) or {}).get("band") == "deep"
    order: list[tuple[str, str]] = [(s, "requested") for s in asked]
    seen = set(asked)
    ideas = sorted((s for s, sc in scores.items() if sc.get("tier") in ("A", "B", "C") and sc.get("depth") != "triage"),
                   key=lambda s: -(scores[s].get("score") or 0))
    fifty = sorted((s for s, sc in scores.items() if sc.get("depth") != "triage" and (sc.get("score") or 0) >= 50),
                   key=lambda s: -(scores[s].get("score") or 0))
    deep = sorted((s for s, b in bands.items() if b.get("band") == "deep"), key=lambda s: bands[s].get("rank") or 1e9)
    for group, syms in (("idea", ideas), ("score 50+", fifty), ("research priority", deep)):
        for s in syms:
            if s not in seen and ok(s):
                order.append((s, group))
                seen.add(s)
    tcut = (now - timedelta(days=TRANSCRIPT_DAYS)).isoformat(timespec="seconds")
    links: dict[str, list] = {}
    for f in store.list("filings", where=[("ingested", ">=", tcut)],
                        fields=("symbol", "subject", "category", "date", "attachment", "extracted")):
        text = f"{f.get('category') or ''} {f.get('subject') or ''}".lower()
        if f.get("attachment") and any(w in text for w in TRANSCRIPT_WORDS):
            links.setdefault(f.get("symbol"), []).append({"url": f["attachment"], "date": f.get("date"),
                                                          "subject": (f.get("subject") or "")[:200],
                                                          "save_as": f"concall-{f['id'][-24:]}.pdf"})
    rows = []
    for sym, group in order:
        need = [k for k in WANTS[group] if latest.get(sym, {}).get(k, "") < cut[k]]
        if group == "requested":
            need = need or list(WANTS[group])
        got = set(have.get(sym, []))
        tr = [x for x in links.get(sym, []) if x["save_as"] not in got][:2]
        if not need and not tr:
            continue  # everything current: no Chrome time spent on it
        c = by_id.get(sym) or {"id": sym}
        rows.append({"symbol": sym, "name": c.get("name") or (scores.get(sym) or {}).get("name"), "priority": group,
                     "score": (scores.get(sym) or {}).get("score"), "lane": c.get("lane"), "playbook": c.get("playbook"),
                     "requested": group == "requested", "need": need, "transcript_urls": tr,
                     "have": sorted(got), "sha256": sums.get(sym, {})})
        if len(rows) >= n + len(asked):
            break
    get_blob().put("docs/wanted.json", json.dumps({"updated": now_iso(), "stocks": rows}, indent=1).encode(),
                   "application/json")
    store.set("control", "docs_wanted", {"updated": now_iso(), "symbols": [r["symbol"] for r in rows],
                                         "groups": {g: sum(1 for r in rows if r["priority"] == g) for g in WANTS}})
    return rows
