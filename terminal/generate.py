#!/usr/bin/env python3
"""
OBEKT TERMINAL — data generator.

VENUE CHANGE 2026-11-19 (operator directive): the live book moved from OKX EEA
crypto X-Perps to ALPACA US STOCKS (engine alpaca_stocks.py, v11.0-news,
news-driven halogen decisions + deterministic code gates, LONG-ONLY). The OKX
era (spot EUR book 09-28→10-15, X-Perp book 10-15→11-19) is RETIRED history.

Reads the LIVE engine telemetry dir (OKX_TERMINAL_BASE env — historical name,
now the Alpaca engine's directory):
  perp_log.jsonl / perp_positions.json / perp_status.json / perp_risk_state.json
  (the stocks engine REUSES the perp filenames + event vocabulary on purpose)
  stocks_news.json (fresh headlines, written by the engine each scan)
+ the retired books' frozen logs (okx_jev_log.jsonl, universe.json)
+ keyless Yahoo Finance public quotes/candles for the stock marquee
+ a local/hosted LLM (OpenAI-compatible) for desk commentary, cached

Writes site/data.json and site/data.js (window.TT_DATA = ...).
Read-only: never touches the trading system, no orders, no credentials.

Usage:  python3 generate.py        (one-shot build)
        served continuously by serve.py
"""
import json
import os
import re
import sys
import time
import hashlib
import urllib.request
import urllib.parse
from datetime import datetime, timedelta, timezone

# Engine telemetry dir. OKX_TERMINAL_BASE is a HISTORICAL env name (the compose
# file sets it); since the 2026-11-19 venue change it points at the Alpaca
# stocks engine's directory. The stocks engine reuses the perp_* filenames.
BASE = os.path.expanduser(os.environ.get("OKX_TERMINAL_BASE", "~/.hermes/workspace/okx"))
SITE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE, "okx_jev_log.jsonl")

# The LIVE engine source file — single source of truth for the version string
# and every parsed gate constant. Never hardcode what this file declares.
LIVE_ENGINE = "alpaca_stocks.py"

# Desk-commentary LLM: ANY OpenAI-compatible chat-completions endpoint works —
# a local model (llama.cpp / LM Studio / vLLM), or a cheap hosted relay.
LLM_URL = os.environ.get("TERMINAL_LLM_URL", "http://localhost:1234/v1/chat/completions")
LLM_MODEL = os.environ.get("TERMINAL_LLM_MODEL", "NemoChonk-Nano-95B-A7B-Preview")
LLM_KEY_ENV = os.environ.get("TERMINAL_LLM_KEY_ENV", "TERMINAL_LLM_API_KEY")
COMMENTARY_MIN_INTERVAL_S = 300      # never call LLM more often than this
COMMENTARY_MAX_AGE_S = 900           # force refresh if inputs changed and this old
# STATE_DIR holds the expensive-to-rebuild artifacts (LLM debrief dossiers, the
# commentary cache, the ticker cache). Point it at a persistent volume so a
# container restart does not re-spend those LLM calls. Defaults to SITE.
STATE_DIR = os.path.expanduser(os.environ.get("TERMINAL_STATE_DIR", SITE))
os.makedirs(STATE_DIR, exist_ok=True)
COMMENTARY_CACHE = os.path.join(STATE_DIR, "commentary_cache.json")
TICKER_CACHE = os.path.join(STATE_DIR, "ticker_cache.json")

# Stock marquee (keyless Yahoo Finance). Was OKX EUR crypto pairs until the
# 2026-11-19 venue change; the live book now trades US equities, so the ticker
# tape shows broad-market benchmarks + the megacaps the news engine watches.
MARQUEE_INSTS = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "TSLA",
                 "AMZN", "GOOGL", "META", "AMD"]

CONTACT_LINE = os.environ.get(
    "TERMINAL_CONTACT_LINE",
    "OBEKT AUTONOMOUS TRADING PLATFORM  //  BUILT BY OBEKT AI WORKS -> https://obekt.com")

def _choice_base(choice):
    """Base symbol from a Jev choice token. Spot emits buy_<base>; the two-way
    perp book emits long_<base> / short_<base>. Accepting only buy_ silently
    empties every panel that resolves the chosen instrument."""
    m = re.match(r"(?:buy|long|short)_(.+)", str(choice or ""))
    return m.group(1) if m else None


def _choice_side(choice):
    s = str(choice or "")
    if s.startswith("short_"):
        return "short"
    if s.startswith("long_"):
        return "long"
    return "long" if s.startswith("buy_") else None


def _p_directional(probs, base):
    """The model's probability for TAKING the directional trade on `base`.
    Spot has one entry key (buy_<base>); the perp book has two (long_/short_) and
    the engine picks the better side — mirror that choice so the deck shows the
    number that actually drove the decision, not an arbitrary one."""
    if not base:
        return None
    pl, psh = probs.get("long_%s" % base), probs.get("short_%s" % base)
    pb = probs.get("buy_%s" % base)
    cands = [v for v in (pb, pl, psh) if v is not None]
    return max(cands) if cands else None


def _live_params():
    """Every number the ARCHITECTURE panel quotes, parsed from the LIVE engine's
    source (alpaca_stocks.py since the 2026-11-19 venue change). This panel was
    the single worst offender for drift under OKX: it hardcoded values from a
    retired engine while the live book ran different ones. Parse, never
    transcribe. Defaults below mirror the stocks engine's declared constants
    and are used ONLY if the source file is unreadable."""
    fname = LIVE_ENGINE
    defaults = {"CONF_FLOOR": 0.55, "MAX_OPEN": 3, "MAX_NOTIONAL_FRAC": 0.96,
                "MAX_NOTIONAL_USD": 500.0, "MAX_SPREAD_PCT": 10.0,
                "ASK_VS_LAST_PCT": 2.5, "QUOTE_STALE_S": 90,
                "SPY_FLOOR_PCT": -1.0, "QQQ_FLOOR_PCT": -1.25,
                "MIN_DAY_CHG_PCT": 0.5,
                "CHASE_CAP_PCT": 3.5, "KNIFE_FLOOR_PCT": -9.0,
                "DEEP_DIP_PCT": -4.0, "DEEP_DIP_CONF": 0.70,
                "ATR_SESSIONS": 14, "ATR_SL_FRAC": 0.35, "ATR_FALLBACK_SL": 1.4,
                "TP_MIN": 1.05, "TP_MAX": 4.5, "SL_MIN": 0.7, "SL_MAX": 3.0,
                "TP_SL_RATIO": 1.5, "TRAIL_ARM_FRAC": 0.55,
                "MAX_HOLD_H": 6.0, "DAILY_LOSS_PCT": 8.0,
                "NEWS_WINDOW_MIN": 90, "MAX_LLM_CALLS": 8, "COOLDOWN_MIN": 60,
                "SL_COOLDOWN_MIN": 240, "STORY_DEDUPE_H": 48,
                "MAX_ENTRIES_PER_SYM_DAY": 1, "OPEN_SETTLE_MIN": 15,
                "SELL_REG_FEE_RATE": 0.00003, "HEARTBEAT_S": 1800}
    try:
        src = open(os.path.join(BASE, fname)).read(65536)
    except Exception:
        return dict(defaults, source=fname, has_prompt_budget=False)
    out = dict(defaults)
    for name, dflt in defaults.items():
        # allow a leading minus (KNIFE_FLOOR_PCT is negative)
        m = re.search(r'^%s\s*=\s*"?(-?[0-9_.]+)"?' % name, src, re.M)
        if not m:
            continue
        raw = m.group(1).replace("_", "")
        try:
            out[name] = float(raw) if "." in raw else int(raw)
        except ValueError:
            out[name] = raw
    # tuple assignments (TP_MIN, TP_MAX = 1.0, 5.0) don't match the per-name
    # regex above — parse them explicitly.
    for a, b in (("TP_MIN", "TP_MAX"), ("SL_MIN", "SL_MAX")):
        m = re.search(r'^%s,\s*%s\s*=\s*([0-9.]+),\s*([0-9.]+)' % (a, b), src, re.M)
        if m:
            out[a], out[b] = float(m.group(1)), float(m.group(2))
    # intraday clock tuples (ENTRY_CUTOFF_ET / FLAT_TIME_ET) -> "HH:MM"
    for name in ("ENTRY_CUTOFF_ET", "FLAT_TIME_ET"):
        m = re.search(r'^%s\s*=\s*\((\d+),\s*(\d+)\)' % name, src, re.M)
        if m:
            out[name] = "%02d:%02d" % (int(m.group(1)), int(m.group(2)))
    out["source"] = fname
    # Prompt-budget machinery: the stocks prompt is ONE headline + summary +
    # price context, so there is no trim loop. Report presence explicitly.
    for pname in ("MAX_STATE_CHARS", "MAX_JEV_INPUT_TOKENS", "CHARS_PER_TOKEN"):
        m = re.search(r'^%s\s*=\s*([0-9_.]+)' % pname, src, re.M)
        try:
            out[pname] = float(m.group(1).replace("_", "")) if m else None
        except Exception:
            out[pname] = None
    out["has_prompt_budget"] = out.get("MAX_STATE_CHARS") is not None
    return out


def _stocks_universe():
    """The fixed US-stock universe, parsed from the LIVE engine source (single
    source of truth — the engine's UNIVERSE list is what it actually scans)."""
    try:
        src = open(os.path.join(BASE, LIVE_ENGINE)).read(65536)
        m = re.search(r'^UNIVERSE\s*=\s*(\[[^\]]+\])', src, re.M | re.S)
        if m:
            import ast
            val = ast.literal_eval(m.group(1))
            if isinstance(val, list) and all(isinstance(x, str) for x in val):
                return val
    except Exception:
        pass
    return []


def _live_llm_model():
    """Decision model parsed from the LIVE engine source (single source of truth)."""
    try:
        src = open(os.path.join(BASE, LIVE_ENGINE)).read(65536)
        m = re.search(r'^LLM_MODEL\s*=\s*os\.environ\.get\([^,]+,\s*["\']([^"\']+)["\']\)', src, re.M)
        if m:
            return m.group(1)
        m = re.search(r'^LLM_MODEL\s*=\s*["\']([^"\']+)["\']', src, re.M)
        if m:
            return m.group(1)
    except Exception:
        pass
    return LLM_MODEL


def _engine_bars(fname="okx_jev.py"):
    """Parse gate thresholds from a specific engine's source so the deck's
    DECISION GATES panel can never drift from what that engine enforces.

    MUST be called with the engine whose decisions are actually being displayed:
    the spot and perp books run DIFFERENT bars (spot CONF_FLOOR 0.50 vs perp
    burn-in 0.40), so scoring one book's call against the other's thresholds
    would show a contradiction — the exact drift this function exists to prevent.
    """
    defaults = (0.30, 0.50, 0.50, 0.45)  # MARGIN_BAR, CONF_BAR, CONF_FLOOR, NOUL_BAR
    names = ("MARGIN_BAR", "CONF_BAR", "CONF_FLOOR", "NOUL_BAR")
    try:
        src = open(os.path.join(BASE, fname)).read(32768)
    except Exception:
        return defaults
    def _num(name):
        m = re.search(r'^%s\s*=\s*([0-9.]+)' % name, src, re.M)
        return float(m.group(1)) if m else None
    vals = [_num(n) for n in names]
    return tuple(vals) if all(v is not None for v in vals) else defaults


def _live_risk():
    """Risk-state summary for the LIVE (stocks) book. v13 intraday: per-symbol
    re-entry COOLDOWN after an exit (news_state.json 'exits', longer after SL),
    <=6h time exit, dynamic close cutoffs (15:30/15:50 ET fallback), -8% daily breaker.
    Windows/limits parsed from the engine source, never hardcoded."""
    p = _live_params()
    exits = (_load_json(os.path.join(BASE, "news_state.json"), {}) or {}).get("exits") or {}
    cd_s = float(p.get("COOLDOWN_MIN") or 45) * 60
    sl_cd_s = float(p.get("SL_COOLDOWN_MIN") or p.get("COOLDOWN_MIN") or 45) * 60
    locked = {}
    for k, v in exits.items():
        # engine writes {"ts": <epoch>, "sl": bool} (new) or a plain epoch (old)
        is_sl = bool(v.get("sl")) if isinstance(v, dict) else False
        ts = v.get("ts") if isinstance(v, dict) else v
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            continue
        lim_s = sl_cd_s if is_sl else cd_s
        if time.time() - ts < lim_s:
            locked[k] = ts
    return {"loss_min": None, "win_min": None, "exits": {},
            "cooldown_min": p.get("COOLDOWN_MIN"),
            "sl_cooldown_min": p.get("SL_COOLDOWN_MIN"),
            "reentry_locked": sorted(locked.keys()),
            "entry_cutoff_et": p.get("ENTRY_CUTOFF_ET"),
            "flat_by_close_et": p.get("FLAT_TIME_ET"),
            "max_hold_h": p.get("MAX_HOLD_H"),
            "daily_loss_pct": p.get("DAILY_LOSS_PCT")}


def _perp_engine_version():
    """ENGINE_VERSION from the LIVE engine source (alpaca_stocks.py) — single
    source of truth, so the panel's version can never drift from the engine
    actually running. Function name is historical (the live book's telemetry
    files are still named perp_*)."""
    return _src_version(LIVE_ENGINE)


# 2026-10-15: the operator consolidated the account into the two-way book. The
# spot EUR engine's timer is disabled and its EUR was converted to USDC, so the
# spot book no longer trades. ONE flag drives every "retired" label and the
# version string so the deck can't contradict itself; flip it back to False if
# the spot timer is ever re-enabled.
SPOT_BOOK_RETIRED = True

# Baked historical fallbacks for the retired engines' final versions — used
# ONLY when their source files are no longer present (e.g. archived after the
# venue cutover). When the sources exist, versions are parsed from them.
OKX_PERP_FINAL_VERSION = "v10.0-fade"   # okx_perp.py at retirement (2026-11-19)
SPOT_FINAL_VERSION = "v3.10"            # okx_jev.py at retirement (2026-10-15)


def _src_version(fname):
    """Read ENGINE_VERSION out of an engine source file. Parsed, never hardcoded."""
    try:
        src = open(os.path.join(BASE, fname)).read(16384)
        m = re.search(r'ENGINE_VERSION\s*=\s*["\']([^"\']+)["\']', src)
        return m.group(1) if m else None
    except Exception:
        return None


def _engine_versions():
    return {"spot": _src_version("okx_jev.py"),
            "perp": _src_version("okx_perp.py"),
            "stocks": _src_version(LIVE_ENGINE)}


_VERSIONS_CACHE = {"ts": 0.0, "val": None}


def _versions():
    """Versions read fresh per build (30s cache). This used to be a module-level
    constant: serve.py keeps this module imported across its 45s rebuilds, so the
    header version froze at whatever the engine source said when the CONTAINER
    STARTED (observed 10-22: header v4.8-perp while the engine ran v4.9.3-perp and
    the build-time perp.engine field was correct — the deck contradicted itself)."""
    now = time.time()
    if _VERSIONS_CACHE["val"] is None or now - _VERSIONS_CACHE["ts"] > 30:
        _VERSIONS_CACHE["val"] = _engine_versions()
        _VERSIONS_CACHE["ts"] = now
    return _VERSIONS_CACHE["val"]


def _engine_version():
    """Combined version line. Read from source = single source of truth; never
    hardcode (it drifts). Since the 2026-11-19 venue change the LIVE engine is
    alpaca_stocks.py; both OKX books are retired history and labelled as such."""
    v = _versions()
    stocks, perp, spot = v.get("stocks"), v.get("perp"), v.get("spot")
    if stocks:
        # retired labels survive the engine sources being archived (baked
        # historical fallbacks; parsed values win when present)
        perp = perp or OKX_PERP_FINAL_VERSION
        spot = spot or SPOT_FINAL_VERSION
        retired = " · ".join(x for x in (
            ("X-PERPS %s (retired)" % perp) if perp else None,
            ("SPOT %s (retired)" % spot) if spot else None) if x)
        return "STOCKS %s (LIVE)%s" % (stocks, (" · " + retired) if retired else "")
    # fallback only if the stocks engine source is unreadable
    if perp and spot:
        if SPOT_BOOK_RETIRED:
            return "X-PERPS %s (LIVE) · SPOT %s (retired)" % (perp, spot)
        return "SPOT %s + PERP %s" % (spot, perp)
    return perp or spot or "unknown"


