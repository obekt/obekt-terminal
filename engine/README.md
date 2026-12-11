# `engine/` — the autonomous trader

**One live book, several engine files.** As of the 2026-11-19 venue change the
live book is `alpaca_stocks.py` — a **news-driven, long-only US-equity engine on
Alpaca** (v14.0-regimegate). Fresh Alpaca News API + Yahoo RSS headlines on a 60-name liquid
universe (`>3`-symbol roundups, opinion/clickbait/PR/rumor headlines, and 48h duplicate stories dropped pre-LLM) become candidates; a **self-hosted halogen** model returns a strict typed JSON
verdict (catalyst classification only; malformed JSON fails closed); deterministic code gates own all risk
including a **broad-tape regime gate (`SPY > -1.0%`, `QQQ > -1.25%`)**, positive tape confirmation (`+0.5%` to `+3.5%`), 1 entry/symbol/day, and **exit geometry** (TP/SL computed from the symbol's latest 14-session
completed ATR with `sort=desc` and split adjustment, SL 0.7–3.0% / TP 1.05–4.5%, plus trailing protection at 55% TP); fractional market orders enter long-only after a 15m opening settle (`09:45 ET`) and a dedicated 60s file-locked `manage` timer polls exits via broker `current_price` whenever positions are open (6h time exit, dynamic flat-everything ≤10m before `/v2/clock` `next_close`). The OKX era is
**retired history**: the X-Perp book (`okx_perp.py` + `okx_mom.py`, final engine
v10.0-fade) retired 2026-11-19 with **426 closes, 40.8% WR, −$26.68 net of all
fees on $134.19 capital**; the spot EUR book (`okx_jev.py`) retired 2026-10-15
with **132 trades, −€21.03**. Their source and ledgers stay in the tree — the
deck still renders their frozen records, and `okx_perp.py`/`okx_jev.py` remain a
library the retired panels read. The entry cycle runs every 5 minutes via systemd timer, paired with a 60s exit-only `manage` timer (0 API calls when flat) — no daemon needed.

> ⚠️ **This trades real money on a real broker.** Read [`../DISCLAIMER.md`](../DISCLAIMER.md).
> Rehearse with `--dry-run` (zero orders) first. Nothing here is advice. The live
> stocks book has **no demonstrated edge yet**; every version's kill-gate is
> pre-registered (30 closes OR 14 calendar days, net ≤ 0 → replace). v12 hit that gate
> (34 closes, −$0.09) and was replaced by v13 on 2026-11-25; v13.1 closed 40 trades
> at −$0.24 (PF 0.98) after a Dec 10 macro sell-off and was replaced by v14.0-regimegate on 2026-12-11.

## Files

