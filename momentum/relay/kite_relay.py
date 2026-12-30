"""Kite relay: the only component that talks to Zerodha. Runs on the mom-kite-vm VM so every
Kite API call leaves from the whitelisted static IP.

It listens on the VM's internal address only; the portal reaches it over the VPC and must send
the shared relay token. The Kite API secret and the relay token come from Secret Manager; the
day's access token stays on this VM (Kite expires it every morning).

Endpoints (all POST, JSON):
  /session   {request_token}   -> exchanges the login token for the day's access token
  /check                       -> profile, funds and holdings summary (read-only)
  /test-order {price}          -> 1 x LIQUIDBEES limit buy at a price that cannot fill, cancelled at once
  /order {symbol, side, qty, price} -> one CNC limit order (an override the owner confirmed in the portal)
  /order-status {order_id}     -> the order's latest state in Kite
  /gtt-list                    -> active GTT triggers (read-only)
  /gtt {symbol, qty, trigger, last_price, gtt_id?} -> place a single-leg stop-loss GTT (SELL, CNC), or modify
                                  one, keeping its type (a two-leg GTT keeps its target leg)
  /gtt-delete {gtt_id}         -> delete a GTT trigger
  /status                      -> whether a session for today exists
Only /test-order, /order and /gtt can place orders (a GTT places its sell when the stop triggers).
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException, Request

KITE = "https://api.kite.trade"
API_KEY = os.getenv("KITE_API_KEY", "")
PROJECT = os.getenv("GOOGLE_CLOUD_PROJECT", "")
STATE = Path(os.getenv("RELAY_STATE", "/var/lib/mom-relay/session.json"))
TEST_SYMBOL = "LIQUIDBEES"
TAG = "Momentum"
SYMBOL = re.compile(r"^[A-Z0-9&\-]{1,20}$")
MAX_ORDER_INR = float(os.getenv("RELAY_MAX_ORDER_INR", "1000000"))  # hard ceiling, whatever the portal sends
IST = timezone(timedelta(hours=5, minutes=30))

app = FastAPI(docs_url=None, redoc_url=None)
_secrets: dict[str, str] = {}


def secret(name: str) -> str:
    """Reads a Secret Manager secret (cached). Tests set RELAY_SECRET_<NAME> instead."""
    env = os.getenv("RELAY_SECRET_" + name.upper().replace("-", "_"))
    if env is not None:
        return env
    if name not in _secrets:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        path = f"projects/{PROJECT}/secrets/{name}/versions/latest"
        _secrets[name] = client.access_secret_version(name=path).payload.data.decode().strip()
    return _secrets[name]


def _auth(request: Request) -> None:
    sent = request.headers.get("x-relay-token", "")
    if not sent or not hmac.compare_digest(sent, secret("mom-relay-token")):
        raise HTTPException(401, "bad relay token")


def _load() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def _session() -> dict:
    s = _load()
    if not s.get("access_token"):
        raise HTTPException(409, "Not connected today. Use Connect Zerodha in the portal first.")
    # Kite access tokens expire at 06:00 IST the next day
    if datetime.now(IST) >= datetime.fromisoformat(s["expires"]):
        raise HTTPException(409, "Today's Zerodha session has expired. Connect Zerodha again.")
    return s


def _kite(method: str, path: str, token: str | None = None, **kw) -> dict:
    headers = {"X-Kite-Version": "3"}
    if token:
        headers["Authorization"] = f"token {API_KEY}:{token}"
    r = requests.request(method, KITE + path, headers=headers, timeout=20, **kw)
    try:
        body = r.json()
    except ValueError:
        raise HTTPException(502, f"Kite returned HTTP {r.status_code}")
    if r.status_code >= 400 or body.get("status") == "error":
        raise HTTPException(r.status_code if r.status_code >= 400 else 502,
                            f"Kite: {body.get('error_type', '')} {body.get('message', '')}".strip())
    return body.get("data", body)


# A price is valid in Kite only as a multiple of the stock's tick size, which NSE sets by price
# band (0.01 for cheap stocks up to 5.00 for the dearest). The exact tick comes from Kite's
# instrument list, fetched once a day. If that fails, a coarser tick is used that is a multiple of
# every tick the band could have, so the price is still accepted.
SAFE_TICK = [(250, 0.05), (1000, 0.10), (5000, 0.50), (20000, 1.00), (math.inf, 5.00)]
_tick_cache: dict = {}


def safe_tick(price: float) -> float:
    return next(t for limit, t in SAFE_TICK if price < limit)


def _instrument_ticks(token: str) -> dict[str, float]:
    today = datetime.now(IST).date().isoformat()
    if _tick_cache.get("date") == today:
        return _tick_cache["ticks"]
    ticks: dict[str, float] = {}
    try:
        r = requests.get(KITE + "/instruments/NSE", timeout=30,
                         headers={"X-Kite-Version": "3", "Authorization": f"token {API_KEY}:{token}"})
        for row in csv.DictReader(io.StringIO(r.text)):
            if row.get("segment") == "NSE" and row.get("tick_size"):
                ticks[row["tradingsymbol"]] = float(row["tick_size"])
    except Exception:
        ticks = {}
    if ticks:
        _tick_cache.update(date=today, ticks=ticks)
    return ticks


def tick_for(sym: str, price: float, token: str) -> float:
    t = _instrument_ticks(token).get(sym)
    return t if t and t > 0 else safe_tick(price)


def to_tick(x: float, tick: float, mode: str = "down") -> float:
    n = x / tick
    n = math.floor(n + 1e-9) if mode == "down" else math.ceil(n - 1e-9) if mode == "up" else round(n)
    return round(n * tick, 2)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.post("/status")
def status(request: Request):
    _auth(request)
    s = _load()
    live = bool(s.get("access_token")) and datetime.now(IST) < datetime.fromisoformat(s.get("expires", "2000-01-01T00:00:00+05:30"))
    return {"connected": live, "user_id": s.get("user_id") if live else None, "since": s.get("created")}


@app.post("/session")
async def session(request: Request):
    _auth(request)
    rt = (await request.json()).get("request_token", "")
    if not rt or len(rt) > 64:
        raise HTTPException(400, "missing request_token")
    checksum = hashlib.sha256((API_KEY + rt + secret("mom-kite-api-secret")).encode()).hexdigest()
    data = _kite("POST", "/session/token", data={"api_key": API_KEY, "request_token": rt, "checksum": checksum})
    now = datetime.now(IST)
    expires = (now + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)
    if now.hour < 6:
        expires = now.replace(hour=6, minute=0, second=0, microsecond=0)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"access_token": data["access_token"], "user_id": data.get("user_id"),
                                 "created": now.isoformat(), "expires": expires.isoformat()}))
    os.chmod(STATE, 0o600)
    return {"connected": True, "user_id": data.get("user_id"), "user_name": data.get("user_name")}


@app.post("/check")
def check(request: Request):
    """Read-only: proves the key, secret, IP whitelist and today's login all work."""
    _auth(request)
    tok = _session()["access_token"]
    profile = _kite("GET", "/user/profile", tok)
    margins = _kite("GET", "/user/margins/equity", tok)
    holdings = _kite("GET", "/portfolio/holdings", tok)
    ip = None
    try:
        ip = requests.get("https://api.ipify.org", timeout=5).text.strip()
    except Exception:
        pass
    return {
        "user_id": profile.get("user_id"), "user_name": profile.get("user_name"),
        "exchanges": profile.get("exchanges"), "products": profile.get("products"),
        "cash_available": (margins.get("available") or {}).get("live_balance"),
        "net": margins.get("net"),
        "holdings_count": len(holdings),
        "holdings": [{"symbol": h.get("tradingsymbol"), "qty": h.get("quantity"), "t1_qty": h.get("t1_quantity") or 0,
                      "avg": h.get("average_price"), "last": h.get("last_price")} for h in holdings][:500],
        "egress_ip": ip,
    }


