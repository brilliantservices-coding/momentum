# Multibagger operations manual

How to run, change and fix the multibagger system. Design is in [README.md](README.md).

## Where things are

| What | Value |
|---|---|
| GCP project / region | `arched-tape-447611-r0` / `asia-south1` (shared with TradeRank and the momentum app) |
| Portal | https://mb-portal-vqfwlbuylq-el.a.run.app (Google sign-in) |
| Portal users | `MB_ALLOWED_USERS` env on `mb-portal` and IAP bindings, both set from `OWNER_EMAILS` in `infra/config.env` |
| Bucket | `gs://mb-arched-tape-447611-r0-raw` |
| Firestore | `(default)` database; multibagger collections are unprefixed, momentum uses `mom_*` |
| Service accounts | `mb-agents` (jobs), `mb-portal` (portal and guard), `mb-scheduler` (Scheduler → jobs), `mb-pubsub` (budget push) |
| Secret | `mb-claude-oauth-token` (Claude subscription token) |
| Budget | `mb-monthly-<project>`, ₹2,500, label filter `app=multibagger`, topic `mb-budget` |
| Deploy machine | Windows PC, Git Bash, gcloud signed in as services.brilliant@gmail.com; checkout in `C:\Users\Admin\MultiBaggerClaudeAgentRun\momentum` |
| Desktop tasks (Claude app on the PC) | "NSE filings → multibagger bucket" Mon/Thu 19:00 IST; Trendlyne fundamentals download, Fri evening |

## Deploying a change

1. Merge the PR into `main`.
2. On the deploy machine, in Git Bash:
   ```bash
   cd /c/Users/Admin/MultiBaggerClaudeAgentRun/momentum && git pull
   cd multibagger && bash infra/deploy.sh
   ```
   The script is idempotent: it builds one image with Cloud Build, then updates every job, schedule,
   the portal, the guard, Pub/Sub and the budget. It takes 5-10 minutes.
3. Check the portal Overview loads and the agent states look right.

`infra/config.env` (never committed) holds `PROJECT_ID`, `REGION`, `BUDGET_AMOUNT`, `BUDGET_CURRENCY`,
`OWNER_EMAILS` and optional `DRIVE_INBOX_ID`. Copy `infra/config.example.env` to start a new one.

What a deploy does **not** change:
- **Pause state** of existing schedules: the portal owns it. A schedule for an agent with
  `default_enabled: false` is created paused, only the first time.