def _engine_header():
    """One compact line for the sticky header — names ONLY the live engine.

    History: composing version + venue + mode here once produced 179 chars /
    1256px and wrapped into four rows; showing a retired engine's version next
    to the live one read as if two engines were current. So the header stays
    short: live version · venue · mode. The retired versions live in
    engine.spot_book / engine.okx_book and their record panels.
    """
    v = _versions()
    live = v.get("stocks") or v.get("perp") or v.get("spot") or "unknown"
    if v.get("stocks"):
        return "%s · ALPACA US STOCKS · LIVE · LONG-ONLY" % live
    mode = "LIVE · TWO-WAY" if SPOT_BOOK_RETIRED else "LIVE · TWO-WAY + SPOT"
    return "%s · OKX EUROPE (EEA) X-PERPS · %s" % (live, mode)

# Launch bankroll (09-28) — the anchor for the all-time realized return %.
# Realized trading P&L is expressed against THIS, not against a moving equity
# base, so the number stays honest as capital is reallocated (e.g. EUR->USDC
# for the perp book is a transfer, not a loss).
LAUNCH_EUR = 147.77

# ---------------------------------------------------------------------------
# CAPITAL BASES — one per book. Realized return % is anchored to money actually
# PUT IN, never to a moving equity value (injections are capital, not P&L).
# ---------------------------------------------------------------------------

# LIVE book: Alpaca US stocks. The OKX account value was moved to Alpaca at the
# 2026-11-19 venue cutover (operator directive).
# TODO-CUTOVER: parent fills real ts + USD amount — replace the placeholder
# tuple below with ("2026-11-19T..:..:..+00:00", <USD actually funded into
# Alpaca>) at cutover. Until then the live book's capital base is 0 and its
# all-time return % renders as None (honest: base not yet confirmed).
STOCKS_CAPITAL_EVENTS = (
    ("2026-11-19T18:47:32+00:00", 123.53),
)
STOCKS_CAPITAL_USD = round(sum(a for _, a in STOCKS_CAPITAL_EVENTS), 4)


def _stocks_capital_at(iso_ts):
    """USD put into the LIVE stocks book as of iso_ts."""
    if not iso_ts:
        return STOCKS_CAPITAL_USD
    base = 0.0
    for ts, amt in STOCKS_CAPITAL_EVENTS:
        if ts <= iso_ts:
            base += amt
        else:
            break
    return base or STOCKS_CAPITAL_USD


# RETIRED book: OKX X-Perps (frozen history — kept for the retired record only;
# the live book no longer uses these). Like LAUNCH_EUR, this anchored the perp
# book's all-time return % to money actually PUT IN.
#   07:22 book funded   22.4017 USDC (bought with ~EUR 20)
#   12:06 consolidation +111.7876 USDC (EUR 99.73 converted at 0.89211, the
#         operator-directed move of the spot bankroll into the two-way book)
OKX_CAPITAL_EVENTS = (
    ("2026-10-15T07:22:07+00:00", 22.4017),
    ("2026-10-15T12:06:30+00:00", 111.7876),
)
OKX_CAPITAL_USD = round(sum(a for _, a in OKX_CAPITAL_EVENTS), 4)


def _okx_capital_at(iso_ts):
    """USDC put into the RETIRED OKX perp book as of iso_ts (history only)."""
    if not iso_ts:
        return OKX_CAPITAL_USD
    base = 0.0
    for ts, amt in OKX_CAPITAL_EVENTS:
        if ts <= iso_ts:
            base += amt
        else:
            break
    return base or OKX_CAPITAL_USD


# ---------------------------------------------------------------------------
# RETIRED OKX X-PERPS — FINAL RECORD (baked static summary).
# Computed 2026-11-19 from the full OKX-era engine log (perp_log.jsonl)
# (13,443 events, 2026-10-15T07:22Z → 2026-11-19T17:01Z) BEFORE the venue
# cutover, so the deck keeps the honest final numbers even though the live
# log file now carries Alpaca telemetry. Method: every perp_close +
# perp_close_detected with dry != true (426 closes; 108 managed + 318
# server-side), each paired to its perp_open for the notional when the close
# event itself lacks notional_usd (258 of 426 do).
#   gross      = sum(upc/100 * notional_usd)               =  -4.6855 USD
#   close fees = sum(abs(realized_fee)) over closes        =  11.9053 USD
#   entry fees = sum(abs(realized_fee)) over paired opens  =  10.0890 USD
#   net_approx = gross - close fees (task formula)         = -16.5908 USD
#   net        = gross - close fees - entry fees (ledger)  = -26.6798 USD
# Win rate from upc > 0: 174 wins / 426 = 40.8%.
# The OKX history files themselves are NOT deleted — they stay in the engine
# dir / its archive; this block is the deck's frozen summary of them.
# ---------------------------------------------------------------------------
OKX_RETIRED_RECORD = {
    "label": "RETIRED 2026-11-19 — venue moved to Alpaca US stocks (operator directive)",
    "status": "RETIRED 2026-11-19",
    "venue": "OKX EUROPE (EEA) · X-PERPS (MiFID, USD-settled, two-way)",
    "engine_version_final": "v10.0-fade",
    "first_ts": "2026-10-15T07:22:07.067123+00:00",
    "last_ts": "2026-11-19T17:01:00.266330+00:00",
    "first_close_ts": "2026-10-15T09:11:17.075074+00:00",
    "last_close_ts": "2026-11-19T05:57:42.366000+00:00",
    "trades_closed": 426,
    "managed_closes": 108,
    "server_side_closes": 318,
    "wins": 174,
    "losses": 252,
    "win_rate_pct": 40.8,
    "longs": 172,
    "shorts": 254,
    "gross_usd": -4.69,
    "fees_close_usd": 11.91,
    "fees_entry_usd": 10.09,
    "fees_all_usd": 21.99,
    # task-formula approximation (close-side fees only) and the full ledger net
    "net_usd_approx": -16.59,
    "net_usd": -26.68,
    "capital_usd": OKX_CAPITAL_USD,
    "net_pct_approx": round(100 * -16.5908 / OKX_CAPITAL_USD, 2),
    "net_pct": round(100 * -26.6798 / OKX_CAPITAL_USD, 2),
    "long_net_usd": -36.27,
    "short_net_usd": 9.59,
    "best_trade": {"inst": "IRYS-USD_UM_XPERP-310530", "upc": 24.65},
    "worst_trade": {"inst": "CL-USD_UM_XPERP-310509", "upc": -8.39},
    "why": ("Operator directive 2026-11-19: trade real US stocks on Alpaca, "
            "deciding on fresh stock-news headlines. The OKX account value was "
            "moved to Alpaca; the X-Perp engine's timer is disabled and its "
            "kill switch set. Engine code and full history retained."),
    "note": ("Net figures are realized, net of fees. 'approx' counts close-side "
             "fees only (the published approximation); 'net' also counts entry "
             "fees and is the honest ledger number. No demonstrated edge "
             "survived the OKX era: the v9 Jev scalp and the v10 fade book both "
             "finished negative at their kill-gates."),
}


ENGINE = {
    "version": _engine_version(),
    # Compact one-liner for the sticky header — see _engine_header() for why the
    # header must not compose version + venue + mode itself.
    "header": _engine_header(),
    # 2026-11-19: VENUE CHANGE (operator directive). The live book is now Alpaca
    # US stocks — long-only, news-driven. Both OKX books (spot EUR, X-Perps) are
    # retired history; their code and records stay on the deck.
    "venue": "ALPACA · US STOCKS",
    "cycle_s": 300,
    "quote": "USD",
    "decision_model_name": _live_llm_model(),
    "decision_model": _live_llm_model() + " — typed JSON news decisions (deterministic code gates own risk)",
    "desk_model": LLM_MODEL,
    "mode": "LIVE CAPITAL — FULLY AUTONOMOUS — LONG-ONLY (NEWS-DRIVEN)",
    "okx_book": {
        "status": OKX_RETIRED_RECORD["status"],
        # Parsed from the retired engine's source when it is still present;
        # the baked final version is the fallback (history must survive the
        # engine dir being archived).
        "version": _versions()["perp"] or OKX_RETIRED_RECORD["engine_version_final"],
        "why": OKX_RETIRED_RECORD["why"],
        "record": OKX_RETIRED_RECORD,
    },
    "spot_book": {
        "status": "RETIRED 2026-10-15" if SPOT_BOOK_RETIRED else "ACTIVE",
        # Parsed from source so the retired record still names the engine that
        # produced it. This is where the spot version lives now that the header
        # names only the LIVE engine — removing it from the header must not mean
        # losing it from the deck.
        "version": _versions()["spot"] or SPOT_FINAL_VERSION,
        "why": ("Capital consolidated into the X-Perp book at operator direction. The spot "
                "EUR book was long-only (no way to profit from a decline) and carried ~0.25% "
                "round-trip fees vs the perp book's ~0.07%. Engine code and full history "
                "retained; its systemd timer is disabled, so it no longer trades. The X-Perp "
                "book itself retired 2026-11-19 when the venue moved to Alpaca US stocks."),
        "trades_closed": None,      # filled from the log by build() — never hardcode,
        "net_eur": None,            # it drifts the moment the engine trades again
        "net_pct": None,
        "profit_factor": None,
    },
}


def _now():
    return datetime.now(timezone.utc)


def fmt_pct(v, dflt):
    """Format a parsed engine constant for prose; fall back to the declared
    default if the source parse failed. Keeps commentary text single-sourced."""
    try:
        return "%g" % float(v)
    except (TypeError, ValueError):
        return "%g" % float(dflt)