def _market_open(now: datetime) -> bool:
    return now.weekday() < 5 and (9, 15) <= (now.hour, now.minute) < (15, 30)


@app.post("/test-order")
async def test_order(request: Request):
    """Places 1 x LIQUIDBEES BUY LIMIT at a price far enough below the market that it cannot fill,
    tagged Momentum, then cancels it and returns what Kite recorded at each step."""
    _auth(request)
    body = await request.json()
    ref = float(body.get("reference_price") or 0)
    if not 100 <= ref <= 5000:
        raise HTTPException(400, "need LIQUIDBEES reference price")
    tok = _session()["access_token"]
    price = round(ref * 0.97, 2)  # LIQUIDBEES barely moves; 3% below cannot fill but is inside the price band
    now = datetime.now(IST)
    variety = "regular" if _market_open(now) else "amo"
    placed = _kite("POST", f"/orders/{variety}", tok, data={
        "exchange": "NSE", "tradingsymbol": TEST_SYMBOL, "transaction_type": "BUY", "order_type": "LIMIT",
        "quantity": 1, "price": price, "product": "CNC", "validity": "DAY", "tag": TAG})
    oid = placed["order_id"]
    steps = [{"step": "placed", "order_id": oid, "variety": variety, "price": price}]
    time.sleep(1.5)
    cancel_error = None
    try:
        _kite("DELETE", f"/orders/{variety}/{oid}", tok)
        steps.append({"step": "cancel requested"})
    except HTTPException as exc:  # e.g. the exchange already rejected it
        cancel_error = exc.detail
        steps.append({"step": "cancel failed", "error": exc.detail})
    time.sleep(1.5)
    history = _kite("GET", f"/orders/{oid}", tok)
    statuses = [{"status": h.get("status"), "message": h.get("status_message"), "at": h.get("order_timestamp")}
                for h in history]
    final = statuses[-1]["status"] if statuses else None
    return {"order_id": oid, "variety": variety, "price": price, "final_status": final, "steps": steps,
            "history": statuses, "ok": final in ("CANCELLED", "REJECTED") or cancel_error is None,
            "filled": final == "COMPLETE"}