- **Budget thresholds and label filter**: set only when the budget is created (gcloud can't update them).
  Change them in the Cloud console under Billing → Budgets & alerts.
- **Secret values**.

## Common changes

### Add or change an agent
1. Write `mb/agents/<id>.py` exposing `run(store, log) -> dict`. The returned dict is the run summary shown in the portal.
2. Add it to `agents.yaml`: `id`, `name`, `description`, `schedule` (cron, IST), `cadence`, `phase`, and
   optionally `default_enabled: false` and `timeout:` in seconds (default 3600).
3. Add a test in `tests/`, run `python -m pytest -q && pyflakes mb portal tests`, merge, deploy.

### Change a schedule
Edit `schedule:` in `agents.yaml` and deploy. To stop an agent temporarily, use **Pause schedule** in the
portal instead. That keeps the cron and resumes cleanly.

### Change screen rules, red flags or scoring
Everything is in `mb/rules.py`: `pass1`, `structured_flags`, `FILING_RULES`, `WEIGHTS`, `TIERS`, `SIZING`.
Update `tests/test_rules.py` alongside. A changed Pass 1 rule takes effect on the next Screener run.

### Add portal users
Add the email to `OWNER_EMAILS` in `infra/config.env` and deploy. That updates both the IAP binding and the
app's allow-list. To remove a user, also remove their IAP binding:
`gcloud iap web remove-iam-policy-binding --member=user:<email> --role=roles/iap.httpsResourceAccessor --region=asia-south1 --resource-type=cloud-run --service=mb-portal`.

### Change the budget amount
Set `BUDGET_AMOUNT` in `config.env` and deploy, or edit it in the Cloud console.

### Switch the AI provider, model or daily cap
Use the portal's **Settings** page. It takes effect on each agent's next run. Vertex needs the Claude models enabled
once in Vertex AI Model Garden for the project.

### Use OpenAI
1. Create an API key at platform.openai.com (a project key with a monthly budget set there is safest).
2. In Git Bash on the PC, without echoing it:
   `read -rs T && printf '%s' "$T" | gcloud secrets create mb-openai-api-key --project=arched-tape-447611-r0 --data-file=- --labels=app=multibagger && unset T`
   (for a new key later: `gcloud secrets versions add mb-openai-api-key ...` with the same pipe).
3. Deploy once (`bash infra/deploy.sh`) so the jobs and portal mount it.
4. On **Settings**, pick *OpenAI API*, a model, and its input/output price per million tokens, then Save.

### Renew the Claude subscription token
The token from `claude setup-token` lasts about a year. When AI runs fail with an authentication error:
1. On the PC, double-click **Claude setup-token** on the Desktop, or run
   `C:\Users\Admin\AppData\Roaming\npm\claude.cmd setup-token`. PowerShell blocks `claude.ps1`, so use the
   `.cmd` file. Copy the printed `sk-ant-oat…` token, and never paste it into chat or a file.
2. Double-click **Store Claude token** (Git Bash), or run:
   `read -rs T && printf '%s' "$T" | gcloud secrets versions add mb-claude-oauth-token --project=arched-tape-447611-r0 --data-file=- && unset T`
3. No redeploy is needed: jobs read `:latest` at start. Disable old versions in Secret Manager if you like.

### Fundamentals sources
- **Yahoo** (Fundamentals agent, Fri 20:00): no action needed. Tunables are env vars on the `mb-fundamentals` job:
  `MB_YAHOO_WORKERS` (1), `MB_YAHOO_PAUSE` (1.0 s between requests), `MB_YAHOO_MAX_MINUTES` (150),
  `MB_YAHOO_LIMIT` (0 means all; set it for a quick test). Yahoo cuts off fast callers with "401 Invalid Crumb";
  after 15 refusals in a row the run stops (`yahoo_cut_off: true` in the summary) and the rest go first next time.
  A run cut short by the time budget carries on from the oldest symbols next time. Each week only
  stocks with new results (seen in the filings) or statements older than 4 weeks get a full download;
  the rest get a one-request price/market-cap refresh, and stocks far outside ₹200-40,000 cr are checked monthly.
  Symbols refreshed in the last 72 h with no results since are left alone (`MB_YAHOO_FRESH_HOURS`), so a
  second run the same week only fetches what is still pending.
  The run summary shows the plan (`planned: full/light/skip/fresh`) and `minutes`.
- **Trendlyne** (desktop task, Friday): downloads the "Multibagger fundamentals" data to
  `gs://…-raw/inbox/fundamentals/`, and the Saturday Screener imports it first. If Trendlyne renames a column,
  add the new name to `ALIASES` in `mb/fundamentals.py`. The Data page shows which columns were recognised.
- **Manual**: upload any Screener/Trendlyne export on the Data page. It is layered over Yahoo in the same way.

### Announcements
The desktop task needs the Claude desktop app open and Chrome available at 19:00 Mon/Thu. If the PC was off,
download the last 7 days from nseindia.com (Corporate filings → Announcements → Download .csv) and upload
it on the Data page. Duplicates are skipped. The Data page shows the latest filing date loaded.

### One run at a time, and no repeated work
- Run now is refused while the agent's previous run is still going (the portal checks Cloud Run's
  executions). A scheduled run that fires meanwhile exits straight away and shows as `skipped` in the run list.
- Exception: a stage run for one stock from its stock page starts at once, in its own execution, even while
  the agent's normal run is going. It records its symbols on its runs/ entry, so it never blocks or skips a
  normal run.
