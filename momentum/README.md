# Weekly momentum strategy (India): design

This folder runs the *Weekly Momentum Strategy for Indian Equities* on Google Cloud, in two parts:

1. **Friday evening ranking** (automatic). A job ranks the Nifty 500 after the close and writes a
   *target list*: which stocks to buy now, which to keep if held, each one's stop and target weight.
   It never looks at or changes your holdings, and needs no sign-off.
2. **Rebalance** (on demand, portal page `/rebalance`). It reads your Zerodha holdings and cash
   through the Kite relay and gives every holding one decision with a quantity (SELL, TRIM, ADD,
   HOLD, REVIEW), plus new BUYs and LIQUIDBEES parking. You tick the orders, confirm, and the portal
   sends them to Zerodha as CNC limit orders tagged `Momentum`. Nothing is sent without confirmation.

Educational, not investment advice.

For day-to-day operations (deploys, secrets, the daily Kite login, troubleshooting, costs), see
[OPERATIONS.md](OPERATIONS.md).

## The pieces

```
 Cloud Scheduler (Fri 18:30 IST)
        │ POST :run
        ▼
 Cloud Run job  mom-weekly ──► NSE (Nifty 500 list) + Yahoo Finance (2y daily prices, LIQUIDBEES)
        │ writes
        ▼
 Firestore (default DB, mom_* collections) ◄──── Cloud Run service mom-portal (behind IAP)
                                                     │  private VPC route (Direct VPC egress)
                                                     ▼
                                       mom-kite-vm (e2-micro, Mumbai, static IP 34.93.168.72)
                                         └─ Kite relay :8080 (internal only) ──► api.kite.trade
```

| Piece | Where | What it does |
|---|---|---|
| `mom/weekly.py` | Cloud Run job `mom-weekly` | Downloads data, computes signals, writes a *ranked* week with its target list |
| `mom/plan.py` | (library) | Part 1: target list (stop, target weight, buy/wait/keep) and model allocation |
| `mom/rebalance.py` | (library) | Part 2: Zerodha holdings + cash + target list → one decision per stock |
| `mom/signals.py` | (library) | Pure indicator maths: MAs, RSI, RS vs Nifty, RS rating, momentum score, regime |
| `mom/strategy.py` | (library) | The weekly routine: filters, ranking, exits, sizing, LIQUIDBEES parking, funnel, summary |
| `mom/book.py` | (library) | The Momentum book and sign-off: applies approved changes, writes the trade journal |
| `mom/store.py` | (library) | Firestore in GCP, JSON files locally; same interface |
| `portal/` | Cloud Run service `mom-portal` | Review, sign-off, history, book, screen, settings, Zerodha page |
| `mom/kite.py` | inside the portal | Thin client for the relay |
| `relay/kite_relay.py` | systemd service on `mom-kite-vm` | The only code that talks to Kite |

## Part 1: the Friday run, step by step

Steps 1 to 4 below run every Friday at 18:30 IST. Instead of proposing trades against a book, the
run then writes the **target list** (`plan.targets`) for the top 40 ranks:

- **stop**: under the 15-day low, at most 8% and at least 3% below the close;
- **target weight**: 1% risk to that stop (halved in Amber), capped at 10% per stock;
- **status**: `buy` (top 15, or top 5 in Amber, with a valid entry this week, not in Red),
  `wait` (top ranks, no entry yet) or `keep` (keep if held, no new buy);
- a **model allocation**: the `buy` stocks filled in rank order within the regime's limit on
  stocks, 25% per sector and 15 positions.

Steps 5 to 8 describe the rules the Rebalance page applies (Part 2). Weeks from before this change
were book proposals with a sign-off; their pages still show that.

1. **Data.** Fetch the Nifty 500 list from NSE (cached in `mom_universe/current` in case NSE is
   down). Then fetch two years of adjusted daily OHLCV from Yahoo (`SYMBOL.NS`) in chunks of 80,
   retrying any symbol lost to errors, plus `^NSEI`, `^CRSLDX` (Nifty 500) and `LIQUIDBEES.NS`.
   LIQUIDBEES is priced but never screened.
2. **Regime** (`signals.regime`). This uses the Nifty 500 weekly close against its 40-week MA, and
   *breadth*, the % of stocks above their 200 DMA.
   - Green: the index is above a rising 40-week MA and breadth is above 50%. Up to 100% in stocks.
   - Red: the index is below a falling 40-week MA, or breadth is under 35%. No new buys, and at
     most 20% in stocks.
   - Amber: anything else. Up to 55% in stocks, and only the top 5 are bought, at half size.
   - Downgrades act at once. An upgrade moves one level, and only after two weekly closes in the
     better regime.