| file | what it is |
|---|---|
| `alpaca_stocks.py` | **LIVE book — US STOCKS, news-driven (v14.0-regimegate, long-only, intraday).** Alpaca News API + Yahoo RSS headlines (≤90m, 18h sweep at 09:45 ET, `>3`-sym roundups, op-ed/clickbait/PR/rumor headlines, and 48h duplicate stories dropped pre-LLM; sorted company-specific/wire/freshest first) on a 60-name universe + SPY/QQQ regime benchmarks → deterministic pre-gates (broad-tape regime `SPY > -1.0%` & `QQQ > -1.25%`, tape confirmation `+0.5%` to `+3.5%`, ask-vs-last ≤2.5%, quote ≤90s, spread disaster-guard, 1 entry/symbol/day) → self-hosted halogen strict typed JSON (`action buy\|no_trade`, confidence, impact, horizon, rationale — catalyst classification only; credit/lease-guarantee/capex risks explicitly rejected; malformed JSON fails closed with no regex fallback) → post-gates (conf ≥0.55, impact ≠ low, MAX_OPEN 3, 60m post-TP / 240m post-SL cooldown, no pyramiding) → fractional market order, cash-clamped sizing (`min(equity×0.96/3, cash×0.96)`, decremented per fill) → **code-computed ATR-scaled TP/SL** (`sort=desc`, `adjustment=split`, SL = 0.35×ATR14 clamped 0.7–3.0%, TP = 1.5×SL clamped 1.05–4.5%) + trailing protection at 55% TP + **60s file-locked `manage` exit polling** via broker `current_price` + 6h time exit (after 09:45 ET settle) + dynamic close cutoffs (`next_close` −30m entries / −10m flat, half-day safe) + −8% daily breaker + STOP/STOP_PERP + orphan reconciliation. Stdlib only. |
| `stocks_health.py` | Compact JSON health snapshot of the live engine (timer active, log/status freshness, `market_open`, `n_pos`, STOP files, equity sanity, 60m error/warn/call rates). Read-only; printed fields feed a watchdog (including stranded-position alerts). |
| `verify_snapshot.py` | Daily signed equity snapshot (GET-only, isolated; never imported by the trader). Reads Alpaca account/positions + log counts, appends to the ed25519 hash chain, anchors the head to GitHub. See [`../verify/README.md`](../verify/README.md). |
| `okx_perp.py` | **RETIRED X-Perp execution host + Jev-signal book (two-way).** Kept as history and as a library: its execution machinery and `--dry-run` paper bookkeeping are reused by the retired fade engine. |
| `okx_mom.py` | **RETIRED deterministic cross-sectional fade engine (v10.0-fade).** Ranks liquid XPERPs by 48h return and fades the extremes. Final live book of the OKX era; retired at the venue change. |
| `okx_jev.py` | **RETIRED spot book (long-only, EUR pairs).** The honest 132-trade record of the first strategy, and a library (`okx_perp.py` imports its signed API / market data / Jev client). |
| `news_feed.py` / `social_feed.py` | Retired spot-era keyless feeds (RSS catalysts; Fear&Greed + CoinGecko sentiment). The live stocks book gets its news from the Alpaca News API instead. |

The live engine writes its log/state/caches **next to itself** (`perp_log.jsonl`,
`perp_positions.json`, `perp_status.json`, `perp_risk_state.json`, `news_state.json`,
`stocks_news.json`). These filenames and the `perp_*` event vocabulary are
**historical identifiers reused on purpose** so the deck adapter and signed chain
keep working across the venue change; all money is **USD** (the `usdc_equity` key
carries Alpaca USD equity). Point the deck's `OKX_TERMINAL_BASE` (historical env
name) at this directory. The live engine requires an **Alpaca US-stocks account**
with fractional trading enabled; at small equity it is long-only 1× (leverage needs
$2k, shorting needs margin approval). See
[`../skills/alpaca-trading/SKILL.md`](../skills/alpaca-trading/SKILL.md).

## Credentials

**Never hardcoded** — a JSON file or env vars (env wins):

```bash
# broker (Alpaca Trading API keys — https://app.alpaca.markets, live)
# file: ~/.config/alpaca/credentials.json  {"key":"***","secret":"***"}
# or env:
export ALPACA_KEY=*** ALPACA_SECRET=***

# decision model (any OpenAI-compatible chat endpoint; self-hosted halogen by default)
export LLM_URL="https://chat.obekt.com/v1/chat/completions"   # or your own relay
export LLM_MODEL="halogen-qwen3.8-flash-next"
export LLM_KEY=***            # or LITELLM_MASTER_KEY; falls back to ~/.config/litellm/credentials.json
```

Missing Alpaca creds → the engine exits **code 2 with a setup message**, not a
traceback. Missing LLM key → the decision path **fails closed to `no_trade`** (the
engine still runs). Alpaca keys are account-scoped; the engine targets the live
hosts (`api.alpaca.markets` trading, `data.alpaca.markets` data) — adapt the base
URLs for paper.

## Modes

```bash
python3 alpaca_stocks.py status    # account/positions summary, no trades (read-only)
python3 alpaca_stocks.py scan      # news scan + universe day-movers + SPY/QQQ regime (read-only)
python3 alpaca_stocks.py manage    # fast exit-only check (60s timer; 0 API calls when flat; flock-safe)
python3 alpaca_stocks.py cycle     # ONE full cycle — this is what the 5m scheduler runs (REAL orders)
PAPER_EQUITY_USD=123.53 python3 alpaca_stocks.py cycle --dry-run   # full path, ZERO orders
```