- The theme analyst, company analyst and red team save a fingerprint of their inputs with each result
  (`inputs_hash`). The analyst skips a stock unless its fundamentals, screen, red flags, filings, facts,
  the active themes or the prompt changed, or the price moved 15%+ since the memo
  (`MB_REANALYSE_PRICE_MOVE`). Timestamps and day-to-day market data don't count. Results are saved per
  stock, so a run that stops early carries on with the pending ones next time. The red team re-reviews
  only when the memo or evidence changed, and the theme analyst only when new filings headlines arrived.
- Extraction marks each filing extracted, so it never reads one twice.
- **Best-qualified first.** The analyst and extraction take the watchlist stocks that met the most Pass 1
  rules first; the red team takes falling holdings, then the highest scores. How many stocks each takes per
  run is on the Settings page (Stocks per run, default 50). `MB_<AGENT>_MAX` on a job overrides it.
- **Minimum rules.** The analyst and extraction only take stocks that met at least 5 of the 7 Pass 1 rules
  (Settings, "Minimum Pass 1 rules met").
- **Run chains.** When eligible stocks are left, the analyst, extraction and red team start their next run
  themselves (summary `next_run`), until all are done or 30 runs in a row (`MB_CHAIN_MAX`). A run stops 10
  minutes before its 3 h timeout and hands over. The daily cap, the kill switch or Stop ends a chain;
  the next Run now or scheduled run picks up from the saved results. "Redo all" redoes each stock once
  across the whole chain (`MB_REDO_SINCE`).
- To redo everything once anyway, use **Run now, redo all** on the agent page (sets `MB_REDO=1`).

### Strategy v2 screening: two lanes, industry percentiles, sector weights

- **Two lanes.** A stock reaches the watchlist through the **Compounder** lane (most of the seven quality rules,
  as before) or the **Inflection** lane: change signals from two different groups (demand, margin, returns on
  new capital, positive filing events) plus health checks (no leverage or promoter failure, positive operating
  margin, pledge 20% or less). `mb/rules.py` `pass1()`.
- **Industry-relative rules.** The screener ranks ROCE, growth, margins and cash conversion within each
  industry (`mb/peers.py`; sector, then everyone, when an industry has fewer than 8 companies). Top-quartile
  growth or top-30% ROCE / cash conversion passes even below the fixed bar.
- **Sector weights.** Conviction family weights depend on the playbook (`mb/playbooks.py` `WEIGHT_PROFILES`;
  each sums to 100). The Research page's "Recalculate scores" rescales old memos to them without LLM calls.
- **Sector-critical data** (`CRITICAL_DATA`) lists what each playbook needs (e.g. GNPA for lenders, order book
  for capital goods); missing items show on the stock page and lower evidence confidence.
