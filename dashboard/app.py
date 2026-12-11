"""
魚菜共生監控 — NiceGUI 儀表板

從 Supabase 讀取即時 / 歷史感測資料、顯示異常、並可編輯警戒範圍
(aqua_thresholds)。NiceGUI 在 Render 伺服器端執行,Supabase service key
只留在容器環境變數,不會傳到瀏覽器。

本機執行:
    cd dashboard
    cp .env.example .env        # 然後編輯
    pip install -r requirements.txt
    python app.py

本檔案架構一覽（由上往下）:
    1. 主題 / 共用常數 (LABEL/UNIT/ICON/NAV_LINKS...)
    2. 資料庫連線 (sb())
    3. 簡易快取 (cached()/clear_cache())
    4. 讀取資料 (load_*: 從 Supabase 撈資料)
    5. 寫入/控制裝置 (save_*/publish_*: 存設定回 DB、發 MQTT 指令給 ESP32)
    6. 介面共用元件 (nav_bar)
    7. 五個頁面：/ 首頁、/forecast AI預測、/anomalies 異常警戒、
       /ask AI問答、/admin 後台設定
    8. 背景快取預熱迴圈 (_warm_cache_loop)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx
import paho.mqtt.client as mqtt
import pandas as pd
from ask.agent import DEFAULT_MODEL, MAX_QUESTION_CHARS, GeminiLLMClient, RateLimiter, answer_question
from ask.tools import AskTools
from auth import LoginLockout, check_password
from mcp_server import build_mcp_asgi_app, build_mcp_server, start_mcp_session, stop_mcp_session
from nicegui import app, run, ui
from supabase import create_client

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

TZ = "Asia/Taipei"
METRICS = ["temperature", "humidity", "water_temp", "ph", "soil_moisture"]
# water_temp/ph/soil_moisture have no sensor wired up on any device yet (their
# threshold rows always render switched off) — hidden from 警戒門檻設定 below
# rather than deleted from METRICS, since the other metric-dicts above still
# need their labels/units/icons/colors for when hardware support lands.
THRESHOLD_METRICS = ["temperature", "humidity"]
LABEL = {
    "temperature": "氣溫",
    "humidity": "濕度",
    "water_temp": "水溫",
    "ph": "pH",
    "soil_moisture": "土壤濕度",
}
UNIT = {
    "temperature": "°C",
    "humidity": "%RH",
    "water_temp": "°C",
    "ph": "",
    "soil_moisture": "%",
}
ICON = {
    "temperature": "thermostat",
    "humidity": "water_drop",
    "water_temp": "set_meal",
    "ph": "science",
    "soil_moisture": "grass",
}
COLOR = {
    "temperature": "#ea580c",   # orange
    "humidity": "#0284c7",      # blue
    "water_temp": "#0d9488",    # teal
    "ph": "#7c3aed",            # violet
    "soil_moisture": "#a16207", # amber-brown
}
# keys must match firmware's petSkinFromString()
PET_LABEL = {"drop": "水滴", "fish": "魚", "cat": "貓", "panda": "熊貓"}
# Shared "functional block" card look for both the main page and admin page.
# `flat` drops Quasar's default elevation shadow so only this Tailwind
# shadow applies (no stacked/doubled shadow) — rounded corners + a soft
# shadow instead of the old flat hard border, for a more modern card look.
SECTION_CARD_CLASSES = "w-full rounded-xl shadow-md border border-gray-100"
# (label, route, icon) in the order they appear in nav_bar() — icon is a
# Material Symbols name (Quasar's default icon set), used on both the
# desktop nav row and the mobile bottom tab bar.
NAV_LINKS = [
    ("首頁", "/", "home"),
    ("異常警戒", "/anomalies", "warning"),
    ("SPC管制", "/spc", "rule"),
    ("AI預測", "/forecast", "insights"),
    ("AI問答", "/ask", "chat"),
    ("後台設定", "/admin", "settings"),
]

# ---------------------------------------------------------------- 主題
# Switchable look, stored per-browser (app.storage.user, a signed cookie —
# see STORAGE_SECRET). Deliberately NOT implemented by threading a second
# set of Tailwind classes through every ui.label()/ui.card() call in this
# file (hundreds of call sites, most with no explicit color class at all,
# relying on the browser/Quasar default) — instead one global stylesheet,
# scoped under a `theme-tech` class nav_bar() puts on <body>, overrides the
# small, consistent set of Tailwind/Quasar classes this app actually uses
# (card backgrounds via Quasar's own `.q-card`, the handful of text-gray-*
# shades, borders, form fields, tables). Adding a theme later means adding
# another `theme-<name>` block here, not touching every page function.
# `!important` throughout: this NiceGUI version's bundled Tailwind runtime
# doesn't reliably let a later same-specificity rule win by source order
# alone (see the `max-md:hidden` vs `hidden md:flex` finding from the same
# session) — important sidesteps that gamble entirely.
THEMES = {"classic": "經典藍（淺色）", "tech": "科技感（深色）"}
DEFAULT_THEME = "classic"
THEME_CSS = """
body { background-color: #dbeafe !important; }

body.theme-tech { background-color: #0b1220 !important; color: #e2e8f0 !important; }
body.theme-tech .q-card {
    background-color: #121a35 !important;
    border-color: #1e3a5f !important;
    box-shadow: 0 0 14px rgba(56, 189, 248, 0.18) !important;
}
body.theme-tech .q-page, body.theme-tech .q-layout, body.theme-tech .q-page-container {
    color: inherit !important;
}
body.theme-tech .text-gray-800 { color: #e2e8f0 !important; }
body.theme-tech .text-gray-700 { color: #cbd5e1 !important; }
body.theme-tech .text-gray-600,
body.theme-tech .text-gray-500,
body.theme-tech .text-gray-400 { color: #94a3b8 !important; }
body.theme-tech .border-gray-100,
body.theme-tech .border-gray-200,
body.theme-tech .border-gray-400 { border-color: #1e3a5f !important; }
body.theme-tech .bg-gray-50 { background-color: #121a35 !important; }
body.theme-tech .bg-sky-50 { background-color: #0f1b3d !important; }
body.theme-tech .bg-sky-100 { background-color: #16204a !important; }
body.theme-tech .border-sky-100,
body.theme-tech .border-sky-600 { border-color: #1e3a5f !important; }
body.theme-tech .text-sky-700,
body.theme-tech .text-sky-600 { color: #7dd3fc !important; }
body.theme-tech .q-drawer,
body.theme-tech .q-drawer__content {
    /* .classes()/.style() land on the inner .q-drawer__content div, not the
       outer <aside class="q-drawer">, so that inner div's opaque background
       was painting over this override when it only targeted .q-drawer —
       both need it. */
    background-color: #121a35 !important;
    border-color: #1e3a5f !important;
}
body.theme-tech .q-field__control,
body.theme-tech .q-field__native,
body.theme-tech .q-field__label,
body.theme-tech .q-field__marginal { background-color: transparent !important; color: #e2e8f0 !important; }
body.theme-tech table, body.theme-tech .q-table,
body.theme-tech .q-table__container { background-color: #121a35 !important; color: #e2e8f0 !important; }
body.theme-tech .q-table tbody tr:nth-child(even) { background-color: #16204a !important; }
/* QMenu popups (e.g. the theme picker) keep their native white background —
   nothing above restyles them — but without this they still inherit the
   page-wide light text color meant for the dark page behind them, making
   unselected items nearly invisible against the popup's white background. */
body.theme-tech .q-menu { color: #1e293b !important; }

/* /ask's assistant replies render as markdown (the model's own output
   naturally uses **bold**/bullet lists) — markdown2's generated <p>/<ul>
   use normal browser block-spacing (~1em), which reads as too loose inside
   a compact chat bubble. Tightened scoped to just this class so it doesn't
   touch any other text on the page. */
.ask-markdown p { margin: 0.2em 0; }
.ask-markdown p:first-child { margin-top: 0; }
.ask-markdown p:last-child { margin-bottom: 0; }
.ask-markdown ul, .ask-markdown ol { margin: 0.2em 0; padding-left: 1.3em; }
.ask-markdown li { margin: 0.1em 0; }
/* The model sometimes heads a section with "# 裝置名稱" rather than just
   **bold** — markdown2 renders that as a real <h1>-<h4>, whose browser
   default sizes (up to ~2em) made the text jump abruptly larger mid-reply
   (user-reported live screenshot). Normalized to the surrounding text's
   own size, bold only — "頂多用粗體就好" as asked — so nothing in a reply
   changes size, only weight. */
.ask-markdown h1, .ask-markdown h2, .ask-markdown h3, .ask-markdown h4 {
    font-size: inherit;
    font-weight: 700;
    margin: 0.3em 0;
}
"""


def get_theme() -> str:
    try:
        return app.storage.user.get("theme", DEFAULT_THEME)
    except Exception:
        return DEFAULT_THEME


def set_theme(name: str) -> None:
    app.storage.user["theme"] = name


ui.add_head_html(f"<style>{THEME_CSS}</style>", shared=True)
RANGE_HOURS = {"24 小時": 24, "7 天": 168, "30 天": 720}
# ~3 days of forecast rows (2 models x 2 metrics x 48 runs/day) — enough
# history for the 「上次預測 vs 實際」date picker to have real choices.
# Used to also bound how many raw telemetry rows load_forecast_eval() had
# to page through to match against (it doesn't anymore — see that
# function's docstring: the match is now pre-computed in baseline.py), so
# this is purely a "how much history to show" knob now, not a performance
# one. Could be widened again without the old timeout risk if the date
# picker ever needs more than 3 days of choices.
FORECAST_EVAL_LOOKBACK_ROWS = 2 * 2 * 48 * 3
METRIC_FILTERS = {  # 「近期異常」「上次預測 vs 實際」的項目篩選
    "溫度": ["temperature"],
    "濕度": ["humidity"],
    "溫溼度": ["temperature", "humidity"],
}

# AI 預測總表 row order within each (device, metric) group: gbm (the more
# accurate challenger model) listed above ewma+drift (the baseline); any
# future model name not in this list sorts alphabetically after both.
MODEL_ORDER = {"gbm": 0, "ewma+drift": 1}


def _model_sort_key(model_name: str):
    return (MODEL_ORDER.get(model_name, 99), model_name)

MQTT_HOST = os.environ.get("MQTT_HOST", "")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "8883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASS = os.environ.get("MQTT_PASS", "")
DASH_USERNAME = os.environ.get("DASH_USERNAME", "")
# A bcrypt hash (e.g. "$2b$12$..."), never the plaintext password — generate
# one with:  python -c "import bcrypt; print(bcrypt.hashpw(b'yourpassword', bcrypt.gensalt()).decode())"
DASH_PASSWORD_HASH = os.environ.get("DASH_PASSWORD_HASH", "")
# Only signs the browser-side cookie that remembers each visitor's chosen
# theme (app.storage.user) — not a secret in the security sense, so a
# stable default is fine; an operator can still override it.
STORAGE_SECRET = os.environ.get("STORAGE_SECRET", "aquaponics-dashboard-theme-prefs")
# Gate the admin page if EITHER is set, so a half-configured pair (one set,
# one forgotten) still locks the page instead of silently leaving it open.
ADMIN_AUTH_REQUIRED = bool(DASH_USERNAME or DASH_PASSWORD_HASH)

# One client per worker thread, not one shared global — run.io_bound()
# calls now fire genuinely concurrently (asyncio.gather across devices),
# each landing on a different thread from NiceGUI's executor pool, and a
# single shared supabase/postgrest/httpx client object isn't documented as
# safe for that: one of two concurrent per-device calls was consistently
# losing/corrupting its result (first device always missing from a
# fleet-wide table, second always fine) once per-device fetches actually
# started overlapping in time. threading.local() gives each worker thread
# its own client, created once and reused for that thread's later calls —
# no shared mutable state to race on, no extra client created per call.
_sb_local = threading.local()


# ---------------------------------------------------------------- 資料庫連線
# SUPABASE_ANON_KEY (optional): Supabase dashboard -> Settings -> API ->
# "anon public" key. Safe to not set — sb_read() below falls back to the
# service-role client if it's empty, so this is safe to deploy before
# that env var exists.
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")


def sb():
    """service_role client — bypasses RLS. Used for writes (set_*/save_*)
    and for the one read (load_all_latest, over the aqua_latest VIEW) that
    has no anon-read policy of its own to ride on; see sb_read()."""
    if not hasattr(_sb_local, "client"):
        _sb_local.client = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
    return _sb_local.client


def sb_read():
    """anon-key client for read-only dashboard queries (load_*). Defense in
    depth: every table these functions read has an anon SELECT-only RLS
    policy and no write policy at all (sql/schema.sql §6, sql/02_thresholds.sql,
    sql/07_notify_pause.sql) — so even if application code here had a bug
    that tried to write through this client, the anon key physically
    cannot. Falls back to the service-role client if SUPABASE_ANON_KEY
    isn't set."""
    if not SUPABASE_ANON_KEY:
        return sb()
    if not hasattr(_sb_local, "read_client"):
        _sb_local.read_client = create_client(os.environ["SUPABASE_URL"], SUPABASE_ANON_KEY)
    return _sb_local.read_client


# ---------------------------------------------------------------- 簡易快取
# Streamlit 原本靠 st.cache_data(ttl=30) 在多個使用者間共享查詢結果,
# 這裡用一個行程內的字典做等效效果,避免每次畫面刷新都打 Supabase。
_cache: dict[tuple, tuple[float, object]] = {}


def cached(ttl: float):
    def deco(fn):
        def wrapper(*args, **kwargs):
            key = (fn.__name__, args, tuple(sorted(kwargs.items())))
            now = time.time()
            hit = _cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
            # One retry on a dropped/reset connection (httpx.TransportError:
            # RemoteProtocolError, timeouts, connect errors) — Supabase's
            # pooled connections occasionally get closed server-side between
            # requests, and without this a single such blip raised all the
            # way up through NiceGUI's page handler as an unhandled
            # exception, 500ing the whole page instead of just retrying a
            # cheap GET. A real HTTP error status (4xx/5xx) is a different
            # exception type and still raises immediately — this only
            # catches the connection itself failing, not a valid response.
            try:
                val = fn(*args, **kwargs)
            except httpx.TransportError:
                time.sleep(0.5)
                val = fn(*args, **kwargs)
            _cache[key] = (now, val)
            return val

        return wrapper

    return deco


def clear_cache() -> None:
    _cache.clear()


# ---------------------------------------------------------------- 讀取資料 (load_*)
@cached(30)
def load_devices():
    return sb_read().table("aqua_devices").select("*").order("device_id").execute().data


@cached(30)
def load_all_latest() -> dict:
    """{device_id: latest row} for every device — for the multi-board
    overview. Stays on sb() (service-role), not sb_read(): aqua_latest is a
    VIEW with no RLS policy of its own (see sb()'s docstring)."""
    rows = sb().table("aqua_latest").select("*").execute().data
    return {r["device_id"]: r for r in rows}


@cached(30)
def load_history(device_id: str, hours: int) -> pd.DataFrame:
    raw = hours <= 48
    table = "aqua_telemetry" if raw else "aqua_telemetry_hourly"
    tcol = "ts" if raw else "bucket"
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    # PostgREST caps a response at ~1000 rows. Ascending + limit therefore
    # returned the OLDEST 1000 rows of the window (missing the last ~7 h of a
    # busy day). Page through NEWEST-first instead until the window is covered.
    rows: list = []
    for page in range(30):                       # 30 * 1000 = 30k row ceiling
        chunk = (
            sb_read().table(table).select("*").eq("device_id", device_id)
            .gte(tcol, since).order(tcol, desc=True)
            .range(page * 1000, page * 1000 + 999).execute().data
        )
        rows.extend(chunk)
        if len(chunk) < 1000:
            break
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df[tcol] = pd.to_datetime(df[tcol], utc=True, format="ISO8601")
    df = df.set_index(tcol).sort_index()
    if raw:
        # 1 row/min is too dense to plot; bin to 10-min means. Empty bins stay
        # NaN so real gaps (device offline) show as breaks in the line.
        df = df.select_dtypes("number").resample("10min").mean()
    # Return a tz-NAIVE index already holding Asia/Taipei wall-clock, so
    # downstream strftime can't misfire. (pandas 2.x drops the tz on a
    # tz-aware .resample(); pandas 3.x keeps it — normalise both to UTC-naive
    # first, then add the fixed +8 h. Taiwan has no DST, so this is exact.)
    idx = df.index
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    df.index = idx + pd.Timedelta(hours=8)
    return df


@cached(30)
def load_anomalies(device_id: str | None, limit: int = 1000) -> pd.DataFrame:
    """device_id=None fetches across every device (for a fleet-wide alarm
    list) instead of filtering to one."""
    q = sb_read().table("aqua_anomalies").select("*")
    if device_id is not None:
        q = q.eq("device_id", device_id)
    rows = q.order("ts", desc=True).limit(limit).execute().data
    df = pd.DataFrame(rows)
    if not df.empty:
        df["ts"] = pd.to_datetime(df["ts"], utc=True, format="ISO8601").dt.tz_convert(TZ)
    return df


@cached(30)
def load_forecasts(device_id: str) -> pd.DataFrame:
    rows = (
        sb_read().table("aqua_forecasts").select("*").eq("device_id", device_id)
        .order("created_at", desc=True).limit(100).execute().data
    )
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for c in ("ts_target", "created_at"):
        df[c] = pd.to_datetime(df[c], utc=True, format="ISO8601").dt.tz_convert(TZ)
    return df


@cached(300)
def load_forecast_eval(device_id: str, limit: int = FORECAST_EVAL_LOOKBACK_ROWS) -> pd.DataFrame:
    """Read the already-settled 「預測 vs 實際」 rows straight off
    aqua_forecasts. Just a plain select — no telemetry pagination, no
    nearest-timestamp matching here anymore.

    That work (matching a due forecast against the actual reading nearest
    its target time, within 15 min) now happens once, in the background,
    in analysis/baseline.py's settle_due_forecasts() — it already runs on
    a schedule and already has the telemetry loaded for forecasting, so it
    fills in aqua_forecasts.actual/err/hit there instead of this page
    redoing the same match-and-compare against days of raw telemetry on
    every view (that used to be this file's slowest call, and the reason
    FORECAST_EVAL_LOOKBACK_ROWS got shrunk from 7 days to 3 — see that
    constant's own comment).

    ttl=300: baseline.py only settles/creates new forecasts every 30 min,
    so a hit here can be up to 5 min stale and still reflect the latest
    run. Keep this in sync with /forecast's own auto-refresh interval
    below."""
    rows = (
        sb_read().table("aqua_forecasts").select("*").eq("device_id", device_id)
        .not_.is_("hit", "null").order("ts_target", desc=True).limit(limit).execute().data
    )
    if not rows:
        return pd.DataFrame()
    f = pd.DataFrame(rows)
    f["ts_target"] = pd.to_datetime(f["ts_target"], utc=True, format="ISO8601").dt.tz_convert(TZ)
    out = [
        {
            "ts_target": r["ts_target"].strftime("%m-%d %H:%M"),
            "_date": r["ts_target"].strftime("%Y-%m-%d"),
            "metric": LABEL.get(r["metric"], r["metric"]),
            "model": r["model"],
            "yhat": round(float(r["yhat"]), 1),
            "actual": round(float(r["actual"]), 1),
            "err": round(float(r["err"]), 2),
            "hit": "✓" if r["hit"] else "✗",
        }
        for _, r in f.iterrows()
    ]
    return pd.DataFrame(out)


def load_global_line_paused() -> bool:
    """Not @cached — this is a manual on/off switch the user just clicked
    on this same page, so it must read back exactly what was written.
    One retry on a dropped connection, same as cached() — falling back to
    a default here (e.g. "not paused") on a transient network blip could
    silently re-enable pushes the user explicitly turned off, so a genuine
    read is worth one retry rather than swallowing the error."""
    try:
        rows = sb_read().table("aqua_settings").select("value").eq("key", "line_push_paused").execute().data
    except httpx.TransportError:
        time.sleep(0.5)
        rows = sb_read().table("aqua_settings").select("value").eq("key", "line_push_paused").execute().data
    return bool(rows and rows[0]["value"])


def set_global_line_paused(paused: bool) -> None:
    sb().table("aqua_settings").upsert(
        {
            "key": "line_push_paused",
            "value": paused,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        on_conflict="key",
    ).execute()


def load_device_line_paused(device_id: str):
    """Per-device override of the global switch above. None = no override
    (follow global); True/False forces this device's push on/off. Not
    @cached, same reasoning as load_global_line_paused().

    Swallows errors and falls back to "no override" — most notably so a
    production DB that hasn't run sql/08_notify_pause_device.sql yet (no
    line_push_paused column) doesn't break rendering of this whole admin
    page section (and everything after it) with an unhandled PostgREST
    error."""
    try:
        rows = (
            sb_read().table("aqua_devices").select("line_push_paused").eq("device_id", device_id).execute().data
        )
        return rows[0]["line_push_paused"] if rows else None
    except Exception:
        return None


def set_device_line_paused(device_id: str, paused) -> None:
    sb().table("aqua_devices").update({"line_push_paused": paused}).eq("device_id", device_id).execute()


@cached(30)
def load_thresholds(device_id: str) -> dict:
    rows = sb_read().table("aqua_thresholds").select("*").eq("device_id", device_id).execute().data
    return {r["metric"]: r for r in rows}


def save_thresholds(device_id: str, edits: dict) -> None:
    payload = [
        {
            "device_id": device_id,
            "metric": m,
            "min_val": mn,
            "max_val": mx,
            "enabled": en,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        for m, (mn, mx, en) in edits.items()
    ]
    sb().table("aqua_thresholds").upsert(payload, on_conflict="device_id,metric").execute()
    clear_cache()


# ---------------------------------------------------------------- 登入紀錄 (auth log)
@cached(10)
def load_auth_log(limit: int = 100) -> pd.DataFrame:
    """Latest /admin、/ask login attempts (sql/10_auth_log.sql). Reads via
    sb() (service_role), not sb_read(): that table deliberately has no anon
    SELECT policy — a login audit log is more useful to an attacker than to
    a public reader (see that file's own comment)."""
    rows = sb().table("aqua_auth_log").select("*").order("ts", desc=True).limit(limit).execute().data
    df = pd.DataFrame(rows)
    if not df.empty:
        df["ts"] = pd.to_datetime(df["ts"], utc=True, format="ISO8601").dt.tz_convert(TZ)
    return df


def _log_auth_event(page: str, username: str, event: str) -> None:
    """Best-effort insert into aqua_auth_log. Wrapped so a DB hiccup here
    never blocks the login/lockout decision itself, which has already been
    made by the time this is called."""
    try:
        sb().table("aqua_auth_log").insert({"page": page, "username": username, "event": event}).execute()
    except Exception as exc:
        print(f"[auth] failed to write auth log: {exc}", flush=True)


# ---------------------------------------------------------------- 寫入/控制裝置 (save_*/publish_*)
def publish_cmd(site_id: str, device_id: str, payload: dict) -> None:
    """Publish a retained MQTT command the ESP32 applies immediately (no
    reboot) and persists to its own NVS. Retained so a currently offline
    device picks it up on reconnect. Short-lived connection — only runs
    inside a button click, not continuously."""
    topic = f"aquaponics/{site_id}/{device_id}/cmd"
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"dash-{device_id}-{os.getpid()}")
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.tls_set(tls_version=ssl.PROTOCOL_TLS_CLIENT)
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=10)
    client.loop_start()
    client.publish(topic, json.dumps(payload), qos=1, retain=True)
    time.sleep(0.3)   # let the publish flush before tearing the connection down
    client.loop_stop()
    client.disconnect()


def publish_pet_state(site_id: str, device_id: str, skin: str, hot: float, cold: float) -> None:
    # One retained message carrying the full pet state, so an offline device
    # catches up on everything at once (a partial retained payload would
    # clobber the rest).
    publish_cmd(site_id, device_id, {"pet": skin, "pet_hot": hot, "pet_cold": cold})


# ---------------------------------------------------------------- 介面
def nav_bar(current: str, on_refresh, device_id_getter=None) -> None:
    """Shared 4-item nav (首頁/異常警戒/AI預測/後台設定) rendered at the top
    of every page. Opens its own ui.header() — call it directly, not
    nested inside another header block.

    Pages are independent NiceGUI sessions with no shared state, so the
    currently-viewed device (where the target page has one) rides along
    as a ?device=... query param, same mechanism the old gear-icon link
    used for /admin. `device_id_getter` is called at CLICK time (not
    render time) so it always reflects whatever the page's device
    selector is currently set to, not just its value when the nav bar
    was first drawn."""

    def go(path: str):
        def _go():
            if device_id_getter is not None and path != "/anomalies":
                ui.navigate.to(f"{path}?device={quote(device_id_getter())}")
            else:
                ui.navigate.to(path)

        return _go

    theme = get_theme()
    if theme != DEFAULT_THEME:
        ui.query("body").classes(f"theme-{theme}")

    def pick_theme(name: str):
        def _pick():
            set_theme(name)
            ui.navigate.reload()

        return _pick

    # p-0 header: padding lives on each child instead of the header itself.
    # Flat fill matching a reference BI-dashboard mockup's header/sidebar
    # color scheme (previously a sky-to-blue gradient).
    with ui.header().classes("bg-blue-500 text-white p-0"):
        with ui.row().classes("w-full items-center justify-between flex-nowrap px-4 py-2"):
            ui.label("💧 AIoT智慧物聯系統").classes("text-lg font-semibold whitespace-nowrap")
            with ui.row().classes("items-center gap-0 shrink-0"):
                with ui.button(icon="palette").props("flat round dense color=white"):
                    with ui.menu():
                        for name, label in THEMES.items():
                            item = ui.menu_item(label, on_click=pick_theme(name))
                            if name == theme:
                                item.classes("font-bold text-sky-700")
                ui.button(icon="refresh", on_click=on_refresh).props(
                    "flat round dense color=white"
                )

    # Nav links live in two different places depending on viewport — a
    # persistent left sidebar on desktop, a bottom `ui.footer()` tab bar on
    # phones — toggled by Quasar's own breakpoint tracking rather than our
    # own CSS, since that's what burned us on `hidden md:flex` (see the
    # 2026-10-01 pitfall entry in docs/architecture.md): leaving `value`
    # unset makes QDrawer auto-show above its 1024px breakpoint and
    # auto-hide (with no toggle button, nothing to open it) below, so
    # there's no screen width with both or neither nav visible. The
    # footer's own Tailwind breakpoint is `lg:hidden` (1024px) to match.
    # Exact navy from the same reference mockup — no stock Tailwind shade
    # lands close enough, hence the inline style instead of a bg-* class.
    with ui.left_drawer().props("bordered").classes("q-pa-sm").style(
        "background-color: #16243f"
    ):
        for label, path, icon in NAV_LINKS:
            is_current = path == current
            btn = ui.button(label, icon=icon, on_click=go(path)).props(
                "flat align=left no-caps"
            ).classes("w-full justify-start my-1")
            if not is_current:
                # Default to white, not a dimmed gray: matches the reference
                # mockup, where only the active item gets a colored
                # highlight and everything else stays plain white text.
                btn.classes("text-white")
            elif path == "/anomalies":
                # amber, matching 異常警戒's old standalone page header — a
                # visual "this is the alert page" cue the generic sky
                # highlight below doesn't carry.
                btn.classes("bg-amber-600 text-white font-bold")
            elif path in ("/forecast", "/ask"):
                # green, matching /forecast's own table headers and toggle
                # color (bg-green / toggle-color=green) — same "this nav
                # item's color says what page you're on" idea as amber above.
                # /ask shares it with /forecast rather than getting its own
                # third color: both are "AI-powered" pages, so one color
                # family for "AI" reads more consistently than a fourth hue.
                btn.classes("bg-green-600 text-white font-bold")
            else:
                # Solid pill, not a pale tint: matches the reference mockup's
                # nav highlight style.
                btn.classes("bg-sky-600 text-white font-bold")

    # overflow-visible on both levels: the active tab's pill is taller than
    # the bar via a negative margin (it visibly pokes up above the footer's
    # top edge, like a raised FAB), and Quasar's own footer/row would
    # otherwise clip that overflow since nothing here asked it not to.
    with ui.footer().classes(
        "bg-gray-50 text-gray-500 p-0 border-t border-gray-200 lg:hidden overflow-visible"
    ):
        # px-2: the active pill is content-width, not flex-1 like its
        # siblings, so when it's the first or last item (首頁 / 後台設定)
        # the flex-1 items next to it consume 100% of the remaining space,
        # leaving justify-around nothing to distribute at that edge — the
        # pill ends up flush against the screen edge with zero margin.
        with ui.row().classes(
            "w-full items-end justify-around flex-nowrap overflow-visible px-2"
        ):
            for label, path, icon in NAV_LINKS:
                is_current = path == current
                if is_current:
                    # Solid raised pill, not just a text-color change: plain
                    # color alone wasn't prominent enough on the small
                    # footer icons. Same color choice as the desktop
                    # sidebar's active pill (amber for 異常警戒, green for
                    # the AI pages, sky for everything else) for a
                    # consistent "this is current" cue across both nav styles.
                    pill = (
                        "bg-amber-600" if path == "/anomalies"
                        else "bg-green-600" if path in ("/forecast", "/ask")
                        else "bg-sky-600"
                    )
                    with ui.column().classes(
                        f"items-center justify-center gap-0 py-2 px-4 -mt-3 cursor-pointer "
                        f"{pill} text-white rounded-2xl shadow-lg"
                    ).on("click", go(path)):
                        ui.icon(icon).classes("text-2xl")
                        ui.label(label).classes("text-[11px] leading-tight font-bold")
                else:
                    with ui.column().classes(
                        "items-center justify-center gap-0 py-2 flex-1 cursor-pointer text-gray-500"
                    ).on("click", go(path)):
                        ui.icon(icon).classes("text-2xl")
                        ui.label(label).classes("text-[11px] leading-tight font-medium")


@ui.page("/", title="💧 AIoT智慧物聯系統 · 首頁")
async def main_page(device: str = "") -> None:
    ui.colors(primary="#0284c7", secondary="#0891b2", accent="#22c55e", positive="#22c55e")

    devices = await run.io_bound(load_devices)

    if not devices:
        with ui.column().classes("w-full items-center gap-3 p-16"):
            ui.icon("warning", size="xl").classes("text-amber-500")
            ui.label("尚未註冊任何裝置。").classes("text-lg text-gray-500")
        return

    ids = [d["device_id"] for d in devices]
    state = {
        "device_id": device if device in ids else ids[0],
        "range_label": "24 小時",
    }

    dev_select = None  # set when the layout is built; kept in sync by select_device

    def select_device(did: str) -> None:
        state["device_id"] = did
        if dev_select is not None:
            dev_select.value = did
        refresh_all()

    def _out_of_band(v, thr_row) -> bool:
        if v is None or not thr_row or not thr_row.get("enabled"):
            return False
        lo, hi = thr_row.get("min_val"), thr_row.get("max_val")
        return (lo is not None and float(v) < float(lo)) or (hi is not None and float(v) > float(hi))

    # ------------------------------------------------------ 各區塊(可局部刷新)
    @ui.refreshable
    def overview_section():
        devs = load_devices()
        if len(devs) < 2:
            return  # 只有一台時不用總覽
        latest_map = load_all_latest()
        ui.label("即時資料總表").classes("text-lg font-semibold")
        # A real ui.table doesn't expose per-cell background/click easily, so
        # this fakes one with a 5-col CSS grid: each row is a `contents` div
        # (renders no box of its own, just lets its children join the grid)
        # so the whole row is one click target while every cell still lands
        # in its own grid column. 5 columns no longer fit a phone screen
        # without wrapping into an unreadable stack, so the grid gets a fixed
        # min-width and the wrapper scrolls horizontally instead of shrinking
        # columns below a legible width.
        with ui.row().classes("w-full overflow-x-auto"):
            with ui.grid(columns="1.3fr 0.9fr 0.7fr 0.7fr 1.3fr").classes(
                "gap-0 rounded overflow-hidden border border-sky-600 min-w-[640px] flex-1"
            ):
                for col in ("裝置名稱", "時間", "溫度", "濕度", "最後上線時間"):
                    ui.label(col).classes("bg-sky-600 text-white font-semibold text-sm px-3 py-2")
                for i, d in enumerate(devs):
                    did = d["device_id"]
                    lt = latest_map.get(did, {})
                    thr = load_thresholds(did)
                    reading_ts = lt.get("ts")
                    reading_time = (
                        pd.to_datetime(reading_ts, utc=True, format="ISO8601")
                        if reading_ts
                        else None
                    )
                    ls = d.get("last_seen")
                    seen = pd.to_datetime(ls, utc=True, format="ISO8601") if ls else None
                    online = bool(
                        seen and (datetime.now(timezone.utc) - seen).total_seconds() < 300
                    )
                    sel = did == state["device_id"]
                    row_bg = "bg-sky-100" if sel else ("bg-sky-50" if i % 2 else "bg-gray-50")
                    cell = f"{row_bg} px-3 py-2 text-sm border-t border-sky-100"
                    with ui.element("div").classes("contents cursor-pointer").on(
                        "click", lambda did=did: select_device(did)
                    ):
                        ui.label(f"{'🟢' if online else '🔴'} {d.get('name') or did}").classes(
                            f"{cell} font-medium"
                        )
                        ui.label(
                            reading_time.tz_convert(TZ).strftime("%m-%d %H:%M")
                            if reading_time
                            else "—"
                        ).classes(f"{cell} text-gray-600")
                        for m in ("temperature", "humidity"):
                            v = lt.get(m)
                            colour = (
                                "text-red-600" if _out_of_band(v, thr.get(m)) else "text-sky-700"
                            )
                            text = f"{v}{UNIT[m]}" if v is not None else "—"
                            ui.label(text).classes(f"{cell} font-semibold {colour}")
                        ui.label(
                            seen.tz_convert(TZ).strftime("%Y-%m-%d %H:%M:%S") if seen else "—"
                        ).classes(f"{cell} text-gray-600")

    @ui.refreshable
    def history_section():
        hours = RANGE_HOURS[state["range_label"]]
        hist = load_history(state["device_id"], hours)
        if hist.empty:
            ui.label("資料量還不足。").classes("text-gray-500")
            return
        ui.label(
            f"資料範圍 {hist.index[0]:%m-%d %H:%M} ～ {hist.index[-1]:%m-%d %H:%M}"
            f"（{len(hist)} 點）"
        ).classes("text-xs text-gray-400")
        thr = load_thresholds(state["device_id"])
        for m in ("temperature", "humidity"):
            col = m if m in hist.columns else (f"{m}_avg" if f"{m}_avg" in hist.columns else None)
            if not col:
                continue
            series = hist[col]                       # keep NaN rows so gaps show
            unit = f"（{UNIT[m]}）" if UNIT[m] else ""
            ui.label(f"{LABEL[m]}{unit}").classes("text-sm text-gray-500 mt-2")
            # Category axis with labels formatted straight from the Asia/Taipei
            # index — no ECharts timezone interpretation to get wrong. Bins are
            # evenly spaced (10 min raw / 1 h rollup) so it still reads as a
            # timeline. A fixed "show every Nth label" step was tuned for a
            # desktop-width chart and overlapped into unreadable mush on a
            # phone-width one — let ECharts measure the actual rendered width
            # and thin + rotate labels itself instead.
            #
            # The tick spacing itself has to depend on the selected range: 6h
            # boundaries (00/06/12/18) read fine over a single day, but the
            # same rule over 7 or 30 days puts a label on every one of those
            # boundaries across the whole window (28+ for 7 days) and the
            # axis turns into a solid wall of text. Widen to one tick/day (or
            # every 3rd day for 30 days) once the window is longer than a day.
            labels = [t.strftime("%m-%d %H:%M") for t in series.index]
            vals = [None if pd.isna(v) else round(float(v), 2) for v in series.values]

            # Overlay the 警戒範圍 upper/lower bounds as dashed reference
            # lines, so a breach is visible on the chart, not just in the
            # anomalies list. Only for an enabled threshold with a set bound.
            t = thr.get(m) or {}
            mark_lines = []
            if t.get("enabled"):
                if t.get("min_val") is not None:
                    mark_lines.append({"name": "下限", "yAxis": float(t["min_val"])})
                if t.get("max_val") is not None:
                    mark_lines.append({"name": "上限", "yAxis": float(t["max_val"])})

            series_def = {
                "type": "line",
                "data": vals,
                "connectNulls": False,
                "smooth": True,
                "showSymbol": False,
                "areaStyle": {"opacity": 0.15},
                "color": COLOR.get(m, "#0284c7"),
            }
            # ECharts' yAxis scale:true only looks at the SERIES data, not
            # markLine values — a threshold far from the current reading
            # (e.g. humidity sitting at 67-72 with a 40-60 band) fell outside
            # the auto-scaled range and the line was silently clipped. When
            # there's a threshold line, size the axis to cover data + bounds
            # explicitly instead of leaving it to auto-scale.
            if mark_lines:
                nums = [v for v in vals if v is not None] + [ml["yAxis"] for ml in mark_lines]
                y_lo, y_hi = min(nums), max(nums)
                pad = (y_hi - y_lo) * 0.08 or 1
                y_axis = {"type": "value", "min": round(y_lo - pad, 2), "max": round(y_hi + pad, 2)}
                series_def["markLine"] = {
                    "symbol": "none",
                    "silent": True,
                    "lineStyle": {"color": "#dc2626", "type": "dashed", "width": 1},
                    "label": {
                        "formatter": "{b} {c}",
                        "color": "#dc2626",
                        "fontSize": 10,
                        "position": "insideEndTop",
                    },
                    "data": mark_lines,
                }
            else:
                y_axis = {"type": "value", "scale": True}

            if hours <= 24:
                # Ticks every 3 hours from midnight (00/03/06/09/12/15/18/21);
                # full date+time.
                tick_formatter = (
                    "function(value){"
                    "var m=/(\\d{2}):(\\d{2})$/.exec(value);"
                    "if(!m)return '';"
                    "var h=parseInt(m[1],10),mi=parseInt(m[2],10);"
                    "return (mi===0&&h%3===0)?value:'';"
                    "}"
                )
            else:
                # One tick per day (7-day view) or every 3rd day (30-day
                # view), always at midnight; show just the date since the
                # time is always 00:00.
                day_step = 1 if hours <= 168 else 3
                tick_formatter = (
                    "function(value){"
                    "var m=/^(\\d{2})-(\\d{2}) (\\d{2}):(\\d{2})$/.exec(value);"
                    "if(!m)return '';"
                    "var d=parseInt(m[2],10),h=parseInt(m[3],10),mi=parseInt(m[4],10);"
                    f"return (mi===0&&h===0&&d%{day_step}===0)?value.slice(0,5):'';"
                    "}"
                )

            ui.echart(
                {
                    "grid": {"left": 45, "right": 40, "top": 10, "bottom": 50},
                    "xAxis": {
                        "type": "category",
                        "data": labels,
                        "axisLabel": {
                            # index-based thinning drifts off clean hours
                            # since the window rarely starts on one; filter
                            # by the label's own timestamp instead (see
                            # tick_formatter above). NiceGUI evaluates a
                            # ":"-prefixed value as JS (see
                            # dynamic_properties.js / echart.js).
                            "interval": 0,
                            "hideOverlap": True,
                            "rotate": 30,
                            "fontSize": 10,
                            ":formatter": tick_formatter,
                        },
                    },
                    "yAxis": y_axis,
                    "tooltip": {"trigger": "axis"},
                    "series": [series_def],
                }
            ).classes("w-full h-48")

    # ------------------------------------------------------------- 事件處理
    def refresh_all():
        overview_section.refresh()
        history_section.refresh()

    def on_device_change(e):
        state["device_id"] = e.value
        refresh_all()

    def on_range_change(e):
        state["range_label"] = e.value
        history_section.refresh()

    def on_refresh_click():
        clear_cache()
        refresh_all()

    # ---------------------------------------------------------------- 排版
    nav_bar("/", on_refresh_click, lambda: state["device_id"])

    with ui.column().classes("w-full max-w-3xl mx-auto p-4 gap-5"):
        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            overview_section()

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("歷史趨勢").classes("text-lg font-semibold")
            dev_select = ui.select(
                ids, value=state["device_id"], label="檢視裝置", on_change=on_device_change
            ).classes("w-56")
            ui.toggle(list(RANGE_HOURS.keys()), value=state["range_label"], on_change=on_range_change)
            history_section()

    # 每 60 秒自動重新整理一次(對齊裝置上傳週期)。
    ui.timer(60.0, on_refresh_click)


async def _gather_per_device(fn, devices: list[dict]) -> list:
    """Run fn(device_id) for every device concurrently (asyncio.gather), but
    a device whose call raises doesn't take the other devices down with it —
    plain asyncio.gather re-raises the first exception and drops every other
    result, which blanked out an entire fleet-wide section (toggle, select
    and all) over one device's bad call. Failed devices come back as an
    empty DataFrame instead, same as a device with genuinely no data."""
    results = await asyncio.gather(
        *(run.io_bound(fn, d["device_id"]) for d in devices), return_exceptions=True
    )
    out = []
    for d, r in zip(devices, results, strict=True):
        if isinstance(r, Exception):
            print(f"[forecast_page] {fn.__name__}({d['device_id']!r}) failed: {r!r}", flush=True)
            out.append(pd.DataFrame())
        else:
            out.append(r)
    return out


def _loading_placeholder():
    """A small "still working" row a refreshable section shows immediately
    on entry, before its first await — callers delete() it once real
    content is ready to render in its place. Without this, a section's
    title/description (created before the section itself is called) show
    up right away but its body stays visibly blank for however long the
    Supabase fetch takes, which reads as the page being stuck rather than
    loading."""
    with ui.row().classes("items-center gap-2 text-gray-400 text-sm py-2") as row:
        ui.spinner(size="sm")
        ui.label("資料分析預測中，請稍候...")
    return row


# --------------------------------------------------------------------- AI 預測
# response_timeout well above NiceGUI's 3.0s default: this page's sections
# each fan out a Supabase call per device (concurrent via asyncio.gather,
# but still one real round trip), and load_forecast_eval pages through
# every telemetry row in its lookback window on top of that — sequential
# round trips that grow with however much telemetry has accumulated.
# 10.0s still wasn't enough once weeks of continuous telemetry built up
# (shrunk the lookback window itself above — FORECAST_EVAL_LOOKBACK_ROWS —
# but keeping this generous too, as a second line of defense rather than
# chasing an exact number against a cost that keeps growing over time).
@ui.page("/forecast", title="🔮 AIoT智慧物聯系統 · AI 預測", response_timeout=20.0)
async def forecast_page(device: str = "") -> None:
    """AI 預測 used to live as a section on the main page; moved to its own
    route for the same reason 全部異常 did — a first-class nav destination
    instead of one more thing to scroll past on 首頁. Per-device (unlike
    /anomalies), so it keeps its own device selector, mirroring /admin's."""
    ui.colors(primary="#0284c7", secondary="#0891b2", accent="#22c55e", positive="#22c55e")

    # Minimal state, then nav_bar drawn right away — BEFORE the devices
    # fetch below, unlike the rest of this page (and every other page in
    # this file). nav_bar's device_id_getter only needs something to close
    # over (state gets its real device_id once devices resolves further
    # down); on_refresh_click/auto_refresh only need to exist as names,
    # their bodies referencing the @ui.refreshable sections aren't run
    # until a later click/timer tick, by which point those are defined.
    # This way the header/sidebar/footer are on screen the instant the
    # page connects, instead of waiting on a Supabase round trip first —
    # normally a 30s-cached hit, but not worth gating the whole chrome on
    # regardless (a cold cache, or the host waking from an idle sleep,
    # otherwise left the page looking like the click did nothing at all).
    state: dict = {"device_id": device}

    def on_refresh_click():
        clear_cache()
        upcoming_section.refresh()
        summary_section.refresh()
        forecast_section.refresh()

    def auto_refresh():
        # Unlike on_refresh_click (the header button, an explicit "fetch me
        # the latest now"), the unattended timer below must NOT clear_cache():
        # that wipes the single module-wide _cache dict, so a /forecast tab
        # left open was forcing every OTHER page's next visit to also pay a
        # cold-cache fetch, on top of recomputing this page's own slowest
        # query (load_forecast_eval's telemetry pagination) every 60s for no
        # reason — forecasts only change every 30 min. Just re-render; each
        # load_*()'s own @cached TTL already decides when data is stale.
        upcoming_section.refresh()
        summary_section.refresh()
        forecast_section.refresh()

    nav_bar("/forecast", on_refresh_click, lambda: state["device_id"])

    # Without this, NONE of the above actually reaches the browser any
    # sooner: NiceGUI only flushes an initial page as a partial/streaming
    # response once the client's websocket is known to be connected, and on
    # a plain top-level navigation (the normal case — not a client-side
    # transition from an already-open NiceGUI tab) nothing marks it
    # "connected" until the page function awaits this itself. Without it,
    # the whole function — nav_bar above included — silently buffers until
    # EVERY await below (all three sections' fetches) finishes, then ships
    # one single complete response; moving nav_bar earlier in the function
    # body alone doesn't change when the browser actually receives it. This
    # is NiceGUI's own documented fix for exactly this ("Await
    # ui.context.client.connected() before long-running setup").
    await ui.context.client.connected()

    devices = await run.io_bound(load_devices)
    if not devices:
        with ui.column().classes("w-full items-center gap-3 p-16"):
            ui.icon("warning", size="xl").classes("text-amber-500")
            ui.label("尚未註冊任何裝置。").classes("text-lg text-gray-500")
        return

    ids = [d["device_id"] for d in devices]
    state.update({
        "device_id": device if device in ids else ids[0],
        "upcoming_metric": "溫度",
        "upcoming_model": "全部",
        "summary_metric": "溫度",
        "summary_model": "全部",
        "fc_metric": "溫溼度",
        # default to today (Asia/Taipei); falls back to 全部 if today has no
        # rows yet (see the date_options guard below). load_forecast_eval
        # returns the full ~7-day history (see the 2026-09-29 fetch-
        # undershoot fix), so 全部 by default would dump a week on screen.
        "fc_date": (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d"),
        "fc_model": "全部",
    })

    @ui.refreshable
    async def upcoming_section():
        """Fleet-wide, one row per (device, metric, model): the forecast
        whose target time HASN'T arrived yet — what the model is currently
        predicting for ~30 min from now. Mirrors summary_section below, but
        filtered to ts_target > now instead of load_forecast_eval's
        already-matured rows, so there's no 實際/命中 column — nothing to
        compare against until that time actually arrives."""
        # load_forecasts() returns aqua_forecasts.metric as stored — the raw
        # key ("temperature"/"humidity"), NOT the Chinese label. Unlike
        # load_forecast_eval() (used by summary_section below), nothing here
        # converts it, so filtering/grouping below must compare against
        # `wanted`/METRICS directly and only map to LABEL for display.
        loading = _loading_placeholder()
        wanted = METRIC_FILTERS[state["upcoming_metric"]]
        now = pd.Timestamp.now(tz=TZ)

        # Concurrent, not sequential: this await was added to stop a direct
        # Supabase call from blocking NiceGUI's shared event loop for every
        # connected client (see the admin-page fix), but one run.io_bound
        # per device awaited one at a time in a loop just moves the same
        # total wait onto THIS page's own build time instead — on a cold
        # cache (e.g. right after a deploy, before the 25s warm loop's
        # first cycle) that chain of real network round trips across every
        # section's device loop can run past NiceGUI's 3s response_timeout
        # and this page 500s. gather lets every device's fetch happen at
        # once, so the wait is one round trip long, not N.
        fcs = await _gather_per_device(load_forecasts, devices)
        loading.delete()
        per_device_fc = []
        all_models: set[str] = set()
        for d, fc in zip(devices, fcs, strict=True):
            if fc.empty:
                continue
            fc = fc[fc["metric"].isin(wanted) & (fc["ts_target"] > now)]
            if fc.empty:
                continue
            per_device_fc.append((d, fc))
            all_models.update(fc["model"].unique())

        model_options = ["全部"] + sorted(all_models)
        if state["upcoming_model"] not in model_options:
            state["upcoming_model"] = "全部"

        def on_upcoming_model_change(e):
            state["upcoming_model"] = e.value
            upcoming_section.refresh()

        with ui.row().classes("items-center gap-4"):
            ui.toggle(
                list(METRIC_FILTERS.keys()),
                value=state["upcoming_metric"],
                on_change=on_upcoming_metric_change,
            ).props("toggle-color=green")
            ui.select(
                model_options,
                value=state["upcoming_model"],
                label="模型",
                on_change=on_upcoming_model_change,
            ).classes("w-40")

        rows = []
        for d, fc in per_device_fc:
            did = d["device_id"]
            for m in METRICS:
                g_metric = fc[fc["metric"] == m]
                if g_metric.empty:
                    continue
                for model_name in sorted(g_metric["model"].unique(), key=_model_sort_key):
                    if state["upcoming_model"] != "全部" and model_name != state["upcoming_model"]:
                        continue
                    g = g_metric[g_metric["model"] == model_name]
                    # Soonest still-upcoming target, not the newest row —
                    # with the warm-cache loop's TTL, a stale-looking older
                    # run could otherwise outrank the one that actually
                    # matters right now.
                    latest = g.sort_values("ts_target").iloc[0]
                    rows.append(
                        {
                            "device_id": d.get("name") or did,
                            "ts_target": latest["ts_target"].strftime("%m-%d %H:%M"),
                            "metric": LABEL.get(m, m),
                            "model": model_name,
                            "yhat": round(float(latest["yhat"]), 1),
                        }
                    )
        if not rows:
            ui.label("尚無即將到期的預測資料。").classes("text-gray-500")
            return
        rows.sort(key=lambda r: _model_sort_key(r["model"]))
        cols = [
            {"name": n, "label": lb, "field": n, "align": "left", "headerClasses": "bg-green text-white"}
            for n, lb in [
                ("device_id", "裝置名稱"),
                ("ts_target", "目標時間"),
                ("metric", "項目"),
                ("model", "模型"),
                ("yhat", "預測值"),
            ]
        ]
        table_rows = [{**r, "_row_id": i} for i, r in enumerate(rows)]
        with ui.element("div").classes("w-full overflow-x-auto"):
            ui.table(columns=cols, rows=table_rows, row_key="_row_id").classes("w-full")

    @ui.refreshable
    async def summary_section():
        """Fleet-wide, one row per (device, metric, model): the single
        latest forecast+actual pair for that combo, plus its aggregate
        平均誤差/命中率 — the same stats already computed per (metric,
        model) in forecast_section's caption loop below, just rolled up
        across every device instead of one device's own detail table.
        Device-independent by design (no 裝置 selector here), mirroring
        /anomalies's fleet-wide table."""
        loading = _loading_placeholder()
        wanted = METRIC_FILTERS[state["summary_metric"]]
        wanted_labels = [LABEL.get(k, k) for k in wanted]

        # Concurrent (asyncio.gather), not one await per device in a loop —
        # see upcoming_section's note above; load_forecast_eval is the
        # slowest call in this file (pages through telemetry to match
        # forecasts), so this loop was the likeliest one to tip a cold-cache
        # page build past NiceGUI's response_timeout.
        evs = await _gather_per_device(load_forecast_eval, devices)
        loading.delete()
        per_device_ev = []
        all_models: set[str] = set()
        for d, ev in zip(devices, evs, strict=True):
            if ev.empty:
                continue
            ev = ev[ev["metric"].isin(wanted_labels)]
            if ev.empty:
                continue
            per_device_ev.append((d, ev))
            all_models.update(ev["model"].unique())

        model_options = ["全部"] + sorted(all_models)
        if state["summary_model"] not in model_options:
            state["summary_model"] = "全部"

        def on_summary_model_change(e):
            state["summary_model"] = e.value
            summary_section.refresh()

        with ui.row().classes("items-center gap-4"):
            ui.toggle(
                list(METRIC_FILTERS.keys()),
                value=state["summary_metric"],
                on_change=on_summary_metric_change,
            ).props("toggle-color=green")
            ui.select(
                model_options,
                value=state["summary_model"],
                label="模型",
                on_change=on_summary_model_change,
            ).classes("w-40")

        rows = []
        for d, ev in per_device_ev:
            did = d["device_id"]
            for m in METRICS:
                label = LABEL.get(m, m)
                g_metric = ev[ev["metric"] == label]
                if g_metric.empty:
                    continue
                for model_name in sorted(g_metric["model"].unique(), key=_model_sort_key):
                    if state["summary_model"] != "全部" and model_name != state["summary_model"]:
                        continue
                    # g_metric is newest-target-first already (load_forecast_eval
                    # builds it by iterating aqua_forecasts ordered ts_target
                    # desc), so each group's first row here is its latest.
                    g = g_metric[g_metric["model"] == model_name]
                    latest = g.iloc[0]
                    rows.append(
                        {
                            "device_id": d.get("name") or did,
                            "ts_target": latest["ts_target"],
                            "metric": label,
                            "model": model_name,
                            "yhat": latest["yhat"],
                            "actual": latest["actual"],
                            "err_avg": round(float(g["err"].mean()), 2),
                            "hit": latest["hit"],
                            "hit_rate": f"{(g['hit'] == '✓').mean() * 100:.0f}%",
                        }
                    )
        if not rows:
            ui.label("尚無預測資料。").classes("text-gray-500")
            return
        # Group by model first (gbm above ewma+drift) rather than by device —
        # a stable sort keeps each model group's original device/metric order.
        rows.sort(key=lambda r: _model_sort_key(r["model"]))
        cols = [
            {"name": n, "label": lb, "field": n, "align": "left", "headerClasses": "bg-green text-white"}
            for n, lb in [
                ("device_id", "裝置名稱"),
                ("ts_target", "目標時間"),
                ("metric", "項目"),
                ("model", "模型"),
                ("yhat", "預測"),
                ("actual", "實際"),
                ("err_avg", "平均誤差"),
                ("hit", "命中"),
                ("hit_rate", "命中率"),
            ]
        ]
        table_rows = [{**r, "_row_id": i} for i, r in enumerate(rows)]
        # overflow-x-auto on a plain div, not the table itself: on a phone
        # this table's 9 columns don't fit, so it needs to scroll — bounded
        # inside the card instead of bleeding past its right border with no
        # visible affordance (how it looked before this wrapper).
        with ui.element("div").classes("w-full overflow-x-auto"):
            ui.table(columns=cols, rows=table_rows, row_key="_row_id").classes("w-full")

    @ui.refreshable
    async def forecast_section():
        loading = _loading_placeholder()
        fc = await run.io_bound(load_forecasts, state["device_id"])
        if fc.empty:
            loading.delete()
            ui.label(
                "尚無預測。執行 analysis/baseline.py（或等排程）後會出現。"
            ).classes("text-gray-500")
            return
        wanted = METRIC_FILTERS[state["fc_metric"]]
        wanted_labels = [LABEL.get(k, k) for k in wanted]

        ev_all = await run.io_bound(load_forecast_eval, state["device_id"])
        loading.delete()
        if not ev_all.empty:
            ev_all = ev_all[ev_all["metric"].isin(wanted_labels)]
        if ev_all.empty:
            return

        dates = sorted(ev_all["_date"].unique(), reverse=True)
        date_options = ["全部"] + dates
        if state["fc_date"] not in date_options:
            state["fc_date"] = "全部"

        model_options = ["全部"] + sorted(ev_all["model"].unique())
        if state["fc_model"] not in model_options:
            state["fc_model"] = "全部"

        def on_fc_date_change(e):
            state["fc_date"] = e.value
            forecast_section.refresh()

        def on_fc_model_change(e):
            state["fc_model"] = e.value
            forecast_section.refresh()

        with ui.row().classes("gap-4"):
            ui.select(
                ids, value=state["device_id"], label="裝置", on_change=on_device_change
            ).classes("w-40")
            ui.select(
                date_options, value=state["fc_date"], label="日期", on_change=on_fc_date_change
            ).classes("w-40")
            ui.select(
                model_options, value=state["fc_model"], label="模型", on_change=on_fc_model_change
            ).classes("w-40")

        ev = ev_all
        if state["fc_date"] != "全部":
            ev = ev[ev["_date"] == state["fc_date"]]
        if state["fc_model"] != "全部":
            ev = ev[ev["model"] == state["fc_model"]]
        if ev.empty:
            ui.label("沒有符合篩選條件的預測資料。").classes("text-xs text-gray-400")
            return

        with ui.column().classes("gap-1 mb-2"):
            ui.label(
                "*ewma+drift模型：近期數值指數加權平均+趨勢外推，計算快、資料需求低，"
                "適合當基準模型，當環境變異大能快速抓到新趨勢。"
            ).classes("text-xs text-gray-500")
            ui.label(
                "*gbm模型：以過去14天資料訓練梯度提升樹，納入時段特徵，能學習日夜週期"
                "變化，但需足夠歷史資料才能訓練。"
            ).classes("text-xs text-gray-500")

        # headerClasses is a genuine Quasar QTable column prop (not a
        # NiceGUI one) — see the same pattern on /anomalies's table.
        cols = [
            {"name": n, "label": lb, "field": n, "align": "left", "headerClasses": "bg-green text-white"}
            for n, lb in [
                ("ts_target", "目標時間"),
                ("metric", "項目"),
                ("model", "模型"),
                ("yhat", "預測"),
                ("actual", "實際"),
                ("err", "誤差"),
                ("hit", "命中"),
            ]
        ]
        # ts_target alone can repeat across rows now (both models predict the
        # same target time each run) — row_key needs a value unique per row.
        rows = ev.reset_index(drop=True).reset_index(names="_row_id").to_dict("records")
        with ui.element("div").classes("w-full overflow-x-auto"):
            ui.table(columns=cols, rows=rows, row_key="_row_id").classes("w-full")

    def on_upcoming_metric_change(e):
        state["upcoming_metric"] = e.value
        upcoming_section.refresh()

    def on_summary_metric_change(e):
        state["summary_metric"] = e.value
        summary_section.refresh()

    def on_device_change(e):
        state["device_id"] = e.value
        forecast_section.refresh()

    def on_fc_metric_change(e):
        state["fc_metric"] = e.value
        forecast_section.refresh()

    with ui.column().classes("w-full max-w-3xl mx-auto p-4 gap-5"):
        # 「即將到來的預測」card disabled for now (kept, not deleted, for an
        # easy re-enable): with upcoming_coro unused, don't include it in
        # the gather below either.
        # with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
        #     ui.label("即將到來的預測").classes("text-lg font-semibold")
        #     ui.label(
        #         "依裝置、溫/溼度、模型顯示下一筆即將到期(約30分鐘後)的AI預測值，"
        #         "目標時間尚未到達，還沒有實際量測值可比對。"
        #     ).classes("text-sm text-gray-500")
        #     upcoming_coro = upcoming_section()

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("AI 預測準確度").classes("text-lg font-semibold")
            ui.label(
                "依裝置、溫/溼度、模型顯示最新一筆已到期的AI預測資料，"
                "並與實際量測值做比較，評估誤差及命中率。"
            ).classes("text-sm text-gray-500")
            summary_coro = summary_section()

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("AI歷史資料查詢").classes("text-lg font-semibold")
            ui.label("依裝置、日期、模型查詢AI預測資料。").classes("text-sm text-gray-500")
            ui.toggle(
                list(METRIC_FILTERS.keys()),
                value=state["fc_metric"],
                on_change=on_fc_metric_change,
            ).props("toggle-color=green")
            forecast_coro = forecast_section()

        # Both cards above are already on screen at this point (their
        # titles, descriptions, and this page's own controls are plain
        # synchronous ui calls) — only the data-dependent body of each is
        # still pending. Running the fetches concurrently, not one card at
        # a time, means AI 預測準確度 being slow no longer holds up
        # AI歷史資料查詢 from finishing first.
        await asyncio.gather(summary_coro, forecast_coro)

    # 300s, not the other pages' 60s: this page's data (forecasts/eval) only
    # changes every 30 min, so a 60s poll bought nothing but 30x the load on
    # the slowest query in the file — see auto_refresh's own note above.
    ui.timer(300.0, auto_refresh)


# ------------------------------------------------------------- 全部異常(跨裝置)
@ui.page("/anomalies", title="🚨 AIoT智慧物聯系統 · 異常警戒")
async def anomalies_page() -> None:
    """Fleet-wide alarm list: every device mixed into one table, sorted by
    time, independent of any single-device selection (same idea as
    Grafana/Zabbix separating Alerting from a host's own dashboard). Its
    own page/route rather than a section on the main page so it reads as
    a first-class destination, not something scrolled past — 首頁's own
    per-device 近期異常 drill-down was removed once this covered the same
    ground for every device at once."""
    ui.colors(primary="#0284c7", secondary="#0891b2", accent="#22c55e", positive="#22c55e")

    devices = await run.io_bound(load_devices)
    if not devices:
        with ui.column().classes("w-full items-center gap-3 p-16"):
            ui.icon("warning", size="xl").classes("text-amber-500")
            ui.label("尚未註冊任何裝置。").classes("text-lg text-gray-500")
        return

    dev_ids = [d["device_id"] for d in devices]
    state = {
        "metric": "溫溼度",
        # default to today (Asia/Taipei); falls back to 全部 if today has no
        # rows yet (see the date_options guard below).
        "date": (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d"),
        "device": "全部",
    }

    @ui.refreshable
    def table_section():
        an = load_anomalies(None)
        wanted = METRIC_FILTERS[state["metric"]]
        if not an.empty:
            an = an[an["metric"].isin(wanted)]
        if not an.empty:
            # 一小時一筆:同一(裝置, 項目, 方法, 整點)只保留最新那筆 —
            # device_id has to be in the dedupe key here (unlike the
            # per-device table on the main page) or two devices' anomalies
            # in the same hour would collapse into one row.
            an = an.assign(_hour=an["ts"].dt.floor("h"))
            an = (
                an.sort_values("ts", ascending=False)
                .drop_duplicates(subset=["device_id", "metric", "method", "_hour"])
            )

        dates = sorted(an["ts"].dt.strftime("%Y-%m-%d").unique(), reverse=True) if not an.empty else []
        date_options = ["全部"] + dates
        if state["date"] not in date_options:
            state["date"] = "全部"
        device_options = ["全部"] + dev_ids
        if state["device"] not in device_options:
            state["device"] = "全部"

        def on_date_change(e):
            state["date"] = e.value
            table_section.refresh()

        def on_device_change(e):
            state["device"] = e.value
            table_section.refresh()

        with ui.row().classes("gap-4"):
            ui.select(
                device_options, value=state["device"], label="裝置", on_change=on_device_change
            ).classes("w-40")
            ui.select(
                date_options, value=state["date"], label="日期", on_change=on_date_change
            ).classes("w-40")
        with ui.column().classes("gap-0.5"):
            ui.label("警戒值每個整點至多一筆，警示類型分為以下兩者：").classes(
                "text-xs text-gray-400"
            )
            ui.label("*超出範圍：數值超出後台設定的上/下限。").classes(
                "text-xs text-gray-400"
            )
            ui.label(
                "*統計偏離：數值相對近1小時平均值的變化幅度異常，"
                "即使未超出上/下限也可能被標記。"
            ).classes("text-xs text-gray-400")

        if state["date"] != "全部" and not an.empty:
            an = an[an["ts"].dt.strftime("%Y-%m-%d") == state["date"]]
        if state["device"] != "全部" and not an.empty:
            an = an[an["device_id"] == state["device"]]

        if an.empty:
            with ui.row().classes("items-center gap-2 text-green-600"):
                ui.icon("check_circle")
                ui.label("目前沒有異常紀錄。")
            return
        method_label = {
            "threshold": "超出範圍",
            "rolling_zscore": "統計偏離",
            "isolation_forest": "多變量偵測",
        }
        show = an[["ts", "device_id", "metric", "value", "method", "note"]].copy()
        show["ts"] = show["ts"].dt.strftime("%m-%d %H:%M")
        show["metric"] = show["metric"].map(lambda x: LABEL.get(x, x))
        show["method"] = show["method"].map(lambda x: method_label.get(x, x))
        # headerClasses is a genuine Quasar QTable column prop (not a NiceGUI
        # one) — it lands each column's header <th> with these classes,
        # which is how a plain ui.table gets a colored header at all.
        columns = [
            {"name": n, "label": lb, "field": n, "align": "left", "headerClasses": "bg-amber-600 text-white"}
            for n, lb in [
                ("ts", "時間"),
                ("device_id", "裝置"),
                ("metric", "項目"),
                ("value", "數值"),
                ("method", "警示類型"),
                ("note", "說明"),
            ]
        ]
        rows = show.reset_index(drop=True).reset_index(names="_row_id").to_dict("records")
        with ui.element("div").classes("w-full overflow-x-auto"):
            ui.table(columns=columns, rows=rows, row_key="_row_id").classes("w-full")

    def on_metric_change(e):
        state["metric"] = e.value
        table_section.refresh()

    def on_refresh_click():
        clear_cache()
        table_section.refresh()

    nav_bar("/anomalies", on_refresh_click)

    with ui.column().classes("w-full max-w-3xl mx-auto p-4 gap-5"):
        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("異常警戒").classes("text-lg font-semibold")
            ui.label(
                "依裝置、日期顯示異常警戒資訊，並發送警戒訊息至LINE群組，"
                "相同裝置警戒間隔1小時推送1筆。"
            ).classes("text-sm text-gray-500")
            ui.toggle(
                list(METRIC_FILTERS.keys()), value=state["metric"], on_change=on_metric_change
            ).props("toggle-color=orange-9")  # matches the amber nav highlight above
            table_section()

    ui.timer(60.0, on_refresh_click)


# ---------------------------------------------------------------- SPC 製程管制
# A different analytical lens on the same aqua_telemetry_hourly/aqua_anomalies
# data /anomalies already lists — that page is the fleet-wide alarm log (what
# happened, when); this one is statistical process control (is this device's
# readings behaving like a stable process, and by how much headroom against
# its own warning thresholds). Not a replacement for /anomalies' own table —
# this page links to it instead of duplicating it.
@ui.page("/spc", title="📏 AIoT智慧物聯系統 · SPC 製程管制", response_timeout=20.0)
async def spc_page(device: str = "") -> None:
    ui.colors(primary="#0284c7", secondary="#0891b2", accent="#22c55e", positive="#22c55e")

    devices = await run.io_bound(load_devices)
    if not devices:
        with ui.column().classes("w-full items-center gap-3 p-16"):
            ui.icon("warning", size="xl").classes("text-amber-500")
            ui.label("尚未註冊任何裝置。").classes("text-lg text-gray-500")
        return

    ids = [d["device_id"] for d in devices]
    state = {
        "device_id": device if device in ids else ids[0],
        "metric": "temperature",
        "range_label": "7 天",
    }

    def cpk_status(cpk: float) -> tuple[str, str]:
        # Thresholds match the textbook Cpk reading: >=1.33 comfortable
        # headroom, 1.0-1.33 marginal, <1.0 the process is wider than spec.
        if cpk >= 1.33:
            return "良好", "green"
        if cpk >= 1.0:
            return "注意", "amber"
        return "不足", "red"

    def kpi_card(
        label: str, value: str, value_cls: str = "text-gray-800",
        badge: tuple[str, str] | None = None, note: str | None = None,
    ) -> None:
        with ui.column().classes(
            "rounded-xl border border-gray-100 shadow-sm px-4 py-3 gap-1 min-w-[150px]"
        ):
            ui.label(label).classes("text-xs text-gray-500")
            with ui.row().classes("items-baseline gap-2"):
                ui.label(value).classes(f"text-2xl font-bold {value_cls}")
                if badge:
                    text, color = badge
                    ui.badge(text, color=color)
            if note:
                ui.label(note).classes("text-[11px] text-gray-400")

    @ui.refreshable
    def control_chart_section():
        hours = RANGE_HOURS[state["range_label"]]
        hist = load_history(state["device_id"], hours)
        m = state["metric"]
        col = m if m in hist.columns else (f"{m}_avg" if f"{m}_avg" in hist.columns else None)
        if hist.empty or not col:
            ui.label("這段期間沒有足夠的資料。").classes("text-gray-500")
            return
        series = hist[col].dropna()
        if len(series) < 5:
            ui.label("資料點太少（少於 5 筆），無法計算管制界限。").classes("text-gray-500")
            return

        cl = float(series.mean())

        # Two different sigmas, two different questions — conflating them
        # was the actual bug here. sigma_within (average moving range / d2,
        # the standard individuals-chart estimator — d2=1.128 for n=2) only
        # sees point-to-point noise, so it's blind to slow drift (e.g. the
        # day/night cycle) and is what control limits and Cpk are supposed
        # to use. sigma_overall (plain sample stdev) sees everything
        # including that drift, which is what Ppk is supposed to use. Using
        # sigma_overall for both — as this used to — makes control limits
        # drift-inflated (too wide to ever flag anything) and mislabels the
        # resulting capability number "Cpk" when it's actually Ppk.
        moving_range = series.diff().abs().dropna()
        sigma_within = float(moving_range.mean()) / 1.128 if len(moving_range) else 0.0
        sigma_overall = float(series.std(ddof=1)) if len(series) > 1 else 0.0

        ucl, lcl = cl + 3 * sigma_within, cl - 3 * sigma_within
        unit = UNIT.get(m, "")

        thr = load_thresholds(state["device_id"]).get(m) or {}
        usl, lsl = thr.get("max_val"), thr.get("min_val")
        cpk = ppk = usl_f = lsl_f = None
        if thr.get("enabled") and usl is not None and lsl is not None:
            usl_f, lsl_f = float(usl), float(lsl)
            if sigma_within > 0:
                cpk = min((usl_f - cl) / (3 * sigma_within), (cl - lsl_f) / (3 * sigma_within))
            if sigma_overall > 0:
                ppk = min((usl_f - cl) / (3 * sigma_overall), (cl - lsl_f) / (3 * sigma_overall))

        ooc_mask = (series > ucl) | (series < lcl)
        ooc_count = int(ooc_mask.sum())
        ooc_pct = ooc_count / len(series) * 100

        with ui.row().classes("w-full flex-wrap gap-3"):
            kpi_card(f"平均{LABEL[m]}", f"{cl:.1f}{unit}")
            kpi_card(
                "管制外點數", f"{ooc_count} ({ooc_pct:.0f}%)",
                "text-red-600" if ooc_count else "text-gray-800",
            )
            if cpk is not None:
                cpk_badge = cpk_status(cpk)
                # A green "良好" next to a red Ppk is exactly the "stable
                # short-term, drifting long-term" case the footnote below
                # explains — but a viewer who only glances at the colour
                # sees "良好" and nothing else. Flag that specific
                # contradiction instead of leaving a plain green badge
                # that reads as "no problem" on its own.
                if cpk_badge[1] == "green" and ppk is not None and cpk_status(ppk)[1] == "red":
                    cpk_badge = ("僅短期穩定", "amber")
                kpi_card(
                    "製程能力指標 Cpk", f"{cpk:.2f}", badge=cpk_badge,
                    note="短期變異（組內，逐點波動）",
                )
            else:
                kpi_card(
                    "製程能力指標 Cpk", "—", "text-gray-400",
                    note="此裝置尚未設定警戒門檻",
                )
            if ppk is not None:
                kpi_card(
                    "製程績效指標 Ppk", f"{ppk:.2f}", badge=cpk_status(ppk),
                    note="長期變異（整體，含飄移趨勢）",
                )

        # sigma_within only sees point-to-point noise, so when the metric's
        # real movement over the window (day/night cycle, a step change)
        # is bigger than that noise, a large share of points end up
        # "out of control" — not because each one is an isolated event,
        # but because the whole window drifted past a narrow band. A
        # control chart is supposed to flag the rare exception; past this
        # point it's flagging the window's own trend instead, which is
        # worth saying plainly rather than leaving a wall of red dots to
        # speak for itself.
        if ooc_pct > 20:
            with ui.row().classes(
                "w-full items-start gap-2 rounded-lg bg-amber-50 border border-amber-200 px-3 py-2"
            ):
                ui.icon("warning", color="amber-600").classes("mt-0.5 text-base")
                ui.label(
                    f"管制外比例偏高（{ooc_pct:.0f}%）：通常代表這段期間本身的真實變化"
                    "（例如日夜溫度循環、階梯式跳動）大過逐點雜訊估計出的管制界限寬度，"
                    "而不是真的有這麼多筆各自獨立的異常讀值。請把它當成「這段期間本身"
                    "不是穩態」的訊號來解讀，而非逐一核對每個紅點代表的事件。"
                ).classes("text-xs text-amber-800")

        labels = [t.strftime("%m-%d %H:%M") for t in series.index]
        vals = [round(float(v), 2) for v in series.values]
        ooc_vals = [
            round(float(v), 2) if flag else None
            for v, flag in zip(series.values, ooc_mask.values, strict=True)
        ]

        nums = [*vals, round(ucl, 2), round(lcl, 2)]
        y_lo, y_hi = min(nums), max(nums)
        span = (y_hi - y_lo) or 1
        # Stretch to include USL/LSL only if that's a modest reach, not
        # however far away it happens to be. A device with real capability
        # margin (this one: Cpk 2.5) can easily have a spec limit far
        # outside where the readings and control limits ever go — forcing
        # the axis open that wide just to fit it then squashes the actual
        # data into a sliver at the top (or bottom) of the chart, on a
        # real device with USL/LSL 31/22 against data that stays in
        # 26-33. Past this reach, the spec line simply doesn't render
        # instead — which is itself the right signal ("the spec isn't
        # anywhere near a real concern here"), not a bug to chase.
        for bound in (usl_f, lsl_f):
            if bound is not None and y_lo - span * 0.25 <= bound <= y_hi + span * 0.25:
                y_lo, y_hi = min(y_lo, bound), max(y_hi, bound)
        pad = (y_hi - y_lo) * 0.08 or 1

        # Same label-thinning approach as the main page's own
        # history_section() (see its comment there) — hideOverlap alone
        # wasn't enough once a 7/30-day window put every hourly tick on
        # screen at once; filter by the label's own timestamp instead of
        # a fixed index step, since the window rarely starts on a clean
        # boundary.
        if hours <= 24:
            tick_formatter = (
                "function(value){"
                "var m=/(\\d{2}):(\\d{2})$/.exec(value);"
                "if(!m)return '';"
                "var h=parseInt(m[1],10),mi=parseInt(m[2],10);"
                "return (mi===0&&h%3===0)?value:'';"
                "}"
            )
        else:
            day_step = 1 if hours <= 168 else 3
            tick_formatter = (
                "function(value){"
                "var m=/^(\\d{2})-(\\d{2}) (\\d{2}):(\\d{2})$/.exec(value);"
                "if(!m)return '';"
                "var d=parseInt(m[2],10),h=parseInt(m[3],10),mi=parseInt(m[4],10);"
                f"return (mi===0&&h===0&&d%{day_step}===0)?value.slice(0,5):'';"
                "}"
            )

        # "end" position lands just past the line's right end — in the
        # grid's right margin, widened below specifically to hold it — so
        # the label sits right next to its own line (unlike the earlier
        # fixed-corner text block) without being able to land on top of
        # the data, which is confined to the grid's interior. USL/LSL
        # (when this device has a threshold configured) use the same
        # mechanism, in a different colour so they read as "the spec
        # limits Cpk compares against", distinct from CL/UCL/LCL.
        mark_lines = [
            {
                "name": "CL", "yAxis": round(cl, 2),
                "lineStyle": {"color": "#94a3b8", "type": "dashed", "width": 1},
                "label": {"color": "#64748b", "formatter": "CL {c}"},
            },
            {
                "name": "UCL", "yAxis": round(ucl, 2),
                "lineStyle": {"color": "#dc2626", "type": "dashed", "width": 1},
                "label": {"color": "#dc2626", "formatter": "UCL {c}"},
            },
            {
                "name": "LCL", "yAxis": round(lcl, 2),
                "lineStyle": {"color": "#dc2626", "type": "dashed", "width": 1},
                "label": {"color": "#dc2626", "formatter": "LCL {c}"},
            },
        ]
        if usl_f is not None:
            mark_lines.append({
                "name": "USL", "yAxis": round(usl_f, 2),
                "lineStyle": {"color": "#16a34a", "type": "dotted", "width": 1},
                "label": {"color": "#16a34a", "formatter": "USL {c}"},
            })
        if lsl_f is not None:
            mark_lines.append({
                "name": "LSL", "yAxis": round(lsl_f, 2),
                "lineStyle": {"color": "#16a34a", "type": "dotted", "width": 1},
                "label": {"color": "#16a34a", "formatter": "LSL {c}"},
            })

        ui.echart(
            {
                "tooltip": {"trigger": "axis"},
                # Pinned explicitly — a user screenshot showed it rendering
                # right on top of the rotated x-axis labels instead of
                # where a bare {"data": [...]} (no position) was expected
                # to put it, on a chart this short (h-64).
                "legend": {"data": [LABEL[m], "管制外讀值"], "top": 0},
                "grid": {"left": 50, "right": 70, "top": 55, "bottom": 75},
                "xAxis": {
                    "type": "category",
                    "data": labels,
                    "axisLabel": {
                        "interval": 0,
                        "hideOverlap": True,
                        "rotate": 30,
                        "fontSize": 10,
                        ":formatter": tick_formatter,
                    },
                },
                "yAxis": {
                    "type": "value",
                    "min": round(y_lo - pad, 2),
                    "max": round(y_hi + pad, 2),
                },
                "series": [
                    {
                        "name": LABEL[m],
                        "type": "line",
                        "data": vals,
                        "connectNulls": False,
                        "smooth": True,
                        "showSymbol": False,
                        "color": COLOR.get(m, "#2563eb"),
                        "markLine": {
                            "symbol": "none",
                            "silent": True,
                            "label": {"fontSize": 10, "position": "end"},
                            "data": mark_lines,
                        },
                    },
                    {
                        "name": "管制外讀值",
                        "type": "scatter",
                        "data": ooc_vals,
                        # A compromise, not a final answer: too big/opaque
                        # and a high out-of-control fraction turns into a
                        # solid red smear (what size 7/opacity 1 looked
                        # like); too small/faint and the points become hard
                        # to see against the line at all (what size
                        # 5/opacity 0.55 turned out to be, per a user
                        # screenshot) — this is a middle ground, not a
                        # guarantee it reads well at every out-of-control
                        # percentage.
                        "symbolSize": 7,
                        "itemStyle": {"opacity": 0.65},
                        "color": "#dc2626",
                        "z": 10,
                    },
                ],
            }
        ).classes("w-full h-72")
        ui.label(
            f"＊中心線與管制界限以目前選取的「{state['range_label']}」資料範圍計算，"
            "並非固定的獨立基準期間。管制界限與 Cpk 用組內（逐點）變異，只對短期波動敏感；"
            "Ppk 用整體變異，連日夜漂移這類長期趨勢也算進去——兩者出現落差（例如 Cpk 高、"
            "Ppk 低）代表製程短期穩定，但長期有真實的漂移，不是計算錯誤。"
        ).classes("text-xs text-gray-400")

    @ui.refreshable
    def pareto_section():
        # Must follow the same range_label the control chart above uses —
        # load_anomalies() on its own has no date filter (just "most
        # recent up to `limit` rows"), so without this the two charts on
        # one page, sharing one range toggle, would silently show two
        # different time windows: the control chart honouring "7 天" and
        # this one quietly going back further. The limit is raised well
        # past load_anomalies()'s own 1000-row default so a busy device's
        # 30-day window isn't truncated before the date filter below even
        # gets to run.
        hours = RANGE_HOURS[state["range_label"]]
        an = load_anomalies(state["device_id"], limit=5000)
        m = state["metric"]
        if not an.empty:
            an = an[an["metric"] == m]
        if not an.empty:
            cutoff = pd.Timestamp.now(tz="UTC").tz_convert(TZ) - pd.Timedelta(hours=hours)
            an = an[an["ts"] >= cutoff]
        if an.empty:
            ui.label("這個範圍內這個項目沒有異常紀錄可供分析。").classes("text-gray-500")
            return

        # Grouping by the individual hour (24 possible categories) spread
        # counts thin enough that "其他" (the folded long tail) ended up
        # the biggest bar most of the time — 5-6 成 of the total — which
        # defeats the point of a Pareto chart (naming a concentrated
        # "vital few", not "everything is roughly equally rare"). 4-hour
        # blocks (6 categories, still a time-of-day story) concentrate
        # enough real counts per bar that 其他 stays genuinely small.
        block_hour = (an["ts"].dt.hour // 4) * 4
        by_block = block_hour.value_counts().sort_values(ascending=False)
        total = int(by_block.sum())

        categories: list[str] = []
        counts: list[int] = []
        for start, count in by_block.items():
            end = (start + 4) % 24
            categories.append(f"{start:02d}-{end:02d}時")
            counts.append(int(count))

        cum_data: list[float] = []
        cum = 0.0
        eighty_idx = None
        for i, count in enumerate(counts):
            cum += count / total * 100
            cum_data.append(round(cum, 1))
            if eighty_idx is None and cum >= 80:
                eighty_idx = i
        pct_data = [round(c / total * 100, 1) for c in counts]

        ui.echart(
            {
                "tooltip": {"trigger": "axis"},
                "legend": {"data": ["單時段占比", "累積百分比"], "top": 0},
                "grid": {"left": 45, "right": 45, "top": 40, "bottom": 70},
                "xAxis": {
                    "type": "category",
                    "data": categories,
                    # Rotated — unrotated, 6 "00-04時"-style labels at
                    # mobile width ran into each other (each label is
                    # roughly as wide as its own bar slot), per a user
                    # screenshot.
                    "axisLabel": {"interval": 0, "rotate": 40, "fontSize": 10, "margin": 10},
                },
                # Two y-axes, not one shared 0-100% axis: with only 6
                # categories a single bar rarely reaches much past ~20%,
                # so sharing the cumulative line's 0-100% axis left most of
                # the chart's vertical space empty above the bars — a
                # user screenshot showed this as a big blank area. Axis 0
                # auto-scales to the bars' own range (0 to whatever's
                # actually there); axis 1 stays a fixed 0-100% for the
                # cumulative line, which is what the 80% reference line
                # and its label now belong to as well.
                "yAxis": [
                    # Left axis (bars) deliberately has no gridlines of its
                    # own: with two y-axes on different scales sharing the
                    # same physical height, a bar's value and the
                    # cumulative line's equal-looking value land at
                    # different heights (e.g. a bar reading 20.8% reaches
                    # ~83% up the chart on a 0-25%-auto-scaled left axis,
                    # while the cumulative line's own first point, also
                    # 20.8%, sits at just 20.8% up the fixed 0-100% right
                    # axis) — drawing both axes' gridlines at once makes it
                    # look like the two series disagree on the same number.
                    # Showing only the right axis's gridlines (a fixed,
                    # consistent 0/20/40/60/80/100% scale) and relying on
                    # the bars' own on-bar value labels for their numbers
                    # avoids that illusion instead of trying to reconcile
                    # two different scales' gridlines.
                    {
                        "type": "value", "min": 0,
                        "axisLabel": {"formatter": "{value}%"},
                        "splitLine": {"show": False},
                    },
                    {
                        "type": "value", "min": 0, "max": 100, "position": "right",
                        "axisLabel": {"formatter": "{value}%"},
                    },
                ],
                "series": [
                    {
                        "name": "單時段占比", "type": "bar", "data": pct_data, "color": "#2563eb",
                        "label": {"show": True, "position": "top", "fontSize": 10,
                                  "formatter": "{c}%"},
                    },
                    {
                        "name": "累積百分比", "type": "line", "data": cum_data, "yAxisIndex": 1,
                        "color": "#0d9488", "symbolSize": 7,
                        # only the last point (100%) and the point where the
                        # cumulative line first crosses 80% get a direct
                        # label — "selective", not every point.
                        "label": {
                            "show": True, "fontSize": 10,
                            ":formatter": (
                                "function(p){"
                                f"return (p.dataIndex==={len(cum_data) - 1}"
                                f"||p.dataIndex==={eighty_idx if eighty_idx is not None else -1})"
                                "?p.value+'%':'';"
                                "}"
                            ),
                        },
                        # the classic Pareto 80/20 reference line — the one
                        # annotation actually worth labelling, rather than
                        # labelling every cumulative point (which is what
                        # overlapped into unreadable mush before). Belongs
                        # on this series (axis 1, the 0-100% one) now that
                        # the bars have their own separate axis.
                        "markLine": {
                            "symbol": "none", "silent": True,
                            "lineStyle": {"color": "#94a3b8", "type": "dashed", "width": 1},
                            "label": {"color": "#64748b", "formatter": "80%", "position": "insideEndTop"},
                            "data": [{"yAxis": 80}],
                        },
                    },
                ],
            }
        ).classes("w-full h-72")

    def refresh_all():
        control_chart_section.refresh()
        pareto_section.refresh()

    def on_device_change(e):
        state["device_id"] = e.value
        refresh_all()

    def on_metric_change(e):
        state["metric"] = e.value
        refresh_all()

    def on_range_change(e):
        state["range_label"] = e.value
        control_chart_section.refresh()

    def on_refresh_click():
        clear_cache()
        refresh_all()

    nav_bar("/spc", on_refresh_click, lambda: state["device_id"])

    with ui.column().classes("w-full max-w-3xl mx-auto p-4 gap-5"):
        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("SPC 製程管制").classes("text-lg font-semibold")
            ui.label(
                "用統計製程管制（SPC）的角度檢視感測資料：管制圖找出偏離穩定範圍的讀值，"
                "柏拉圖找出異常最集中的時段，Cpk、Ppk 評估短期與長期表現跟警戒門檻的餘裕。"
            ).classes("text-sm text-gray-500")
            with ui.row().classes("items-center gap-4 flex-wrap"):
                ui.select(
                    ids, value=state["device_id"], label="檢視裝置", on_change=on_device_change
                ).classes("w-56")
                ui.toggle(
                    {"temperature": "溫度", "humidity": "濕度"},
                    value=state["metric"], on_change=on_metric_change,
                )
                ui.toggle(
                    list(RANGE_HOURS.keys()), value=state["range_label"], on_change=on_range_change
                )
            control_chart_section()

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("異常時段分布（柏拉圖）").classes("text-lg font-semibold")
            ui.label("依 4 小時時段分組的警戒觸發次數，由多到少排列。").classes("text-sm text-gray-500")
            # This "異常" is a different thing from the control chart's own
            # "管制外點數" above — easy to read the two numbers side by side
            # on one page and assume they're counting the same thing, so
            # say plainly that they aren't: this one counts /admin's
            # manually-set threshold breaches (aqua_anomalies), the
            # control chart counts breaches of the statistically-computed
            # CL/UCL/LCL above, from this device's own recent data.
            ui.label(
                "＊這裡的「異常」是 /admin 設定的警戒門檻被觸發的次數，"
                "跟上面管制圖的「管制外點數」是兩種不同的判斷標準——"
                "管制圖看的是跟這台裝置自己最近的波動範圍比，這裡看的是有沒有"
                "超出你手動設定的門檻值，兩者數字不一致是正常的。"
            ).classes("text-xs text-gray-400")
            pareto_section()

        with ui.row().classes("w-full justify-end"):
            ui.button(
                "查看完整異常明細 →", on_click=lambda: ui.navigate.to("/anomalies")
            ).props("flat color=primary no-caps")

    ui.timer(60.0, on_refresh_click)


# ---------------------------------------------------------------- AI 問答
# Bound once at import time (not per-page-visit) — AskTools is just a thin
# wrapper over the same load_*() functions every other page already calls,
# cheap to construct and fine to share across every connection. GEMINI_API_KEY
# missing is the normal "not configured yet" state (mirrors worker/ingest.py's
# LINE_CHANNEL_TOKEN pattern): the page renders a "功能未啟用" card instead of
# failing dashboard startup, so a demo deploy with no key still serves every
# other page normally.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL
ASK_REQUIRE_AUTH = os.environ.get("ASK_REQUIRE_AUTH", "false").strip().lower() == "true"
ASK_ENABLED = bool(GEMINI_API_KEY)

_ask_rate_limiter = RateLimiter()
_login_lockout = LoginLockout()
_ask_llm: GeminiLLMClient | None = None  # lazy: only built on the first real
# question, not at import time, so a misconfigured/invalid key surfaces as a
# normal in-chat error on first use rather than crashing the whole process
# before any page can render.


def _get_ask_llm() -> GeminiLLMClient:
    global _ask_llm
    if _ask_llm is None:
        _ask_llm = GeminiLLMClient(api_key=GEMINI_API_KEY, model=GEMINI_MODEL)
    return _ask_llm


def search_kb(query: str) -> list[dict]:
    """RAG retrieval for search_manual (ask/tools.py). Embeds `query` with
    the asymmetric "search result" task prefix — see GeminiLLMClient.embed's
    own docstring for why this exact prefix has to match
    tools/build_kb_embeddings.py's document-side "title: ... | text: ..."
    prefix — then returns the closest FAQ/manual entries via the
    match_aqua_kb Postgres function (pgvector cosine distance).

    sb_read() (anon key) is safe here, unlike load_all_latest(): aqua_kb has
    its own anon SELECT policy (sql/11_knowledge_base.sql) since this is
    public FAQ content, not sensitive."""
    vector = _get_ask_llm().embed(f"task: search result | query: {query}")
    return sb_read().rpc("match_aqua_kb", {"query_embedding": vector, "match_count": 5}).execute().data


_ask_tools = AskTools(
    load_devices=load_devices,
    load_history=load_history,
    load_anomalies=load_anomalies,
    load_forecasts=load_forecasts,
    load_all_latest=load_all_latest,
    search_kb=search_kb,
)

# ---------------------------------------------------------------- MCP server
# Exposes the same _ask_tools (above) over the Model Context Protocol, so
# any MCP client (Claude Desktop, Claude Code, ...) can query this system's
# live data directly — not only through /ask's Gemini agent. Off unless
# MCP_API_KEY is set, same "missing secret = feature off" pattern as
# GEMINI_API_KEY/LINE_CHANNEL_TOKEN elsewhere in this project. Mounted on
# this same NiceGUI service (no new Render service, no new cost) — see
# mcp_server.py's own docstring for why it needs app.on_startup/on_shutdown
# wired in, not just app.mount() on its own.
MCP_API_KEY = os.environ.get("MCP_API_KEY", "")
if MCP_API_KEY:
    _mcp_allowed_hosts = [
        h.strip()
        for h in os.environ.get(
            "MCP_ALLOWED_HOSTS",
            os.environ.get("RENDER_EXTERNAL_HOSTNAME", "localhost,127.0.0.1"),
        ).split(",")
        if h.strip()
    ]
    _mcp_server = build_mcp_server(_ask_tools)
    app.mount("/mcp", build_mcp_asgi_app(_mcp_server, api_key=MCP_API_KEY, allowed_hosts=_mcp_allowed_hosts))
    app.on_startup(lambda: start_mcp_session(_mcp_server))
    app.on_shutdown(stop_mcp_session)


def _browser_identity() -> str:
    """Stable per-browser id — same app.storage.user (signed cookie, see
    STORAGE_SECRET) mechanism get_theme()/set_theme() already use, not the
    NiceGUI connection id, so refreshing the page doesn't quietly reset a
    visitor's /ask quota or login-lockout state. Used by both the /ask rate
    limiter and the login lockout (LoginLockout, in auth.py)."""
    try:
        store = app.storage.user
        if "browser_id" not in store:
            store["browser_id"] = secrets.token_hex(8)
        return store["browser_id"]
    except Exception:
        return "unknown"


@ui.page("/ask", title="🤖 AIoT智慧物聯系統 · AI 問答")
async def ask_page() -> None:
    ui.colors(primary="#0284c7", secondary="#0891b2", accent="#22c55e", positive="#22c55e")

    state = {"unlocked": not (ASK_REQUIRE_AUTH and ADMIN_AUTH_REQUIRED), "messages": [], "busy": False}

    @ui.refreshable
    def chat_log() -> None:
        if not state["messages"]:
            # Two example groups so a first-time visitor sees /ask can answer
            # both live-data questions (query tools) and how-to questions
            # (search_manual over the FAQ knowledge base). Every how-to
            # example below has a matching entry in tools/kb_content.py.
            with ui.column().classes("gap-1"):
                ui.label("可查數據：").classes("text-sm text-gray-500")
                ui.label(
                    "「最新溫度是多少？」「昨天最高溫幾度？」「過去24小時有沒有異常？」「接下來的預測？」"
                ).classes("text-sm text-gray-400 italic")
                ui.label("可問使用方式：").classes("text-sm text-gray-500 mt-2")
                ui.label(
                    "「怎麼重設 Wi-Fi？」「LINE 通知怎麼設定？」「登入被鎖住怎麼辦？」"
                ).classes("text-sm text-gray-400 italic")
        for m in state["messages"]:
            is_user = m["role"] == "user"
            with ui.row().classes("w-full " + ("justify-end" if is_user else "justify-start")):
                with ui.card().classes(
                    # Quasar's own "green" utility (bg-green), not Tailwind's
                    # bg-green-600 — matching /forecast's table headers and
                    # toggle (headerClasses "bg-green", toggle-color=green)
                    # exactly rather than a similar-but-different shade.
                    ("bg-green text-white" if is_user else "bg-gray-100 text-gray-800")
                    + " max-w-[85%] p-3"
                ).props("flat"):
                    if is_user:
                        # Plain text, not markdown: this is an exact echo of
                        # what the visitor typed, not model output — no
                        # reason to interpret any *asterisks* they happened
                        # to type as formatting.
                        ui.label(m["text"]).classes("whitespace-pre-wrap text-sm")
                    else:
                        # The model's answers commonly use **bold**/bullet
                        # lists (its own habit, not something the system
                        # prompt asks for) — rendered as markdown so that
                        # shows up as actual formatting instead of literal
                        # asterisks. sanitize=True (ui.markdown's default)
                        # runs the content through DOMPurify client-side, so
                        # this stays safe even though the text ultimately
                        # originates from a public, unauthenticated LLM
                        # response on a public page.
                        ui.markdown(m["text"]).classes("text-sm ask-markdown")

    @ui.refreshable
    async def gate_or_content() -> None:
        if not ASK_ENABLED:
            with ui.card().classes(SECTION_CARD_CLASSES + " items-center gap-2 p-10").props("flat"):
                ui.icon("smart_toy", size="xl").classes("text-gray-400")
                ui.label("功能未啟用").classes("text-lg text-gray-500")
                ui.label("尚未設定 GEMINI_API_KEY。").classes("text-xs text-gray-400")
            return

        if ASK_REQUIRE_AUTH and ADMIN_AUTH_REQUIRED and not state["unlocked"]:
            with ui.card().classes("w-full max-w-sm mx-auto mt-10 items-center gap-3 p-6"):
                ui.icon("lock", size="xl").classes("text-gray-400")
                ui.label("AI 問答登入").classes("text-lg font-semibold")
                user = ui.input("帳號").classes("w-full")
                pw = ui.input("密碼", password=True).classes("w-full")
                ui.label(_login_lockout.describe()).classes("text-xs text-gray-400")

                def try_unlock(user=user, pw=pw):
                    identity = _browser_identity()
                    locked = _login_lockout.check(identity)
                    if locked:
                        _log_auth_event("ask", user.value, "blocked")
                        ui.notify(locked, type="negative")
                        return
                    ok = secrets.compare_digest(user.value, DASH_USERNAME) and check_password(
                        pw.value, DASH_PASSWORD_HASH
                    )
                    if ok:
                        _login_lockout.record_success(identity)
                        _log_auth_event("ask", user.value, "success")
                        state["unlocked"] = True
                        gate_or_content.refresh()
                    else:
                        _login_lockout.record_failure(identity)
                        _log_auth_event("ask", user.value, "failed")
                        ui.notify("帳號或密碼錯誤", type="negative")

                pw.on("keydown.enter", try_unlock)
                ui.button("登入", on_click=try_unlock).classes("w-full").props("color=primary")
            return

        with ui.card().classes(SECTION_CARD_CLASSES + " gap-3 p-4").props("flat"):
            with ui.column().classes("w-full gap-2 max-h-[55vh] min-h-[200px] overflow-y-auto"):
                chat_log()
            # Input and button stacked on their own rows (input full-width,
            # button right-aligned below it) rather than side by side —
            # requested after the side-by-side layout (with flex-nowrap)
            # still read as cramped on a real phone. Sidesteps that whole
            # class of "does it fit on one line at this width" problem:
            # each row always has its own full width to work with.
            with ui.column().classes("w-full gap-2"):
                # outlined: the default Quasar "standard" input is just a
                # bottom border, easy to miss as a tappable field on mobile
                # (user feedback from a live screenshot).
                question_input = ui.input(
                    placeholder="輸入問題，例如「最新溫度是多少？」或「怎麼重設 Wi-Fi？」"
                ).classes("w-full")
                question_input.props(f"outlined dense maxlength={MAX_QUESTION_CHARS}")

                # Nested here (not a sibling of gate_or_content) so it closes
                # over question_input/send_button directly — those are local
                # to this refreshable's own call, recreated fresh on every
                # gate_or_content.refresh(), so a function defined outside it
                # could only ever see a stale or undefined reference.
                async def send(_=None) -> None:
                    if state["busy"]:
                        return
                    question = question_input.value.strip()
                    if not question:
                        return
                    if len(question) > MAX_QUESTION_CHARS:
                        ui.notify(f"問題請在 {MAX_QUESTION_CHARS} 字以內。", type="warning")
                        return
                    reason = _ask_rate_limiter.check(_browser_identity())
                    if reason:
                        ui.notify(reason, type="warning")
                        return

                    question_input.value = ""
                    state["busy"] = True
                    send_button.props("loading")
                    state["messages"].append({"role": "user", "text": question})
                    state["messages"].append({"role": "assistant", "text": "思考中…"})
                    chat_log.refresh()
                    try:
                        _ask_rate_limiter.record(_browser_identity())
                        answer = await run.io_bound(
                            answer_question, question, llm=_get_ask_llm(), tools=_ask_tools
                        )
                    except Exception as exc:
                        logging.getLogger(__name__).warning("ask page: generate failed: %s", exc)
                        answer = "發生錯誤，請稍後再試。"
                    state["messages"][-1] = {"role": "assistant", "text": answer}
                    state["busy"] = False
                    send_button.props(remove="loading")
                    chat_log.refresh()

                question_input.on("keydown.enter", send)
                with ui.row().classes("w-full justify-end"):
                    # color=green: same Quasar named color as the user
                    # bubble above and /forecast's table headers/toggle —
                    # not the page-wide primary (sky blue).
                    send_button = ui.button("送出", icon="send", on_click=send).props("color=green")

    nav_bar("/ask", lambda: chat_log.refresh(), None)

    with ui.column().classes("w-full max-w-3xl mx-auto p-4 gap-3"):
        ui.label("AI 問答").classes("text-lg font-semibold")
        ui.label(
            "用中文提問：可以查感測數據、異常警戒與 AI 預測（AI 會呼叫唯讀查詢工具取得真實數值），"
            "也可以問系統的使用方式與故障排除（AI 會查內建的 FAQ 說明）。"
            "回答最後會附上資料來源，方便驗證。"
        ).classes("text-xs text-gray-400")
        await gate_or_content()


# ---------------------------------------------------------------- 管理後台
@ui.page("/admin", title="⚙️ AIoT智慧物聯系統 · 後台設定")
async def admin_page(device: str = "") -> None:
    """所有需要設定/會改變裝置或雲端行為的功能都集中在這裡:推播設定、
    顯示設定(OLED 虛擬寵物)、警戒設定。主頁維持純檢視,不放任何設定。

    `device` is an optional ?device=... query param nav_bar() carries over
    from whichever page linked here, so switching to admin doesn't reset
    back to the first device in the list — pages are independent NiceGUI
    sessions with no shared state, so this query param is the only link
    between them."""
    ui.colors(primary="#0284c7", secondary="#0891b2", accent="#22c55e", positive="#22c55e")

    devices = await run.io_bound(load_devices)
    if not devices:
        with ui.column().classes("w-full items-center gap-3 p-16"):
            ui.icon("warning", size="xl").classes("text-amber-500")
            ui.label("尚未註冊任何裝置。").classes("text-lg text-gray-500")
        return

    ids = [d["device_id"] for d in devices]
    state = {"device_id": device if device in ids else ids[0], "unlocked": not ADMIN_AUTH_REQUIRED}

    def device() -> dict:
        return next(d for d in devices if d["device_id"] == state["device_id"])

    OVERRIDE_LABEL = {"default": "跟隨全域設定", "pause": "強制暫停", "on": "強制開啟"}
    OVERRIDE_TO_VALUE = {"default": None, "pause": True, "on": False}

    # notify_section and its two Supabase calls below are deliberately async:
    # load_global_line_paused/load_device_line_paused aren't @cached (see
    # their own docstrings — they must read back exactly what was just
    # written), so unlike every other load_*() in this file they hit
    # Supabase directly on every single visit to this page, with nothing to
    # warm them. Calling them synchronously blocked NiceGUI's one shared
    # event loop for that round-trip — stalling the websocket ping/pong of
    # every other connected client (web or mobile) at the same time,
    # regardless of which page they were on. That matched a real complaint:
    # frequent "connection lost" reports whenever anyone switched pages.
    @ui.refreshable
    async def notify_section():
        paused = await run.io_bound(load_global_line_paused)

        async def on_toggle(e):
            await run.io_bound(set_global_line_paused, not e.value)
            ui.notify(
                "已開啟 LINE 推播（全域）" if e.value else "已關閉 LINE 推播（全域）",
                type="positive" if e.value else "warning",
            )
            notify_section.refresh()

        # No justify-between: on a wide desktop card that stretches the
        # switch all the way to the far right edge, well past the label it
        # belongs to. A plain row hugs the switch right next to its text
        # instead, at a normal gap.
        with ui.row().classes("items-center gap-4"):
            with ui.column().classes("gap-0"):
                ui.label("LINE 警示推播").classes("font-medium")
                ui.label(f"全域預設：{'已關閉' if paused else '已開啟'}").classes(
                    "text-xs text-gray-400"
                )
            with ui.row().classes("items-center gap-1"):
                if paused:
                    ui.icon("notifications_off").classes("text-amber-500")
                ui.switch(value=not paused, on_change=on_toggle)

        ui.separator().classes("my-2")

        device_id = state["device_id"]
        override = await run.io_bound(load_device_line_paused, device_id)
        override_key = "default" if override is None else ("pause" if override else "on")

        async def on_override_change(e, device_id=device_id):
            try:
                await run.io_bound(set_device_line_paused, device_id, OVERRIDE_TO_VALUE[e.value])
            except Exception as exc:
                ui.notify(f"更新失敗：{exc}", type="negative")
                return
            ui.notify(f"已更新「{device_id}」的個別覆寫設定。", type="positive")
            notify_section.refresh()

        ui.select(
            OVERRIDE_LABEL,
            value=override_key,
            label=f"「{device_id}」個別覆寫",
            on_change=on_override_change,
        ).classes("w-56")
        ui.label(
            "個別裝置可覆寫全域設定，例如全域開啟推播時，仍可為單一裝置（如維修中）強制暫停。"
        ).classes("text-xs text-gray-400")

    @ui.refreshable
    def display_section():
        dev = device()
        current_pet = dev.get("pet_skin") or "drop"
        hot0 = float(dev.get("pet_hot") if dev.get("pet_hot") is not None else 28)
        cold0 = float(dev.get("pet_cold") if dev.get("pet_cold") is not None else 18)
        with ui.card().classes("w-full"):
            ui.label("OLED 虛擬寵物").classes("font-semibold")
            with ui.row().classes("items-center gap-3 flex-wrap"):
                sel = ui.select(dict(PET_LABEL), value=current_pet, label="外觀").classes("w-32")
                n_hot = ui.number(label="流汗門檻 °C", value=hot0, step=0.5).classes("w-32")
                n_cold = ui.number(label="發抖門檻 °C", value=cold0, step=0.5).classes("w-32")
            if not MQTT_HOST:
                ui.label("尚未設定 MQTT_HOST 等環境變數，無法從這裡送出變更。").classes(
                    "text-xs text-gray-400"
                )
            else:
                site_id = dev.get("site_id", "default")
                device_id = state["device_id"]

                async def apply(sel=sel, n_hot=n_hot, n_cold=n_cold, site_id=site_id, device_id=device_id):
                    hot, cold = float(n_hot.value), float(n_cold.value)
                    if cold >= hot:
                        ui.notify("發抖門檻要小於流汗門檻。", type="negative")
                        return
                    try:
                        await run.io_bound(
                            publish_pet_state, site_id, device_id, sel.value, hot, cold
                        )
                        ui.notify(
                            f"已送出：{PET_LABEL[sel.value]}、>{hot}°C 流汗、<{cold}°C 發抖。"
                            "裝置上線後立即套用。",
                            type="positive",
                        )
                    except Exception as exc:
                        ui.notify(f"送出失敗：{exc}", type="negative")

                ui.button("套用", on_click=apply).classes("mt-1")

    @ui.refreshable
    def alert_section():
        th = load_thresholds(state["device_id"])
        edits: dict = {}
        # A plain column, not a nested ui.card(): the outer SECTION_CARD_CLASSES
        # card already provides the border/shadow, and a second card here just
        # ate an extra ~32px of padding on both sides for nothing — exactly
        # the padding this row's content needed on a 390px-wide phone screen.
        with ui.column().classes("w-full gap-0"):
            for i, m in enumerate(THRESHOLD_METRICS):
                cur = th.get(m, {})
                enabled0 = bool(cur.get("enabled", False))
                row_classes = "w-full items-center gap-2 py-2 flex-nowrap"
                if i > 0:
                    row_classes += " border-t border-gray-100"
                if not enabled0:
                    row_classes += " opacity-60"
                # The number inputs are allowed to shrink (down to a 32px
                # floor — still room for 2 digits) instead of being rigidly
                # fixed: real phones (variable font metrics, text-boosting
                # on narrow columns, etc.) render this row a bit wider than
                # this file's own desktop-Chromium test runs do, and a fully
                # rigid row has no give — the switch at the end is simply
                # the first thing pushed past the card's edge. Everything
                # else stays shrink-0 since it's already at its minimum.
                with ui.row().classes(row_classes) as row:
                    ui.icon(ICON.get(m, "info")).classes("text-xl text-sky-600 shrink-0")
                    ui.label(LABEL.get(m, m)).classes("w-16 shrink-0 text-sm font-medium")
                    mn = ui.number(value=float(cur.get("min_val") or 0.0), step=0.5).props(
                        "dense"
                    ).classes("w-14 min-w-[32px]")
                    ui.label("–").classes("text-gray-400 shrink-0")
                    mx = ui.number(value=float(cur.get("max_val") or 0.0), step=0.5).props(
                        "dense"
                    ).classes("w-14 min-w-[32px]")
                    # Fixed width (not just "render it if present"): pH has
                    # no unit, and without a same-size placeholder for it,
                    # that row's switch would land in a different column
                    # than the rest, since nothing after this point has a
                    # fixed width of its own to re-align on.
                    ui.label(UNIT[m]).classes("text-xs text-gray-400 shrink-0 -ml-1 w-8")
                    # dense shrinks the switch's touch-target box toward its
                    # visible track size — without it, the invisible hit-area
                    # alone was wide enough to tip this row into overflow on
                    # a narrow screen. ml-4 (not ml-auto): auto pushed the
                    # switch all the way to the card's far right edge on a
                    # wide desktop card, well past the controls it belongs
                    # to — a fixed gap keeps it right next to them instead,
                    # while the fixed-width unit label above still keeps
                    # every row's switch in the same column.
                    en = ui.switch(value=enabled0).props("dense").classes("ml-4 shrink-0")
                mn.set_enabled(enabled0)
                mx.set_enabled(enabled0)

                def sync_row(e, mn=mn, mx=mx, row=row):
                    mn.set_enabled(e.value)
                    mx.set_enabled(e.value)
                    if e.value:
                        row.classes(remove="opacity-60")
                    else:
                        row.classes(add="opacity-60")

                en.on_value_change(sync_row)
                edits[m] = (mn, mx, en)

            def do_save(edits=edits):
                payload = {m: (mn.value, mx.value, en.value) for m, (mn, mx, en) in edits.items()}
                save_thresholds(state["device_id"], payload)
                ui.notify("已儲存。", type="positive")
                alert_section.refresh()

            ui.button("儲存", on_click=do_save).classes("mt-2")
        ui.label(
            "雲端每分鐘檢查一次(aqua_check_thresholds),持續超標最多每小時記一筆,"
            "顯示在「異常警戒」的「超出範圍」。"
        ).classes("text-xs text-gray-400 mt-1")

    def on_device_change(e):
        state["device_id"] = e.value
        notify_section.refresh()
        display_section.refresh()
        alert_section.refresh()

    @ui.refreshable
    async def gate_or_content():
        if ADMIN_AUTH_REQUIRED and not state["unlocked"]:
            with ui.card().classes("w-full max-w-sm mx-auto mt-10 items-center gap-3 p-6"):
                ui.icon("lock", size="xl").classes("text-gray-400")
                ui.label("AIoT智慧物聯管理後台登入").classes("text-lg font-semibold")
                user = ui.input("帳號").classes("w-full")
                pw = ui.input("密碼", password=True).classes("w-full")
                ui.label(_login_lockout.describe()).classes("text-xs text-gray-400")

                def try_unlock(user=user, pw=pw):
                    identity = _browser_identity()
                    locked = _login_lockout.check(identity)
                    if locked:
                        _log_auth_event("admin", user.value, "blocked")
                        ui.notify(locked, type="negative")
                        return
                    # compare_digest avoids leaking a match via response-time
                    # differences; not that it matters much for a personal
                    # dashboard, but it's free. The password itself goes
                    # through bcrypt (check_password, in auth.py), not
                    # compare_digest — DASH_PASSWORD_HASH is a hash, not
                    # the plaintext.
                    ok = secrets.compare_digest(user.value, DASH_USERNAME) and check_password(
                        pw.value, DASH_PASSWORD_HASH
                    )
                    if ok:
                        _login_lockout.record_success(identity)
                        _log_auth_event("admin", user.value, "success")
                        state["unlocked"] = True
                        gate_or_content.refresh()
                    else:
                        _login_lockout.record_failure(identity)
                        _log_auth_event("admin", user.value, "failed")
                        ui.notify("帳號或密碼錯誤", type="negative")

                pw.on("keydown.enter", try_unlock)
                ui.button("登入", on_click=try_unlock).classes("w-full").props("color=primary")
            return

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("系統設定總覽").classes("text-lg font-semibold")
            ui.select(
                ids, value=state["device_id"], label="監測裝置", on_change=on_device_change
            ).classes("w-full")

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("警戒門檻設定").classes("text-lg font-semibold")
            alert_section()

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("推播與警示設定").classes("text-lg font-semibold")
            await notify_section()

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("裝置面板顯示設定").classes("text-lg font-semibold")
            ui.label("面板可選擇不同寵物，並設定流汗、發抖門檻。").classes(
                "text-xs text-gray-400"
            )
            ui.label("「僅影響面板寵物表情，非異常警戒門檻」").classes(
                "text-xs text-gray-400 mb-1"
            )
            display_section()

        with ui.card().classes(SECTION_CARD_CLASSES).props("flat"):
            ui.label("登入紀錄").classes("text-lg font-semibold")
            ui.label("顯示後台登入紀錄（成功／失敗／被鎖定）").classes("text-xs text-gray-400 mb-1")
            auth_log = await run.io_bound(load_auth_log)
            if auth_log.empty:
                ui.label("尚無登入紀錄。").classes("text-sm text-gray-400")
            else:
                EVENT_LABEL = {"success": "成功", "failed": "失敗", "blocked": "被鎖定"}
                PAGE_LABEL = {"admin": "後台設定", "ask": "AI 問答"}
                auth_rows = [
                    {
                        "id": r["id"],
                        "ts": r["ts"].strftime("%Y-%m-%d %H:%M:%S"),
                        "page": PAGE_LABEL.get(r["page"], r["page"]),
                        "username": r["username"],
                        "event": EVENT_LABEL.get(r["event"], r["event"]),
                    }
                    for _, r in auth_log.iterrows()
                ]
                auth_cols = [
                    {"name": n, "label": lb, "field": n, "align": "left", "headerClasses": "bg-green text-white"}
                    for n, lb in [
                        ("ts", "時間"),
                        ("page", "頁面"),
                        ("username", "帳號"),
                        ("event", "結果"),
                    ]
                ]
                ui.table(columns=auth_cols, rows=auth_rows, row_key="id").classes("w-full")

    def on_refresh_click():
        # No auto ui.timer for this page — unlike the read-only pages, a
        # background refresh here would call alert_section.refresh() and
        # silently wipe whatever threshold edits are sitting unsaved in the
        # number inputs. Manual only.
        clear_cache()
        notify_section.refresh()
        display_section.refresh()
        alert_section.refresh()

    nav_bar("/admin", on_refresh_click, lambda: state["device_id"])

    with ui.column().classes("w-full max-w-3xl mx-auto p-4 gap-5"):
        await gate_or_content()


# ---------------------------------------------------------------- 快取預熱
# Switching pages re-runs its whole render function, which on a cold cache
# makes a chain of blocking Supabase calls per device. A background loop
# keeps the shared @cached() entries warm continuously (server is an
# always-on Render instance, not spun up per request), so a page visit
# usually finds the data already sitting in cache.
#
# load_history(24h) and load_forecast_eval are deliberately NOT warmed here
# (temporary, until Supabase usage is back under quota — see git history for
# the pre-cutback version). Both were the two most expensive calls in the
# file — load_history pages through up to 24h of raw telemetry per device,
# load_forecast_eval pages through telemetry to match it against forecasts —
# and warming them around the clock regardless of visitors is what drove the
# project through its Supabase plan quota. Visiting 歷史趨勢 or /forecast now
# costs a normal cold-cache wait (a second or two) instead of always being
# pre-warmed; everything else (overview, thresholds, forecasts list) still
# warms as before.
CACHE_WARM_INTERVAL = 180

# Skip warming during the small-hours window (Asia/Taipei) nobody realistically
# visits in — a cold-cache load during these hours just costs the one visitor
# a second or two, in exchange for cutting roughly another third off the
# round-the-clock request volume. Kept wide (08:00–24:00 stays active) since
# this is a public portfolio link that could get opened at any reasonable hour.
WARM_ACTIVE_HOURS = range(8, 24)


async def _warm_cache_once() -> None:
    devices = await run.io_bound(load_devices)
    device_ids = [d["device_id"] for d in devices]

    async def warm_device(did: str) -> None:
        await run.io_bound(load_thresholds, did)
        await run.io_bound(load_forecasts, did)

    await asyncio.gather(
        run.io_bound(load_all_latest),
        run.io_bound(load_anomalies, None),
        *(warm_device(did) for did in device_ids),
    )


async def _warm_cache_loop() -> None:
    while True:
        try:
            if pd.Timestamp.now(tz=TZ).hour in WARM_ACTIVE_HOURS:
                await _warm_cache_once()
        except Exception as exc:  # never let a bad cycle kill the loop
            print(f"[cache warm] cycle failed: {exc}", flush=True)
        await asyncio.sleep(CACHE_WARM_INTERVAL)


# Passing the async function itself (not a task/coroutine) lets NiceGUI
# wrap it with its own background_tasks.create() — same exception routing
# and clean cancellation on shutdown as every other NiceGUI background task.
app.on_startup(_warm_cache_loop)


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8080)),
        favicon="💧",
        reload=False,
        show=False,
        storage_secret=STORAGE_SECRET,
    )
