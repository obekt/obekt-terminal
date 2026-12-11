# `terminal/` — the read-only observation deck

A modern dark-slate quant dashboard over the engine's live telemetry. Pure HTML/CSS/JS —
**no framework, no build step, no CDN**. A generator turns the engine's JSONL
log into a static `data.js`; the page renders it across four tabs and re-polls every 10 seconds.

**Venue:** the live book is **Alpaca US stocks** (news-driven, long-only) since
2026-11-19. The deck is **stocks-first** (`Overview`, `Analytics`, `Engine & Logs`);
the retired OKX crypto books (X-Perps + spot EUR) and their sentiment feeds live
in the dedicated **`History` tab**, with their final losing records intact.

**It is observation-only by construction.** The UI serves static telemetry only —
it holds no broker keys and exposes no order controls. You cannot place an order
from this page. That's deliberate — it's a window into a machine that runs itself.

## Preview it in 30 seconds (no keys, no engine)

Ships with **real frozen telemetry** from our live run so you can see exactly
what it looks like before wiring anything up:

```bash
cd terminal
cp sample_data/data.js data.js
cp sample_data/data.json data.json
cp -r sample_data/dossiers dossiers
cp sample_data/og.png og.png
python3 -m http.server 8770
# → http://localhost:8770
```

Every panel and chart works off that sample data. The live stocks book has no
closed trades yet, so the ledger shows its honest empty state (each row will link
to a decision replay once the first fill lands). The replay viewer is wired and
the 500+ retired OKX dossiers are retained in `sample_data/dossiers/`.

## Run it against the live engine

```bash
cd terminal
# OKX_TERMINAL_BASE is a HISTORICAL env name (kept for compatibility); it now
# points at the Alpaca engine's dir — the one holding perp_log.jsonl + state.
export OKX_TERMINAL_BASE=/path/to/engine
python3 serve.py --port 8770                          # rebuilds data.js every 45s, serves the page
```

`serve.py` regenerates from the live log in the background and serves the static
files. Point it at your engine's workspace and it just works. The engine must be
running (see `../engine`) for the numbers to move.

### Optional: desk commentary + per-trade post-mortems (a local LLM)