- **Research priority** = rules met − rules failed + Inflection lane + half the numbers-only inflection score +
  filing triggers (+ 0.3 × the analyst's BIS once analysed). It orders every AI agent's queue.
- **Who gets AI time.** Extraction, analyst and red team only take health-qualified watchlist stocks: Compounders
  meeting the Settings minimum rules, and Inflection-lane stocks.
- **Positive filing triggers.** The forensic agent tags order wins, capacity commissioning, rating upgrades,
  approvals, promoter buying and QIPs in announcements (`triggers/`); the screener counts the last 180 days.
- **Change variables.** Yahoo (annual and quarterly statements, reinvestment rate, CWIP / net block) and the
  Trendlyne columns (quarterly margin vs 4 quarters ago, TTM revenue and operating profit vs a year ago, total
  assets, industry/sector revenue growth). When `yahoo.metrics()` gains fields, bump `STMT_FIELDS` in
  `mb/agents/fundamentals.py`: every in-range stock then gets one full fetch on the next run.

### Catching early multibaggers (14 Dec 2026)

Shreyas chose these changes after Lal PathLabs, Cupid, Ather, Laurus, SAI Life and Craftsman were all missed.
- **Inflection lane.** Only real health failures block it: a pledge over 20%, leverage, or a negative operating
  margin. Promoter holding of 40% or less, a 5–20% pledge and promoter selling (often an offer for sale) are
  `warnings` on the candidate, shown on the stock page.
- **Debt for growth** (`rules.growth_capex`). Leverage is allowed when sales grow 15%+, capital work in
  progress is rising or capex is 2x+ depreciation, and net debt stays under 4x EBITDA. A net-cash company
  never fails on debt.
- **Near breakeven** (`rules.near_breakeven`). A company qualifies when its operating margin is 5% or less but
  up 8+ points, revenue grows 20%+, and cash covers two years of its recent burn. It skips the interest-cover,
  operating-cash-flow and Piotroski early rejects. Net-cash companies also skip the interest-cover gate.
- **Triage on rotation** (`_context.analyst_bands`). A stock keeps a triage under 30 days old. Up to
  `analyst_light_count` (default 150) other survivors get one each run, never-analysed first, so the whole
  watchlist is read within a few runs. The daily AI cap still bounds the spend.
- **Missed-winners check** on /screens#missed. It shows where each named winner stands today. Owners add or
  remove symbols, stored in `control/missed_winners`.

### Early rejects (screener gates)

Before any AI stage, `mb/rules.py` `early_rejects()` adds five gates next to market cap and liquidity. A stock
that fails any of them fails Pass 1, so extraction, the analyst and the red team never spend on it, and the funnel
shows the reason ("Rej" column, "fails ..." in Stopped because). Missing data never rejects.

| Gate | Rejects when | Data |
|---|---|---|
| `pledge_20_or_less` | promoter pledge over 20% | Trendlyne pledge column |
| `interest_coverage` | EBIT / interest under 2 (lenders exempt) | Yahoo (Interest Expense), or Trendlyne "Interest Coverage Ratio Annual" |
| `cfo_positive_recently` | operating cash flow negative in each of the last 3 years (lenders exempt) | Yahoo cash flow, or Trendlyne "Cash from Operating Activity Annual" + "1Yr Ago" + "2Yr Ago" |
| `piotroski` | Piotroski score 2 or lower | Trendlyne "Piotroski Score" |
| `no_surveillance` | under exchange surveillance (ASM/GSM) | a Trendlyne/export column named like "ASM/GSM" or "Surveillance"; any value other than blank/No/0 counts |

### Company documents (annual reports, presentations, concall transcripts)

The screener writes `docs/wanted.json` to the bucket: up to 100 stocks (`MB_DOCS_WANTED`) where documents change a
decision, in this order: requested on their page, current ideas (tier A-C), stocks scoring 50+, then deep-band stocks by
research priority. Stocks that failed the screen, have an open hard red flag or aren't in the analyst's deep band are
left out. Each stock has `priority`, a `need` list of only the missing or stale kinds (annual report for the latest
financial year, concall and presentation for the latest quarter, a rating within 12 months; ideas want all four,
score 50+ the annual report, concall and rating) and `transcript_urls`: recent exchange transcript filings for the PC
to download directly. A stock with nothing needed is not listed. Extraction reads the inbox in the same order, the
newest concall first. Read documents can be opened or downloaded from the stock page (`/stock/<SYM>/docs/<file>`). The desktop task downloads, for each, the latest annual report, investor presentation and concall
transcript into `gs://mb-<project>-raw/inbox/docs/<SYMBOL>/` named `<type>-<period>.pdf`, where the type is one
of `annual-report`, `presentation`, `concall`, `results`, `rating` (e.g. `concall-Q2FY27.pdf`). The extraction
agent reads each once (up to 80 pages / 120k characters, one model call), saves the facts (annual reports and
results P1, presentations and transcripts P2) and moves the file to `docs/<SYMBOL>/`.

Each document's SHA-256 is stored. The same content uploaded again (even under another name) is filed with no
model call. A file with the same name but new content is read again: its old facts are replaced and the earlier
version is kept as `<name>@<date>`. `wanted.json` lists each stock's checksums under `sha256`, so the desktop
task can re-upload a file whose content changed instead of skipping by name.

A document or filing whose extraction fails twice (`MB_EXTRACT_FAIL_LIMIT`, default 2) is set aside: a document
moves to `set-aside/docs/<SYMBOL>/`, a filing is marked skipped. Failures are counted in `extraction_failures`.
When a batch of filings fails, each filing is retried on its own, so one bad filing doesn't block the rest. The
same file uploaded again goes straight back to the set-aside folder with no model call. The Data page lists them
under "Set aside", where the owner can open each one, put it back in the queue ("Try again") or remove it.

### Documents on demand, and "not fetched" vs "not available"

"Fetch documents" on a stock's research or stages page puts it first in `docs/wanted.json` (marked
`"requested": true`), right away. The PC documents task runs daily: on most days it only fetches the requested
stocks, and on Saturdays it fetches the full top-50 list as well. After each run it writes `docs/fetch_report.json`:

```json
{"updated": "2026-12-06T08:30:00", "stocks": {"SYMBOL": {"found": ["concall-Q2FY27.pdf"],
  "not_found": [{"type": "concall", "note": "company does not publish transcripts"}]}}}
```

The research page's "What this research is based on" table then shows, for each document type, one of these states:
- read
- waiting (downloaded, not yet extracted)
- not available (the task looked and found none)
- on exchange (a concall filing exists)
- not fetched (never downloaded)

Run Fact extraction and then the Company analyst for the stock to use the new documents. The request is marked
done when the first document for it is read.

### Viewer comments

Everyone who can open the portal, viewers included, can share a view at the bottom of a research page
(`comments/`, 2,000 characters, 20 a day per person). Owners can remove any comment, and authors can remove their own.
These two form posts are the only ones the read-only rule lets through (`VIEWER_POSTS` in portal/app.py).

### Read-only viewers

`ADMIN_EMAILS` in infra/config.env (default: all of `OWNER_EMAILS`) may run agents and change settings.
Everyone else who gets in (the rest of `OWNER_EMAILS`, plus `VIEWER_EMAILS`) sees a read-only portal:
the funnel is their landing page, every page and run state is visible, and buttons are greyed out with
"Sorry, you are not authorized to run the stage." The server refuses every non-GET request from a viewer
(403), so the API cannot be used to get round the page. `VIEWER_EMAILS=*` lets in any Google account that
passes sign-in (deploy.sh then grants IAP access to allAuthenticatedUsers; the OAuth consent screen must be
published, or each viewer added as a test user). Open sign-up is capped: the first 40 accounts (`MB_VIEWER_CAP`,
or the limit on the Viewers page) are recorded in `viewers/` with first and last visit; later ones see "this
portal has reached its limit of viewers". On the Viewers page (owners only) Block stops an account for good and
frees its place; Remove deletes the record so the account may sign up again. Named accounts don't count.

### Stage pipeline (overview page)

The overview lists the agents as a pipeline in run order: universe → fundamentals → ingestion → forensic →
screener → extraction → analyst → red team → portfolio (`mb/pipeline.py`). The theme analyst is quarterly and
sits outside the chain. Each card keeps its schedule, last run and buttons, plus a "Ready to run" line saying
what is waiting (announcement files in the inbox, filings since the last forensic run, new fundamentals for
the screener, company documents and deep-band filings for extraction, stocks without a memo or with new facts
for the analyst, names waiting for the red team, possible tickets). These are cheap reads, refreshed when the
page loads and whenever a stage starts or ends.

Buttons act in place: the page posts by fetch and polls `/pipeline/status` (every 8 s while something runs,
every minute otherwise), re-rendering the block when a stage changes state. A run shows "starting" until its
container is up ("failed to start" after 10 minutes).

"Run pipeline" starts the first stage with work ready; "Run from here" runs that stage and then the later ones.
Each stage's job carries `MB_PIPELINE`; when its run (and its own follow-up runs) end, the runner starts the
next stage with work ready and records skipped ones in `control/pipeline`. A failure, the kill switch or
"Stop pipeline" ends it. Settings → Pipeline: "after a scheduled stage run, run the later stages that have work
ready" (off by default) does the same after every scheduled run.