3. **Filters** (`strategy.rank_universe`). Each stock gets one pass/fail per factor: price history,
   ₹10 cr/day turnover, the 8 Minervini Trend Template conditions, weekly RSI > 60, daily RSI > 50,
   RS 55 > 0, RS 123 > 0, not on your exclusion list, and a light quality filter on the
   multibagger fundamentals (defaults: market cap > ₹500 cr, ROCE > 8%, debt/equity < 2, pledge < 25%,
   3y sales growth > 0%, 3y profit growth > -10%, positive 3y operating cash flow; all editable in
   Settings, ROCE and debt/equity skipped for financials, missing numbers never block).
4. **Ranking.** Stocks passing every filter are ranked by the volatility-adjusted 6- and 12-month
   return, skipping the latest month (the NSE momentum index method).
5. **Exits** for every holding. A holding is sold on any of these: its stop is hit, a weekly close
   below the 30-week MA (or that MA turns down), RS 55 below 0 two weeks running with price under
   the 10-week MA, weekly RSI under 40, its rank falls below 40, it's on your exclusion list, or
   (after a +10% move) a weekly close under the 10-week MA. Stops only move up: to breakeven after
   +10%, then to the 3-week swing low. A one-third trim is proposed after a fast 20% gain.
6. **Regime cap.** If holdings exceed the regime's exposure cap, the weakest-ranked are sold.
7. **Buys.** Candidates are the top 15 (top 5 in Amber, none in Red), and each needs a valid entry
   this week. That means a breakout above the 10-week base on 1.5x volume, or a quiet pullback to a
   rising 10-week MA, and no more than 5% above the pivot. Sizing:
   - 1% of the book at risk, halved in Amber or after a 10% drawdown.
   - Stop under the 15-day low, never more than 8% away.
   - Caps: 10% per stock, 25% per sector, 6% total open risk, and 15 positions.
8. **Idle cash.** Whatever isn't needed goes into LIQUIDBEES as a `park` change, keeping a 1% cash
   buffer. Units are sold (`unpark`) to fund buys.
9. **Output.**
   - `mom_weeks/{week}`: regime, target list, ranking, funnel, and a plain-English summary.
   - `mom_screens/{week}`: every stock's factor bits and key numbers.
   - `mom_perf/{week}`: Nifty levels (and the Zerodha account value from the last read).
   - A previous week that was still pending is marked *superseded*.

The week id is the Friday the run reviews (for example `2026-11-06`). A signed-off week is never
recomputed unless forced.

## Part 2: Rebalance

`rebalance.build` works from the last Zerodha read (Refresh from Zerodha) and the latest target list:

- **Managed money** = every holding except the keep-out list in Settings, plus Zerodha's available
  cash (or an amount you type, to plan for money you're about to add) plus any LIQUIDBEES.
- **SELL** when an exit rule fires (30-week MA, RS 55 with the 10-week MA, weekly RSI < 40, rank
  below 40, exclusion list). **TRIM** a stock above the per-stock cap by more than the drift band
  (default 25%), back to the cap. Stops are not checked here: they live in Zerodha as GTTs.
- **Regime limit**: if stocks are above the regime's limit, the weakest ranks are sold first (the
  last one only partly).
- **ADD** to a held stock in the buy ranks that is more than the drift band below its target
  weight, up to that weight (this tops up to the target when money is added; it is not pyramiding
  on performance).
- **BUY** new `buy` stocks in rank order within money, regime limit, sector cap and positions.
- **REVIEW** a holding the ranking can't judge (outside the Nifty 500, no data). Put such stocks
  on the keep-out list if they aren't part of this strategy.
- **LIQUIDBEES**: what's left after a 1% cash buffer is parked; units are sold to pay for buys.

## Sign-off and the Momentum book (older weeks)

Kite has no named sub-holdings, so the strategy keeps its own book in `mom_portfolio/Momentum`:
cash, positions (qty, entry, stop, entry date, sector, highest close) and peak value. On the week
page you untick anything you don't want, edit quantities and prices to your actual fills, and sign
off. `book.sign_off` applies exactly what you signed and writes each change to `mom_journal`.
Orders you place by hand in Kite web or the app cannot carry a tag, so this book is the record of the strategy's trades. Orders placed through the API (today only the test order) carry the tag `Momentum`.

