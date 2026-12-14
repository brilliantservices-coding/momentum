"""Hindsight test agent: rebuilds the sample's numbers 12/24/36 months back from Yahoo (paced, cached for two
weeks, resumable), then re-checks them with the current and the pre-14-Dec rules. No AI calls. Run by hand from
the Hindsight page; see mb/hindsight.py."""
from __future__ import annotations

from .. import hindsight, inputs, llm
from ..rules import liquidity_bands


def run(store, log) -> dict:
    cfg = store.get("control", "hindsight_settings") or {}
    syms = hindsight.sample(store, int(cfg.get("sample") or hindsight.DEFAULT_SAMPLE))
    got = hindsight.collect(store, syms, log=log, out_of_time=inputs.out_of_time)
    log.info("hindsight: %s of %d symbols", got, len(syms))
    out = hindsight.report(store, liquidity_bands(llm.get_settings(store)))
    summary = {k: {s: {x: v[x] for x in ("picks", "hits", "hit_rate", "recall")} for s, v in o["sets"].items()}
               for k, o in out["offsets"].items()}
    return {**got, "symbols": len(syms), "rebuilt": out["stocks_rebuilt"], "results": summary}