AI limits don't end the pipeline. When the model answers with a usage/rate limit or overload (429/529, "hit
your 5-hour limit"), the AI stage (extraction, analyst, red team, theme) stops at once instead of trying every
stock, the run ends as "limited" (not failed), and the pipeline goes to **waiting** on that same stage. It
resumes at the reset time the provider gave plus 5 minutes, or an hour later when none was given; the daily
LLM cap waits until 00:05 IST. Cloud Scheduler job `mb-pipeline-tick` (every 10 min, OIDC as mb-scheduler)
posts to the private `mb-guard` service's `/hooks/tick`, which resumes a waiting pipeline when it is due and
recovers a running one whose stage ended unnoticed. After 12 waits on one stage the pipeline stops and says
why; the count starts again at every hand-off. The overview shows the waiting state with "Resume now" and
"Stop pipeline". A scheduled AI run that hits the limit starts a waiting pipeline when the setting above is on.

### Fact extraction (filings)

Filings are read once (marked `extracted`). To keep runs short, extraction works only on deep-band stocks
(below), skips routine notices (newspaper ads, trading window, AGM/postal ballot, ESOP allotments...) and filings
older than 90 days without a model call, reads at most 90 filings per run in batches of 15 with 12 attachment
pages each, and stops reading PDFs after 5 download failures. The model is the Settings "extraction model"
(default Sonnet). The run summary shows what is still to do; the next run continues.

### Company analyst bands (how much analysis each stock gets)

The analyst no longer writes a full memo for every qualified stock (`_context.analyst_bands`, Settings):
- **Deep** (full memo): the top `analyst_deep_count` (default 40) by research priority, plus tier A/B/C names
  from a full analysis, stocks with company documents read, stocks with a positive filing trigger, stocks
  whose quick triage scored 62+, and stocks run from their page.
- **Light** (quick triage): the next `analyst_light_count` (default 80). One short call on the numbers alone
  with the triage model (default Sonnet, low effort), redone at most every 30 days. Stored as depth "triage",
  tier "Triage": no tier, red team or buy ticket. A stock that already has a full memo keeps it.
- **Tail**: no LLM call.
A full memo is redone when its evidence changes (new facts, documents or red flags, a 15%+ price move);
other input changes (a new filing headline) wait until the memo is `analyst_redo_days` (default 14) old.

### Governance score (computed from data)

Governance points are no longer the analyst's guess (it gave most stocks about 6/10). `mb/governance.py` starts
from 10 and deducts for: pledge above 5%/10% (-2/-3), pledge rising (-1), promoter holding down 2+ points without
new shares (-1.5), auditor resignation (-3), qualified/adverse opinion or emphasis of matter (-3/-1), SEBI orders,
defaults and rating downgrades (-3 each kind, max -6), contingent liabilities over 25%/50% of net worth
(-1.5/-3), related-party transactions over 10% of revenue (-2), debtor days up 25%+ in 3 years (-1), profit
without cash (-2, or -0.5 for developers, shipyards, defence and holding companies), Beneish M-score above -1.78
(-2) and Altman Z below 1.8 (-1) (these four not for lenders), and ASM/GSM surveillance (-2).

- A check with no data is skipped; the share of checks without data counts at the unverified share (half), so
  a stock with no data gets 5/10, not 10 and not a default 6.
- Under 50% of checks with data: "partly verified" on the stock page, and governance can't count as a strong family.
- The analyst may adjust by at most 20% of the family weight (±2 of 10), only with a cited fact.
- A red flag dismissed on the Red flags page also silences the same finding in extracted facts.
- M-score, Z-score and latest revenue come from Yahoo statements (STMT_FIELDS bumped, so the next Friday
  Yahoo run refetches every stock in full).
- Research → Recalculate scores applies the floor to existing memos without LLM calls.

### Scoring v3 beside v2 (stage and business model)

`mb/v3.py` gives each analysed stock a business model (from its playbook, overridden by industry words: defence,
EPC and shipyards are order-book; utilities and transmission are regulated) and a stage from its numbers
(cyclical peak, turnaround, investing, inflecting, compounding, mature, else unclear). The stage tilts the family
weights by at most 5 points (governance never lower). v3 then rescales the v2 family points to those weights,
uses the governance floor, counts unverified families at 35%, softens red flags that are normal for the model
(profit without cash for order-book and real estate; CWIP jump for investing manufacturers), and caps investing
or turnaround stocks at tier C without documented demand or with interest cover under 3.