## Zerodha link

- **Why a VM:** SEBI's rules (from April 2026) reject API orders that don't come from a registered
  static IP. Cloud Run has no fixed outbound IP, so all Kite traffic goes through `mom-kite-vm`,
  whose IP 34.93.168.72 is whitelisted on the Kite developer profile.
- **Kite app:** "Momentum", on the free Personal plan. That covers orders, GTT and portfolio, with
  no market data, which is fine because prices come from Yahoo.
- **Relay security:**
  - It listens only on the VM's internal IP, and the firewall rule `mom-allow-relay` opens port
    8080 to the asia-south1 subnet only.
  - Each request must carry the shared `mom-relay-token` (Secret Manager).
  - The Kite API secret is in Secret Manager (`mom-kite-api-secret`) and is read only by the VM.
  - The day's access token is stored only on the VM (`/var/lib/mom-relay/session.json`, mode 600)
    and expires at 06:00 IST.
- **Login:** Portal "Connect Zerodha" → Kite login page → Kite redirects to
  `/kite/callback?request_token=…` → the relay exchanges it for an access token.
- **What it can do:** `/check` reads profile, funds and holdings. `/test-order` places 1
  LIQUIDBEES limit BUY at 3% below the last price (it cannot fill), tagged Momentum, then cancels
  it. `/order` places one CNC limit order that you confirmed on the Reconcile page. `/gtt`,
  `/gtt-list` and `/gtt-delete` manage stop-loss GTTs.
- **Stop-loss GTTs:** the Reconcile page's "Stop-losses in Zerodha" section has one row per stock
  Zerodha holds (not LIQUIDBEES or the keep-out list), for the quantity Zerodha holds. The stop
  only moves up: the highest of the current GTT, the stop set when it was bought from the portal,
  the old book's stop, and the trailing rule (breakeven after +10%, then the 3-week swing low).
  With none of these it gets the ranking's initial stop, or 8% under your average price. It offers
  Place, Update, or Delete (a GTT for a stock Zerodha no longer holds). An update keeps the GTT's
  type: a two-leg (OCO) GTT you set in Kite keeps its target leg, with the new stop and quantity. Each GTT is a single
  trigger at the book's stop that sells the held quantity, CNC, with a limit 1% under the trigger.
  Nothing is sent until you tick the confirmation box.
- **Tick sizes:** NSE accepts a price only as a multiple of the stock's tick (0.01 to 5.00 by price
  band). The relay reads each stock's tick from Kite's NSE instrument list once a day and aligns
  every order limit, GTT trigger and GTT limit to it (stop prices round down). If the list can't be
  read it uses a coarser tick that is a multiple of every tick the band could have.
- **Funding buys:** when override buys cost more than the book's plain cash, the review page adds
  a LIQUIDBEES sell for the shortfall, so the book's cash does not go negative.

## Shared with the multibagger app

Both apps run in GCP project `arched-tape-447611-r0` (asia-south1) and share the (default) Firestore
database. Multibagger uses unprefixed collections; this app uses only `mom_*`. If multibagger has a
Screener fundamentals upload, this app's quality filter reads that `fundamentals` collection. One
IAP OAuth client is applied project-wide, so both portals use Google sign-in. Every momentum
resource is named `mom-*` and labelled `app=momentum`, and the `mom-monthly-…` budget counts only
that label.

## Firestore collections

| Collection | Doc id | Contents |
|---|---|---|
| `mom_weeks` | week (Friday date) | proposal, status `pending` / `signed_off` / `superseded`, decisions |
| `mom_screens` | week | factor list and per-stock rows for the Screen page |
| `mom_portfolio` | `Momentum` | the book |
| `mom_journal` | `{week}-{change}-{symbol}` | signed-off changes (trade log) |
| `mom_perf` | week | book value, Nifty 500, Nifty 50 |
| `mom_runs` | Cloud Run execution id | status, summary, log tail |
| `mom_settings` | `current` | parameters edited in the portal |
| `mom_universe` | `current` | last good Nifty 500 list |
| `mom_kite` | `last` | last connection check and test-order result (no tokens) |
| `mom_audit` | timestamped | runs started, Kite logins and test orders from the portal |

## Develop locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r relay/requirements.txt pytest httpx
python -m pytest -q                       # synthetic market data and mocked Kite; no network
uvicorn portal.app:app --reload           # MOM_BACKEND=local keeps data in .localdata/
python -m mom.weekly --force              # a real run (needs internet for NSE and Yahoo)
```
