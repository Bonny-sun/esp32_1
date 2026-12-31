#!/usr/bin/env python3
"""
worker/e_screener_push.py — piggybacks the user's separate `auto-stock-picker`
app's "E主力法人營收（三線共振）" screener job onto THIS already-paid,
always-on Render worker, instead of relying on that other repo's GitHub
Actions schedule — same reasoning (GitHub's `schedule` trigger is
best-effort and unreliable) and same fix as this worker's own AI forecast
job and worker/stock_alerts.py; see ingest.py's module docstring and
stock_alerts.py's own docstring for that precedent.

This is a PORT, not a shared import: auto-stock-picker
(github.com/Bonny-sun/auto-stock-picker) is a separate repo/app, not
something this repo depends on at the code level. Render only builds
THIS repo, so the modules this needs (config.py, modules/combo_screener.py,
modules/week_screener.py, modules/data_fetcher.py, modules/market_universe.py,
modules/indicators.py) are vendored unmodified under worker/stock_screener/
— see that folder's VENDORED_FROM.md for the exact source commit and how
to re-sync by hand if the upstream logic ever changes. The actual screening
logic lives entirely in those vendored files; this module is just the
"glue" (build the LINE message, decide when to fire), ported from that
repo's own scripts/run_e_screener_push.py.

Unlike worker/stock_alerts.py, this feature needs NO database — it's a
stateless, on-demand scan (yfinance + FinMind + TWSE/TPEx open data), so
there are no STOCK_DATABASE_URL tables to read, and no slot-claim dedup:
auto-stock-picker's own GitHub Actions workflow for this same job
(.github/workflows/e_screener_push.yml there) has had its schedule
deliberately commented out (2026-12-28, by the user) in favor of this
worker being the one real trigger — only `workflow_dispatch` (manual) is
left there as a free backup, so there is no second automatic source this
could race against.

Pushes through the SAME separate LINE Official Account as
worker/stock_alerts.py (STOCK_LINE_CHANNEL_ACCESS_TOKEN) — this must never
be set to the aquaponics system's own LINE_CHANNEL_TOKEN, or this would
push to aquaponics friends instead of the stock-alert channel. If unset,
this feature is silently disabled and nothing else in this worker changes
(same "missing secret = feature off" pattern as elsewhere in this worker).

Fires once on weekdays (~09:20 Asia/Taipei), matching auto-stock-picker's
own (now-disabled) GitHub Actions cron time ("20 1 * * 1-5" in UTC).

Env vars (Render dashboard -> Environment):
  STOCK_LINE_CHANNEL_ACCESS_TOKEN  same token worker/stock_alerts.py uses —
                                   required for this feature to run at all.
  FINMIND_TOKEN                    optional but recommended. Read directly
                                   by the vendored modules/data_fetcher.py
                                   via os.getenv — nothing in this file
                                   needs to pass it through. Without it,
                                   FinMind falls back to its free anonymous
                                   tier (~300 requests/hour), which can run
                                   into rate limits with a pool this size
                                   and screen out stocks incompletely.
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

# Same local-testing-only .env loader as ingest.py's own 【1-1】 — a no-op
# in production (Render injects real env vars, no .env file there).
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# Vendored modules live under worker/stock_screener/ (see that folder's
# VENDORED_FROM.md); add it to sys.path so their own internal
# `from config import ...` / `from modules.xxx import ...` imports resolve
# exactly as they do in auto-stock-picker's own repo root, with no source
# changes needed in the vendored copies.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stock_screener"))

from config import STOCK_CATEGORY, STOCK_NAMES, STOCK_POOL  # noqa: E402
from modules.combo_screener import run_combo_screener  # noqa: E402

STOCK_LINE_TOKEN = os.environ.get("STOCK_LINE_CHANNEL_ACCESS_TOKEN", "")

LINE_BROADCAST_URL = "https://api.line.me/v2/bot/message/broadcast"
VOL_RATIO_MIN = 1.5
TOP_N = 20
_TAIPEI_TZ = timezone(timedelta(hours=8))

# Weekday Taipei time this fires at — matches auto-stock-picker's own
# (now-disabled) GitHub Actions cron exactly. Checked once a minute against
# wall-clock time by run_e_screener_loop() below, same pattern as
# worker/stock_alerts.py's _STOCK_ALERT_TIMES.
_E_SCREENER_TIMES = {(9, 20)}


def _ticker_code(ticker: str) -> str:
    return ticker.replace(".TWO", "").replace(".TW", "")


def _build_extra_pool() -> list:
    """Same as auto-stock-picker's own build_extra_pool(): union in today's
    volume-surge candidates so black-horse stocks outside the fixed pool
    still get a chance. Any failure here falls back to an empty list —
    never blocks the fixed-pool screen."""
    try:
        from modules.market_universe import get_volume_surge_candidates

        surge_df = get_volume_surge_candidates(exclude_tickers=set(STOCK_POOL))
        if surge_df.empty:
            return []
        STOCK_NAMES.update(dict(zip(surge_df["ticker"], surge_df["name"], strict=False)))
        for t in surge_df["ticker"]:
            STOCK_CATEGORY.setdefault(t, "🔥爆量股")
        return surge_df["ticker"].tolist()
    except Exception as e:
        print(f"[e-screener] extra pool fetch failed, pool-only scan: {e}", flush=True)
        return []


def _build_message(rows: list) -> str:
    """LINE's plain-text broadcast has no font color, so a "hot sector"
    (2+ stocks on today's list sharing the same base category — ignoring
    the "龍頭"/"前三大" leader suffix, and ignoring unknown "-" categories,
    which aren't a real sector) is marked with a 🟡 right before its
    category instead of actual yellow text."""
    cat_counts: dict[str, int] = {}
    for r in rows:
        cat = STOCK_CATEGORY.get(r["ticker"], "-")
        if cat != "-":
            cat_counts[cat] = cat_counts.get(cat, 0) + 1

    blocks = [f"🧪 E主力法人營收 — 量能達標股（{datetime.now(_TAIPEI_TZ).strftime('%Y-%m-%d')}）"]
    for i, r in enumerate(rows, 1):
        cat = STOCK_CATEGORY.get(r["ticker"], "-")
        mark = "🟡" if cat_counts.get(cat, 0) >= 2 else ""
        blocks.append(
            f"({i}) {_ticker_code(r['ticker'])} {r['name']} {mark}{r['類別']}　量能 ×{r['vol_ratio']:.1f}"
        )
    return "\n".join(blocks)


def _send_line_message(text: str) -> None:
    resp = requests.post(
        LINE_BROADCAST_URL,
        headers={"Authorization": f"Bearer {STOCK_LINE_TOKEN}", "Content-Type": "application/json"},
        json={"messages": [{"type": "text", "text": text}]},
        timeout=15,
    )
    resp.raise_for_status()


def run_e_screener_cycle() -> None:
    """One pass: scan, filter, push only if something qualifies. Never
    raises — the caller (run_e_screener_loop(), or ingest.py's own worker
    loop) must never let this feature's failure take down this process's
    actual job, MQTT ingest."""
    if not STOCK_LINE_TOKEN:
        return

    if not os.environ.get("FINMIND_TOKEN"):
        print(
            "[e-screener] FINMIND_TOKEN not set — using FinMind's free anonymous tier "
            "(~300 requests/hour), screening may be incomplete on a large pool.",
            flush=True,
        )

    extra_pool = _build_extra_pool()
    print(f"[e-screener] scanning {len(STOCK_POOL) + len(extra_pool)} tickers "
          f"({len(extra_pool)} from today's volume-surge candidates)...", flush=True)

    df = run_combo_screener(
        net_institutional_min=200.0,
        revenue_growth_min=1.0,
        macd_cross_weeks_max=8,
        top_n=TOP_N,
        extra_pool=extra_pool,
        include_near_cross=False,
    )

    if df.empty:
        print("[e-screener] no candidates, not pushing.", flush=True)
        return

    hits = df[df["vol_ratio"] > VOL_RATIO_MIN].sort_values("vol_ratio", ascending=False).to_dict("records")
    if not hits:
        print(f"[e-screener] no candidate with vol_ratio > {VOL_RATIO_MIN}, not pushing.", flush=True)
        return

    _send_line_message(_build_message(hits))
    print(f"[e-screener] pushed {len(hits)} qualifying ticker(s).", flush=True)


def run_e_screener_loop(
    *,
    sleep=time.sleep,
    now=lambda: datetime.now(timezone.utc),
    cycle=run_e_screener_cycle,
) -> None:
    """Runs forever in its own thread (see ingest.py's main()): once a
    minute, checks whether "now" (Taipei time, weekday) matches
    _E_SCREENER_TIMES, and if so runs one cycle. `fired` remembers which
    (date, hour, minute) this process already triggered on, so a 60s poll
    landing on the exact same minute twice in a row can't fire twice — same
    belt-and-braces guard as worker/stock_alerts.py's run_stock_alert_loop(),
    though here it's the ONLY guard (no cross-process slot-claim needed —
    see this module's own docstring for why).

    `now` and `cycle` are injectable (defaulting to the real wall clock and
    the real run_e_screener_cycle) purely so tests can drive this
    deterministically without actually waiting on real time."""
    fired = set()
    while True:
        now_tw = now().astimezone(_TAIPEI_TZ)
        key = (now_tw.date(), now_tw.hour, now_tw.minute)
        if now_tw.weekday() < 5 and (now_tw.hour, now_tw.minute) in _E_SCREENER_TIMES and key not in fired:
            fired.add(key)
            try:
                cycle()
            except Exception as exc:              # noqa: BLE001 - must never kill the worker
                print(f"[e-screener] cycle failed: {exc}", flush=True)
        sleep(60)


# Lets this be run standalone for a manual test (e.g. locally, with
# STOCK_LINE_CHANNEL_ACCESS_TOKEN set in the shell), without waiting for
# 09:20 Taipei — same manual-run purpose as worker/stock_alerts.py's own
# __main__ block. Not used by ingest.py, which calls run_e_screener_loop()
# directly as a library, not as a subprocess.
if __name__ == "__main__":
    run_e_screener_cycle()