- Stored on scores/ as score_v3, tier_v3, stage, model, stage_why. v2 still decides tiers and buy tickets.
- Shown on the stock page, as an optional "v3 column" on Ideas, and on Operate → "v2 vs v3 scores" (/compare).
- Refreshed by the analyst, the red team and Research → Recalculate scores (no AI calls).

### Liquidity gate by market cap

Minimum average daily traded value: ₹25 lakh under ₹1,000 cr market cap, ₹50 lakh to ₹5,000 cr, ₹1 cr above.
The bands are Settings values (liq_*), applied from the next screen.

### Per-stock stages

Every stock has a page at `/stock/<SYMBOL>` (click a symbol on the Watchlist or Funnel): each stage, what is
done and what is left, and a Run button per stage. A run there handles that stock only, even if unchanged or
not health-qualified (MB_SYMBOLS); if the agent is busy, the request waits in `requests/` and goes first in its
next run, and a run that ends with requests waiting starts a run for just those.

### Portfolio tracker (your holdings)

`/portfolio` (owners only; viewers get 403 and the stock page hides the holding) lists what you actually bought.
Record trades there, with "I bought this" on a stock page, or by typing quantity, price and date when approving
a ticket. Each stock keeps its lots in `holdings/{SYMBOL}` (average cost; a sell takes shares out at the
average cost and books realised profit). Selling to zero moves the record to `closed_holdings/`. A buy approved
without a quantity is listed as "record what you bought"; an exit approved on a holding with no trades removes it.

The first buy freezes the thesis (`holdings.thesis`): the score, tier, families, stage, bear/base/bull values,
drivers, kill criteria, the red team's bear case and the open hard flags. Later buys add a snapshot in
`thesis_updates`. `mb/holdings.py` works out a signal from stored data with no model call:
- EXIT: a new hard flag, a red-team reject, a score under 50 or down 10+, or the price above the base case.
- TRIM: under 1.2x upside, over 1.5x the tier maximum, or the stage now mature or at a cyclical peak.
- REVIEW: the memo is over 90 days old or only a triage. The analyst is asked once a week.
- ADD: the thesis is intact (score ≥ buying score - 2), 1.5x+ upside, below the tier maximum, and good news
  since buying (score +3, a better stage, or a positive filing trigger).
- HOLD: everything else.

Size rules apply only once "Capital for this strategy" is set on the page (`control/portfolio.capital`).
The portfolio agent now runs Mon-Sat 16:45 IST. It fetches each holding's price from Yahoo (one light request
per stock), refreshes signals (history in `signal_history`), raises exit/trim/add tickets and withdraws them
when the signal changes. The pipeline runs it after the analyst and red team whenever you hold anything.
Holdings are always in the analyst's deep band ("you hold it"), even if they no longer pass the screen. A signal
change shows under Needs you on the overview until you press "Seen".

### Hindsight test (Operate → Hindsight test)

`mb/hindsight.py` and the `mb-hindsight` job check whether the screen would have caught the later winners. The
job is manual (its schedule ships paused); start it with "Run hindsight test" on `/hindsight`.
- **Sample.** The known winners (`KNOWN_WINNERS` plus the missed-winners list) and a fixed random sample of the
  universe (default 400, seed 14).
- **Rebuild.** Each stock's numbers are rebuilt 12, 24 and 36 months back. Only annual results whose fiscal year
  ended 75+ days before that date are used, with the price, market cap, P/E and traded value that day.
- **Unknown data.** Promoter, pledge and surveillance have no history on Yahoo, so they are unknown. Quarterly
  numbers are not rebuilt.
- **Cost.** About 5 Yahoo requests per stock, paced. Rebuilt numbers are kept in `hindsight_data/` for 14 days.
- **Evaluation.** `pass1` runs with industry percentiles over the sample, once with today's rules and once with
  `strict=True` (the rules before 14 Dec). The outcome is the price multiple to the latest close; 3x+ counts
  as a winner.
