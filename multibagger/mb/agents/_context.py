"""Shared prompt context for the phase 2 research agents (pure data shaping, no LLM calls)."""
from __future__ import annotations

import json
import os

ARCHETYPES = ["Small leader in a large, growing market", "Policy tailwind beneficiary", "Turnaround",
              "Cyclical at the bottom", "Formalisation and premiumisation", "Platform or financialisation"]

GROUND_RULES = """You are a research analyst for an educational Indian small/mid-cap (NSE/BSE) multibagger
research system. A human reviews everything you write and places any trades themselves.
Rules: use only the evidence provided plus widely known public facts; never invent numbers. Every claim
that moves a score must cite its source as one of: "fund:<field>", "filing:<id>", "fact:<id>",
"theme:<id>" or "general knowledge". Prefer saying "unknown" over guessing. Tone (management
optimism, TV interviews) may move management or visibility by at most 3 points.
Source grades: P1 audited filing / exchange disclosure / regulator / government data; P2 concall or investor
presentation; P3 rating agency or contemporaneous institutional research; P4 customer/supplier publication or
trade body; P5 reputable media or interview; P6 forum or social. P6 can raise a question but never earns
points. The more extraordinary the reported performance, the more independent corroboration it needs."""


def compact(obj, limit: int = 60000) -> str:
    """JSON for a prompt. Large inputs are reduced by dropping the oldest list items, never cut mid-item."""
    text = json.dumps(obj, default=str, ensure_ascii=False)
    while len(text) > limit and isinstance(obj, dict):
        lists = [k for k, v in obj.items() if isinstance(v, list) and len(v) > 5]
        if not lists:
            break
        k = max(lists, key=lambda k: len(json.dumps(obj[k], default=str)))
        obj = {**obj, k: obj[k][: max(5, len(obj[k]) * 3 // 4)], f"{k}_note": "older items omitted for length"}
        text = json.dumps(obj, default=str, ensure_ascii=False)
    return text


def company_record(store, symbol: str, max_filings: int = 60) -> dict:
    f = store.get("fundamentals", symbol) or {}
    filings = store.list("filings", where=[("symbol", "==", symbol)], order_by="ingested", limit=max_filings)
    facts = store.list("facts", where=[("symbol", "==", symbol)], order_by="extracted", limit=80)
    alerts = store.list("alerts", where=[("symbol", "==", symbol)])
    from ..playbooks import brief, critical_missing, weights_for
    cand = store.get("candidates", symbol) or {}
    pb = cand.get("playbook") or "general"
    docs = store.list("documents", where=[("symbol", "==", symbol)])
    return {
        "symbol": symbol,
        "fundamentals": {k: v for k, v in f.items() if v is not None and k not in ("id",)},
        "screen": cand.get("rules"),
        "playbook": brief(pb),
        "family_weights": weights_for(pb),
        "secondary_playbooks": cand.get("secondary_playbooks") or [],
        "screen_lane": cand.get("lane"),
        "industry_percentiles": cand.get("peer_pct") or {},
        "inflection_screen": {"candidate": cand.get("inflection_candidate"), "triggers": cand.get("trigger_events") or [],
                              "signal_groups": cand.get("signal_groups") or [],
                              "numbers_only_bis": cand.get("quant_bis"), "bis_parts": cand.get("quant_bis_parts")},
        "sector_critical_data_missing": critical_missing(pb, f, [x.get("type") for x in facts]),
        "documents_read": [{k: d.get(k) for k in ("file", "kind", "source_grade", "facts")} for d in docs],
        "red_flags": [{k: a.get(k) for k in ("rule", "severity", "detail", "status", "source")} for a in alerts],
        "filings": [{"id": x["id"], "date": x.get("date"), "category": x.get("category"),
                     "subject": (x.get("subject") or "")[:600]} for x in filings],
        "extracted_facts": [{k: v for k, v in x.items() if k not in ("symbol",)} for x in facts],
    }


def strength(c: dict) -> tuple:
    """Sort key for watchlist candidates: highest research priority first (strategy v2: rules met, rules
    failed, the inflection lane, the numbers-only Business Inflection Score and filing triggers), then most
    rules met."""
    met, known = c.get("met") or 0, c.get("known") or 0
    prio = c.get("research_priority")
    if prio is None:
        prio = 10 * met - 5 * (known - met)
    return (-prio, -met, known - met, c.get("id") or "")


def qualified(c: dict, need: int) -> bool:
    """Health-qualified for LLM work: on the watchlist (passed, no open hard flag) and either a Compounder
    meeting the Settings "minimum Pass 1 rules met" (default 5 of 7) or an Inflection-lane stock, which has
    passed its own health checks (leverage only for growth capex, positive margin unless turning fast, pledge
    20% or less; promoter holding and selling are warnings, not failures)."""
    if not c.get("passed"):
        return False
    lanes = c.get("lanes")
    if lanes is None:  # screened before the two lanes existed
        return (c.get("met") or 0) >= need
    return bool(lanes.get("inflection")) or (bool(lanes.get("compounder")) and (c.get("met") or 0) >= need)


def eligible(store) -> list[dict]:
    """Watchlist stocks worth the research agents' (LLM) time, strongest first."""
    from .. import llm
    need = int(llm.get_settings(store).get("min_rules_met") or 5)
    return sorted((c for c in store.list("candidates", where=[("passed", "==", True)]) if qualified(c, need)),
                  key=strength)


def per_run(store, agent: str, default: int = 50) -> int:
    """Stocks an agent handles per run: the Settings page value; MB_<AGENT>_MAX on the job overrides it."""
    from .. import llm
    return int(os.getenv(f"MB_{agent.upper()}_MAX") or llm.get_settings(store).get(f"{agent}_per_run") or default)


DEEP_TIERS = ("A", "B", "C")
PROMOTE_AT = 62  # a triage score this high earns a full memo on the next run
BAND_LABELS = {"deep": "Full analysis", "light": "Quick triage", "tail": "Not analysed (screen only)"}


def analyst_bands(store, cands: list[dict] | None = None, scores: dict | None = None, asked=()) -> dict[str, dict]:
    """Which health-qualified stocks get the company analyst's time, and how much:

    deep  - the full memo: the top `analyst_deep_count` by research priority, plus current tier A/B/C names,
            stocks with company documents read, stocks with a positive filing trigger, stocks whose quick
            triage scored 62+ and stocks requested on their page;
    light - a short triage on the numbers alone: stocks with a recent triage, plus up to `analyst_light_count`
            more per run on rotation (never analysed first);
    tail  - waiting their turn for a triage: no LLM call yet, ranked by the screen only.
    Returns {symbol: {"band", "why", "rank"}} for every qualified (or requested) stock."""
    from .. import llm
    cfg = llm.get_settings(store)
    deep_n, light_n = int(cfg.get("analyst_deep_count") or 40), int(cfg.get("analyst_light_count") or 80)
    cands = cands if cands is not None else eligible(store)
    scores = scores if scores is not None else {s["id"]: s for s in store.list("scores")}
    with_docs = {d.get("symbol") for d in store.list("documents")}
    out: dict[str, dict] = {}
    for sym in asked:
        out[sym] = {"band": "deep", "why": "requested on its page"}
    for h in store.list("holdings"):  # money is in it: always the full analysis
        out.setdefault(h["id"], {"band": "deep", "why": "you hold it"})
    for rank, c in enumerate(cands, 1):
        sym, s = c["id"], scores.get(c["id"]) or {}
        if sym in out:
            out[sym]["rank"] = rank
            continue
        why = None
        if rank <= deep_n:
            why = f"top {deep_n} by research priority"
        elif s.get("depth") != "triage" and s.get("tier") in DEEP_TIERS:
            why = f"tier {s.get('tier')} from a full analysis"
        elif sym in with_docs:
            why = "company documents on file"
        elif "event" in (c.get("signal_groups") or []):
            why = "positive filing trigger"
        elif s.get("depth") == "triage" and (s.get("triage_score") or 0) >= PROMOTE_AT:
            why = f"quick triage scored {s.get('triage_score')}"
        if why:
            out[sym] = {"band": "deep", "why": why, "rank": rank}
    # Quick triage on rotation (14 Dec 2026): a stock with a triage under TRIAGE_REDO_DAYS old keeps it; up to
    # `analyst_light_count` others per run get one, never-triaged first, then by research priority, so every
    # stock that passes the screen is read within a few runs instead of the same top names each time.
    light_left = light_n
    order = sorted(enumerate(cands, 1), key=lambda rc: (bool(scores.get(rc[1]["id"])), rc[0]))
    for rank, c in order:
        sym = c["id"]
        if sym in out:
            continue
        s = scores.get(sym) or {}
        if s.get("depth") == "triage" and _age(s.get("analysed")) < TRIAGE_REDO_DAYS:
            out[sym] = {"band": "light", "why": "quick triage on file", "rank": rank}
        elif s and s.get("depth") != "triage":  # an earlier full memo stands; no triage needed
            out[sym] = {"band": "light", "why": "earlier full analysis on file", "rank": rank}
        elif light_left > 0:
            out[sym] = {"band": "light", "why": "next for a quick triage" + ("" if s else " (never analysed)"),
                        "rank": rank}
            light_left -= 1
        else:
            out[sym] = {"band": "tail", "why": "waiting its turn for a quick triage", "rank": rank}
    return out


TRIAGE_REDO_DAYS = 30


def _age(iso) -> float:
    from datetime import datetime, timezone
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(iso))).total_seconds() / 86400
    except (TypeError, ValueError):
        return 1e9
