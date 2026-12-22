---
name: alpaca-trading
description: "Use for Alpaca trading: stocks engine, news decisions, API."
version: 1.0.0
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [trading, alpaca, stocks, news, api, venue-migration]
---

# Alpaca Trading (US stocks; crypto API available)

Venue of the ObekT live trading platform after the OKX→Alpaca migration
(operator directive: real stocks, decisions from stock news, crypto value
moved over as buying power — NO crypto trading). Live engine:
`engine/alpaca_stocks.py` (v14.0-regimegate) in this repo, run on the VPS by a
systemd timer (`obekt-stocks.timer`) every 5m plus a 60s exit-only timer
(`obekt-stocks-manage.timer`, file-locked, 0 API calls when flat). Public deck trader.obekt.com reads its
telemetry; signed transparency chain continues across the venue change.
The OKX era is archived in `*_okx_retired` files — the okx-trading skill covers
the retired venue.

Algorithm history: v11.0-news (11-19, catalyst-only, 48h holds) → v12.0-intraday
(11-20, operator directive "multiple trades a day, flat by the close") →
v13.0-volbrackets (11-25, kill-gate replacement: v12 closed 34 trades at net
−$0.09; fixed LLM-set 0.8% stops sat inside the noise band, 53% stop-outs) →
v13.1-volbrackets (11-27, audit fix release: dynamic `next_close` flat for
half-days, 15m open settle, `sort=desc` split-adjusted ATR, multi-symbol target
fix, 4h post-SL lockout, +3.5% chase cap, broker NBBO exits + trailing stop) →
v14.0-regimegate (12-11, audit replacement: v13.1 closed 40 trades at −$0.24 /
PF 0.98 after a Dec 10 Fed-hike sell-off wiped −$2.50 in one session; adds
SPY/QQQ risk-off gate, +0.5% tape confirmation, strict fail-closed JSON with no
regex fallback, pre-LLM clickbait/roundup/op-ed filter, credit/capex prompt
hardening, 48h cross-cycle story dedupe, 1 entry/sym/day, uncapped 0.7–3.0% ATR
stops + 55% TP trail arm, and a 60s file-locked `manage` exit-only timer).

## When to Use

- Operating or extending the stocks engine, any Alpaca API/data question.
- Moving funds between OKX and Alpaca (stablecoin route below).
- Validating a news/catalyst strategy before going live.

## Account + credentials

- Creds `~/.config/alpaca/credentials.json` `{"key","secret"}` on the machine
  that runs the engine (chmod 600); env override `ALPACA_KEY`/`ALPACA_SECRET`.
  Keys are Trading API keys from app.alpaca.markets. Never commit the file; if
  you copy it between machines, verify the checksum matches end to end.
- Margin account, fractional trading enabled. At small equity (<$2k):
  effectively 1x LONG-ONLY — leverage needs $2k under Alpaca's intraday margin
  framework; shorting needs margin approval. PDT rule was retired by FINRA
  (2026): no day-trade count limit, no $25k minimum.
- Stocks commission-free; sells pay ~0.003% SEC/TAF (estimate it on close).
  Crypto pairs (if ever used): 0.15% maker / 0.25% taker, long-only, 24/7 —
  ~5x the OKX perp round-trip cost, never port a crypto fee model blind.
- Regular hours 09:30–16:00 ET (`GET /v2/clock`). The engine is INTRADAY:
  no entries after 15:30 ET, flat everything 15:50 ET — overnight/weekend gap
  risk is designed out, the book is flat every night.

## Standing operator rules

- Platform stays LIVE. Failed algorithms get REPLACED at a pre-registered
  kill-gate (30 closes OR 14 calendar days, net ≤ 0 → replace), never silently
  stopped; no paper trading for live capital. The gate is enforced on the
  REALIZED net of the version's own closes — v12 and v13.1 were both replaced.
- Intraday turnover is the operator directive: multiple trades a day, flat by
  the close — "not aiming long term stocks with that pocket money".
- Strategy edge is venue-specific. Re-validate on the new venue's data, fees
  and leverage before going live; report honest EV ("no demonstrated edge
  yet" is a valid launch state when the kill-gate is pre-registered).
- Trade with all available funds (all-in sizing across slots), but code owns
  risk: the LLM never sizes positions or overrides a gate.
- A venue/platform migration is DONE only when: (a) the SERVED public UI is
  audited panel-by-panel (old-venue strings, empty states, data-source
  claims, stale retired-book state files) — engine + header checks are not
  enough; (b) the public repo is re-released in the same change (engine,
  deck, skills, README, sample data — the signed-chain anchor auto-push is
  NOT a repo update); (c) the page is live-venue-first: retired history
  lives in ONE collapsed block at the bottom with a one-line final-stats
  summary, never as big mid-page sections. The operator checks the live
  page and the repo, and will call the migration unfinished if either lags.

## Engine architecture (manage/decide split)

News signal (Alpaca News API + Yahoo RSS, free) + SPY/QQQ regime benchmarks →
deterministic pre-gates (`SPY > −1.0%` & `QQQ > −1.25%`, tape confirmation
`+0.5%` to `+3.5%`, noise/clickbait/roundup/PR/rumor filter, 48h per-symbol
story dedupe, 1 entry/sym/day) → self-hosted `NemoChonk-Nano-95B-A7B-Preview` via chat.obekt.com/v1
($0 marginal) returns STRICT TYPED JSON (action/confidence/impact/horizon/rationale
— catalyst classification ONLY; credit/lease-guarantee/capex risks rejected) →
deterministic post-gates → fractional market orders → engine-managed exits:
TP/SL computed BY CODE from the symbol's 14-session ATR (SL = 0.35×ATR% clamped
0.7–3.0, TP = 1.5×SL clamped 1.05–4.5) + trailing protection at 55% TP + 60s
file-locked `manage` exit timer + 6h time exit + dynamic flat-by-close
(fractional orders cannot carry server brackets). Any LLM transport,
malformed-JSON, or schema failure FAILS CLOSED to no_trade (no regex fallback).
Full gate list, LLM contract, telemetry schema and the validation recipe:
`references/news-engine.md`. Endpoint/feed/wallet quirks and the fund-move
procedure: `references/api-and-data.md`.