A `cycle` is: check breaker/kill files → read equity → manage open positions
(reconcile orphans, TP/SL/time-exit, defer exits if market closed) → scan news +
universe → pre-gate candidates → ask halogen → apply conf/impact/slot gates →
maybe open one fractional long → heartbeat → write status. Every step logs a JSONL
event to `perp_log.jsonl` — that file is the terminal's data source and your audit
trail.

### Scheduling

The engine is one-shot by design — a scheduler calls `cycle` every 5 minutes.

```cron
*/5 * * * * cd /path/to/engine && /usr/bin/python3 alpaca_stocks.py cycle >> cycle.log 2>&1
```

**Prefer a systemd timer** (this is what we run in production): `Persistent=true`
catches up a run missed while the box was down, journald collects the logs, and it
survives reboot once `enabled`. Example unit files are in the main
[README → Run it → step 4](../README.md#b-the-full-live-system-your-capital-your-keys-your-responsibility).

### Kill switch

```bash
touch engine/STOP        # halts NEW entries immediately; management of open positions continues
touch engine/STOP_PERP   # same effect (historical second kill file)
rm engine/STOP           # resume (a daily-breaker STOP also auto-clears at UTC midnight)
```

## The strategy surface (tune these)

All at the top of `alpaca_stocks.py`, each with a comment. **These are the live
production values** — the deck's `DECISION GATES` panel parses them from source so
the UI can never drift from what the engine actually enforces.

| constant | default | meaning |
|---|---|---|
| `UNIVERSE` | 60 names | fixed liquid US-stock universe (30 mega-caps + 30 news-heavy mid/high-beta); news, not liquidity ranking, picks candidates |
| `NEWS_WINDOW_MIN` | 90 | headline freshness window (widened to 1080 on the closed→open transition) |
| `MAX_LLM_CALLS` | 8 | per-cycle cap on halogen calls |
| `ASK_VS_LAST_PCT` | 2.5 | ghost-quote guard: IEX ask >2.5% off the last trade = broken/stale quote |
| `QUOTE_STALE_S` | 90 | max quote age |
| `MAX_SPREAD_PCT` | 10.0 | disaster guard ONLY — IEX BBO is not the NBBO; Alpaca routes to the inside market |
| `SPY_FLOOR_PCT` / `QQQ_FLOOR_PCT` | −1.0 / −1.25 | broad-tape risk-off gate: block new long entries when `SPY <= −1.0%` or `QQQ <= −1.25%` (exits/trails still run) |
| `MIN_DAY_CHG_PCT` / `CHASE_CAP_PCT` | +0.5 / +3.5 | require positive tape confirmation (`<=0%` bled `-$1.61` across 30 live trades); don't chase `>+3.5%` |
| `CONF_FLOOR` | 0.55 | medium-quality catalysts admitted; malformed JSON fails closed (no regex fallback); prompt bans credit/capex risks & caveats |
| impact gate | ≠ low | low-impact news never trades |
| `MAX_OPEN` / `MAX_HEADLINE_SYMS` | 3 / 3 | open-position slots (no pyramiding) + drop `>3`-ticker roundups & noise/clickbait/op-ed headlines pre-LLM |
| `COOLDOWN_MIN` / `SL_COOLDOWN_MIN` | 60 / 240 | 60m post-TP lockout; 4h post-SL lockout |
| `STORY_DEDUPE_H` / `MAX_ENTRIES_PER_SYM_DAY` | 48 / 1 | 48h per-symbol token-overlap story dedupe (`>=0.55`) + max 1 entry per symbol per US trading day |
| `MAX_NOTIONAL_FRAC` / `MAX_NOTIONAL_USD` | 0.96 / 500 | cash-clamped leg sizing (`min(eq×0.96/3, cash×0.96)`, decremented per fill); USD term is a bug guard |
| `ATR_SESSIONS` / `ATR_SL_FRAC` | 14 / 0.35 | volatility measurement: SL = 0.35 × latest 14 completed daily ATR% (`sort=desc`, `adjustment=split`) |
| `TP_MIN`/`TP_MAX` · `SL_MIN`/`SL_MAX` | 1.05–4.5% · 0.7–3.0% | uncapped high-beta volatility clamps enforced in code (v13.1 saturated 58% of trades at 2.0% SL) |
| `TP_SL_RATIO` / `TRAIL_ARM_FRAC` | 1.5 / 0.55 | TP ≥ 1.5×SL; trailing stop arms at 55% of TP (50% SL giveback, +0.15% floor) |
| `MAX_HOLD_H` / `OPEN_SETTLE_MIN` | 6 / 15 | intraday hold time-exit; 15m opening settle (`09:30–09:45 ET` blocks entries & time-exits) |
| `ENTRY_CUTOFF_BEFORE_CLOSE_MIN` / `FLAT_BEFORE_CLOSE_MIN` | 30 / 10 | dynamic cutoffs off `/v2/clock` `next_close` (handles 13:00 ET half-days; falls back to `15:30`/`15:50 ET`) |
| `DAILY_LOSS_PCT` | 8.0 | software backstop breaker; auto-clears at UTC roll |
| `SELL_REG_FEE_RATE` | 0.00003 | SEC+TAF estimate on sells (commission-free venue) |

Sizing: budget/leg = min(equity × 0.98 / MAX_OPEN, cash × 0.98); fractional qty =
budget/ask, min $1 notional. Entry: market order in regular hours, none after
15:30 ET. Exits: **engine-managed** — fractional orders cannot carry server-side
brackets, so the engine polls every 5m and exits at the code-computed
ATR-scaled TP/SL or the 6h time exit; everything is flattened at 15:50 ET.
`--dry-run` runs the full decision path with zero order placement and a paper
equity (`PAPER_EQUITY_USD`).

## What the log looks like

One JSON object per line — `mom_scan` (signal:"news", day movers), `perp_universe`,
`perp_gate_reject`, `perp_jev` (the halogen call: choice, conf, impact, pairs,
headline, rationale, token usage), `perp_no_trade`, `perp_open`, `perp_close`,
`perp_close_detected`, `stocks_exit_signal` / `stocks_exit_deferred`, `news_llm_err`
(fail-closed), `breaker_fire` / `breaker_clear`, `stocks_orphan_adopted`,
`mom_heartbeat`… Every record carries `ts`, `engine:"stocks"`, `strategy:"news"`,
`dry`. The terminal renders this file; you can also replay/calibrate from it.

## Hard-won lessons baked in (details in `../skills/alpaca-trading/`)

- **IEX BBO is a noisy NBBO proxy** — gate execution cost on ask-vs-last deviation
  (≤2.5% ghost guard), not raw bid/ask spread (routinely 2–4% on liquid names while
  the real spread is ~0.01%). Tight IEX spread gates starve the book of legitimate
  candidates.
- **Alpaca timestamps carry nanoseconds** — truncate the fraction to 6 digits before
  `fromisoformat`, else every quote reads stale and the gates reject the whole universe.
- **The news API `start` param is unreliable** — fetch newest pages without it and
  filter `created_at` client-side.
- **LLM JSON breaks in the rationale string — fail closed, never regex-buy** —
  parse direct JSON or outermost balanced `{...}` only; v13.1's regex fallback
  once executed a live buy on a banned midday roundup with an empty rationale.
  v14.0 fails closed to `no_trade` on any malformed JSON.
- **Broad-tape regime matters for long-only news momentum** — v13.1 had zero
  index awareness and fired 6 longs into a −3% Fed-hike sell-off on 2026-12-10
  (−$2.50 in one afternoon). v14.0 gates entries on SPY/QQQ day change and
  passes market regime into the prompt.
- **Fractional orders can't carry server brackets** — 5-minute polling caused
  +0.37% average SL overshoot (up to +1.42%). v14.0 pairs the 5m `cycle` timer
  with a file-locked 60s `manage` exit-only timer (zero API calls when flat).
- **No demonstrated edge yet** — raw news has no blind edge (measured); the LLM
  catalyst filter is the hypothesis. Launch with a pre-registered kill-gate, not a
  fake backtest number.