The generator can ask an **OpenAI-compatible** chat endpoint to write the desk
note and one-line trade debriefs. This is **optional** — without it the terminal
still shows all telemetry, just with fallback commentary. Use a **local** model
(LM Studio, llama.cpp, vLLM, Ollama's OpenAI shim) or any cheap hosted endpoint:

```bash
export TERMINAL_LLM_URL="http://localhost:1234/v1/chat/completions"  # LM Studio default
export TERMINAL_LLM_MODEL="qwen3-flash"                              # any small instruct model
export TERMINAL_LLM_API_KEY="***"                               # local servers ignore it
export TERMINAL_LLM_KEY_ENV="TERMINAL_LLM_API_KEY"                 # which env var holds the key
```

It's hash-cached and rate-limited (desk note ≥5 min; debriefs capped per build),
so a local model costs nothing but compute. We run a Qwen-3-class flash model on
a self-hosted relay — the point is the *decision* model is separate and typed;
this LLM only ever **explains** facts already in the engine state.

## What's on screen

Organized into four hash-routed tabs (`#overview`, `#analytics`, `#engine`, `#history`) under a compact sticky header with open-position status, cycle countdown, `/verify` link, and GitHub link:

**1. Overview (default live view):**
- **Hero strip** — live equity (USD), stocks return % (trades & base), win rate & profit factor, open position/slots, today's P&L & cycle count.
- **Lifetime signed-ledger banner** — honest all-time equity trajectory across venue changes, linking to `History` and `/verify`.
- **Cumulative realized P&L curve** — SVG area/line chart with peak/trough and live return.
- **Open positions & latest model call** — active slots (or honest flat status), plus the latest halogen vote, confidence bar, impact, headline, and rationale.
- **AI desk note** — the local LLM's concise read of the tape + live session activity strip.
- **Closed trade ledger** — **click any row → full decision replay modal**.

**2. Analytics:**
- **Exit breakdown · Daily net P&L (USD) · P&L by symbol · P&L by entry hour (UTC).**
- **Decision scatter** (stocks axes: confidence × day-move) **· Decision economics · Model stack & cost optimization.**

**3. Engine & Logs:**
- **Active risk gates** — all 13 `v14.0-regimegate` deterministic checks (news freshness, market hours/settle, SPY/QQQ broad-tape regime, tape confirmation, noise filter/48h dedupe, conf/impact, slots, ATR brackets, 60s exit poll, breaker, cooldowns, dynamic intraday close) parsed live from engine source.
- **Selectivity funnel** — universe scans → fresh-headline candidates → model evaluations → buy picks → positions opened.
- **News catalysts** (`stocks_news.json`) **· Recent model calls · Scanned universe (60 stocks) · Raw event tape · Pipeline architecture.**

**4. History (retired books):**
- Frozen OKX X-Perp final record (426 closes, 40.8% WR, −$26.68 net), Spot EUR record (132 trades, −€21.03), retired ledgers/replays, and frozen crypto sentiment feeds — all clearly labelled historical, never narrated as current.

### The decision-replay dossier (the click-any-trade view)

Each closed trade has an immutable `dossiers/<tid>.json` rendering:
0. **candlestick chart** (keyless Yahoo Finance 5m OHLC) with ▲entry / ▼exit + cyan TP / red SL lines
1. the model vote (stocks: confidence + impact + rationale; retired OKX: probabilities + margin/noul)
2. the exact market state the model was shown (stocks: the headline + price context; retired: candidate pairs, funding, prompt size)
3. the news catalyst that was in the prompt (stocks: the headline IS the signal)
4. the pre-entry gauntlet it survived + its bracket
5. the full lifecycle timeline (entry → exit signals → exit)
6. the ledger outcome + an LLM post-mortem + a verbatim excerpt of the strategy prompt

## Files

| file | role |
|---|---|
| `index.html` `style.css` `app.js` `verify.html` | the 4-tab dark-slate UI + `/verify` ledger verifier (no deps) |
| `generate.py` | engine log + keyless Yahoo Finance market data (+ optional LLM) → `data.js` / `data.json` / `dossiers/` / `og.png`. **Read-only over the engine; never signs requests, never reads broker keys.** |
| `serve.py` | static server + 45s rebuild loop; injects absolute OG urls when `PUBLIC_BASE` is set; tiered cache headers |
| `make_og.py` | renders the 1200×630 Open Graph share card (Pillow) so shared links preview live numbers |
| `deploy.sh` | one-shot build + rsync a clean static bundle to a web root or `user@host:path` |
| `sync-telemetry.sh` | optional whitelist rsync bridge: engine host → deck host (stocks-era `perp_*` files + retired spot history) |
| `refresh-sample.sh` | gated `sample_data/` refresh (fetch → secret-scan → schema-check → swap) |
| `sample_data/` | frozen real telemetry for zero-credential preview |

## Environment variables

| var | default | purpose |
|---|---|---|
| `OKX_TERMINAL_BASE` | `~/.hermes/workspace/okx` | **historical name** — engine telemetry dir to read (the Alpaca engine's dir, holding `perp_log.jsonl`) |
| `TERMINAL_STATE_DIR` | *(the code dir)* | where generated artifacts land (`dossiers/`, `data.js`, `og.png`, caches). Point at a persistent path/volume so a restart doesn't re-spend LLM calls |
| `TERMINAL_LLM_URL` | `http://localhost:1234/v1/chat/completions` | desk-commentary endpoint (any OpenAI-compatible) |
| `TERMINAL_LLM_MODEL` | `qwen3-flash` | model name at that endpoint |
| `TERMINAL_LLM_KEY_ENV` | `TERMINAL_LLM_API_KEY` | which env var holds the key (blank ⇒ local, no key) |
| `TERMINAL_CONTACT_LINE` | Obekt footer | the contact strip in the page footer |
| `PUBLIC_BASE` | *(unset)* | absolute base for og:image/og:url when hosting publicly |

## Host it publicly

The deployed site is 100% static — `data.js` + `dossiers/` + `og.png`. Build and
ship it anywhere:

```bash
PUBLIC_BASE=https://terminal.yourdomain.com ./deploy.sh user@host:/var/www/terminal
```

…then cron that on the box with the engine log:

```cron
*/2 * * * * cd /path/to/terminal && PUBLIC_BASE=https://terminal.yourdomain.com ./deploy.sh user@host:/var/www/terminal >> deploy.log 2>&1
```

No secrets leave the machine that has the log — `data.js` is public telemetry
only. Set `PUBLIC_BASE` so link previews on X/Telegram/etc. resolve the OG image.

## Safety

`generate.py` **never writes to the engine workspace, never signs broker
requests, and never reads `credentials.json`.** Its inputs are the JSONL/JSON
state files, keyless public market endpoints (Yahoo Finance), and (optionally) the
LLM relay. Its only writes are inside `terminal/` (`data.js`, `og.png`,
`dossiers/`, caches).