def _state(tok: str, oid: str) -> dict:
    history = _kite("GET", f"/orders/{oid}", tok)
    last = history[-1] if history else {}
    return {"order_id": oid, "status": last.get("status"), "message": last.get("status_message"),
            "filled_qty": last.get("filled_quantity") or 0, "avg_price": last.get("average_price") or None}


@app.post("/order")
async def order(request: Request):
    """One delivery (CNC) limit order, tagged Momentum. Regular in market hours, AMO otherwise."""
    _auth(request)
    b = await request.json()
    sym, side = str(b.get("symbol", "")).upper(), str(b.get("side", "")).upper()
    try:
        qty, price = int(b.get("qty") or 0), round(float(b.get("price") or 0), 2)
    except (TypeError, ValueError):
        raise HTTPException(400, "qty and price must be numbers")
    if not SYMBOL.match(sym) or side not in ("BUY", "SELL") or not 1 <= qty <= 100000 or price <= 0:
        raise HTTPException(400, "need symbol, side BUY or SELL, qty and a limit price")
    if qty * price > MAX_ORDER_INR:
        raise HTTPException(400, f"order value above the relay limit of {MAX_ORDER_INR:,.0f}")
    tok = _session()["access_token"]
    price = to_tick(price, tick_for(sym, price, tok), "nearest")
    variety = "regular" if _market_open(datetime.now(IST)) else "amo"
    placed = _kite("POST", f"/orders/{variety}", tok, data={
        "exchange": "NSE", "tradingsymbol": sym, "transaction_type": side, "order_type": "LIMIT",
        "quantity": qty, "price": price, "product": "CNC", "validity": "DAY", "tag": TAG})
    time.sleep(1.5)
    return {**_state(tok, placed["order_id"]), "variety": variety, "price": price}


@app.post("/order-status")
async def order_status(request: Request):
    _auth(request)
    oid = str((await request.json()).get("order_id", ""))
    if not oid.isalnum() or len(oid) > 32:
        raise HTTPException(400, "missing order_id")
    return _state(_session()["access_token"], oid)


GTT_SLIP = 0.01  # the stop's sell limit sits 1% under the trigger so it still fills on a gap down


def _gtt_view(g: dict) -> dict:
    """The stop-loss leg of a GTT. For a two-leg (OCO) GTT Kite lists the lower trigger and its
    order first; that is the stop. The upper one (the target) is returned as `target`."""
    cond, orders = g.get("condition") or {}, g.get("orders") or [{}]
    tv = cond.get("trigger_values") or [None]
    return {"gtt_id": g.get("id"), "symbol": cond.get("tradingsymbol"), "status": g.get("status"),
            "type": g.get("type"), "trigger": tv[0],
            "side": orders[0].get("transaction_type"), "qty": orders[0].get("quantity"),
            "price": orders[0].get("price"), "product": orders[0].get("product"),
            "target": tv[1] if g.get("type") == "two-leg" and len(tv) > 1 else None}