## Top pitfalls (always-on)

- Market data lives on `data.alpaca.markets`, trading on `api.alpaca.markets`
  — snapshots/bars/news on the trading host return 404.
- Alpaca timestamps carry nanoseconds: truncate the fraction to 6 digits
  before `fromisoformat` (older Python fails → every quote reads stale →
  gates silently reject the whole universe).
- IEX BBO is a noisy NBBO proxy: gate execution cost on ask-vs-last-trade
  deviation (≤2.5% ghost guard), not raw bid/ask spread — mega-cap IEX spreads
  routinely read 2–4% while the real spread is ~0.01%, and Alpaca routes to
  NBBO anyway. A 10% spread disaster-guard is effectively off; tight IEX
  gates starve the book of legitimate candidates.
- Free data plan: long-range historical SIP bars 403; IEX historical works
  for multi-month studies (prices near-identical for drift measurement).
- LLM JSON breaks in the rationale string — fail closed, never regex-buy
  (fixed v14.0): parse direct JSON or outermost balanced `{...}` ONLY and forbid
  double-quote chars inside rationale in the prompt; regex field-parse fallback
  was removed after it executed a live buy on malformed JSON.
- Broad-tape regime, tape confirmation, and fast exit polling (fixed v14.0):
  gate long entries on `SPY > −1.0%` & `QQQ > −1.25%`, require positive tape
  (`day_chg >= +0.5%`), block clickbait/op-ed/PR/rumor headlines pre-LLM, dedupe
  stories over 48h per symbol, cap entries at 1/symbol/day, uncap ATR stops to
  0.7–3.0%, and pair the 5m cycle with a file-locked 60s `manage` exit timer.
- Never let the LLM set exit geometry: v12's model templated tp 1.2 / sl 0.8
  on 32/39 trades (confidence anchored at 0.62 on 30/39). Brackets belong to
  code, scaled to measured per-symbol volatility; ask the model only to
  classify the catalyst, and prompt for calibrated confidence across the full
  range.
- Symbol-keyed position meta + re-entry while held = overwritten exit
  management (v12 bug): never pyramid into a held symbol; clamp the leg
  budget to actual cash and fail-soft entry errors, else an Alpaca 40310000
  (cash spent) kills the cycle before the status write.
- Unit-test the decision contract with a synthetic strong catalyst AND a
  noise item before trusting live cycles — live news may all gate-reject,
  masking a broken LLM path.
- Never hardcode `15:50` / `15:30 ET` close cutoffs (fixed v13.1): US markets
  have 13:00 ET half-days (Black Friday, Christmas Eve, July 3). Always compute
  flat/entry cutoffs dynamically from `/v2/clock` `next_close`.
- `/v2/stocks/bars` defaults to `sort=asc` (fixed v13.1): pass `sort=desc` +
  `adjustment=split` + `end=yesterday 23:59Z`, then sort chronologically before
  True Range calculation so the latest sessions are never dropped.
- Avoid 09:30–09:45 ET entries & time-exits (`OPEN_SETTLE_MIN=15`, fixed v13.1)
  so opening-minute imbalances don't trigger immediate stop-outs or auction-spread
  dumps; keep TP/SL active at 09:30 ET and fire the 18h overnight sweep at 09:45 ET.
- Multi-symbol headlines & failed sells (fixed v13.1): pass the candidate's
  actual `sym` (not `item["symbols"][0]`), drop `>3`-sym roundups pre-LLM, lock
  out stopped-out symbols for 4h (`SL_COOLDOWN_MIN=240`), use broker `/v2/positions`
  `current_price` for exits + trailing stop at 65% TP, and never delete
  `meta[sym]` when a sell order fails (`od is None`).

## Ops anchors

- Keep a staging copy of the engine (source, systemd units, signer, health
  script, staged deck) separate from the live dir so you can compile-gate and
  dry-run before promoting. Dry-run: `PAPER_EQUITY_USD=120 python3
  alpaca_stocks.py cycle --dry-run` — full decision path, zero orders.
- Watchdog: a scheduler runs `engine/stocks_health.py` on the VPS and alerts on
  the JSON it prints; health = timer active + log/status freshness + STOP files
  + equity sanity + err-rate.
- Transparency signer `engine/verify_snapshot.py` (daily timer) reads Alpaca
  equity/positions + log counts; chain key/seq unchanged across venues.
