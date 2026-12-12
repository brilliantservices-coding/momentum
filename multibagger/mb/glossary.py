"""Plain-language explanations of the strategy's terms, shown as hover info icons across the portal."""
from __future__ import annotations

GLOSSARY: dict[str, str] = {
    "tier": "The conviction band from the score: A 75+, B 62+, C 52+, Research 50-51 (no capital, look again later), below that Reject. Tier gates can move a stock "
            "down (for example, A needs High evidence confidence and a passed sector convergence test).",
    "score": "Conviction score out of 100: the seven signal families added up, minus points for red flags. "
             "It ranks how strong the multibagger case is on the evidence read so far.",
    "bis": "Business Inflection Score (0-100): is the business at a turning point? Demand and share gains (20), "
           "better economics on new capital (25), room to reinvest (20), a moat that strengthens with scale (20) "
           "and a credible second growth engine (15). It is a diagnostic, separate from the score.",
    "quant_bis": "The numbers-only version of the Business Inflection Score, worked out by the screener from "
                 "the financials before any AI reads the company. The analyst's own BIS replaces it later.",
    "evidence_confidence": "How well the case is backed by sources, separate from how good the case is. High: most "
                           "score-driving claims checked against primary documents, from 2+ independent sources. "
                           "Moderate: one important item unverified. Low: little primary evidence read (often no "
                           "annual report, results or concall on file yet), or the case rests on management's word.",
    "sector_signals": "The few things that must be true for this kind of business to inflect (for a lender: loan "
                      "growth and asset quality; for capital goods: order book and utilisation). Each is CONFIRMED, "
                      "PARTIAL, UNTESTED or FAILED, with the grade of its source.",
    "convergence": "Sector Signal Convergence Test: passes with 3+ confirmed sector signals from 2+ independent "
                   "sources, at least one from a primary filing, and none failed. Needed for tier A.",
    "source_grade": "How reliable a source is: P1 statutory filings and results, P2 management's own words "
                    "(concalls, presentations), P3 regulators and industry data, down to P6 rumour or unsourced.",
    "inflection_tracker": "The main leading signals turned into falsifiable predictions: what should show up in "
                          "earnings, by when. A FAILED expectation lowers the visibility family and the score.",
    "families": "The seven parts of the conviction score: theme, financial, management, visibility, ecosystem, "
                "valuation and governance. Weights depend on the sector playbook.",
    "stage": "Scoring v3 (shown beside v2, which still decides tiers): each company gets a business model (capacity "
             "manufacturer, order book, brand, services, lender...) and a stage (investing, inflecting, compounding, "
             "mature, cyclical peak, turnaround) from its numbers. The stage tilts the family weights by at most 5 "
             "points (an investing company weighs visibility more and today's margins less), unverified families "
             "get 35% of their weight, and red flags that are normal for the business model count as soft.",
    "governance_floor": "Governance is computed by rules, not guessed: start at 10 and deduct for pledge, promoter "
                        "selling, auditor resignation, a qualified audit opinion, SEBI orders, defaults or rating "
                        "downgrades, large contingent liabilities or related-party sales, rising debtor days, profit "
                        "without cash, a high Beneish M-score, a low Altman Z-score and exchange surveillance. Checks "
                        "without data count at half weight. The analyst can move it by at most 20% of the weight, "
                        "and only with a cited fact.",
    "unverified": "A family with no usable evidence gets half its weight and never counts as strong. Two or more "
                  "unverified families cap the stock at tier C.",
    "playbook": "The sector rule book (lender, cyclical, capital goods, consumer...) that decides which facts matter "
                "and how the score families are weighted. It never qualifies a stock on its own.",
    "base_multiple": "The analyst's base-case value in 3 years divided by today's price. Tier A needs 2.5x or more.",
    "tier_gates": "Extra conditions on top of the score. A: High evidence confidence, convergence passed, 5+ strong "
                  "families, base case 2.5x+, no hard red flag. B: at least Moderate confidence, no hard red flag.",
    "kill_criteria": "Observable conditions that would force a sale, decided in advance so the thesis can be "
                     "proved wrong.",
    "key_risks": "What could break the case: the analyst's main worries for this company.",
    "add_trim_exit": "Pre-agreed rules for adding to, trimming or exiting the position as evidence arrives.",
    "open_questions": "What still needs to be read or checked; these usually lower evidence confidence until answered.",
    "red_team": "A second AI pass that argues the bear case against tier A and B names and can lower the score.",
    "lane": "How a stock reached the watchlist. Compounder: most of the seven quality rules. Inflection: change "
            "signals from two different groups (demand, margins, returns, filing events) plus basic health checks.",
    "research_priority": "Orders the AI agents' queues: rules met minus rules failed, plus the Inflection lane, the "
                         "numbers-only inflection score and recent positive filing triggers.",
    "change_variables": "Is the business getting better, not just good? Growth acceleration, margin change and "
                        "returns on new capital, year on year and quarter on quarter.",
    "reinvestment": "How much profit goes back into the business and what growth that can fund at current returns.",
    "early_rejects": "Stocks dropped before any AI stage: promoter pledge over 20%, interest cover under 2, "
                     "operating cash flow negative 3 years running, Piotroski score 2 or lower, or exchange "
                     "surveillance (ASM/GSM).",
    "facts": "Statements extracted from filings and company documents, each citing its source and page.",
    "documents": "Annual reports, investor presentations and concall transcripts. The PC task downloads them for "
                 "the top 50 stocks each Saturday, or sooner for a stock you request.",
    "band": "How much AI time a stock gets: full analysis (deep), a quick triage on the numbers (light), or none.",
    "archetype": "The kind of multibagger story (for example a niche leader, a turnaround or a capacity expansion).",
}