def _leg(sym: str, qty: int, price: float, product: str = "CNC") -> dict:
    return {"exchange": "NSE", "tradingsymbol": sym, "transaction_type": "SELL", "quantity": qty,
            "order_type": "LIMIT", "product": product or "CNC", "price": price}


@app.post("/gtt-list")
def gtt_list(request: Request):
    _auth(request)
    rows = _kite("GET", "/gtt/triggers", _session()["access_token"]) or []
    return {"triggers": [_gtt_view(g) for g in rows if g.get("status") == "active"]}


@app.post("/gtt")
async def gtt(request: Request):
    """A stop-loss for a holding: when the price falls to `trigger`, Kite places a CNC SELL limit
    order for `qty` at 1% under the trigger. With gtt_id, the existing trigger is modified."""
    _auth(request)
    b = await request.json()
    sym = str(b.get("symbol", "")).upper()
    try:
        qty, trig, last = int(b.get("qty") or 0), round(float(b.get("trigger") or 0), 2), float(b.get("last_price") or 0)
        gid = int(b["gtt_id"]) if b.get("gtt_id") not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(400, "qty, trigger, last_price and gtt_id must be numbers")
    if not SYMBOL.match(sym) or not 1 <= qty <= 100000 or trig <= 0 or last <= 0:
        raise HTTPException(400, "need symbol, qty, trigger and last_price")
    if qty * last > MAX_ORDER_INR:
        raise HTTPException(400, f"position value above the relay limit of {MAX_ORDER_INR:,.0f}")
    tok = _session()["access_token"]
    tick = tick_for(sym, last, tok)
    trig = to_tick(trig, tick, "down")
    price = to_tick(trig * (1 - GTT_SLIP), tick, "down")
    if trig >= last:
        raise HTTPException(400, f"the stop {trig} must be below the last price {last}")
    kind, triggers, legs = "single", [trig], [_leg(sym, qty, price)]
    if gid:
        # Kite cannot change a GTT's type, so a two-leg (OCO) GTT stays two-leg: its stop leg gets
        # the new stop and quantity, its target leg keeps its trigger and price (new quantity)
        cur = _kite("GET", f"/gtt/triggers/{gid}", tok) or {}
        if (cur.get("condition") or {}).get("tradingsymbol", sym) != sym:
            raise HTTPException(400, f"GTT {gid} is not for {sym}")
        if cur.get("type") == "two-leg":
            tv = (cur.get("condition") or {}).get("trigger_values") or []
            olds = cur.get("orders") or []
            if len(tv) < 2 or len(olds) < 2:
                raise HTTPException(502, f"GTT {gid} is two-leg but Kite did not return both legs")
            target, tleg = float(tv[1]), olds[1]
            if not trig < last < target:
                raise HTTPException(400, f"a two-leg GTT needs stop {trig} < last price {last} < target {target}")
            kind, triggers = "two-leg", [trig, target]
            legs = [_leg(sym, qty, price, olds[0].get("product")),
                    _leg(sym, qty, to_tick(float(tleg.get("price") or target), tick, "nearest"), tleg.get("product"))]
    data = {"type": kind,
            "condition": json.dumps({"exchange": "NSE", "tradingsymbol": sym, "trigger_values": triggers, "last_price": last}),
            "orders": json.dumps(legs)}
    if gid:
        res = _kite("PUT", f"/gtt/triggers/{gid}", tok, data=data)
    else:
        res = _kite("POST", "/gtt/triggers", tok, data=data)
    return {"gtt_id": res.get("trigger_id") or gid, "symbol": sym, "qty": qty, "trigger": trig, "price": price,
            "tick": tick, "type": kind, "target": triggers[1] if kind == "two-leg" else None, "modified": bool(gid)}


@app.post("/gtt-delete")
async def gtt_delete(request: Request):
    _auth(request)
    try:
        gid = int((await request.json()).get("gtt_id"))
    except (TypeError, ValueError):
        raise HTTPException(400, "missing gtt_id")
    _kite("DELETE", f"/gtt/triggers/{gid}", _session()["access_token"])
    return {"gtt_id": gid, "deleted": True}