- **Judged on the rules with data (1 Jan 2027).** Rebuilt history leaves 2-3 of the 7 rules with data, so the
  test passes `min_known=2` to `pass1` (the live screen keeps 4). Past market cap is today's share count (market cap / price, one snapshot) times
  the adjusted price then (`past_mcap`): old balance sheets count pre-split shares against split-adjusted prices, which
  had made winners look tiny. Records stored before the fix are corrected on re-check (`corrected`), so
  "Re-check with today's rules" applies both without calling Yahoo.
- **Results** go to `control/hindsight`: picks, hits, hit rate, recall, the median pick against the median stock,
  each known winner's verdict and blocking reasons, and per check the share of winners vs others it failed.
  "Re-check with today's rules" recomputes from the stored numbers without calling Yahoo.

## Running things by hand

```bash
P=--project=arched-tape-447611-r0; R=--region=asia-south1
gcloud run jobs execute mb-<agent> $R $P --update-env-vars=MB_FORCE=1   # same as Run now (ignores pause)
gcloud run jobs executions list --job=mb-<agent> $R $P --limit=5
gcloud scheduler jobs list --location=asia-south1 $P --filter="name~mb-"
gcloud scheduler jobs pause|resume mb-<agent>-schedule --location=asia-south1 $P
```
Prefer the portal buttons, which also update the Firestore flags the runner checks.

## Troubleshooting

- "pipeline stopped: could not start <stage>" with 403 run.jobs.run: the agents' service account needs run.developer on that mb-* job. deploy.sh grants it on every mb-* job; redeploy.

| Symptom | Where to look / fix |
|---|---|
| Agent shows **failed** | Portal → agent page → run's log. More detail: Cloud Run → Jobs → `mb-<agent>` → Logs. |
| Screener: "no fundamentals loaded" | The Fundamentals agent hasn't run or failed. Run it, or upload an export. |
| Fundamentals: many errors / 429 / Invalid Crumb | Yahoo rate limiting. Raise `MB_YAHOO_PAUSE` (e.g. 2) on the job and run again later. |
| AI agent: "CLAUDE_CODE_OAUTH_TOKEN is not set" | Secret missing or not mounted. Store it, then redeploy. |
| AI agent: authentication error | Token expired. Renew it (above). |
| AI agent: "daily LLM cap reached" | Wait for tomorrow (UTC date) or raise the cap on Settings. |
| AI agent: "reply was not valid JSON" | One-off model output issue. Run again. If it repeats, check the prompt in the agent module. |
| Everything paused, red banner | Kill switch tripped (budget at 100% or manual). Check Costs, then **Release kill switch** on Overview. |
| Portal 403 "Not authorised" | Email missing from `OWNER_EMAILS`. Add it and deploy. |
| Portal 502 "Empty Google Account OAuth client" | The project-wide IAP OAuth client was removed. Re-apply it with `gcloud iap settings set` (client id in `C:\Users\Admin\MultiBaggerClaudeAgentRun\iap-oauth.txt`). |
| No new filings since Thursday | Desktop task didn't run (PC off or Claude app closed). Upload manually. |
| Deploy: budget step error | gcloud budget updates are limited. Thresholds and labels are create-only (see above). |

## Costs

Expected monthly spend is well under the cap: jobs run minutes a week, the portal scales to zero, and
Firestore and Cloud Build stay mostly in their free tiers. The Costs page shows month-to-date spend from the
budget notifications. Vertex AI (if selected) is the only component that can grow quickly, and the daily
LLM cap bounds it.

## Ground rules

- No broker integration and no automated orders. Approvals only record your decision.
- Don't spoof browser headers or scrape sites that block automation. Use exports from accounts you own.
- Never commit `infra/config.env`, tokens or OAuth secrets. Secrets live in Secret Manager.
- Keep momentum (`mom-*`, `mom_*`) and TradeRank resources untouched from this folder.