def _load_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def read_log():
    """The RETIRED spot book's frozen event stream. After the venue cutover the
    OKX files may be archived under *_okx_retired names (the stocks engine's
    docstring declares that pattern), so fall back to the archived name if the
    original is gone. Never reads the live stocks log — that is read_perp_log."""
    events = []
    for name in ("okx_jev_log.jsonl", "okx_jev_log_okx_retired.jsonl"):
        try:
            with open(os.path.join(BASE, name), errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except Exception:
                        pass
        except FileNotFoundError:
            continue
        if events:
            break
    return events


def parse_ts(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def read_perp_log():
    """The LIVE book's raw event stream (perp_log.jsonl)."""
    events = []
    try:
        with open(os.path.join(BASE, "perp_log.jsonl"), errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        events.append(json.loads(line))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    return events


def read_stocks_news():
    """Fresh stock-news headlines written by the LIVE engine each scan.

    Contract (stocks_news.json): a JSON list of up to 12 objects
        [{"ts": <iso utc>, "headline": str, "symbols": [str, ...],
          "source": str, "url": str}, ...]
    newest first. The file may be ABSENT (engine not yet updated to write it,
    or first scan pending) — return [] then, never crash. Malformed entries
    are skipped individually."""
    raw = _load_json(os.path.join(BASE, "stocks_news.json"), None)
    if not isinstance(raw, list):
        return []
    out = []
    for n in raw:
        if not isinstance(n, dict) or not n.get("headline"):
            continue
        out.append({"ts": n.get("ts"), "headline": str(n.get("headline")),
                    "symbols": [str(s) for s in (n.get("symbols") or []) if s],
                    "source": n.get("source") or "wire", "url": n.get("url") or ""})
    return out[:12]


def _chosen_funding(e, base):
    """Funding rate for the chosen perp contract. The perp engine logs funding per
    contract inside `pairs`, not as a top-level market field like spot did, so the
    dossier's funding box would otherwise be empty for every live trade."""
    if not base:
        return None
    for p in (e.get("pairs") or []):
        if str(p.get("base", "")).lower() == base:
            v = p.get("funding_bps")
            if v is not None:
                return v
    return None


def normalize_perp_events(pevents):
    """Adapt the perp engine's flat event vocabulary onto the generic shapes the
    panel builders already consume (open/close/close_detected/jev/no_trade/
    universe_scan/quality_gate_reject/entry_unfilled), so ONE set of tested
    builders serves both books instead of a second copy that would drift.

    Monetary fields carry the LIVE book's currency (USD), not EUR — the key names
    are internal identifiers; `ccy` on the returned dicts tells the UI which
    symbol to print. Never reuse the spot builders' EUR assumption here.

    perp_jev is flat (choice/conf/margin/noul/probabilities/pairs at top level)
    while spot nests them under answers.best_action + state.pairs. Synthesising
    the nested shape is what lets build_scatter/build_jev_history work unchanged.
    """
    out = []
    for e in pevents:
        ev = e.get("event")
        if ev == "perp_open":
            out.append(dict(e, event="open", ccy="USD",
                            stake=e.get("notional_usd"),
                            qty=e.get("contracts"),
                            # stocks engine fills are MARKET (fractional shares);
                            # the OKX era was maker-first. Use the logged type.
                            entry_type=e.get("entry_type") or "maker"))
        elif ev == "perp_close":
            out.append(dict(e, event="close", ccy="USD",
                            stake_eur=e.get("notional_usd"),
                            reason=e.get("reason") or "exit"))
        elif ev == "perp_close_detected":
            out.append(dict(e, event="close_detected", ccy="USD",
                            stake_eur=e.get("notional_usd"),
                            reason=e.get("note") or "server OCO"))
        elif ev == "perp_jev":
            probs = e.get("probabilities") or {}
            choice = e.get("choice") or "no_trade"
            side = e.get("chosen_side")
            # The generic builders resolve a chosen instrument by (a) looking the
            # choice string up in `probabilities` and (b) regex-extracting the base
            # symbol from it. Perp's real probability keys are long_<base> /
            # short_<base>, so pass the REAL key through — inventing a synthetic
            # buy_<base> made the probabilities lookup return None and silently
            # emptied the scatter panel. The extraction regexes accept all three
            # prefixes (buy_/long_/short_).
            base = None
            inst = e.get("chosen_inst")
            if inst:
                base = inst.split("-")[0].lower()
            pairs = {}
            for p in (e.get("pairs") or []):
                pk = p.get("inst")
                if pk:
                    pairs[pk] = p
            # direction-specific noul: longs use the rise prob, shorts the fall prob
            noul_key = "noul_up" if side == "long" else "noul_dn"
            noul_val = e.get("noul")
            if base:
                for p in (e.get("pairs") or []):
                    if p.get("base", "").lower() == base and p.get(noul_key) is not None:
                        noul_val = p.get(noul_key)
                        break
            out.append(dict(e, event="jev", ccy="USD",
                            answers={"best_action": {
                                "choice": choice,
                                "confidence": e.get("conf"),
                                "probabilities": probs,
                            }, **({"p_up_%s" % base: {"noul": noul_val}} if base else {})},
                            state={"pairs": pairs,
                                   "cash_eur": e.get("collateral_usdc"),
                                   "stake_eur": e.get("budget_usd"),
                                   # funding for the CHOSEN contract, so the dossier's
                                   # funding field is populated for perp trades too
                                   "market_funding_bps": _chosen_funding(e, base)},
                            usage={"input_tokens": e.get("input_tokens"),
                                   "output_tokens": e.get("output_tokens")},
                            prompt_stats={"n_pairs": e.get("n_pairs")},
                            _perp_side=side))
        elif ev == "perp_no_trade":
            out.append(dict(e, event="no_trade", ccy="USD", why=e.get("why")))
        elif ev == "perp_universe":
            out.append(dict(e, event="universe_scan", ccy="USD",
                            n_eur=e.get("n_perps"),
                            n_candidates=e.get("n_cands"),
                            selected=e.get("selected")))
        elif ev == "perp_gate_reject":
            out.append(dict(e, event="quality_gate_reject", ccy="USD",
                            fails=[e.get("why") or "gate"]))
        elif ev == "perp_entry_unfilled":
            out.append(dict(e, event="entry_unfilled", ccy="USD"))
        elif ev == "perp_cooldown_skip":
            out.append(dict(e, event="cooldown_skip", ccy="USD", min=e.get("mins")))
        # --- stocks-era events (alpaca_stocks.py) — same adapter, new vocabulary.
        # perp_dry_open/perp_dry_close stay unmapped (dry telemetry must not
        # count as trades), exactly as in the OKX era.
        elif ev == "stocks_exit_signal":
            out.append(dict(e, event="exit_signal", ccy="USD"))
        elif ev == "stocks_exit_deferred":
            out.append(dict(e, event="exit_deferred", ccy="USD"))
        elif ev == "news_llm_err":
            out.append(dict(e, event="llm_err", ccy="USD"))
        elif ev == "breaker_fire":
            out.append(dict(e, event="daily_breaker", ccy="USD"))
        elif ev == "breaker_clear":
            out.append(dict(e, event="breaker_clear", ccy="USD"))
        elif ev == "perp_skip":
            out.append(dict(e, event="skip", ccy="USD", why=e.get("why")))
        elif ev == "stocks_orphan_adopted":
            out.append(dict(e, event="orphan_adopted", ccy="USD"))
    return out


def _lifetime_from_chain():
    """Lifetime account equity from the SIGNED chain — single source of truth,
    never hardcode numbers that drift. Peak + latest across both venue eras
    (okx_equity_usdc pre-cutover, alpaca_equity_usd after)."""
    try:
        rows = []
        with open(os.path.join(STATE_DIR, "chain.jsonl"), errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                p = e.get("payload") or {}
                eq = p.get("okx_equity_usdc")
                if eq is None:
                    eq = p.get("alpaca_equity_usd")
                if eq is None:
                    continue
                try:
                    rows.append((e.get("ts", "")[:10], float(eq)))
                except Exception:
                    continue
        if not rows:
            return None
        peak_ts, peak = max(rows, key=lambda r: r[1])
        now_ts, now = rows[-1]
        return {"peak": round(peak, 2), "peak_date": peak_ts[5:],
                "now": round(now, 2), "now_date": now_ts[5:],
                "drawdown_pct": round((now / peak - 1) * 100, 1) if peak else 0.0}
    except Exception:
        return None


def build_round_trips(events, ccy="EUR", capital_base=None):
    """Pair open -> close/close_detected per instrument, chronologically.

    ccy/capital_base let the SAME logic serve every book: spot amounts are EUR
    against LAUNCH_EUR, live stocks amounts are USD against STOCKS_CAPITAL_USD.
    The `*_eur` key names are historical identifiers — read them as "book currency".
    """
    if capital_base is None:
        capital_base = LAUNCH_EUR
    open_by_inst = {}
    trips = []
    for e in events:
        ev = e.get("event")
        inst = e.get("inst")
        if ev == "open":
            open_by_inst.setdefault(inst, []).append(e)
        elif ev in ("close", "close_detected"):
            stack = open_by_inst.get(inst)
            o = stack.pop() if stack else None
            upc = e.get("upc")
            if upc is None:
                continue
            stake = (o or {}).get("stake") or 0
            fee_close = abs(float(e.get("realized_fee") or 0))
            # ENTRY FEE — denomination differs by book, and getting this wrong
            # inflates costs by ~10x:
            #   spot  : open realized_fee is in BASE TOKEN units (e.g. -0.34 CT),
            #           NOT EUR. Unusable as a quote amount -> use the rate
            #           estimate (maker 0.1% / taker 0.2%).
            #   perp  : fees are quoted in the settle ccy (USDC) on both legs, so
            #           the logged value IS the true USD cost. Use it.
            et = (o or {}).get("entry_type", "")
            fee_open_logged = (o or {}).get("realized_fee")
            if ccy == "USD" and fee_open_logged is not None:
                fee_open = abs(float(fee_open_logged or 0))
            else:
                fee_open = stake * (0.002 if "taker" in str(et) else 0.001)
            gross = stake * upc / 100.0
            fees = fee_open + fee_close
            ts_close = parse_ts(e.get("ts", ""))
            ts_open = parse_ts((o or {}).get("ts", "")) if o else None
            age_min = None
            if ts_close and ts_open:
                age_min = round((ts_close - ts_open).total_seconds() / 60, 1)
            anchor_ts = (o or {}).get("ts") or e.get("ts") or ""
            tid = "%s-%s" % (inst, re.sub(r"[^0-9]", "", anchor_ts)[:14])
            trips.append({
                "tid": tid,
                "inst": inst,
                "open_ts": (o or {}).get("ts"),
                "close_ts": e.get("ts"),
                "entry_px": (o or {}).get("fill_px"),
                "exit_px": e.get("fill_px"),
                "stake_eur": round(stake, 2),
                "side": (o or {}).get("side"),
                "upc": upc,
                "ccy": ccy,
                "capital_base": capital_base,
                "net_pct": round(100 * (gross - fees) / stake, 3) if stake else None,
                "gross_eur": round(gross, 2),
                "fees_eur": round(fees, 3),
                "net_eur": round(gross - fees, 2),
                "age_min": age_min if age_min is not None else e.get("age_min"),
                "reason": e.get("reason") or e.get("note") or "exit",
                "exit_kind": "server-oco" if ev == "close_detected" else "managed",
                "conf": (o or {}).get("conf"),
                "margin": (o or {}).get("margin"),
                "noul": (o or {}).get("noul"),
                "entry_type": et or None,
                "algo_ok": (o or {}).get("algo_ok"),
                "bracket": (o or {}).get("bracket"),
            })
    return trips


def build_stats(trips, events, ccy="EUR", capital_base=None, capital_base_fn=None):
    """Aggregate a book's closed trades. ccy/capital_base select the book:
    spot = EUR vs LAUNCH_EUR, live stocks = USD vs STOCKS_CAPITAL_USD. The
    `*_eur` key names are historical identifiers, not a currency claim — `ccy`
    says which symbol the UI must print, so the stocks book never renders
    '$131' as '€131'.

    capital_base_fn(ts) -> base at that time. Needed whenever capital was added
    mid-history: dividing early trades by today's larger base understates them.
    """
    if capital_base is None:
        capital_base = LAUNCH_EUR
    wins = [t for t in trips if t["net_eur"] > 0]
    losses = [t for t in trips if t["net_eur"] <= 0]
    gross_win = sum(t["net_eur"] for t in wins)
    gross_loss = abs(sum(t["net_eur"] for t in losses))
    by_day = {}
    for t in trips:
        if not t.get("close_ts"):
            continue
        d = t["close_ts"][:10]
        b = by_day.setdefault(d, {"date": d, "trades": 0, "wins": 0, "net_eur": 0.0})
        b["trades"] += 1
        b["net_eur"] = round(b["net_eur"] + t["net_eur"], 2)
        if t["net_eur"] > 0:
            b["wins"] += 1
    days = sorted(by_day.values(), key=lambda x: x["date"])[-14:]
    best = max(trips, key=lambda t: t["net_eur"], default=None)
    worst = min(trips, key=lambda t: t["net_eur"], default=None)

    # cumulative PnL series (chronological) for sparkline.
    # v4: express as PERCENT, not fiat. HONEST BASIS = running realized net as a
    # % of LAUNCH capital (LAUNCH_EUR), NOT sum-of-per-trade-%-of-own-stake
    # (that conflated €18 and €120 stakes into a meaningless -32%). This is the
    # true account return curve and is venue-agnostic (EUR + USDC both count as
    # deployed capital against the one launch figure).
    chrono = sorted([t for t in trips if t.get("close_ts")], key=lambda t: t["close_ts"])
    cum, cum_pct, run = [], [], 0.0
    for t in chrono:
        run = round(run + t["net_eur"], 2)
        cum.append(run)
        base_at = capital_base_fn(t["close_ts"]) if capital_base_fn else capital_base
        cum_pct.append(round(100 * run / base_at, 3) if base_at else 0.0)

    # PnL per instrument
    per_inst = {}
    for t in trips:
        b = per_inst.setdefault(t["inst"], {"inst": t["inst"], "trades": 0, "wins": 0, "net_eur": 0.0})
        b["trades"] += 1
        b["net_eur"] = round(b["net_eur"] + t["net_eur"], 2)
        if t["net_eur"] > 0:
            b["wins"] += 1
    per_inst = sorted(per_inst.values(), key=lambda x: -x["net_eur"])

    # hold-time histogram
    buckets = [(0, 15), (15, 30), (30, 45), (45, 60), (60, 90), (90, 10**6)]
    hold = []
    for lo, hi in buckets:
        n = sum(1 for t in trips if t.get("age_min") is not None and lo <= t["age_min"] < hi)
        label = "%dm-%s" % (lo, ("%dm" % hi) if hi < 10**5 else "+")
        hold.append({"label": label, "n": n})

    # streaks (chronological)
    cur_kind, cur_len, max_w, max_l, run_kind, run_len = None, 0, 0, 0, None, 0
    for t in chrono:
        k = "W" if t["net_eur"] > 0 else "L"
        if k == run_kind:
            run_len += 1
        else:
            run_kind, run_len = k, 1
        if k == "W":
            max_w = max(max_w, run_len)
        else:
            max_l = max(max_l, run_len)
    cur_kind, cur_len = run_kind, run_len

    # PnL by UTC hour of entry
    hours = {}
    for t in chrono:
        h = (t.get("open_ts") or t.get("close_ts") or "")[11:13]
        if not h.isdigit():
            continue
        b = hours.setdefault(int(h), {"h": int(h), "n": 0, "net_eur": 0.0})
        b["n"] += 1
        b["net_eur"] = round(b["net_eur"] + t["net_eur"], 2)
    by_hour = [hours.get(i, {"h": i, "n": 0, "net_eur": 0.0}) for i in range(24)]

    # exit-reason breakdown
    def exit_cat(t):
        r = (t.get("reason") or "").lower()
        # stocks engine (v13.0-volbrackets): code-computed ATR TP/SL + 6h time
        # exit + deterministic flat-by-close 15:50 ET
        if "flat-by-close" in r:
            return "FLAT BY CLOSE"
        if r.startswith("tp "):
            return "TP EXIT"
        if r.startswith("sl "):
            return "SL EXIT"
        if "time exit" in r:
            return "TIME EXIT"
        if "trail" in r:
            return "TRAIL EXIT"
        if "time-stop" in r:
            return "TIME STOP"
        if "stale" in r:
            return "STALE EXIT"
        if "rebalance" in r:
            return "REBALANCE"
        if "server-side" in r or t.get("exit_kind") == "server-oco":
            return "OCO TAKE-PROFIT" if (t.get("upc") or 0) >= 0 else "OCO STOP-LOSS"
        return "OTHER"
    exits = {}
    for t in chrono:
        c = exit_cat(t)
        b = exits.setdefault(c, {"cat": c, "n": 0, "net_eur": 0.0, "wins": 0})
        b["n"] += 1
        b["net_eur"] = round(b["net_eur"] + t["net_eur"], 2)
        if t["net_eur"] > 0:
            b["wins"] += 1
    by_exit = sorted(exits.values(), key=lambda x: -x["n"])

    def _slim(t):
        return None if not t else {k: t[k] for k in
                                   ("inst", "close_ts", "upc", "net_eur", "reason", "age_min")}

    return {
        "trades_all": len(trips),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(100 * len(wins) / len(trips), 1) if trips else None,
        "net_all_eur": round(sum(t["net_eur"] for t in trips), 2),
        # realized P&L as a PERCENT of the book's own CAPITAL BASE (never a sum of
        # per-trade %-of-own-stake: that conflates an $8 and a $131 position).
        "net_all_pct": round(100 * sum(t["net_eur"] for t in trips) / capital_base, 2) if capital_base else None,
        "ccy": ccy,
        "capital_base": capital_base,
        "fees_all_eur": round(sum(t["fees_eur"] for t in trips), 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "avg_win_eur": round(gross_win / len(wins), 2) if wins else None,
        "avg_loss_eur": round(-gross_loss / len(losses), 2) if losses else None,
        "avg_hold_min": round(sum(t["age_min"] for t in chrono if t.get("age_min")) /
                              max(1, sum(1 for t in chrono if t.get("age_min"))), 1) if chrono else None,
        "best_trade": _slim(best),
        "worst_trade": _slim(worst),
        "days": days,
        "cum_pnl": cum,
        "cum_pnl_pct": cum_pct,
        "per_inst": per_inst,
        "hold_buckets": hold,
        "by_hour": by_hour,
        "by_exit": by_exit,
        "streak": {"cur_kind": cur_kind, "cur_len": cur_len, "max_win": max_w, "max_loss": max_l},
    }


def build_scatter(events):
    """One dot per model buy-vote, outcome from the trade it caused.

    Two shapes:
    * OKX era (retired): x=margin p(chosen)−p(no_trade), y=noul. The old logs
      carried an explicit no_trade probability, so the margin is real.
    * Stocks era (live): the halogen news call emits ONLY a confidence (no
      no_trade probability exists — inventing one would be a fabricated
      number). So x=confidence, y=the day move at decision time (the chase /
      knife context the code gates check). app.js renders the matching axes.
    """
    opens = [e for e in events if e.get("event") == "open"]
    closes = [e for e in events if e.get("event") in ("close", "close_detected")]
    pts = []
    for e in events:
        if e.get("event") != "jev":
            continue
        ba = (e.get("answers") or {}).get("best_action") or {}
        choice = ba.get("choice")
        if not choice or choice == "no_trade":
            continue
        m = re.match(r"(?:buy|long|short)_(.+)", choice)
        if not m:
            continue
        base = m.group(1)
        is_stocks = e.get("engine") == "stocks"
        probs = ba.get("probabilities") or {}
        if is_stocks:
            conf = ba.get("confidence")
            if conf is None:
                continue
            inst = base.upper()      # stocks inst IS the symbol
            day_chg = None
            for p in ((e.get("state") or {}).get("pairs") or {}).values():
                if str(p.get("inst", "")).upper() == inst:
                    day_chg = p.get("day_chg_pct")
                    break
            margin = noul = None
        else:
            p_no = probs.get("no_trade")
            p_c = probs.get(choice)
            if p_c is None or p_no is None:
                continue
            inst = None
            for k in (e.get("state") or {}).get("pairs") or {}:
                if k.split("-")[0].lower() == base:
                    inst = k
                    break
            noul = ((e.get("answers") or {}).get("p_up_%s" % base) or {}).get("noul")
            margin = round(p_c - p_no, 3)
            conf = ba.get("confidence")
            day_chg = None
        jts = parse_ts(e.get("ts", ""))
        if not inst or not jts:
            continue
        # find the open this call caused
        fired = None
        for o in opens:
            if o.get("inst") != inst:
                continue
            ots = parse_ts(o.get("ts", ""))
            if ots and 0 <= (ots - jts).total_seconds() <= 200:
                fired = o
                break
        outcome = "blocked"
        net = None
        if fired:
            ots = parse_ts(fired.get("ts", ""))
            # stocks holds run up to 48h (time exit); OKX scalps closed <6h
            max_hold_s = (50 * 3600) if is_stocks else (6 * 3600)
            for c in closes:
                if c.get("inst") != inst:
                    continue
                cts = parse_ts(c.get("ts", ""))
                if cts and ots and cts >= ots and (cts - ots).total_seconds() < max_hold_s:
                    outcome = "win" if (c.get("upc") or 0) > 0 else "loss"
                    net = c.get("upc")
                    break
            else:
                outcome = "open"
        pts.append({"ts": e.get("ts"), "inst": inst, "margin": margin,
                    "noul": noul, "conf": conf, "day_chg_pct": day_chg,
                    "outcome": outcome, "upc": net})
    return pts[-120:]


def build_funnel(events, universe):
    """Selectivity funnel + model I/O stats over the whole log."""
    c = {"universe_scan": 0, "quality_gate_reject": 0, "universe_depth_reject": 0,
         "jev": 0, "buy_picks": 0, "open": 0, "cooldown_skip": 0}
    tok_in = tok_out = state_chars = 0
    tok_today = 0
    # v7.0: split legacy TypeSafe spend ($0.04/M) from self-hosted halogen ($0)
    tok_in_legacy = tok_today_legacy = 0
    legacy_calls = halogen_calls = halogen_calls_today = 0
    sum_n_eur = sum_n_cand = sum_jev_pairs = 0
    last_scan_n = None      # most recent per-cycle universe size (see below)
    today = _now().strftime("%Y-%m-%d")
    first_ts = None
    cycle_starts = []
    prev_ts = None
    for e in events:
        ev = e.get("event")
        ts = e.get("ts")
        if ts and first_ts is None:
            first_ts = ts
        if ev in c:
            c[ev] += 1
        if ev == "universe_scan":
            sum_n_eur += e.get("n_eur") or 0
            sum_n_cand += e.get("n_candidates") or 0
            # remember the most recent per-cycle universe size (perp logs n_perps
            # via the normalizer's n_eur alias) so the funnel can say "sweeps N
            # contracts/pairs every cycle" for the LIVE book.
            last_scan_n = e.get("n_eur") or last_scan_n
        if ev == "jev":
            ans = (e.get("answers") or {}).get("best_action") or {}
            if ans.get("choice") and ans.get("choice") != "no_trade":
                c["buy_picks"] += 1
            u = e.get("usage") or {}
            tok_in += u.get("input_tokens") or 0
            tok_out += u.get("output_tokens") or 0
            # stocks-era calls carry engine="stocks" — they are ALL self-hosted ($0).
            # Without this branch every live call would be miscounted as paid legacy TypeSafe spend.
            if str(e.get("model") or "").lower().startswith(("halogen", "qwen", "nemochonk")) or e.get("engine") == "stocks":
                halogen_calls += 1
                if (ts or "").startswith(today):
                    halogen_calls_today += 1
            else:                # legacy TypeSafe jev-latest era
                legacy_calls += 1
                tok_in_legacy += u.get("input_tokens") or 0
                if (ts or "").startswith(today):
                    tok_today_legacy += u.get("input_tokens") or 0
            pstat = e.get("prompt_stats") or {}
            state_chars += pstat.get("state_chars") or 0
            sum_jev_pairs += pstat.get("n_pairs") or len((e.get("state") or {}).get("pairs") or {})
            if (ts or "").startswith(today):
                tok_today += u.get("input_tokens") or 0
        # cycle clustering: gap > 90s = new cycle
        ets = parse_ts(ts or "")
        if ets:
            if prev_ts is None or (ets - prev_ts).total_seconds() > 90:
                cycle_starts.append(ets)
            prev_ts = ets
    gaps = sorted((cycle_starts[i] - cycle_starts[i - 1]).total_seconds()
                  for i in range(1, len(cycle_starts)))
    cycle_median = gaps[len(gaps) // 2] if gaps else 300
    n = c["jev"] or 1
    first_dt = parse_ts(first_ts) if first_ts else None
    uptime_h = round((_now() - first_dt).total_seconds() / 3600, 1) if first_dt else None
    return {
        "eur_pairs": universe.get("n_eur_pairs"),
        # per-cycle universe size of the LIVE book (perp_universe.json has no
        # count field, so it comes from the scan events themselves)
        "perps_scanned": last_scan_n,
        "cycles": len(cycle_starts),
        "cycle_median_s": int(cycle_median),
        "last_cycle_ts": cycle_starts[-1].isoformat() if cycle_starts else None,
        "scans": c["universe_scan"],
        "pair_scans_all": sum_n_eur,
        "candidates_all": sum_n_cand,
        "jev_pair_evals_all": sum_jev_pairs,
        "gate_rejects": c["quality_gate_reject"],
        "depth_rejects": c["universe_depth_reject"],
        "cooldown_skips": c["cooldown_skip"],
        "jev_calls": c["jev"],
        "buy_picks": c["buy_picks"],
        "opens": c["open"],
        "avg_input_tok": int(tok_in / n),
        "avg_output_tok": int(tok_out / n),
        "avg_state_chars": int(state_chars / n),
        "max_input_tok": max((e.get("usage") or {}).get("input_tokens") or 0 for e in events if e.get("event") == "jev") if c["jev"] else 0,
        "budget_warns": sum(1 for e in events if e.get("event") == "prompt_budget_warn"),
        "tok_input_today": tok_today,
        "tok_input_all": tok_in,
        "tok_output_all": tok_out,
        # Legacy TypeSafe Jev pricing $0.04/M input — halogen is self-hosted
        # ($0 marginal), so spend counts ONLY pre-v7.0 calls (no model field).
        "usd_today": round(tok_today_legacy * 0.04 / 1e6, 6),
        "usd_all": round(tok_in_legacy * 0.04 / 1e6, 4),
        "legacy_calls_all": legacy_calls,
        "halogen_calls_all": halogen_calls,
        "halogen_calls_today": halogen_calls_today,
        "uptime_h": uptime_h,
        "first_ts": first_ts,
    }


def build_equity(events, trips):
    day_start = None
    day = None
    for e in reversed(events):
        if e.get("event") == "day_roll":
            day_start = e.get("start_equity_eur")
            day = e.get("day")
            break
    today = _now().strftime("%Y-%m-%d")
    day_pnl = round(sum(t["net_eur"] for t in trips
                        if (t.get("close_ts") or "").startswith(today)), 2)
    day_trades = sum(1 for t in trips if (t.get("close_ts") or "").startswith(today))
    # latest known cash from newest jev state
    cash = None
    for e in reversed(events):
        if e.get("event") == "jev":
            cash = (e.get("state") or {}).get("cash_eur")
            break
    equity = round(day_start + day_pnl, 2) if day_start is not None else None
    return {
        "day": day or today,
        "day_start_eur": day_start,
        "day_pnl_eur": day_pnl,
        "day_pnl_pct": round(100 * day_pnl / day_start, 2) if day_start else None,
        "day_trades": day_trades,
        "equity_eur": equity,
        "cash_eur": cash,
    }


def _sym(e):
    """Currency symbol for an event's book. The retired spot book logged EUR; the
    live X-Perp book settles in USD. Formatters must never assume EUR — printing
    '$131' as '€131' is the same class of lie as a wrong P&L sign."""
    return "$" if e.get("ccy") == "USD" else "€"


def _side(e):
    """Direction label for two-way books; empty for the long-only spot book."""
    s = (e.get("side") or "").lower()
    if s == "short":
        return "SHORT "
    if s == "long":
        return "LONG "
    return ""


TAPE_FMT = {
    "open": lambda e: ("OPEN", "%sOPEN %s  qty %s @ %s  notional %s%s  conf %s%s [%s]" % (
        "▲ " if (e.get("side") or "").lower() != "short" else "▼ ",
        e.get("inst"), e.get("qty"), e.get("fill_px"), _sym(e), e.get("stake"),
        e.get("conf"),
        # OKX logged margin/noul; the stocks news call has neither — show the
        # headline instead of printing "None None".
        ("  «%s»" % str(e.get("headline"))[:60]) if e.get("engine") == "stocks" and e.get("headline")
        else (" margin %s noul %s" % (e.get("margin"), e.get("noul"))),
        e.get("entry_type", "-"))),
    "close": lambda e: ("CLOSE", "▼ CLOSE %s %s %+.2f%%  %s%s  after %sm — %s" % (
        e.get("inst"), _side(e), e.get("upc", 0), _sym(e),
        round((e.get("stake_eur") or 0), 2) if e.get("stake_eur") else "-",
        e.get("age_min", "?"), e.get("reason", ""))),
    "close_detected": lambda e: ("CLOSE", "▼ EXIT %s %s %+.2f%% — %s" % (
        e.get("inst"), _side(e), e.get("upc") or 0,
        e.get("note") or ("server-side OCO fired" if e.get("engine") != "stocks"
                          else "position closed externally — reconciled"))),
    "trail_armed": lambda e: ("TRAIL", "◈ TRAIL ARMED %s  hwm +%.2f%%  callback %.3f%%  active @ %s" % (
        e.get("inst"), e.get("hwm_pct", 0), 100 * (e.get("callBackRatio") or 0), e.get("activePx"))),
    "jev": None,  # special-cased
    "no_trade": lambda e: (("MODEL", "MODEL → NO-TRADE (%s)") if e.get("engine") == "stocks" else ("JEV", "JEV → NO-TRADE (%s)")) % (e.get("why", ""),),
    "quality_gate_reject": lambda e: ("GATE", "GATE REJECT %s: %s" % (
        e.get("inst"), "; ".join(e.get("fails", [])))),
    "universe_scan": lambda e: ("SCAN", "UNIVERSE SCAN %s %s → %s candidates%s" % (
        e.get("n_eur"), ("US STOCKS" if e.get("engine") == "stocks"
                         else ("X-PERP CONTRACTS" if e.get("ccy") == "USD" else "EUR PAIRS")),
        e.get("n_candidates"),
        (" · movers: " + ", ".join("%s %+.1f%%" % (m[0], m[1]) for m in (e.get("top") or [])[:4]))
        if e.get("engine") == "stocks"
        else (" → top: " + ",".join(str(x)[:24] for x in (e.get("selected") or [])[:5])))),
    "universe_depth_reject": lambda e: ("GATE", "DEPTH REJECT %s — top5 book %s%s < floor" % (
        e.get("inst"), _sym(e), e.get("depth_eur"))),
    # cooldown_skip has TWO field shapes in the spot log (305 events use
    # left_min+after, 75 use min) — the perp normalizer emits `min`. Accept all
    # three or the majority case renders "locked undefinedm".
    "cooldown_skip": lambda e: ("RISK", "COOLDOWN %s — re-entry locked %sm after %s" % (
        e.get("inst"), e.get("left_min") if e.get("left_min") is not None else e.get("min"),
        e.get("after") or "exit")),
    "entry_unfilled": lambda e: ("FILL", "ENTRY UNFILLED %s — cancelled, no chase" % e.get("inst")),
    "day_roll": lambda e: ("DAY", "═ DAY ROLL %s — opening equity %s%s" % (
        e.get("day"), _sym(e), e.get("start_equity_eur"))),
    "daily_breaker": lambda e: ("ALERT", "‼ DAILY LOSS BREAKER TRIPPED — entries halted until UTC midnight"),
    "algo_fallback": lambda e: ("RISK", "OCO ATTACH FALLBACK %s — standalone stop placed" % e.get("inst")),
    "algo_fallback_err": lambda e: ("ALERT", "OCO ATTACH FAILED %s — poll stop-loss owns the position" % e.get("inst")),
    "sweep": lambda e: ("CASH", "STABLE SWEEP → EUR"),
    "close_dust": lambda e: ("DUST", "DUST CLEANUP %s" % e.get("inst")),
    "jev_pair_cap": lambda e: ("JEV", "JEV PAIR CAP — dropped lowest-ranked candidates"),
    "prompt_budget_warn": lambda e: ("JEV", "PROMPT BUDGET WARN — state trimmed"),
    # --- stocks-era tape rows (alpaca_stocks.py vocabulary) ---
    "exit_signal": lambda e: ("EXIT", "◈ EXIT SIGNAL %s %+.2f%% — %s" % (
        e.get("inst"), e.get("upc") or 0, e.get("reason") or "")),
    "exit_deferred": lambda e: ("EXIT", "◈ EXIT DEFERRED %s %+.2f%% — %s (market closed; executes at next open)" % (
        e.get("inst"), e.get("upc") or 0, e.get("reason") or "")),
    "llm_err": lambda e: ("ALERT", "⚠ NEWS LLM FAIL-CLOSED %s — no_trade (%s)" % (
        e.get("inst"), str(e.get("err") or "")[:80])),
    "breaker_clear": lambda e: ("DAY", "═ DAILY BREAKER AUTO-CLEARED — UTC rollover"),
    "skip": lambda e: ("RISK", "CYCLE SKIP — %s" % (e.get("why") or "")),
    "orphan_adopted": lambda e: ("RISK", "ORPHAN POSITION ADOPTED %s qty %s — engine now manages its TP/SL" % (
        e.get("inst"), e.get("contracts"))),
}


def build_tape(events, limit=90):
    tape = []
    for e in events:
        ev = e.get("event")
        ts = e.get("ts")
        if not ts:
            continue
        if ev == "jev":
            ans = e.get("answers") or {}
            ba = ans.get("best_action") or {}
            probs = ba.get("probabilities") or {}
            choice = ba.get("choice", "?")
            if e.get("engine") == "stocks":
                kind = "MODEL"
                sym = (e.get("chosen_inst") or "").upper()
                rat = (e.get("rationale") or "")[:80]
                if choice == "no_trade":
                    txt = "HALOGEN → NO-TRADE%s  conf %s · %s" % ((" " + sym) if sym else "", ba.get("confidence"), rat)
                else:
                    txt = "HALOGEN → %s  conf %s · %s" % (choice.replace("buy_", "BUY ").upper(), ba.get("confidence"), rat)
            else:
                txt = "JEV CALL → %s  conf %s  p[%s]" % (
                    choice.upper(), ba.get("confidence"),
                    " ".join("%s=%.2f" % (k, v) for k, v in sorted(probs.items(), key=lambda kv: -kv[1])[:4]))
                kind = "JEV"
        elif ev == "close":
            fmt = TAPE_FMT[ev]
            kind, txt = "CLOSE", ("▼ CLOSE %s  %+.2f%%  after %sm — %s" % (
                e.get("inst"), e.get("upc", 0), e.get("age_min", "?"), e.get("reason", "")))
        elif ev in TAPE_FMT and TAPE_FMT[ev]:
            try:
                kind, txt = TAPE_FMT[ev](e)
            except Exception:
                continue
        else:
            continue
        color = "dim"
        if kind == "OPEN":
            color = "green"
        elif kind == "CLOSE":
            upc = e.get("upc", 0) or 0
            color = "green" if upc >= 0 else "red"
        elif kind in ("ALERT",):
            color = "red"
        elif kind in ("JEV", "MODEL"):
            color = "amber"
        elif kind in ("SCAN", "TRAIL", "DAY", "EXIT"):
            color = "cyan"
        tape.append({"ts": ts, "kind": kind, "text": txt, "color": color, "event": ev})
    return tape[-limit:][::-1]


DOSSIER_DIR = os.path.join(STATE_DIR, "dossiers")
DEBRIEFS_PER_RUN = 3  # cap LLM debrief calls per build (dossiers are cached forever)


def make_debrief(dossier):
    """One-line LLM post-mortem for a closed trade. Cached in the dossier file."""
    t = dossier["trade"]
    dec = dossier["decision"]
    fg = (dec.get("fear_greed") or {})
    ccy = t.get("ccy") or "USD"
    net_key = "net_usd" if ccy == "USD" else "net_eur"
    ccy_rule = ("Currency is USD ($) — NEVER write EUR."
                if ccy == "USD" else "Currency is EUR (€).")
    snap = json.dumps({
        "inst": t["inst"], "ccy": ccy, net_key: t["net_eur"], "upc": t["upc"],
        "held_min": t["age_min"], "exit": t["reason"], "entry_type": t.get("entry_type"),
        "vote": {"choice": dec.get("choice"), "conf": dec.get("confidence"),
                 "margin": None, "noul": dec.get("noul"),
                 "probs": dec.get("probabilities")},
        "headline": dec.get("headline"), "impact": dec.get("impact"),
        "mkt_30m": (dec.get("pair_state") or {}).get("chg_30min_pct"),
        "day_chg_pct": (dec.get("pair_state") or {}).get("day_chg_pct"),
        "mkt_7d": (dec.get("pair_state") or {}).get("chg_7d_pct"),
        "fear_greed": fg.get("value"),
        "timeline": [e.get("event") for e in dossier.get("timeline", [])],
    }, separators=(",", ":"))
    prompt = (
        "You are the post-mortem voice of OBEKT TERMINAL, the dashboard of a LIVE autonomous US-stock "
        "news trader (Alpaca, long-only, fractional shares, real capital). "
        "One closed trade, raw telemetry:\n" + snap + "\n"
        "Write ONE complete debrief sentence, max 140 chars, ALL-CAPS terminal voice: name what worked or failed "
        "(news catalyst, entry timing, engine-managed TP/SL/trail/time exit, model confidence vs outcome) using ONLY these facts. "
        + ccy_rule + " No advice, no filler. Reply with the complete line alone, no JSON, no quotes."
    )
    key = os.environ.get(LLM_KEY_ENV, "")
    if not key:
        if LLM_URL.startswith(("http://localhost", "http://127.0.0.1")):
            key = "***"
        else:
            return None
    try:
        body = json.dumps({
            "model": LLM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1024, "temperature": 0.4,
            "reasoning_effort": "none",
        }).encode()
        req = urllib.request.Request(LLM_URL, data=body, headers={
            "Content-Type": "application/json", "Authorization": "Bea" + "rer " + key})
        with urllib.request.urlopen(req, timeout=45) as r:
            resp = json.loads(r.read().decode())
        txt = (resp["choices"][0]["message"].get("content") or "").strip().strip('"').strip("'")
        txt = txt.splitlines()[0].strip() if txt else None
        if txt and len(txt) > 160:
            txt = txt[:157].rsplit(" ", 1)[0] + "..."
        return txt
    except Exception as ex:
        print("debrief failed: %s" % ex, file=sys.stderr)
        return None


def fetch_trade_candles(inst, ts_open, ts_close, bar="5m"):
    """OHLC 5m candles covering a trade window (+pad). Keyless Yahoo Finance
    chart API with period1/period2 (replaced the OKX history-candles endpoint
    at the 2026-11-19 venue change). Yahoo keeps 5m data ~60 days, which covers
    every live stocks trade (max hold 48h). Returns [ts_ms,o,h,l,c] oldest→newest;
    [] on any failure so a dossier never blocks on the chart."""
    if not (ts_open and ts_close):
        return []
    hi = int((ts_close + timedelta(minutes=45)).timestamp())
    lo = int((ts_open - timedelta(minutes=45)).timestamp())
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s?interval=5m&period1=%d&period2=%d"
           % (urllib.parse.quote(inst), lo, hi))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (obekt-terminal)"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        res = (data.get("chart") or {}).get("result") or []
        if not res:
            return []
        ts = res[0].get("timestamp") or []
        q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
        out = []
        for i, t in enumerate(ts):
            try:
                o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
                if None in (o, h, l, c):
                    continue
                out.append([int(t) * 1000, float(o), float(h), float(l), float(c)])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
        out.sort(key=lambda x: x[0])
        return out
    except Exception as ex:
        print("candle fetch failed %s: %s" % (inst, ex), file=sys.stderr)
        return []


DOSSIER_CANDLE_BACKFILL = 8  # cached dossiers get their chart backfilled, capped per run


# Bump when the dossier's CONTENT is recomputed differently; a cached dossier
# marked complete=True is otherwise served forever even after a fix. That is
# exactly what stranded the perp dossiers at timeline=0 once build_dossier
# started reading the live log — the cache had the pre-fix empty result.
# v3: venue change — stocks decisions carry headline/impact/rationale instead
# of funding/fear&greed context.
# v4: fix dossier trigger matching to require symbol match (multi-stock cycles
# emit several jev events within seconds, so timestamp-only matching paired
# trades with another stock's no_trade/buy call); USD-aware untruncated debriefs.
DOSSIER_SCHEMA = 4


def _match_trigger_jev(inst, ts_open, jev_events):
    """Find the jev decision event that triggered an open for `inst`.
    Prioritizes an exact directional vote for `inst`, then any evaluation of
    `inst`, and only falls back to timestamp proximity for legacy logs."""
    if not ts_open:
        return None
    base = inst.split("-")[0].lower()
    want_choices = {"buy_" + base, "long_" + base, "short_" + base}

    exact = None
    in_pairs = None
    fallback = None
    for e in jev_events:
        ets = parse_ts(e.get("ts", ""))
        if not ets:
            continue
        dt = (ts_open - ets).total_seconds()
        if not (-2 <= dt <= 600):
            continue
        ba = (e.get("answers") or {}).get("best_action") or {}
        choice = str(ba.get("choice") or "").lower()
        chosen_inst = e.get("chosen_inst")
        pairs = (e.get("state") or {}).get("pairs") or {}
        if chosen_inst == inst or choice in want_choices:
            exact = e  # keep latest matching vote at/before open
        elif inst in pairs:
            in_pairs = e
        elif dt >= 0:
            fallback = e

    if exact is not None:
        return exact
    if in_pairs is not None:
        return in_pairs
    # wider fallback for legacy logs with slightly drifted timestamps
    for e in jev_events:
        if base in json.dumps(e.get("answers") or {}).lower():
            ets = parse_ts(e.get("ts", ""))
            if ets and abs((ts_open - ets).total_seconds()) <= 900:
                return e
    return fallback


def build_dossier(trip, events, jev_events, debrief_budget=0, candle_budget=0):
    """Full decision replay for one closed trade. Cached: closed trades are immutable."""
    os.makedirs(DOSSIER_DIR, exist_ok=True)
    path = os.path.join(DOSSIER_DIR, trip["tid"] + ".json")
    cached = _load_json(path)
    prev_candles = (cached or {}).get("candles") or []
    if cached and cached.get("schema") != DOSSIER_SCHEMA:
        cached = None
    if cached and cached.get("complete"):
        used_d = 0
        if (not cached.get("debrief") and debrief_budget > 0
                and (cached.get("debrief_fails") or 0) < 3):
            line = make_debrief(cached)
            if line:
                cached["debrief"] = line
                used_d = 1
            else:
                cached["debrief_fails"] = (cached.get("debrief_fails") or 0) + 1
                with open(path, "w") as f:
                    json.dump(cached, f, separators=(",", ":"))
        used_c = 0
        if not cached.get("candles") and candle_budget > 0:
            tso = parse_ts(cached.get("trade", {}).get("open_ts") or "")
            tsc = parse_ts(cached.get("trade", {}).get("close_ts") or "")
            cnd = fetch_trade_candles(cached["trade"]["inst"], tso, tsc)
            if cnd:
                cached["candles"] = cnd
                used_c = 1
        # cheap in-place schema top-ups (no network / LLM cost)
        dec = cached.get("decision") or {}
        margin_added = False
        if dec.get("margin") is None and dec.get("probabilities"):
            probs = dec["probabilities"]
            p_no = probs.get("no_trade")
            p_c = probs.get(dec.get("choice") or "")
            if p_c is not None and p_no is not None:
                dec["margin"] = round(p_c - p_no, 3)
                margin_added = True
        if (cached.get("trade") or {}).get("bracket") is None:
            pb = (dec.get("pair_state") or {}).get("bracket")
            if pb:
                cached["trade"]["bracket"] = pb
                margin_added = True
        if used_d or used_c or margin_added:
            with open(path, "w") as f:
                json.dump(cached, f, separators=(",", ":"))
        return cached, used_d, used_c

    inst = trip["inst"]
    ts_open = parse_ts(trip.get("open_ts") or "")
    ts_close = parse_ts(trip.get("close_ts") or "")

    # the triggering jev call: match symbol first (multi-stock cycles emit
    # back-to-back calls within seconds, so timestamp-only matching pairs the
    # wrong stock/headline).
    trigger = _match_trigger_jev(inst, ts_open, jev_events)

    state = (trigger or {}).get("state") or {}
    answers = (trigger or {}).get("answers") or {}
    ba = answers.get("best_action") or {}
    probs = ba.get("probabilities") or {}
    base = inst.split("-")[0].lower()
    pair_state = (state.get("pairs") or {}).get(inst) or {}
    p_no = probs.get("no_trade")
    p_c = probs.get(ba.get("choice") or "")
    margin = round(p_c - p_no, 3) if (p_c is not None and p_no is not None) else None

    # gates that this pair passed pre-jev: look back for rejects (absence = passed)
    gate_window_start = (ts_open - timedelta(minutes=12)) if ts_open else None
    recent_rejects = []
    if gate_window_start:
        for e in events:
            if e.get("event") != "quality_gate_reject" or e.get("inst") != inst:
                continue
            ets = parse_ts(e.get("ts", ""))
            if ets and gate_window_start <= ets <= (ts_open or ets):
                recent_rejects.append({"ts": e.get("ts"), "fails": e.get("fails", [])})

    # lifecycle: every event for this inst between open-6m and close+2m
    timeline = []
    lo = (ts_open - timedelta(minutes=6)) if ts_open else None
    hi = (ts_close + timedelta(minutes=2)) if ts_close else None
    for e in events:
        ets = parse_ts(e.get("ts", ""))
        if not ets:
            continue
        if e.get("inst") != inst:
            continue
        if lo and ets < lo:
            continue
        if hi and ets > hi:
            continue
        ev = e.get("event")
        if ev == "jev":
            continue  # rendered separately as the decision block
        timeline.append(e)

    # news/social/macro context that was in the prompt
    dossier = {
        "tid": trip["tid"],
        "schema": DOSSIER_SCHEMA,
        "complete": bool(trip.get("close_ts")),
        "trade": trip,
        "decision": {
            "ts": (trigger or {}).get("ts"),
            "choice": ba.get("choice"),
            "confidence": ba.get("confidence"),
            "probabilities": probs,
            "noul": (answers.get("p_up_%s" % base) or {}).get("noul"),
            "margin": margin,
            "pair_state": pair_state,
            # stocks-era decision context: the headline IS the signal
            "headline": pair_state.get("headline") or (trigger or {}).get("headline"),
            "impact": pair_state.get("impact"),
            "rationale": (trigger or {}).get("rationale"),
            "all_pairs": {k: v for k, v in (state.get("pairs") or {}).items()},
            "cash_eur": state.get("cash_eur"),
            "stake_eur": state.get("stake_eur"),
            "open_positions": state.get("open_positions"),
            "funding_bps": state.get("market_funding_bps"),
            "news": state.get("news_catalysts", []),
            "news_updated": state.get("news_updated"),
            "fear_greed": state.get("fear_greed"),
            "trending": state.get("trending_syms", []),
            "macro_upcoming": state.get("macro_events_24h", []),
            "macro_surprises": state.get("macro_released_3h_surprises", []),
            "usage": (trigger or {}).get("usage"),
            "prompt_stats": (trigger or {}).get("prompt_stats"),
            "context": state.get("context"),
        },
        "pre_entry_rejects": recent_rejects[-3:],
        "timeline": timeline,
        "candles": prev_candles or (fetch_trade_candles(inst, ts_open, ts_close) if ts_open and ts_close else []),
    }
    used = 0
    if dossier["complete"] and debrief_budget > 0:
        line = make_debrief(dossier)
        if line:
            dossier["debrief"] = line
            used = 1
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(dossier, f, separators=(",", ":"))
    os.replace(tmp, path)
    return dossier, used, (1 if dossier["candles"] else 0)


def build_jev_latest(events):
    latest = None
    for e in reversed(events):
        if e.get("event") == "jev":
            latest = e
            break
    if not latest:
        return None
    ans = latest.get("answers") or {}
    ba = ans.get("best_action") or {}
    probs = ba.get("probabilities") or {}
    state = latest.get("state") or {}
    pairs = state.get("pairs") or {}
    rows = []
    for inst, p in pairs.items():
        base = inst.split("-")[0].lower()
        noul = (ans.get("p_up_%s" % base) or {}).get("noul")
        rows.append({
            "inst": inst,
            "p_buy": _p_directional(probs, base),
            "p_long": probs.get("long_%s" % base),
            "p_short": probs.get("short_%s" % base),
            "two_way": bool(probs.get("long_%s" % base) is not None
                            or probs.get("short_%s" % base) is not None),
            "noul": noul,
            "chg_30min_pct": p.get("chg_30min_pct"),
            "chg_4h_pct": p.get("chg_4h_pct"),
            "chg_7d_pct": p.get("chg_7d_pct"),
            "range30_pos_pct": p.get("range30_pos_pct"),
            "spread_pct": p.get("spread_pct"),
            "bracket": p.get("bracket"),
            # stocks-era pair context (None for the retired OKX/spot shapes)
            "day_chg_pct": p.get("day_chg_pct"),
            "headline": p.get("headline"),
            "impact": p.get("impact"),
            "target_pct": p.get("target_pct"),
            "stop_pct": p.get("stop_pct"),
        })
    rows.sort(key=lambda r: -(r.get("p_buy") or 0))
    choice = ba.get("choice", "no_trade")
    p_no = probs.get("no_trade")
    p_choice = probs.get(choice) if choice != "no_trade" else p_no
    margin = round(p_choice - p_no, 3) if (p_choice is not None and p_no is not None) else None
    chosen_inst = None
    chosen_noul = None
    chosen_side = latest.get("_perp_side")
    if choice != "no_trade":
        base = _choice_base(choice)
        if base:
            for inst in pairs:
                if inst.split("-")[0].lower() == base:
                    chosen_inst = inst
                    chosen_noul = (ans.get("p_up_%s" % base) or {}).get("noul")
                    break
    # Engine bars: PARSED FROM ENGINE SOURCE (single source of truth).
    # Stocks era (live): the halogen news call is scored against CONF_FLOOR +
    # the impact gate from alpaca_stocks.py — there is no margin/noul concept.
    # OKX/spot era (retired panels): the historical conjunctive bar
    #   edge_ok = (margin >= MARGIN_BAR or conf >= CONF_BAR) and conf >= CONF_FLOOR
    #   fire    = edge_ok and noul >= NOUL_BAR
    conf = ba.get("confidence")
    is_stocks = latest.get("engine") == "stocks"
    if is_stocks:
        try:
            _src = open(os.path.join(BASE, LIVE_ENGINE)).read(32768)
            _m = re.search(r'^CONF_FLOOR\s*=\s*([0-9.]+)', _src, re.M)
            CFLOOR = float(_m.group(1)) if _m else 0.60
        except Exception:
            CFLOOR = 0.60
        MBAR = CBAR = NBAR = None
        impact = None
        for p in (pairs or {}).values():
            if p.get("impact"):
                impact = p.get("impact")
                break
        if chosen_inst:
            bar_conf = (conf is not None and conf >= CFLOOR)
            impact_ok = impact in ("high", "medium")
            fired = bool(bar_conf and impact_ok)
            bar_margin = bar_noul = None
            conf_floor_ok = bar_conf
            verdict_ok = fired
        else:
            bar_margin = bar_conf = bar_noul = None
            conf_floor_ok = None
            impact_ok = None
            fired = False
            verdict_ok = False
        criteria = {"margin_bar": None, "conf_bar": None, "conf_floor": CFLOOR,
                    "noul_bar": None, "margin_ok": bar_margin, "conf_ok": bar_conf,
                    "noul_ok": bar_noul, "conf_floor_ok": conf_floor_ok,
                    "impact": impact, "impact_ok": impact_ok,
                    "fire": verdict_ok, "book": "stocks",
                    "engine_source": LIVE_ENGINE}
    else:
        MBAR, CBAR, CFLOOR, NBAR = _engine_bars(
            "okx_perp.py" if latest.get("ccy") == "USD" else "okx_jev.py")
        if chosen_inst:
            bar_margin = (margin is not None and margin >= MBAR)
            bar_conf = (conf is not None and conf >= CBAR)
            conf_floor_ok = (conf is not None and conf >= CFLOOR)
            bar_noul = (chosen_noul is not None and chosen_noul >= NBAR)
            fired = (bar_margin or bar_conf) and conf_floor_ok
            verdict_ok = bool(fired and bar_noul)
        else:
            bar_margin = bar_conf = bar_noul = None
            fired = False
            verdict_ok = False
        criteria = {"margin_bar": MBAR, "conf_bar": CBAR, "conf_floor": CFLOOR,
                    "noul_bar": NBAR,
                    "margin_ok": bar_margin, "conf_ok": bar_conf, "noul_ok": bar_noul,
                    "fire": verdict_ok}
    # what actually happened right after (open OR no_trade veto within 3 min)?
    action = None
    lts = parse_ts(latest.get("ts", ""))
    if chosen_inst and lts:
        for e in events:
            ets = parse_ts(e.get("ts", ""))
            if not ets or not (0 <= (ets - lts).total_seconds() <= 180):
                continue
            if e.get("event") == "open" and e.get("inst") == chosen_inst:
                action = {"type": "opened", "ts": e.get("ts"), "fill_px": e.get("fill_px"),
                          "stake": e.get("stake"), "entry_type": e.get("entry_type"),
                          "text": "ORDER SENT — %s filled @ %s (%s%s, %s entry)" % (
                              e.get("inst"), e.get("fill_px"), _sym(e), e.get("stake"), e.get("entry_type"))}
                break
            if e.get("event") == "no_trade":
                why = e.get("why", "")
                action = {"type": "blocked", "ts": e.get("ts"), "why": why,
                          "text": "BLOCKED BY RISK LAYER — %s" % why}
                break
    usage = latest.get("usage") or {}
    ps = latest.get("prompt_stats") or {}
    return {
        "ts": latest.get("ts"),
        "choice": choice,
        "chosen_inst": chosen_inst,
        "chosen_side": chosen_side or _choice_side(choice),
        "ccy": latest.get("ccy") or "EUR",
        "confidence": conf,
        "margin": margin,
        "noul": chosen_noul,
        "probabilities": probs,
        "pairs": rows,
        "criteria": criteria,
        "action": action,
        "tokens": {"in": usage.get("input_tokens"), "out": usage.get("output_tokens"),
                   "state_chars": ps.get("state_chars"), "n_pairs": ps.get("n_pairs")},
        "cash_eur": state.get("cash_eur"),
        "stake_eur": state.get("stake_eur"),
        "funding_bps": state.get("market_funding_bps"),
        "open_positions": state.get("open_positions") or [],
        # stocks-era context (None for retired shapes)
        "headline": latest.get("headline"),
        "rationale": latest.get("rationale"),
        "engine": latest.get("engine"),
    }


def build_jev_history(events, limit=40):
    out = []
    for e in events:
        if e.get("event") != "jev":
            continue
        ba = (e.get("answers") or {}).get("best_action") or {}
        probs = ba.get("probabilities") or {}
        choice = ba.get("choice", "?")
        p_no = probs.get("no_trade")
        p_c = probs.get(choice)
        ans = e.get("answers") or {}
        noul = None
        m = re.match(r"(?:buy|long|short)_(.+)", choice or "")
        if m:
            noul = (ans.get("p_up_%s" % m.group(1)) or {}).get("noul")
        out.append({
            "ts": e.get("ts"), "choice": choice, "conf": ba.get("confidence"),
            "margin": round(p_c - p_no, 3) if (p_c is not None and p_no is not None) else None,
            "noul": noul,
            "tok": (e.get("usage") or {}).get("input_tokens"),
            "engine": e.get("engine"),
            "impact": next((p.get("impact") for p in ((e.get("state") or {}).get("pairs") or {}).values()
                            if p.get("impact")), None),
        })
    return out[-limit:][::-1]


def _yahoo_chart(sym, params):
    """One keyless Yahoo Finance chart call. Returns the first result dict or
    None. Replaced the OKX public ticker/candle endpoints at the 2026-11-19
    venue change — the deck now tracks US stocks, so the market feed must too."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%s?%s" % (
        urllib.parse.quote(sym), params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (obekt-terminal)"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read().decode())
    res = (data.get("chart") or {}).get("result") or []
    return res[0] if res else None


def fetch_tickers(extra_insts=()):
    """Stock marquee quotes (keyless Yahoo Finance, cached in ticker_cache).
    chg24h_pct is the regular-session day change vs previous close — the stock
    equivalent of the old 24h crypto change. Key names are kept for the UI."""
    wanted = list(dict.fromkeys(list(MARQUEE_INSTS) + list(extra_insts)))
    rows = {}
    for sym in wanted:
        try:
            res = _yahoo_chart(sym, "interval=1d&range=1d")
            meta = (res or {}).get("meta") or {}
            last = float(meta.get("regularMarketPrice") or 0)
            # With range=1d, chartPreviousClose is the prior trading session's
            # close (with range=5d it was 5 sessions back, inflating daily %).
            prev = float(meta.get("previousClose") or meta.get("chartPreviousClose") or 0)
            if not last:
                continue
            rows[sym] = {
                "inst": sym, "last": last,
                "chg24h_pct": round(100 * (last - prev) / prev, 2) if prev else None,
                "high24": float(meta.get("regularMarketDayHigh") or 0),
                "low24": float(meta.get("regularMarketDayLow") or 0),
                "vol24h_eur": int(meta.get("regularMarketVolume") or 0),  # historical key; shares
            }
        except Exception as ex:
            print("ticker fetch failed %s: %s" % (sym, ex), file=sys.stderr)
    if rows:
        out = [rows[i] for i in MARQUEE_INSTS if i in rows]
        # keep any extra (open-position) symbols too, for the position panel
        out += [rows[i] for i in wanted if i not in MARQUEE_INSTS and i in rows]
        with open(TICKER_CACHE, "w") as f:
            json.dump({"ts": time.time(), "tickers": out,
                       "px": {i: rows[i]["last"] for i in rows}}, f)
        return out, {i: rows[i]["last"] for i in rows}
    c = _load_json(TICKER_CACHE) or {}
    return c.get("tickers", []), c.get("px", {})


def fetch_candles(inst, bar="5m", limit=36):
    """Last N 5m closes for a stock symbol (keyless Yahoo Finance). Returns
    [close,...] oldest→newest; [] on failure (sparks/charts degrade quietly)."""
    try:
        res = _yahoo_chart(inst, "interval=5m&range=1d")
        q = ((res or {}).get("indicators") or {}).get("quote") or [{}]
        closes = [float(c) for c in (q[0].get("close") or []) if c is not None]
        return closes[-limit:]
    except Exception:
        return []


def fetch_sparks(insts, limit=24):
    """Mini price series for the marquee (keyless, cached in ticker_cache)."""
    out = {}
    for inst in insts:
        out[inst] = fetch_candles(inst, "5m", limit)
    return out


def build_positions(positions_raw, px):
    out = []
    now = _now()
    for inst, meta in (positions_raw or {}).items():
        if not isinstance(meta, dict):
            continue
        qty = meta.get("qty") or meta.get("sz")
        entry = (meta.get("entry_ref") or meta.get("entry_px") or meta.get("avgPx")
                 or meta.get("open_px"))
        last = px.get(inst)
        upc = upnl = None
        if last and entry:
            upc = round(100 * (float(last) - float(entry)) / float(entry), 2)
            upnl = round(float(qty or 0) * (float(last) - float(entry)), 2)
        ots = parse_ts(meta.get("opened_ts", ""))
        age_min = round((now - ots).total_seconds() / 60, 1) if ots else None
        candles = fetch_candles(inst)
        out.append({
            "inst": inst, "qty": qty, "entry_px": entry, "last_px": last,
            "upc": upc, "upnl_eur": upnl, "hwm_pct": meta.get("hwm_pct"),
            "age_min": age_min, "stake_eur": round(meta.get("stake") or 0, 2),
            "entry_type": meta.get("entry_type"), "jev_conf": meta.get("jev_conf"),
            "jev_noul": meta.get("jev_noul"), "candles_5m": candles,
            "opened_ts": meta.get("opened_ts") or meta.get("ts"),
            "bracket": meta.get("bracket"), "algo_ok": meta.get("algo_ok"),
        })
    return out


def build_commentary(jev_latest, stats, equity, news, sentiment, trips, positions=None,
                     perp=None, retired=None):
    """LLM desk note via self-hosted LiteLLM relay. Cached + rate-limited.

    `stats`/`equity`/`trips` describe the LIVE book. `retired` carries the retired
    spot book's OWN frozen stats/equity/trips. They must stay separate: passing the
    live values into the retired_spot_* payload keys publishes perp USD numbers as
    spot's final EUR record (it did — "4 closed trades, net -0.59 EUR" instead of
    132 trades / -21.03 EUR), which is a wrong number, not a missing one.
    """
    cache = _load_json(COMMENTARY_CACHE, {}) or {}
    retired = retired or {}
    r_stats = retired.get("stats") or {}
    r_equity = retired.get("equity") or {}
    r_trips = retired.get("trades") or []
    perp = perp or {}
    perp_positions = perp.get("positions") or []
    perp_stats = perp.get("stats") or {}
    # True when the spot book has been decommissioned: the payload then reports
    # the live stocks book as "today" and labels every OKX number as frozen history.
    _spot_retired = SPOT_BOOK_RETIRED
    # Description constants come from the LIVE engine source / parsed params —
    # never transcribed (the OKX era proved transcription drifts).
    _p = _live_params()
    _ver = _versions().get("stocks") or "unknown"
    _dec_model = _live_llm_model()
    _engine_desc = (
        "The engine (alpaca_stocks.py, " + _ver + "): NEWS is the signal. Each 5-min cycle polls the "
        "Alpaca News API + Yahoo per-ticker RSS for fresh headlines (<=" + str(int(_p.get("NEWS_WINDOW_MIN") or 90)) + " min old) on a fixed "
        + str(len(_stocks_universe()) or 60) + "-name US-stock universe; "
        "fresh headlines become candidates after deterministic pre-filters (<=3 tagged symbols, "
        "roundup/op-ed/clickbait/PR/rumor rejection, " + str(int(_p.get("STORY_DEDUPE_H") or 48)) + "h cross-cycle story dedupe, "
        "and max " + str(int(_p.get("MAX_ENTRIES_PER_SYM_DAY") or 1)) + " entry per symbol per trading day). "
        "The self-hosted " + _dec_model + " LLM reads ONE headline + summary + price context "
        "+ broad market regime (SPY/QQQ day change) per candidate and returns STRICT TYPED JSON "
        "{action: buy|no_trade, confidence, impact, horizon_hours, rationale} — catalyst "
        "classification ONLY; exit levels are NOT model outputs. "
        "Any transport, malformed-JSON, or schema failure FAILS CLOSED to no_trade (no regex fallback). "
        "The LLM never sizes positions and never overrides a gate — CODE owns risk: regular-market-hours clock (09:30-16:00 ET), "
        "broad-tape risk-off gate (blocks new longs when SPY <= " + fmt_pct(_p.get("SPY_FLOOR_PCT"), -1.0)
        + "% or QQQ <= " + fmt_pct(_p.get("QQQ_FLOOR_PCT"), -1.25) + "%), "
        "spread/staleness/ask-vs-last gates, positive tape confirmation (day change >= +"
        + fmt_pct(_p.get("MIN_DAY_CHG_PCT"), 0.5) + "%) and chase guard (<= +"
        + fmt_pct(_p.get("CHASE_CAP_PCT"), 3.5) + "% on the day), "
        "confidence >= " + fmt_pct(_p.get("CONF_FLOOR"), 0.55) + " and impact not low, "
        "60m post-TP / 240m post-SL re-entry cooldown and no pyramiding (a held symbol is never re-entered), "
        "MAX_OPEN=" + str(int(_p.get("MAX_OPEN") or 3)) + " slots, cash-clamped fractional sizing "
        "(min(equity*" + fmt_pct(_p.get("MAX_NOTIONAL_FRAC"), 0.96) + "/" + str(int(_p.get("MAX_OPEN") or 3)) + ", cash*" + fmt_pct(_p.get("MAX_NOTIONAL_FRAC"), 0.96) + ") per leg, decremented per fill), "
        "TP/SL brackets COMPUTED BY CODE from the symbol's measured " + str(int(_p.get("ATR_SESSIONS") or 14)) + "-session completed daily ATR (sort=desc, split-adjusted) "
        "(SL = " + fmt_pct(_p.get("ATR_SL_FRAC"), 0.35) + " x ATR%, clamped " + fmt_pct(_p.get("SL_MIN"), 0.7) + "-"
        + fmt_pct(_p.get("SL_MAX"), 3.0) + "%; TP = " + fmt_pct(_p.get("TP_SL_RATIO"), 1.5) + " x SL, clamped "
        + fmt_pct(_p.get("TP_MIN"), 1.05) + "-" + fmt_pct(_p.get("TP_MAX"), 4.5) + "%) plus trailing protection at "
        + str(int(round(float(_p.get("TRAIL_ARM_FRAC") or 0.55) * 100))) + "% of TP — fractional orders cannot carry "
        "server-side brackets, so a dedicated 60s exit-only timer polls broker NBBO current_price whenever positions are open; "
        + str(int(_p.get("MAX_HOLD_H") or 6)) + "h time exit, "
        "15m opening settle (no entries or time-exits before 09:45 ET), dynamic close cutoffs from /v2/clock next_close "
        "(no entries <=30m to close, FLAT EVERYTHING <=10m to close — handles half-days automatically), -"
        + fmt_pct(_p.get("DAILY_LOSS_PCT"), 8) + "% daily equity "
        "breaker with UTC-rollover auto-clear, STOP/STOP_PERP kill files, orphan reconciliation. "
        "LONG-ONLY, commission-free stocks (tiny sell-side SEC/TAF regulatory fee on closes), "
        "fractional shares, small experimental capital (live_equity.capital_put_in is authoritative). "
        "Honest EV: no demonstrated edge yet — the "
        "OKX fade edge was venue-specific and does NOT transfer; prior stock versions v12 (34 closes, -$0.09) "
        "and v13.1 (40 closes, -$0.24 after Dec 10 Fed-hike sell-off) were replaced per the operator's standing rule. "
        "This " + _ver + " release carries a pre-registered kill-gate (30 closed trades OR 14 calendar days, whichever first; "
        "live realized net <= 0 -> replace).\n\n"
    )
    perp_open = [{
        "book": "STOCKS", "inst": p.get("inst"), "side": p.get("side"),
        "entry": p.get("entry_ref"), "notional_usd": p.get("notional_usd"),
        "upc_pct": p.get("upc"),
    } for p in perp_positions]
    _lj = perp.get("last_jev") or {}
    _lnt = perp.get("last_no_trade") or None
    _halted_now = os.path.exists(os.path.join(BASE, "STOP")) or os.path.exists(os.path.join(BASE, "STOP_PERP"))
    _mkt_open_now = perp.get("market_open")
    payload_txt = json.dumps({
        "trading_state": {
            "mode": ENGINE["mode"],
            "venue": "Alpaca US equities — the ONE live book",
            "live_capital": True,
            # authoritative flags from the engine snapshot; dry=true means a
            # dry-run (no orders), otherwise the engine trades live.
            "dry": bool(perp.get("dry")),
            "halted": _halted_now,
            "market_open": _mkt_open_now,
            "status_ts_utc": perp.get("status_ts"),
            "last_no_trade": _lnt,
            "regular_hours_et": "09:30-16:00 (15m opening settle until 09:45 ET)",
            "spot_book_status": ENGINE.get("spot_book", {}).get("status"),
            "spot_book_why": ENGINE.get("spot_book", {}).get("why"),
            "okx_book_status": ENGINE.get("okx_book", {}).get("status"),
            "okx_book_why": ENGINE.get("okx_book", {}).get("why"),
            "spot_open_positions": len(positions or []),
            "stocks_open_positions": len(perp_positions),
            "open_positions": len(positions or []) + len(perp_positions),
            "stocks_halted": perp.get("halted"),
            "strategy": perp.get("strategy") or "news",
            # day_trades = the LIVE stocks book's count (both OKX books are frozen)
            "day_trades": perp_stats.get("day_trades"),
            "day_trades_book": "live stocks book",
        },
        # these two are the RETIRED spot book's numbers — relabelled so they are
        # never read as current account state (live_equity above is the truth)
        "retired_spot_equity_series": r_equity,
        "retired_spot_stats": {k: r_stats.get(k) for k in ("trades_all", "win_rate_pct", "net_all_eur",
                                        "profit_factor", "fees_all_eur")},
        # the RETIRED OKX X-Perp book's FINAL record — frozen history, baked
        # from the full OKX-era log at cutover. Never narrate as current.
        "retired_okx_record": {k: OKX_RETIRED_RECORD.get(k) for k in (
            "label", "status", "venue", "engine_version_final", "first_ts", "last_close_ts",
            "trades_closed", "win_rate_pct", "net_usd", "net_usd_approx", "net_pct",
            "capital_usd", "longs", "shorts", "why")},
        # key name 'perp_book' is HISTORICAL (telemetry filenames stayed perp_*);
        # its contents are the LIVE Alpaca stocks book.
        "perp_book": {
            "venue": "Alpaca US equities",
            "open_positions": perp_open,
            "equity_usd": perp.get("usdc_equity"),
            "last_call": _lj and {
                "ts": _lj.get("ts"), "choice": _lj.get("choice"),
                "chosen_side": _lj.get("chosen_side"),
                "conf": _lj.get("conf"), "headline": _lj.get("headline")},
            "closed_trades": perp_stats.get("trades_all"),
            "realized_pct": perp_stats.get("net_all_pct"),
        },
        # LIVE decision stream = the stocks book's last halogen news call. This
        # is the only thing to call "the latest decision"; every retired_* call
        # is a frozen historical artifact.
        "live_decision": _lj and {
            "book": "STOCKS (LIVE)",
            "ts": _lj.get("ts"),
            "choice": _lj.get("choice"),
            "inst": _lj.get("chosen_inst"),
            "side": _lj.get("chosen_side"),
            "conf": _lj.get("conf"),
            "headline": _lj.get("headline"),
            "rationale": _lj.get("rationale"),
            "impact": _lj.get("impact"),
            "probabilities": _lj.get("probabilities"),
            "gate_verdict": (_lj.get("criteria") or {}).get("fire"),
        },
        # The retired spot book's FINAL logged call — explicitly labelled as
        # historical. Never describe it as the current decision or intent.
        "retired_spot_last_call": jev_latest and {
            "book": "SPOT (RETIRED — historical record only, not trading)",
            "ts": jev_latest["ts"], "choice": jev_latest["choice"],
            "inst": jev_latest["chosen_inst"], "conf": jev_latest["confidence"],
            "margin": jev_latest["margin"], "noul": jev_latest["noul"],
            "probabilities": jev_latest["probabilities"]},
        "live_equity": {"equity_usd": perp.get("usdc_equity"),
                        "account_total_usd": perp.get("account_total_usd"),
                        "capital_put_in": perp_stats.get("capital_usd"),
                        "realized_usd_all_time": perp_stats.get("net_all_usd"),
                        "realized_pct_all_time": perp_stats.get("net_all_pct"),
                        "today_trades": perp_stats.get("day_trades"),
                        "today_pnl_pct": perp_stats.get("day_pnl_pct")},
        "retired_spot_record": {
            "status": ENGINE.get("spot_book", {}).get("status"),
            "trades_closed": r_stats.get("trades_all"),
            "win_rate_pct": r_stats.get("win_rate_pct"),
            "net_eur": r_stats.get("net_all_eur"),
            "net_pct_of_launch": r_stats.get("net_all_pct"),
            "profit_factor": r_stats.get("profit_factor"),
            "fees_eur": r_stats.get("fees_all_eur"),
        },
        # spot closed trips, labelled as history (ONLY from the retired stream)
        "recent_trades_retired_spot": [
            {k: t[k] for k in ("inst", "upc", "net_eur", "reason", "close_ts") if k in t}
            for t in r_trips[-6:]],
        # the LIVE stocks book's recent closed trades
        "recent_trades_live_stocks": [
            {"inst": t.get("inst"), "upc": t.get("upc"), "net_usd": t.get("net_eur"),
             "reason": t.get("reason"), "close_ts": t.get("close_ts")}
            for t in trips[-6:]],
        # fresh stock-news headlines — the LIVE book's actual signal
        "news": news[:6],
    }, separators=(",", ":"))
    h = hashlib.sha256(payload_txt.encode()).hexdigest()
    age = time.time() - (cache.get("ts") or 0)
    if cache.get("hash") == h and age < COMMENTARY_MAX_AGE_S * 4:
        return cache.get("out")
    # The rate limit must only apply when nothing MATERIAL changed. Position
    # count, breaker state, halt flag, and market_open transitions are all
    # material: when the US market opens at 09:30 ET (or closes at 16:00 ET),
    # the desk note must flip immediately instead of contradicting the top bar
    # for up to COMMENTARY_MIN_INTERVAL_S.
    n_pos_now = len(perp_open or []) + len(positions or [])
    breaked_now = bool((perp or {}).get("breaked"))
    material = (
        (cache.get("n_pos") != n_pos_now)
        or (cache.get("breaked") != breaked_now)
        or (cache.get("market_open") != _mkt_open_now)
        or (cache.get("halted") != _halted_now)
    )
    if age < COMMENTARY_MIN_INTERVAL_S and cache.get("out") and not material:
        return cache.get("out")

    key = os.environ.get(LLM_KEY_ENV, "")
    # local servers (llama.cpp/LM Studio) need no key; send a dummy bearer then
    if not key:
        if LLM_URL.startswith(("http://localhost", "http://127.0.0.1")):
            key = "***"
        else:
            print("no LLM key in env — skipping desk note", file=sys.stderr)
            return cache.get("out")
    prompt = (
        "You are the desk commentator for OBEKT TERMINAL, the live observation dashboard of a "
        "LIVE autonomous US-STOCK trading system trading REAL capital on ALPACA, 5-min cycles "
        "(plus 60s exit-only polling while any position is open). "
        "It runs ONE live book: ALPACA US EQUITIES — LONG-ONLY, fractional shares, commission-free "
        "(tiny sell-side SEC/TAF regulatory fees on closes), USD cash, no leverage, small experimental "
        "capital (~$124 at the 2026-11-19 cutover; live_equity.capital_put_in is authoritative). "
        "Entries happen ONLY in regular market hours (09:30-16:00 ET, after the 09:45 ET 15m opening settle); "
        "outside them the engine scans news and waits for the next open — a closed market is a NORMAL state, "
        "not a malfunction. "
        "ALWAYS check trading_state.market_open FIRST: true means regular US trading hours are OPEN RIGHT NOW; "
        "false means the market is CLOSED RIGHT NOW. Never claim the market is closed when market_open is true, "
        "or open when market_open is false. Check trading_state.last_no_trade for the latest cycle's exact "
        "stand-aside reason (e.g. opening settle wait, SPY/QQQ risk-off gate, no candidates), and compare "
        "live_decision.ts against trading_state.status_ts_utc — if live_decision is from an earlier session/day, "
        "refer to it as the last prior-session call rather than today's action. "
        "The strategy is NEWS-DRIVEN: fresh stock-news headlines (Alpaca News API + Yahoo RSS) are the signal; "
        "the self-hosted " + _dec_model + " LLM returns strict typed JSON buy/no_trade decisions with confidence and "
        "impact (catalyst classification only — malformed JSON fails closed, and it does NOT set exit levels); "
        "deterministic CODE gates own all risk (SPY/QQQ broad-tape regime gate, pre-LLM clickbait/roundup/op-ed "
        "filter + 48h story dedupe, spread/staleness, +0.5% positive tape confirmation & <=3.5% chase cap, "
        "confidence floor, impact, 1 entry/symbol/day, slot limits, 60m post-TP / 240m post-SL cooldown, "
        "no pyramiding) and the engine manages TP/SL brackets COMPUTED FROM THE SYMBOL'S MEASURED VOLATILITY "
        "(14-session ATR) plus trailing protection at 55% TP, 60s NBBO exit polling while open, a 6h time exit, "
        "15m opening settle (09:45 ET), dynamic close cutoffs from /v2/clock next_close (no entries <=30m, "
        "FLAT <=10m — half-day safe), and a -8% daily equity breaker. The LLM never sizes or overrides a gate. "
        "TWO retired books are FROZEN HISTORY on this dashboard: (1) the OKX X-PERP book "
        "(2026-10-15 → 2026-11-19, two-way crypto perps, final engine v10.0-fade) and (2) the OKX "
        "SPOT EUR book (2026-09-28 → 2026-10-15). The whole OKX era ended 2026-11-19 by operator "
        "directive — the venue moved to Alpaca US stocks. trading_state.okx_book_status and "
        "spot_book_status say so; retired_okx_record carries the X-Perp book's FINAL numbers. "
        "Do not describe either OKX book as live, paused, waiting or idle; if you mention them at "
        "all, describe them as retired with their final record. No crypto is traded anymore. "
        "CRITICAL — read the payload keys by their labels: live_decision, live_equity and perp_book "
        "(historical key name — its contents are the LIVE STOCKS book) are the CURRENT system. "
        "Keys prefixed retired_ (retired_okx_record, retired_spot_last_call, retired_spot_record, "
        "retired_spot_stats, retired_spot_equity_series, recent_trades_retired_spot) are FROZEN "
        "HISTORY. Never present a retired call or record as the latest decision or current intent. "
        "When you refer to 'the latest decision', mean live_decision (the " + _dec_model + " news call). "
        "If live_decision has no inst, the model chose no_trade and the engine is standing aside — "
        "that is a real, correct state, not missing data. Few or zero trades in a day is normal "
        "gate selectivity (fresh high-impact news is rare), not a mode change. "
        "The dashboard displays telemetry read-only, but the ENGINE behind it places real orders. "
        "The trading_state block is authoritative: dry=true means a dry-run with zero orders; "
        "halted=true means a kill switch is on; otherwise it is trading live. NEVER invent modes "
        "(no 'demo', 'paper', 'showcase' or 'read-only trading' unless dry=true literally says so). "
        "open_positions is the live stocks book's count; perp_book.open_positions lists each open "
        "stock position (all long). "
        + _engine_desc +
        "LIVE SYSTEM SNAPSHOT (UTC):\n" + payload_txt + "\n\n"
        "Write for sophisticated visitors who might hire the sysop to build one. Rules: "
        "reference ONLY facts in the snapshot, no invented numbers, no invented modes or states, "
        "no financial advice, terse terminal voice. If capital_put_in is 0 the cutover funding "
        "figure is not confirmed yet — say realized % is pending the capital base, do not invent one. "
        "Reply STRICT JSON: {\"desk_note\": \"<3-5 sentences: tape read, what the engine is doing and why, "
        "risk posture>\", \"decision_line\": \"<ONE line <=110 chars explaining the latest news decision or "
        "why the engine is flat>\"}"
    )
    try:
        body = json.dumps({
            "model": LLM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1536, "temperature": 0.4,
            "reasoning_effort": "none",
        }).encode()
        req = urllib.request.Request(LLM_URL, data=body, headers={
            "Content-Type": "application/json", "Authorization": "Bea" + "rer " + key})
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.loads(r.read().decode())
        txt = (resp["choices"][0]["message"].get("content") or "").strip()
        txt = re.sub(r"^```(json)?|```$", "", txt, flags=re.M).strip()
        if not txt.startswith("{") and "{" in txt and "}" in txt:
            txt = txt[txt.find("{"):txt.rfind("}") + 1]
        out = json.loads(txt)
        if not isinstance(out.get("desk_note"), str):
            raise ValueError("bad shape")
        out["model"] = LLM_MODEL
        out["generated"] = _now().isoformat()
        with open(COMMENTARY_CACHE, "w") as f:
            json.dump({"hash": h, "ts": time.time(), "out": out,
                       # recorded so the next build can tell a MATERIAL change
                       # (position opened/closed, breaker tripped, market open/close,
                       # halt toggled) from noise and bypass the rate limit immediately.
                       "n_pos": n_pos_now, "breaked": breaked_now,
                       "market_open": _mkt_open_now, "halted": _halted_now}, f)
        return out
    except Exception as ex:
        print("LLM commentary failed: %s" % ex, file=sys.stderr)
        return cache.get("out") or {
            "desk_note": "Desk note unavailable — LLM relay offline. Engine telemetry below is live and unaffected.",
            "decision_line": "COMMENTARY FEED DEGRADED — SHOWING RAW TELEMETRY",
            "model": LLM_MODEL, "generated": _now().isoformat()}


def build_perp(shared_trips=None):
    """The LIVE book panel. Since the 2026-11-19 venue change this is the ALPACA
    US-STOCKS news book (alpaca_stocks.py); the function/file names are historical
    (the engine reuses perp_log.jsonl / perp_positions.json / perp_status.json and
    the perp_* event vocabulary on purpose, so this adapter keeps working).
    Returns a compact block for a dedicated deck panel; None-safe if the engine
    has never run.

    `shared_trips` is the round-trip list already built by the shared matcher in
    build(). Passing it in avoids a SECOND independent open/close pairing of the
    same log — two matchers is how the panels end up disagreeing with each other.
    """
    events = read_perp_log()
    if not events:
        return None

    if shared_trips is not None:
        trips = shared_trips
    else:
        trips = build_round_trips(normalize_perp_events(events), "USD", STOCKS_CAPITAL_USD)
    # `net_usd` is the canonical key for this panel; the shared matcher names the
    # same value net_eur (a historical identifier meaning "book currency").
    for t in trips:
        t["net_usd"] = t.get("net_usd", t.get("net_eur"))
        t["notional_usd"] = t.get("notional_usd", t.get("stake_eur"))
    longs = [t for t in trips if t.get("side") == "long"]
    shorts = [t for t in trips if t.get("side") == "short"]
    wins = [t for t in trips if (t.get("net_usd") or 0) > 0]
    # Equity curve in % of CAPITAL PUT INTO THE LIVE BOOK AS OF EACH TRADE — not
    # a sum of per-trade net_pct (that mixes $8 and $130 notionals and is
    # meaningless). Injections raise the denominator, so they never show as gain.
    cum, run = [], 0.0
    for t in sorted([x for x in trips if x.get("close_ts")], key=lambda x: x["close_ts"]):
        run += (t.get("net_usd") or 0)
        base = _stocks_capital_at(t.get("close_ts"))
        cum.append(round(100 * run / base, 3) if base else 0.0)
    # all-time realized % uses the CURRENT capital base (money in the book now).
    # With the cutover placeholder still unfilled (base 0) this is None — honest.
    net_all_usd_val = sum((t.get("net_usd") or 0) for t in trips)
    net_all_pct = round(100 * net_all_usd_val / STOCKS_CAPITAL_USD, 2) if STOCKS_CAPITAL_USD else None

    # TODAY for the live book: realized USD from trades closed today, as a % of
    # the engine's own day_equity_start (re-based whenever capital moves, so this
    # stays meaningful across the consolidation). Unrealized on an open position
    # is NOT included — realized only, matching how the spot book reported.
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    day_trips = [t for t in trips if (t.get("close_ts") or "").startswith(today_utc)]
    day_net_usd = sum((t.get("net_usd") or 0) for t in day_trips)

    # live equity + open positions from the engine's own files (the stocks
    # engine reuses the perp_* filenames; key names are historical, money is USD)
    pmeta = _load_json(os.path.join(BASE, "perp_positions.json"), {}) or {}
    prank = _load_json(os.path.join(BASE, "perp_risk_state.json"), {}) or {}
    psnap = _load_json(os.path.join(BASE, "perp_status.json"), {}) or {}
    positions = []
    # live rows from perp_status.json carry last/upc (engine has creds; the
    # container does not) — prefer them, fall back to raw meta.
    live_by = {}
    for p in (psnap.get("positions") or []):
        if isinstance(p, dict) and p.get("inst"):
            live_by[p["inst"]] = p
    for inst, m in pmeta.items():
        if not isinstance(m, dict):
            continue
        lv = live_by.get(inst, {})
        positions.append({"inst": inst, "side": m.get("side"),
                          "entry_ref": m.get("entry_ref"), "contracts": m.get("contracts"),
                          "notional_usd": m.get("notional_usd") or lv.get("notional_usd"),
                          "bracket": m.get("bracket"),
                          "hwm_pct": m.get("hwm_pct"), "algo_ok": m.get("algo_ok"),
                          "opened_ts": m.get("opened_ts"), "jev_conf": m.get("jev_conf"),
                          "news_headline": m.get("news_headline"),
                          "news_rationale": m.get("news_rationale"),
                          "max_hold_h": m.get("max_hold_h"),
                          "last": lv.get("last"), "upc": lv.get("upc"),
                          "liq_px": lv.get("liq_px"), "upl": lv.get("upl"),
                          "lever": lv.get("lever")})
    last_mom = None
    for e in reversed(events):
        if e.get("event") == "mom_scan":
            last_mom = {"ts": e.get("ts"), "longs": e.get("longs"), "shorts": e.get("shorts"),
                        "n_universe": e.get("n_universe"), "n_ranked": e.get("n_ranked"),
                        # stocks-era scan context: news signal + day movers
                        "signal": e.get("signal"),
                        "n_fresh_headlines": e.get("n_fresh_headlines"),
                        "top": e.get("top"), "bottom": e.get("bottom")}
            break
    # universe: the stocks engine logs perp_universe events each scan and keeps
    # its fixed UNIVERSE in source; perp_universe.json (OKX era) is a fallback.
    _uni_syms = _stocks_universe()
    _last_univ_ev = next((e for e in reversed(events) if e.get("event") == "perp_universe"), None)
    puniv = _load_json(os.path.join(BASE, "perp_universe.json"), {}) or {}
    if _uni_syms:
        universe_list = _uni_syms
        universe_selected = (_last_univ_ev or {}).get("selected") or []
        universe_scanned_iso = (_last_univ_ev or {}).get("ts")
    else:
        universe_list = puniv.get("pairs", [])
        universe_selected = puniv.get("selected", [])
        universe_scanned_iso = (datetime.fromtimestamp(puniv.get("scanned"), timezone.utc).isoformat()
                                if puniv.get("scanned") else None)
    # market-open flag: prefer perp_status.json (written fresh every 5m cycle
    # from Alpaca /v2/clock) over mom_heartbeat (which only fires every ~30m),
    # picking whichever timestamp is newer so market open/close flips within
    # one cycle rather than lagging up to 30 minutes.
    _hb_ev = next(
        (e for e in reversed(events) if e.get("event") == "mom_heartbeat" and e.get("market_open") is not None),
        None,
    )
    _snap_open = psnap.get("market_open")
    _snap_ts = psnap.get("ts") or ""
    _hb_ts = (_hb_ev or {}).get("ts") or ""
    if _snap_open is not None and (_hb_ev is None or _snap_ts >= _hb_ts):
        _market_open = bool(_snap_open)
    elif _hb_ev is not None:
        _market_open = bool(_hb_ev.get("market_open"))
    else:
        _market_open = None
    _last_nt_ev = next((e for e in reversed(events) if e.get("event") == "perp_no_trade"), None)
    _last_no_trade = (
        {"ts": _last_nt_ev.get("ts"), "why": _last_nt_ev.get("why")}
        if _last_nt_ev else None
    )
    # breaker state: risk file (OKX shape) or the stocks STOP file content
    _breaked = prank.get("breaked")
    if _breaked is None:
        try:
            _stop_txt = open(os.path.join(BASE, "STOP")).read().strip()
            _breaked = _stop_txt.startswith("breaker")
        except Exception:
            _breaked = False
    last_jev = None
    for e in reversed(events):
        if e.get("event") == "perp_jev":
            _pairs = e.get("pairs") or []
            _p0 = _pairs[0] if _pairs else {}
            last_jev = {"ts": e.get("ts"), "choice": e.get("choice"), "conf": e.get("conf"),
                        "margin": e.get("margin"), "noul": e.get("noul"),
                        "chosen_inst": e.get("chosen_inst"), "chosen_side": e.get("chosen_side"),
                        "probabilities": e.get("probabilities") or {},
                        "pairs": _pairs,
                        "collateral_usdc": e.get("collateral_usdc"),
                        "budget_usd": e.get("budget_usd"),
                        # stocks-era decision context (the headline IS the signal)
                        "headline": e.get("headline") or _p0.get("headline"),
                        "rationale": e.get("rationale"),
                        "impact": _p0.get("impact"),
                        "day_chg_pct": _p0.get("day_chg_pct"),
                        "tokens": {"in": e.get("input_tokens"), "out": e.get("output_tokens")}}
            p_conf = e.get("conf")
            na = not e.get("chosen_inst")
            if e.get("engine") == "stocks":
                # Gate verdict scored against the STOCKS engine's own bars,
                # parsed from alpaca_stocks.py (never hardcoded): the engine
                # fires only when conf >= CONF_FLOOR AND impact != low (after
                # the deterministic pre-gates already passed).
                try:
                    _src = open(os.path.join(BASE, LIVE_ENGINE)).read(32768)
                    _m = re.search(r'^CONF_FLOOR\s*=\s*([0-9.]+)', _src, re.M)
                    pCFLOOR = float(_m.group(1)) if _m else 0.60
                except Exception:
                    pCFLOOR = 0.60
                _impact = _p0.get("impact")
                _conf_ok = None if na else (p_conf is not None and p_conf >= pCFLOOR)
                _impact_ok = None if na else (_impact in ("high", "medium"))
                last_jev["criteria"] = {
                    "margin_bar": None, "conf_bar": None,
                    "conf_floor": pCFLOOR, "noul_bar": None,
                    "margin_ok": None, "conf_ok": _conf_ok, "noul_ok": None,
                    "conf_floor_ok": _conf_ok,
                    "impact": _impact, "impact_ok": _impact_ok,
                    "confidence": p_conf,
                    "fire": False if na else bool(_conf_ok and _impact_ok),
                    "book": "stocks",
                    "engine_source": LIVE_ENGINE,
                }
            else:
                # legacy OKX shape (kept so an old log still renders honestly)
                pMBAR, pCBAR, pCFLOOR, pNBAR = _engine_bars("okx_perp.py")
                p_margin = e.get("margin")
                p_noul = e.get("noul")
                last_jev["criteria"] = {
                    "margin_bar": pMBAR, "conf_bar": pCBAR,
                    "conf_floor": pCFLOOR, "noul_bar": pNBAR,
                    "margin_ok": None if na else (p_margin is not None and p_margin >= pMBAR),
                    "conf_ok": None if na else (p_conf is not None and p_conf >= pCBAR),
                    "noul_ok": None if na else (p_noul is not None and p_noul >= pNBAR),
                    "confidence": p_conf,
                    "fire": False if na else bool(
                        ((p_margin is not None and p_margin >= pMBAR) or
                         (p_conf is not None and p_conf >= pCBAR))
                        and (p_conf is not None and p_conf >= pCFLOOR)
                        and (p_noul is not None and p_noul >= pNBAR)),
                    "book": "x-perp",
                    "engine_source": "okx_perp.py",
                }
            break
    # Strategy detection. Stocks era: the scan carries signal="news" — the
    # halogen calls ARE the live decisions, so a newer scan does not freeze the
    # last call (cycles without fresh candidates legitimately log no call).
    # Legacy OKX momentum kept the freshness rule: a Jev call older than the
    # latest momentum scan was a dead engine's artifact.
    _strategy = "jev"
    if last_mom and last_mom.get("signal") == "news":
        _strategy = "news"
    elif last_mom and (not last_jev or (last_mom.get("ts") or "") > (last_jev.get("ts") or "")):
        _strategy = "momentum"
        last_jev = None
    return {
        # version read from the LIVE engine source (never hardcoded)
        "engine": _perp_engine_version(),
        "strategy": _strategy,
        "last_mom": last_mom,
        "mom_anchor": (_load_json(os.path.join(BASE, "mom_state.json"), {}) or {}).get("last_rebalance_ts"),
        "venue": psnap.get("venue") or "Alpaca US equities",
        "halted": os.path.exists(os.path.join(BASE, "STOP")) or os.path.exists(os.path.join(BASE, "STOP_PERP")),
        "breaked": _breaked, "day": prank.get("day"),
        "dry": psnap.get("dry"),
        "market_open": _market_open,
        "last_no_trade": _last_no_trade,
        # key name usdc_equity is HISTORICAL — the value is Alpaca USD equity
        "usdc_equity": psnap.get("usdc_equity"),
        "eur_float": psnap.get("eur_float"),
        "account_total_usd": psnap.get("account_total_usd"),
        "collateral_ccy": psnap.get("collateral_ccy") or "USD",
        "status_ts": psnap.get("ts"),
        "universe": universe_list,
        "universe_selected": universe_selected,
        "universe_scanned": puniv.get("scanned"),
        "universe_scanned_iso": universe_scanned_iso,
        "positions": positions,
        "last_jev": last_jev,
        "trades": trips[-20:][::-1],
        "stats": {
            "trades_all": len(trips),
            "win_rate_pct": round(100 * len(wins) / len(trips), 1) if trips else None,
            "longs": len(longs), "shorts": len(shorts),
            "net_all_pct": net_all_pct,
            "net_all_usd": round(net_all_usd_val, 2),
            "capital_usd": STOCKS_CAPITAL_USD,
            "day_trades": len(day_trips),
            "day_net_usd": round(day_net_usd, 2),
            # % of the engine's own day_equity_start (re-based on capital moves)
            "day_pnl_pct": (round(100 * day_net_usd / float(prank.get("day_equity_start")), 2)
                            if prank.get("day_equity_start") else None),
            "day_equity_start": prank.get("day_equity_start"),
            "breaked": _breaked,
        },
        "cum_pnl_pct": cum,
    }


def build():
    t0 = time.time()
    # TWO event streams. `events` = the retired spot EUR book (frozen history).
    # `perp_events` = the LIVE book (Alpaca US stocks since 2026-11-19; the
    # engine reuses the perp_* filenames/vocabulary), normalized onto the same
    # generic event shapes so one set of tested builders serves both. Every
    # non-retired panel must read the LIVE book: pointing them at a retired log
    # makes the deck present dead-engine data as current (it did once — 15
    # panels frozen at the moment spot was disabled while claiming to be live).
    events = read_log()
    perp_raw = read_perp_log()
    perp_events = normalize_perp_events(perp_raw)
    live_events = perp_events if (SPOT_BOOK_RETIRED and perp_events) else events
    live_ccy = "USD" if (SPOT_BOOK_RETIRED and perp_events) else "EUR"
    live_base = STOCKS_CAPITAL_USD if live_ccy == "USD" else LAUNCH_EUR

    trips = build_round_trips(live_events, live_ccy, live_base)
    jev_events = [e for e in live_events if e.get("event") == "jev"]
    # dossiers for the trades shown in the ledger (cached; only new ones rebuild).
    # Debriefs cost one LLM call each — capped per build so 40 cached dossiers backfill
    # gradually without hammering the relay; new closed trades get one immediately.
    debrief_budget = DEBRIEFS_PER_RUN
    candle_budget = DOSSIER_CANDLE_BACKFILL
    for t in trips[-40:][::-1]:
        try:
            dos, used_d, used_c = build_dossier(t, live_events, jev_events, debrief_budget, candle_budget)
            debrief_budget -= used_d
            candle_budget -= used_c
            if dos.get("debrief"):
                t["debrief"] = dos["debrief"]
        except Exception as ex:
            print("dossier failed %s: %s" % (t.get("tid"), ex), file=sys.stderr)
    stats = build_stats(trips, live_events, live_ccy, live_base,
                        capital_base_fn=(_stocks_capital_at if live_ccy == "USD" else None))
    equity = build_equity(live_events, trips)
    jev_latest = build_jev_latest(live_events)
    jev_hist = build_jev_history(live_events)
    tape = build_tape(live_events)
    # the LIVE book's universe. Stocks era: fixed list parsed from the engine
    # source + the latest perp_universe scan event (the stocks engine does not
    # write perp_universe.json). Retired spot: its frozen universe.json.
    if live_ccy == "USD":
        _us = _stocks_universe()
        _ue = next((e for e in reversed(perp_raw) if e.get("event") == "perp_universe"), None)
        universe = {"n_stocks": len(_us), "stocks": _us,
                    "n_eur_pairs": None,
                    "selected": (_ue or {}).get("selected") or [],
                    "scanned_iso": (_ue or {}).get("ts")}
    else:
        universe = _load_json(os.path.join(BASE, "universe.json"), {}) or {}
    funnel = build_funnel(live_events, universe)
    scatter = build_scatter(live_events)
    risk = _load_json(os.path.join(BASE, "risk_state.json"), {}) or {}
    positions_raw = _load_json(os.path.join(BASE, "positions.json"), {}) or {}

    positions_raw_keys = [k for k in (positions_raw or {}) if isinstance((positions_raw or {}).get(k), dict)]
    tickers, px_map = fetch_tickers(extra_insts=positions_raw_keys)
    positions = build_positions(positions_raw, px_map)

    # Perp panel reuses the SAME round-trip matcher as every other live panel
    # (live_events are already the normalized perp stream when spot is retired).
    # Passing the shared list means one open/close pairing for the whole deck.
    perp = build_perp(shared_trips=(trips if live_ccy == "USD" else None))
    if isinstance(perp, dict) and perp.get("strategy") == "momentum":
        # v5.0-mom: a frozen Jev call must not present itself as the LIVE
        # decision (freshness rule). Momentum decisions surface via
        # perp.last_mom + the momentum rows in DECISION GATES.
        jev_latest = None

    # NEWS: the LIVE book's actual signal — fresh Alpaca News API headlines
    # written by the engine to stocks_news.json each scan (absent file → []).
    # The OKX-era crypto catalyst.json/social.json feeds are retired with the
    # venue and are no longer read.
    news = read_stocks_news()
    news_updated = max((n.get("ts") for n in news if n.get("ts")), default=None)
    # MACRO: source-honest publishing. The stocks news book decides on company
    # headlines; it does not inject an econ calendar. Never show the retired
    # spot engine's frozen macro as live context.
    macro = {"source": None, "upcoming": [], "surprises": []}
    if live_ccy == "USD":
        macro = {"source": "alpaca-news-headlines",
                 "upcoming": [], "surprises": [],
                 "note": ("The live book decides on fresh company headlines (Alpaca News API). "
                          "No econ-calendar is injected; macro releases reach the book only "
                          "insofar as they move the names it watches. The retired OKX spot "
                          "engine's econ-calendar gating is history.")}
    elif jev_latest:
        st = None
        for e in reversed(events):
            if e.get("event") == "jev":
                st = e.get("state") or {}
                break
        macro = {"source": "spot-engine-jev-state",
                 "upcoming": (st or {}).get("macro_events_24h", []),
                 "surprises": (st or {}).get("macro_released_3h_surprises", [])}

    # SENTIMENT: crypto Fear&Greed / CoinGecko / funding panels retired with the
    # OKX venue. Keys stay (None/empty) so the UI renders its retired notice
    # instead of crashing or showing stale crypto polls as live context.
    sentiment = {
        "fear_greed": None,
        "trending": [],
        "coins": {},
        "updated": None,
        "funding_bps": None,
        "retired_note": ("Crypto sentiment feeds (Fear&Greed, CoinGecko polls, perp funding) "
                         "retired 2026-11-19 with the OKX venue. The live book's context is "
                         "stock-news headlines — see the NEWS panel."),
    }

    # Retired spot book: publish its FINAL record, derived from the log — not
    # The retired spot book's FINAL record must be computed from the SPOT log.
    # `stats`/`trips` above now describe the LIVE book, so reusing them here would
    # publish perp numbers as spot's final ledger — a wrong attribution, not a
    # missing one. Compute the retired record from its own frozen stream, and give
    # the retired-labelled panels (PERFORMANCE / JEV CALL / universe) their own
    # frozen blocks so they can never render live perp data under a "SPOT RECORD"
    # heading.
    spot_trips = build_round_trips(events, "EUR", LAUNCH_EUR)
    spot_stats = build_stats(spot_trips, events, "EUR", LAUNCH_EUR) if spot_trips else {}
    spot_jev_latest = build_jev_latest(events) if SPOT_BOOK_RETIRED else None
    spot_universe = (_load_json(os.path.join(BASE, "universe.json"), {}) or {}) \
        if SPOT_BOOK_RETIRED else {}
    if SPOT_BOOK_RETIRED and not spot_universe:
        # the OKX archive may rename retired files (*_okx_retired pattern)
        spot_universe = _load_json(os.path.join(BASE, "universe_okx_retired.json"), {}) or {}
    spot_equity = build_equity(events, spot_trips) if SPOT_BOOK_RETIRED else {}
    # 10-24: header/version were STILL frozen at container-start values — the
    # ENGINE dict evaluates _engine_version()/_engine_header() at IMPORT time and
    # nothing re-called them per build (the 10-22 TTL fix made the reader lazy but
    # left this call site import-bound; build() only refreshed spot_book stats).
    # Observed: header v4.9.3-perp beside perp.engine v4.9.6-perp. Refresh here;
    # the 30s TTL cache keeps the re-parse cheap.
    ENGINE["version"] = _engine_version()
    ENGINE["header"] = _engine_header()
    _dm = _live_llm_model()
    ENGINE["decision_model_name"] = _dm
    ENGINE["decision_model"] = _dm + " — typed JSON news decisions (deterministic code gates own risk)"
    ENGINE["desk_model"] = LLM_MODEL
    ENGINE["spot_book"]["version"] = _versions()["spot"] or SPOT_FINAL_VERSION
    ENGINE["spot_book"]["trades_closed"] = spot_stats.get("trades_all")
    ENGINE["spot_book"]["net_eur"] = spot_stats.get("net_all_eur")
    ENGINE["spot_book"]["net_pct"] = spot_stats.get("net_all_pct")
    ENGINE["spot_book"]["profit_factor"] = spot_stats.get("profit_factor")
    ENGINE["spot_book"]["win_rate_pct"] = spot_stats.get("win_rate_pct")
    ENGINE["spot_book"]["fees_eur"] = spot_stats.get("fees_all_eur")

    # One frozen record, used by BOTH the retired panels and the desk-note payload.
    retired_spot = {
        "trades": spot_trips[-40:][::-1],
        "stats": spot_stats,
        "cum_pnl_pct": spot_stats.get("cum_pnl_pct"),
        "jev_latest": spot_jev_latest,
        "universe": spot_universe,
        "equity": spot_equity,
    }

    desk = build_commentary(jev_latest, stats, equity, news, sentiment, trips,
                            positions, perp, retired=retired_spot)

    data = {
        "generated": _now().isoformat(),
        # Heartbeat of the LIVE book. Reading the retired spot log here made the
        # deck permanently flash "FEED STALE — ENGINE MAY BE PAUSED" while the
        # live engine was cycling normally: a false alarm that trains visitors
        # (and me) to ignore real staleness.
        "last_event_ts": live_events[-1].get("ts") if live_events else (
            events[-1].get("ts") if events else None),
        "live_ccy": live_ccy,
        "live_book": "STOCKS" if live_ccy == "USD" else "SPOT",
        # Lifetime account story parsed from the signed chain (drift-proof).
        "lifetime": _lifetime_from_chain(),
        # Live engine constants parsed from source for the ARCHITECTURE panel.
        "params": _live_params(),
        "build_ms": int((time.time() - t0) * 1000),
        "engine": ENGINE,
        "contact": CONTACT_LINE,
        # The LIVE book's risk state (stocks: one-entry-per-symbol-per-day,
        # 48h time exit, -8% breaker — parsed from alpaca_stocks.py). The
        # `risk` block below is the retired spot book's — kept for the record.
        "live_risk": _live_risk(),
        "equity": equity,
        "stats": stats,
        # Retired spot book: its own frozen ledger, explicitly namespaced so no
        # panel can mistake it for live state. Same object the desk note was given
        # — one definition, so the two can never disagree.
        "retired_spot": retired_spot,
        # Retired OKX X-Perp book: baked FINAL record (computed from the full
        # OKX-era log at cutover — see OKX_RETIRED_RECORD). Frozen history;
        # the live log file now carries Alpaca telemetry, so this block is the
        # only place the OKX final numbers live on the deck.
        "retired_okx": OKX_RETIRED_RECORD,
        "funnel": funnel,
        "scatter": scatter,
        "positions": positions,
        "perp": perp,
        "jev_latest": jev_latest,
        "jev_history": jev_hist,
        "universe": universe,
        "tickers": tickers,
        "sparks": fetch_sparks(MARQUEE_INSTS[:6]),
        "news": news,
        "news_updated": news_updated,
        "macro": macro,
        "sentiment": sentiment,
        "risk": {"day": risk.get("day"), "breaked": risk.get("breaked"),
                 "cooldowns": {k: v for k, v in (risk.get("exits") or {}).items()}},
        "tape": tape,
        "trades": trips[-40:][::-1],
        "desk_note": desk,
    }
    tmp = os.path.join(STATE_DIR, "data.json.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, os.path.join(STATE_DIR, "data.json"))
    tmp = os.path.join(STATE_DIR, "data.js.tmp")
    with open(tmp, "w") as f:
        f.write("window.TT_DATA = ")
        json.dump(data, f, separators=(",", ":"))
        f.write(";\n")
    os.replace(tmp, os.path.join(STATE_DIR, "data.js"))
    # regenerate the OG share card, throttled (numbers don't need 45s churn)
    try:
        og_path = os.path.join(STATE_DIR, "og.png")
        og_age = time.time() - (os.path.getmtime(og_path) if os.path.exists(og_path) else 0)
        if og_age > 300 or "--og" in sys.argv:
            import make_og
            make_og.render(data)
    except Exception as ex:
        print("og render skipped: %s" % ex, file=sys.stderr)
    print("built in %dms — trades=%d tape=%d tickers=%d desk=%s" % (
        data["build_ms"], stats["trades_all"], len(tape), len(tickers),
        "ok" if desk and desk.get("model") else "fallback"))
    return data


if __name__ == "__main__":
    build()
