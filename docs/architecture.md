# Architecture — Smart Aquaponics Edge Monitor

## 1. System overview

```
  ESP32 (WROOM-32)                HiveMQ Cloud            Render (paid)          Supabase (Postgres)
  ┌───────────────┐   MQTT/TLS    ┌────────────┐  sub    ┌─────────────────┐  REST  ┌──────────────────┐
  │ DHT  OLED  RGB │ ───────────▶ │  broker    │ ──────▶ │ ingest.py       │ ─────▶ │ aqua_telemetry   │
  │ millis() FSM   │  8883 QoS0   │ pub/sub    │  QoS1   │ (worker)        │        │ aqua_devices     │
  └───────────────┘              └────────────┘         │                 │        │ aqua_*_hourly    │
        ▲  publishes JSON every 120 s (Phase 1)         │ + baseline.py   │ ─────▶ │ aqua_forecasts   │
        │                                                │   on its own    │ ◀───── │ aqua_anomalies   │
        │                                                │   30-min timer  │ (read history, write results)
        └──────────────────────────────────────────────▶ └─────────────────┘        └──────────────────┘
```

`baseline.py` (the AI forecast job) is imported directly into `ingest.py` and
driven by an internal timer in the same always-on worker process — not a
separate scheduled job. It used to run as a GitHub Actions `schedule`
trigger, but that's best-effort and was silently dropping most ticks (see
§9 decisions log, 2026-11-05); this worker is already paid-for and already
running continuously for MQTT, so folding the forecast job into it costs
nothing extra and isn't at an external scheduler's mercy.

The edge device never touches the database. Everything is event-driven through
MQTT, so any number of consumers (ingest, a live dashboard, an alerting rule)
can attach without changing the firmware.

## 2. Hardware

### Phase 1 wiring (in use)

| Peripheral | Signal | ESP32 pin | Notes |
|---|---|---|---|
| DHT11 (blue) | DATA | **GPIO4** | onboard pull-up; **power from 3.3V** (data line sits at VCC → 5V would over-volt the pin) |
| SSD1306 OLED 128×64 | SDA | **GPIO21** | I²C @ 400 kHz |
| | SCL | **GPIO22** | |
| RGB LED (common cathode) | R / G / B | **GPIO16 / 17 / 18** | 220 Ω per leg; driven by LEDC PWM |

Expansion-board power-rail jumper → **3.3V** (all Phase-1 parts are 3.3V).

### Phase 2 reserved pins (do not reuse)

| Future sensor | Pin | Type |
|---|---|---|
| DFRobot pH (SEN0161-V2) | GPIO36 | ADC1, input-only |
| Resistive soil moisture | GPIO39 | ADC1, input-only |
| DS18B20 waterproof water temp | GPIO19 | digital OneWire + 4.7 kΩ pull-up |

ADC1 pins are used so the ADC keeps working while Wi-Fi is on (ADC2 does not).

## 3. MQTT

### Topics

| Topic | Payload | Retained | QoS |
|---|---|---|---|
| `aquaponics/<site>/<device>/telemetry` | JSON (below) | no | 0 (device) / 1 (worker sub) |
| `aquaponics/<site>/<device>/status` | `{"online":true}` / `{"online":false}` | yes | 1 |

`status` uses the MQTT Last Will — the broker publishes `{"online":false}`
automatically if the device drops without a clean disconnect.

### Telemetry JSON (schema 1)

```json
{
  "schema": 1,
  "device_id": "esp32-aqua-01",
  "site_id": "home",
  "fw": "0.1.0",
  "uptime_s": 3600,
  "ts": "2026-09-04T02:15:00Z",
  "metrics": {
    "temperature": 26.4,
    "humidity": 58.2,
    "water_temp": null,
    "ph": null,
    "soil_moisture": null
  },
  "net": { "rssi": -58, "ip": "192.168.1.42" }
}
```

* `ts` is omitted until the device completes an NTP sync; the ingester then
  falls back to the DB `default now()`.
* Phase-2 metrics are sent as explicit `null` now. When the hardware lands,
  the firmware just fills real numbers — **no schema migration**.
* Anything in `metrics`/`net` without a dedicated DB column is folded into
  the `extra` jsonb by the worker.

## 4. Data model

| Table | Purpose |
|---|---|
| `aqua_devices` | registry, `last_seen` heartbeat |
| `aqua_telemetry` | raw time-series; wide columns + `extra jsonb` |
| `aqua_telemetry_hourly` | 1-hour rollup (avg/min/max); keeps storage bounded |
| `aqua_forecasts` | model output (`metric`, `horizon_min`, `yhat`, bounds) + settled eval (`actual`/`err`/`hit`, filled in later once due) |
| `aqua_anomalies` | flagged points (`method` = `rolling_zscore` → `isolation_forest`) |
| `aqua_latest` (view) | newest row per device |

Design choice: **wide table + `extra jsonb`**. Known metrics are real,
indexable columns (fast for pandas / SQL / ML); `extra` is a safety valve
for unforeseen fields. Rule: once a field matters long-term, promote it to
a real column.

All `aqua_*` objects carry the `aqua_` prefix so the schema is safe to drop
into a shared Supabase project without name collisions.

RLS: enabled on every table. `anon` = read-only (dashboard). Writes come
from the `service_role` key (worker + AI job), which bypasses RLS.

Retention (`pg_cron`): rollup every 15 min, delete raw rows older than
30 days daily at 03:10 UTC.

## 5. Deployment runbook

### 5.1 HiveMQ Cloud
1. Create a **Serverless** cluster (free).
2. Add MQTT credentials (username/password) under *Access Management*.
3. Note the cluster URL → `MQTT_HOST` (port `8883`, TLS).

### 5.2 Supabase
1. New **organization** → new project inside it (the existing org is at the
   2-project free limit). Same region as Render (e.g. Singapore).
2. Write down the DB password, `Project URL`, `anon` key, `service_role` key.
3. SQL editor → paste `sql/schema.sql` → run.
4. *Database → Extensions* → enable **pg_cron** (then re-run the schedule
   lines at the bottom of `schema.sql` if needed).

### 5.3 Render worker
1. Push this repo to GitHub.
2. Render → **New + → Blueprint** → pick the repo (reads `render.yaml`).
3. Fill the `sync: false` env vars: `MQTT_HOST`, `MQTT_USER`, `MQTT_PASS`,
   `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`.
4. Deploy. Logs should show `[mqtt] connected; subscribed to …` then
   `[ok] esp32-aqua-01 T=… H=…` once the device publishes.

### 5.4 AI job
Nothing extra to deploy — `worker/ingest.py` imports `analysis/baseline.py`
directly and runs it on its own internal 30-min timer, as part of the same
worker set up in §5.3. It starts forecasting once there's ~1 day of data.

Local testing only: `cd analysis` → `cp .env.example .env`, edit,
`python baseline.py` to run one pass by hand against the real database
without waiting for the worker's timer. `.github/workflows/forecast.yml`
offers the same thing via its `workflow_dispatch` button, no local setup
needed.

## 6. Free-tier watch-outs

| Risk | Mitigation |
|---|---|
| Render containers run in **UTC** (naive `datetime.now()` off by 8 h) | `TZ=Asia/Taipei` in `render.yaml`; code uses `datetime.now(timezone.utc)` explicitly; DB columns are `timestamptz` |
| Supabase **direct** connection is IPv6-only → `psycopg2 Network is unreachable` | worker uses the HTTPS PostgREST API (supabase-py), not psycopg2. If switching: use the IPv4 **pooler** string |
| Supabase pauses a project after **7 days** with zero connections | the worker holds a persistent MQTT link and writes every 120 s → never idle |
| Supabase free storage cap **500 MB** (~200 MB/device/year raw) | hourly rollup + 30-day raw retention via `pg_cron`; raise the publish interval further if needed |
| Render Background Workers are **paid** | on the purchased plan (`plan: starter`) |
| **HiveMQ Cloud Serverless (incl. Pay-As-You-Go) retires 31 Dec 2026** — confirmed via HiveMQ's own email (10/1); existing broker does not auto-migrate | not yet done — see §9 decisions log entry below for the migration plan |

## 7. LINE push notifications (optional)

When a threshold breach is detected, the worker pushes a LINE message.
**LINE Notify was shut down 2025-03-31** — this uses the **Messaging API**
`broadcast` call instead, which sends to every friend of one LINE Official
Account. Fine for a single person; if you ever add other friends to the OA
they'll get the alerts too.

### Setup (one-time)

1. **Create a LINE Official Account** — free, via
   [manager.line.biz](https://manager.line.biz) → Create account. Any name.
2. **[LINE Developers Console](https://developers.line.biz/console/)** →
   your account → **Create a new provider** (if you don't have one) →
   inside it, **Create a Messaging API channel** and pick the OA from
   step 1 as its "company/organisation" — this links the two.
3. Open the new channel → **Messaging API** tab → scroll to
   **Channel access token** → **Issue** (long-lived token). Copy it.
4. On your **phone**, open the OA's page (there's a QR code on the
   Messaging API tab, or search the OA's LINE ID) and **add it as a
   friend** — broadcast only reaches friends.
5. Render → `aquaponics-ingest` → **Environment** → add
   `LINE_CHANNEL_TOKEN` = the token from step 3 → save (redeploys).

That's it — no webhook, no stored user ID. To disable, delete/blank the
env var; every code path treats a missing token as "feature off".

### How it fires

`aqua_check_thresholds()` (pg_cron, unchanged) still writes at most one
`aqua_anomalies` row per device/metric/hour when a value is outside its
`aqua_thresholds` band. The worker, once per incoming telemetry message
(~every 120 s per device), looks for rows with `method='threshold'` and
`notified_at is null`, pushes each via LINE, and stamps `notified_at`. So
the hourly log dedupe is also the LINE rate limit — no extra throttling
code, and delivery lags the actual breach by at most ~2 min. Rolling
z-score anomalies (`method='rolling_zscore'`) do **not** push — those are
informational, not real threshold breaches.

## 8. AI 問答 (Tool Calling)

```
使用者 (/ask 頁面)
   │ 中文問題
   ▼
dashboard/ask/agent.py  answer_question()
   │ messages=[{"role":"user","text":...}]
   ▼
GeminiLLMClient.generate()  ──► Gemini API (manual function calling,
   │                               automatic_function_calling.disable=True)
   │ ModelTurn(tool_calls=[...]) or ModelTurn(text=...)
   ▼
dashboard/ask/tools.py  AskTools.<tool>(**args)
   │ (device_id validated against load_devices(), metric/hours/limit
   │  validated+clamped — never raises, returns {"error": ...} instead)
   ▼
app.py's existing load_devices/load_history/load_anomalies/
load_forecasts/load_all_latest()  ──► Supabase (same @cached() path
                                        every other page already uses)
   │ small JSON dict: numbers, Asia/Taipei timestamps, device names
   ▼
appended back into messages as a {"role":"tool", ...} entry, loop
repeats (max 4 rounds) until Gemini returns final text
```

**Why Tool Calling, not text-to-SQL.** The data model is small and fixed (a
handful of read-only query shapes cover every question worth asking), so
letting the model write its own SQL buys little flexibility in exchange for
a real risk surface — a malformed query, an expensive full-table scan, or a
write the model was never supposed to attempt. Tool Calling makes "the model
can only do these specific things" a structural guarantee, not a
prompt-level request the model could ignore.

**`dashboard/ask/tools.py` — `AskTools`.** Takes `load_devices`/
`load_history`/`load_anomalies`/`load_forecasts`/`load_all_latest` as
constructor-injected callables (the exact functions already defined in
app.py) rather than talking to Supabase itself — keeps the module importable
and unit-testable with fake loaders, with zero dependency on NiceGUI or
`google-genai`. Every method returns a plain dict and never raises for a bad
argument: unknown `device_id` → `{"error": ...}`; `metric` restricted to
`temperature`/`humidity` (the only two with wired sensors — see §2); `hours`
clamped to 1-168, `limit` to 1-50; empty data → `{"rows": 0, ...}` rather
than the model inventing a number. One pitfall this had to get right:
`load_history(device_id, hours)` returns two different column shapes
depending on the window (§ load_history in app.py — raw `temperature`/
`humidity` columns for `hours<=48`, `{metric}_avg`/`_min`/`_max` from the
hourly rollup table above that), so `get_stats`'s max/min for a >48h window
must read the `_max`/`_min` columns' own extremes, not the max/min of the
`_avg` column (which would answer "highest hourly average", silently
hiding a real spike that happened within an otherwise-average hour). Every
timestamp in a tool's output is formatted as explicit Asia/Taipei wall-clock
— three different raw shapes flow in (load_history's tz-naive-but-already-
+8h index, load_anomalies/load_forecasts's tz-aware TZ-converted
Timestamps, load_all_latest's raw un-converted UTC string) and a single
`_fmt_taipei()` helper normalizes all three so the model (and the user
reading its citation) never has to reason about which one it got.

**`dashboard/ask/agent.py` — the loop.** `LLMClient` is a one-method
Protocol (`generate(messages) -> ModelTurn`) so the loop itself
(`answer_question()`) is Gemini-agnostic and unit-testable with a scripted
fake — no SDK, no network, no API key needed to test round-counting, tool
dispatch, or error handling. `messages` is a plain list of dicts (not
`google.genai.types.Content`/`Part`), translated to/from the real SDK's
types only inside `GeminiLLMClient`. Manual (not automatic) function
calling was chosen specifically so the loop enforces its own hard cap —
`MAX_TOOL_ROUNDS = 4` — independent of the SDK's own automatic-calling loop
(which defaults to up to 10 remote calls and isn't driven by this file's own
give-up message). A tool that raises is caught and reported back to the
model as `{"error": str(exc)}` rather than crashing the request — the model
can say "無法查詢該資料" instead of the page 500ing.

**Abuse/cost guard — `RateLimiter`.** Per-visitor (keyed by a random id
stored in `app.storage.user`, the same signed-cookie mechanism the theme
picker already uses) per-minute and per-day caps, plus a site-wide daily
cap, all with environment-variable-overridable defaults
(`ASK_RATE_PER_MINUTE`/`ASK_RATE_PER_DAY`/`ASK_RATE_SITE_PER_DAY`). Plain
in-process lists of timestamps, not a DB table — this only needs to survive
one Render instance's uptime, and avoids spending a Supabase round trip on
every keystroke's worth of protection. Resets to zero on every
restart/redeploy; accepted as a single-instance-demo-site tradeoff, not
something a real multi-tenant product would ship.

**Feature flag.** `GEMINI_API_KEY` unset → `/ask` renders a "功能未啟用" card
instead of calling Gemini — same "missing secret = feature off, not a
crash" pattern `LINE_CHANNEL_TOKEN` already uses on the worker (§7). The
`GeminiLLMClient` itself is constructed lazily (only on the first real
question, not at process startup), so a misconfigured/invalid key surfaces
as an in-chat error on first use rather than failing the whole dashboard's
startup. `GEMINI_MODEL` defaults to a Google-maintained alias
(`gemini-flash-latest`) rather than a dated model name — the Gemini model
lineup was found to move fast enough during implementation that pinning an
exact version in code would have gone stale before merge.

## 9. Decisions log

* **2026-09-03** — Board confirmed ESP32-WROOM-32 (not WROVER) → RGB stays on
  GPIO16/17/18. Power jumper → 3.3V.
* **2026-09-03** — Sensor: start with the DHT11 on hand; DHT22/BME280 is a
  one-line upgrade later for better data quality.
* **2026-09-03** — Broker: HiveMQ Cloud Serverless. Ingest: Python worker on
  Render (paid plan) rather than a broker→webhook bridge, to keep a
  writeable "backend service" artifact in the portfolio.
* **2026-09-04** — DB: the "new free org" trick is dead (Supabase enforces the
  2-project limit **per account** now). Reused the existing `auto-stock-picker`
  project instead; the `aqua_` table prefix keeps it isolated. Schema shape:
  wide + `extra jsonb`.
* **2026-09-04** — Pixel pet drawn procedurally (U8g2 primitives), not a baked
  XBM array — easier expression swaps, less flash, `tools/png_to_xbm.py` left
  as the path to hand-drawn art later.
* **2026-09-04** — Publish interval set to 60 s (≈1440 rows/day) — plenty for
  slow-moving environment data and lighter on the shared 500 MB.
* **2026-09-04** — Added WiFiManager captive-portal provisioning so Wi-Fi/MQTT
  creds can be changed on-site without a laptop (auto-opens on >2 min Wi-Fi
  loss, or hold BOOT 3 s after reset). `min_spiffs` partition for the extra
  flash. Setup AP carries a WPA2 password (`aquaguardian`) — open APs are
  unreliable on Android.
* **2026-09-04** — **Deployed.** Render Blueprint `ESP32_1` → `aquaponics-ingest`
  (worker, Starter) + `aquaponics-dashboard` (web, free) in **us-oregon**.
  Dashboard: https://aquaponics-dashboard-bja1.onrender.com . Cross-region to
  Supabase (ap-southeast) adds ~200 ms/query — acceptable; optional fix is
  `region: singapore` in `render.yaml`.
* **2026-09-04** — Timestamp parsing: `aqua_telemetry.ts` mixes microsecond
  (DB default `now()`) and second (device NTP) precision; dashboard + analysis
  parse with `pd.to_datetime(..., format="ISO8601")`.
* **2026-09-07** — Dashboard rewritten on **NiceGUI** (from Streamlit) for a
  more polished UI; merged via PR #1. Firmware gained backup Wi-Fi (2nd SSID +
  WiFiMulti), zh-TW captive-portal strings, and selectable OLED pet skins
  (drop/fish/cat/panda) settable in the portal or remotely via retained MQTT
  `.../cmd`. `aqua_devices.pet_skin` column (`sql/03_pet_skin.sql`).
* **2026-09-07** — Fixed `saveParamsCallback()` restarting before WiFiManager
  applied the new SSID/pass (rebooted onto old creds); now a deferred restart
  from `loop()` once connected or after a 15 s grace.
* **2026-09-07** — **PostgREST 1000-row cap**: `load_history` (dashboard *and*
  `baseline.py`) ordered ascending + `.limit()`, so it only ever got the
  OLDEST ~1000 rows of the window — chart ended ~7 h early and the first AI
  run scored on 3-day-old data. Fix: page NEWEST-first
  (`.order(col, desc=True).range(p*1000, p*1000+999)`) until a short page.
* **2026-09-07** — Chart timezone: ECharts axis TZ handling is unreliable, and
  **pandas 2.x drops the tz on a tz-aware `.resample()`** (Render runs 2.2.x;
  local dev 3.0.5 does not — bug only showed in prod). `load_history` now
  returns a tz-naive index already holding Asia/Taipei wall-clock
  (`… .tz_localize(None) + Timedelta(hours=8)`); category axis, `strftime`
  labels; raw data binned to 10-min means; per-metric line colours.
* **2026-09-07** — Dashboard **AI 預測** section (latest forecast + predicted-
  vs-actual table + hit-rate/MAE). `.github/workflows/forecast.yml` runs
  `baseline.py` every 30 min (`workflow_dispatch` also); needs repo secrets
  `SUPABASE_URL` / `SUPABASE_SERVICE_KEY`.
* **2026-09-07** — z-score anomaly detector was crying wolf on near-flat
  signals (tiny rolling std → huge z from a trivial wiggle). Now needs z>3.5
  **and** a per-metric minimum absolute deviation, with a std floor.
* **2026-09-09** — Anomalies: `aqua_check_thresholds()` dedupe window 10 min
  → 1 h; dashboard 近期異常 gains a 溫度/濕度/溫溼度 filter + hourly thinning.
  Same filter added to the AI 預測 section (`METRIC_FILTERS`).
* **2026-09-09** — Live metric cards turn **red** when the value is outside
  that device's enabled `aqua_thresholds` band (`_out_of_band()` helper).
* **2026-09-09** — **Multi-board.** One firmware image → per-board `裝置 ID`
  field in the captive portal (NVS key `devid`), used for the MQTT client id,
  topic paths and payload. Dashboard: a **裝置總覽** row (shows when ≥2
  devices) with each board's live temp/humidity + online dot; click a card to
  switch the detail view.
* **2026-09-09** — Redrew the cat (pointed ears + white whiskers) and panda
  (white-rimmed black ears + tilted black eye patches) — the old versions
  were near-identical blobs on the 48 px OLED.
* **2026-09-09** — Pet-expression thresholds are runtime now: firmware
  `g_tempHot`/`g_tempCold` (NVS `thi`/`tlo`, default 28/18), set from the
  dashboard 虛擬寵物 card, delivered as one retained MQTT
  `{"pet":…,"pet_hot":…,"pet_cold":…}` on `.../cmd`, echoed back in telemetry.
  `sql/04_pet_temp.sql` adds `aqua_devices.pet_hot` / `pet_cold`. Hysteresis
  stays fixed at 1 °C. Independent of the cloud `aqua_thresholds` alerting.
* **2026-09-16** — LINE push on threshold breach. Chose the Messaging API
  `broadcast` call (not per-user push) to avoid needing a webhook receiver
  for the user ID — appropriate since it's one person's OA. Put the trigger
  in the **worker**, not a `pg_net`/Vault call inside `aqua_check_thresholds()`
  — keeps the whole feature in Python/Render logs the user already knows,
  at the cost of ~1 min extra latency (next telemetry message, not
  immediate). `aqua_anomalies.notified_at` (`sql/05_notify.sql`) is both the
  "already pushed" flag and, combined with the existing hourly dedupe,
  the notification rate limit.
* **2026-09-16** — Two LINE bugs fixed same day: (1) turning the feature on
  broadcast the entire historical backlog at once (every pre-existing
  `notified_at is null` row) — one-time backfill in `sql/05_notify.sql`
  marks old rows notified before the column is used. (2) A Render redeploy
  briefly running two worker instances let both claim-and-push the same
  row — `notify_pending_threshold_alerts()` now does one atomic
  `UPDATE ... WHERE notified_at IS NULL` (PostgREST returns the claimed
  rows) instead of select-then-update, so a row can only ever be claimed
  once. Also: the push text showed raw UTC (`_fmt_taipei()` now converts)
  and duplicated the band info as English `note` text — redesigned to
  labelled fields with a separate 判讀 (verdict) line, and
  `aqua_anomalies.min_val`/`max_val` (`sql/06_anomaly_bounds.sql`,
  populated by `aqua_check_thresholds()`) replaced parsing bounds out of
  `note`.
* **2026-09-16** — Dashboard/LINE rebrand to **AIoT智慧物聯系統** (matches
  the LINE Official Account name) — page title, header bar, push header.
* **2026-09-16** — Mobile-session additions merged to main: `baseline.py`
  processes every device in `aqua_devices` (not a hardcoded ID) and dedupes
  anomaly inserts against what's already stored so a 30-min cron doesn't
  re-write the same z-score point on every run; dashboard 近期異常 gained a
  日期 dropdown (options = dates actually present) — defaulted to **今天**
  instead of 全部 so it opens un-scrolled.
* **2026-09-16** — Chart: overlay the 警戒範圍 bounds as dashed ECharts
  `markLine`s. Two follow-on bugs from this: `yAxis scale:true` only sizes
  to the *series* data, so a bound far from the current reading (e.g.
  humidity running 67-72 against a 40-60 band) fell outside the visible
  range — now compute explicit `min`/`max` from data union bounds (+8% pad)
  whenever a markLine is present. And the line labels were clipped at the
  right edge (`grid.right` too small + default label position past the
  line's end) — moved to `insideEndTop` and widened the margin.
* **2026-09-16** — X-axis tick labels: index-based `interval:'auto'`
  thinning drifted off clean clock times (11:40, 12:40, ... since the 24h
  window rarely starts on a boundary). Switched to a client-side JS
  `axisLabel` formatter — NiceGUI evaluates any option key prefixed `:` as
  JavaScript (`convertDynamicProperties` in `dynamic_properties.js`,
  confirmed in the installed package, also how `EChart.from_pyecharts`
  handles `JsCode`) — that blanks any tick not exactly on a 3-hour
  boundary. First deliberate use of that mechanism in this codebase.
* **2026-09-21** — README rewritten for portfolio use (Mermaid architecture,
  dashboard screenshot + hardware photo in `docs/images/`, wiring table).
  Added `tests/` (pytest, Supabase faked via `tests/conftest.py`), `ruff`
  config in `pyproject.toml`, and `.github/workflows/ci.yml` (ruff + pytest +
  `pio run`, CI badge in README). CI green on `6c40ddc`.
  **OPEN BUG (handoff — not yet fixed):** `analysis/baseline.py`
  `detect_univariate` (rolling z-score, method `rolling_zscore`, shown as
  「統計偏離」) can never fire. The 12-point rolling window includes the point
  being scored, so |z| <= (n-1)/sqrt(n) = 3.18 < `Z_THRESH` 3.5 (verified
  empirically, max 3.175 even for huge spikes). Threshold alerts / LINE push
  are unaffected (they use `aqua_check_thresholds()` in SQL, method
  `threshold`). Pinned by a strict `xfail` in
  `tests/test_baseline.py::test_zscore_flags_a_real_spike`.
  **Planned fix:** in `build_features`/`detect_univariate`, score each point
  against the PREVIOUS window (`roll_mean`/`roll_std` computed on
  `out[c].shift(1)`), keep the `Z_MIN_ABS_DEV` / `Z_STD_FLOOR` gates, remove
  the xfail. **Before pushing:** dry-run against real data (read-only, no
  `save()`) and count how many new `rolling_zscore` anomalies appear per day
  for each device; if it is more than a handful per day, raise the gates
  first. Once fixed the dashboard 近期異常 will start showing 「統計偏離」rows
  (expected, intended) — the next `forecast` workflow run (every 30 min)
  writes them. Note `test_zscore_ignores_tiny_wiggle_on_flat_signal` currently
  passes only because nothing fires; re-check it after the fix.
* **2026-09-21 (later) — FIXED.** `build_features` now also computes
  `{col}_roll_mean_prev`/`{col}_roll_std_prev` — rolling stats over
  `out[c].shift(1)`, i.e. the window ending right before the point being
  scored, never including it. `detect_univariate` scores against these
  `_prev` columns instead of the inclusive `_roll_mean`/`_roll_std` (which
  `forecast()` still uses unchanged — that's a "current volatility" estimate,
  not a self-comparison, so it was never part of the bug). Removed the
  `xfail` from `test_zscore_flags_a_real_spike`; it and
  `test_zscore_ignores_tiny_wiggle_on_flat_signal` both pass for real now
  (32/32 tests, ruff clean). **Still open:** the real-data dry-run called for
  above — nobody has run `baseline.py` against production Supabase since
  this fix to confirm daily `rolling_zscore` volume is sane before the next
  scheduled `forecast` workflow run writes rows with it live. Do that first;
  raise `Z_THRESH`/the `Z_MIN_ABS_DEV` gates if it's noisy.
* **2026-09-22 — champion-challenger forecasting.** `ewma+drift` is a local
  linear extrapolation — structurally unable to anticipate a predictable
  diurnal swing (e.g. evening cool-down), since it only ever looks at the
  recent slope. Added `forecast_gbm()`: a `GradientBoostingRegressor`
  (scikit-learn, already a dependency) retrained from scratch every run on
  the same 72h window, using the existing lag/rolling `_prev` features plus
  a new `hour_sin`/`hour_cos` time-of-day feature (a raw hour number looks
  like a cliff to a tree split; sin/cos makes 23:00 and 00:00 neighbours).
  Direct multi-step supervised forecasting: each training row's target is
  `out[col]` shifted back `HORIZON_STEPS`, i.e. a value that — for every row
  except the very last one — already happened; only the final row's target
  is unknown, and that's the one row actually predicted. Confidence band
  comes from a holdout split's residual std, not in-sample error (which
  would understate it), then the model is refit on all of `train` for the
  actual point forecast. Returns `None` below `GBM_MIN_TRAIN_ROWS=30` rather
  than fit noise.
  `ewma+drift` is untouched and keeps running — both write to
  `aqua_forecasts` every cycle, distinguished only by the `model` column, so
  nothing is replaced and a `gbm` bug can't take down the existing forecast.
  Dashboard's 「上次預測 vs 實際」now groups hit-rate/MAE by (metric, model)
  instead of metric alone, so the two can be compared head-to-head once
  enough evaluated pairs accumulate (see the "how long to observe" note:
  want 1-2+ days, ideally spanning a real day/night transition, before
  trusting either model's numbers over the other's).
  Tests: `forecast_gbm` returns `None` on too little data, produces a sane
  in-range prediction on a synthetic diurnal signal, is deterministic
  (`random_state=42`), and a training-frame test confirms the row being
  predicted never appears with a real target (its target doesn't exist
  yet). `test_process_device_saves_both_forecast_models` confirms both
  `ewma+drift` and `gbm` rows actually get written per run. 37/37 tests
  pass, ruff clean.
* **2026-09-22 (later) — GBM gets its own longer training window.**
  `forecast_gbm` was training on the same `LOOKBACK_H=72h` (3 day) window
  as `ewma+drift`/anomaly detection — barely 2-3 examples per hour-of-day,
  not enough for `hour_sin`/`hour_cos` to mean anything over noise. Added
  `GBM_LOOKBACK_H = 24*14` (2 weeks, ~14 examples/hour-of-day) as a
  separate constant; `process_device` now calls `load_history` a second
  time with it and builds a second features frame just for `forecast_gbm`.
  Deliberately NOT raising `LOOKBACK_H` itself — that window is also
  `ewma+drift`'s "recent slope" signal and z-score's baseline, both of
  which want recent-only, not 2 weeks. `df.empty` is checked before either
  fetch, so a device with less than 72h of data still bails out early
  without wasting a second query.
  Decided against first collecting a few days of baseline metrics on the
  72h-window `gbm` before switching: the only comparison that matters for
  this project is ewma+drift vs gbm, not gbm-3day vs gbm-14day, and the
  72h version has no evaluated predictions yet anyway — switching now
  means the first real numbers already reflect the version being kept.
  Test: `test_process_device_fetches_a_longer_window_for_gbm` locks in that
  `process_device` asks `load_history` for both windows, with GBM's
  strictly longer. 38/38 tests pass, ruff clean.
  **Still open:** same as before — give this 1-2+ days spanning a real
  day/night transition before reading anything into the hit-rate/MAE
  numbers.
* **2026-09-23 — history chart x-axis: 6-hour boundaries.** The 24h chart's
  tick labels landed on 3-hour boundaries (12:00, 15:00, ...); switched the
  `axisLabel` `:formatter`'s `h%3===0` to `h%6===0` so only 00:00/06:00/
  12:00/18:00 get a label — reads more naturally.
* **2026-09-23 (later) — tick spacing scaled to the selected range.** The
  same 6-hour rule applied unchanged to the 7-day and 30-day views put a
  label on every 6h boundary across the whole window (28+ for 7 days),
  crowding the axis into an unreadable wall of text. `history_section()`
  now builds a different `tick_formatter` depending on `hours`: 6h
  boundaries for the 24h view, one tick/day for 7 days, one every 3rd day
  for 30 days (date only, since the time is always 00:00).
* **2026-09-23 (later) — forecast eval gains a date + model picker.**
  「上次預測 vs 實際」was always "whatever `load_forecast_eval`'s default
  limit happened to return," with no way to look at a specific day or
  isolate one model. `load_forecast_eval`'s default `limit` raised from 96
  (barely half a day once champion-challenger doubled the row rate) to
  `FORECAST_EVAL_LOOKBACK_ROWS` (~7 days), each row gains a `_date` field,
  and the matching `aqua_telemetry` query's limit now scales with the
  fetched window instead of a flat 1000 that silently starved older dates
  of any match. `forecast_section()` gained 日期 and 模型 selects mirroring
  the 近期異常 pattern (`state["fc_date"]`/`state["fc_model"]`, "全部" by
  default, `forecast_section.refresh()` on change).
* **2026-09-23 (later) — 近期異常 gains a 裝置 column; row_key fix.** The
  table was already scoped to `state["device_id"]`, but nothing on the row
  said so — easy to lose track once you've scrolled past the device
  selector. Added a `裝置` column. Also fixed `row_key="ts"`: two metrics
  anomalous in the same minute share a `ts` and collided as table rows;
  switched to the `_row_id` pattern already used in the forecast eval
  table.
* **2026-09-23 (later) — rolling_zscore anomalies get a note.** 說明 was
  blank for `method=rolling_zscore` rows — the bare value (e.g. "31.7")
  gives no hint why it was flagged when it barely differs from neighbouring
  in-band readings. The real story is what it deviated from (the previous
  1h rolling average via `{col}_roll_mean_prev`), which wasn't surfaced
  anywhere. `detect_univariate()` now builds a `note` in the same English,
  SQL-note style as the `threshold` method
  ("temperature 31.7 deviated +0.6 from 1h avg 31.1 (z=3.8)").
* **2026-09-24 — fleet-wide 全部異常 section.** Every section below the
  device selector (AI 預測, 歷史趨勢, 近期異常) was scoped to whichever
  device happened to be selected — a device could go anomalous and stay
  invisible unless you happened to have it selected at the time. Real
  monitoring systems (Grafana, Zabbix, PRTG) split this into two layers:
  a fleet-wide alarm list for triage and a per-device view for deep
  investigation, rather than one view that only ever shows one device.
  `load_anomalies(device_id)` now accepts `None` to fetch across every
  device. New `all_anomalies_section()` reuses the same table shape as
  `anomalies_section()` but is unscoped, with its own 裝置/項目/日期
  filters, placed right after 裝置總覽 and before the device selector so
  it reads as independent of "詳細檢視裝置". Its hourly dedupe key had to
  gain `device_id` — the existing per-device dedupe (`metric`, `method`,
  `_hour`) would otherwise collapse two different devices' anomalies in
  the same hour into one row. The existing per-device 近期異常 is
  untouched; the two sections now cover the two use cases.
* **2026-09-24 (later) — moved to its own page.** Embedded in the main
  page, 全部異常 read as one more section to scroll past rather than a
  distinct destination — real systems (Grafana Alerting, Zabbix Problems)
  give this its own nav entry, not a spot on a host's dashboard. Pulled
  `all_anomalies_section()` and its state out of `main_page()` into a new
  `@ui.page("/anomalies")` route (`anomalies_page()`) with its own local
  `state` dict (`metric`/`date`/`device`, no `all_` prefix needed once it
  isn't sharing a dict with the main page) — same table, filters and
  hourly-dedupe fix as before, just no longer entangled with
  `main_page()`'s `state`/`refresh_all()`. Main page's header gained a
  `warning` icon button linking to `/anomalies`, mirroring the existing
  `settings` icon → `/admin` pattern; the new page's header (amber, unlike
  the main page's blue or admin's slate, so it's visually distinct in a
  screenshot) carries a `← 返回主頁` button back. No auth gate — same
  already-visible data as the per-device table, just unscoped, so it
  doesn't need `/admin`'s `ADMIN_AUTH_REQUIRED` treatment.
* **2026-09-29 — forecast eval telemetry fetch undershoot.** After ~7 days
  of gbm running (both devices), 「上次預測 vs 實際」only ever showed 3-4
  matched samples per (metric, model), reaching back barely 18-24h, even
  though `ewma+drift` has produced forecasts since project start and the
  24h/72h/336h telemetry views all showed fully dense data — ruled out via
  the resampled-row counts in a fresh forecast.yml job log (`865`/`4033`
  rows matching the theoretical maximum for 72h/336h at 5-min bins) and the
  24h chart's `144/144` 10-min bins. Root cause: `load_forecast_eval`'s
  telemetry fetch estimated one `tel_limit` from the `[lo, hi]` window's
  span in minutes (~1 row/min) and fetched that many rows in a single
  `.order(desc).limit()` call. Once `ewma+drift`'s history stretched that
  window past 3 weeks, the margin over the real row count was down to
  ~0.6% in the worst case checked — any real-world variance in reporting
  rate silently truncates the fetch to the newest slice, starving every
  older forecast of a match even though the telemetry existed. Same class
  of bug as the 2026-09-07 "PostgREST 1000-row cap" fix, just with a
  bigger guess instead of no guessing. Fixed by paging through
  NEWEST-first with `.range()` until a short page — the same pattern
  `baseline.py`'s `load_history()` already uses for the identical
  PostgREST limit, so it can't undershoot regardless of the real
  telemetry density. Verified with a fake Supabase client: a 22-day
  window with ~31.7k telemetry rows against 132 sparse forecast rows —
  the old single-shot `limit(31670)` undershot the real count (31701) by
  31 rows; the paginated fetch matched all 132 rows across all 23
  distinct dates.
* **2026-09-29 (later) — forecast eval defaults to today.** With the
  undershoot fixed, 上次預測 vs 實際 started returning its full ~7-day
  history by default (`state["fc_date"]` initialized to `"全部"`), which
  is too much to read at a glance. Defaults `fc_date` to today
  (Asia/Taipei) instead; the existing "not in `date_options`" guard
  already falls back to `全部` on a day with no rows yet, so this needed
  no new fallback logic.
* **2026-09-29 (later) — dropped the seeded device name.** `esp32-aqua-01`
  showed as "Water Guardian #1" on 裝置總覽 while `esp32-aqua-02` (added
  later via the multi-board auto-register flow, which never sets `name`)
  showed its raw `device_id` — an inconsistency from `schema.sql`'s
  one-time seed insert, not a real distinction. Removed the seeded `name`
  so both devices fall back to `device_id` the same way; a comment in
  `schema.sql` explains why it's left unset.
* **2026-09-29 (later) — visible borders on every functional section.**
  Each card-like section (裝置總覽, 歷史趨勢, 近期異常, and admin's
  推播設定/顯示設定/警戒設定) used Quasar's default `QCard` elevation,
  whose box-shadow is heavier below the card than above or beside it — at
  a glance it read as "a line under this block," not a box around it.
  Added a module-level `SECTION_CARD_CLASSES` (`.props("flat")` to drop
  the shadow, plus explicit Tailwind `border-2 border-gray-400` for a
  uniform 4-side border) and applied it to every section's outer card,
  including 推播設定 on the admin page which previously had no box at all
  and 顯示設定/警戒設定 which only boxed their inner content card, not the
  section as a whole.
* **2026-09-29 (later) — AI 預測 moved to its own /forecast page; shared
  nav bar.** 首頁 had grown five independent sections to scroll past
  (裝置總覽/裝置詳情/歷史趨勢/近期異常/AI預測), and `/anomalies`/`/admin`
  each had their own one-off header (icon links, a `← 返回主頁` button)
  with no consistent way to move between pages — the same "first-class
  destination, not a spot on a host's dashboard" reasoning that moved
  全部異常 to `/anomalies` on 2026-09-24. Added a shared `nav_bar()`
  rendering 首頁/異常警戒/AI預測/後台設定, in that fixed order, at the top
  of every page, highlighting whichever one is current. Pulled the
  AI 預測 section (and its `fc_metric`/`fc_date`/`fc_model` state) out of
  `main_page()` into a new `@ui.page("/forecast")` route with its own
  device selector, mirroring `/admin`'s. The active device now rides
  along as a `?device=` query param between pages that have one — read at
  click time via a closure over the page's `state` dict, not render time,
  so it always reflects whatever the selector is currently set to, not
  just its value when the nav bar first drew; `/anomalies` has no
  per-device concept, so it's the one nav link that never gets the
  param.
* **2026-09-29 (later) — 裝置總覽 rebuilt as a table.** Per-device cards
  worked for two devices but didn't read as a summary table at a glance,
  and would wrap awkwardly past two. Rebuilt as a 4-column CSS grid
  (裝置名稱/時間/溫度/濕度) styled like a real table — blue header, banded
  rows — matching a mockup the user provided. `ui.table` doesn't expose
  per-cell background or a whole-row click target without fighting its
  Quasar internals, so each row is instead a `display: contents` div: it
  renders no box of its own, so its four `ui.label` children still land
  directly in the parent grid's own columns, while the div itself is one
  click target for `select_device()`. Keeps the existing behaviour:
  online/offline dot, red text when a value is outside the configured
  threshold, and the selected device's row highlighted.
* **2026-09-29 (later) — 裝置總覽 gains a 最後上線時間 column.** Added a
  5th column at the end of the table. Gave it a distinct meaning from the
  existing "時間" column rather than showing the same value twice: "時間"
  now reads `aqua_latest.ts` (the latest telemetry reading's own
  timestamp, previously unused on this page), while "最後上線時間" is the
  device's `last_seen` heartbeat field as a full date-time — the same
  value and wording already used in 詳細檢視's "上線 · 最後上線" line
  below. 5 columns no longer fit a phone screen without the new header
  wrapping across 3 lines, so the grid got a fixed `min-w` and its
  wrapper scrolls horizontally on narrow viewports instead of shrinking
  columns below a legible width.
* **2026-09-30 — 裝置總覽「時間」欄格式改為 %m-%d %H:%M.** `HH:MM:SS`
  alone didn't say which day, and read as more precise than the 30-min
  forecast cadence needs.
* **2026-09-30 (later) — 異常警戒預設顯示當日異常.** `/anomalies`'s 日期
  filter defaulted to 全部, dumping every day's alarms across every device
  at once. Defaults to today (Asia/Taipei) instead, the same pattern
  already used for 近期異常 and AI 預測's date pickers — falls back to
  全部 via the existing `date_options` guard if today has no rows yet.
* **2026-09-30 (later) — 異常警戒 nav 選中時改回橘色.** The nav bar
  restructure (2026-09-29) put 異常警戒 through the same generic
  white/sky-700 "current page" highlight as the other three links,
  losing the amber cue its old standalone page header (`bg-amber-700`)
  used to mark it as the alert page. Gives just this one link's active
  state `bg-amber-500` instead; the other three keep the generic
  highlight.
* **2026-09-30 (later) — 異常警戒的項目篩選按鈕選中時也改成橘色.** The
  溫度/濕度/溫溼度 `ui.toggle` still used the page-wide sky-blue "primary"
  color for its selected state, standing out against the amber nav
  highlight added above. `toggle-color=orange` on just this instance; the
  identically-shaped toggle on 首頁's 近期異常 is untouched.
* **2026-09-30 (later) — 導覽列網站名稱區塊底色調深.** The brand label sat
  directly on the header's own `bg-sky-600`, no visual separation from the
  nav buttons beside it. Gave it its own `bg-sky-800` block, with negative
  margin canceling the header's `px-4`/`py-2` padding on just this label
  so the darker background bleeds flush to the header's top/bottom/left
  edges instead of floating as a rounded chip.
* **2026-09-30 (later) — negative-margin bleed swapped for per-child
  padding.** The math on the negative-margin fix above canceled exactly
  and read clean in this session's own Playwright screenshots, but a
  user screenshot from the live site showed a thin lighter seam around
  the block anyway — plausibly sub-pixel rounding on some browser's
  zoom/DPI setting, a known fragility of negative-margin bleeds in flex
  layouts. Removed the header's own padding entirely (`p-0`) and gave
  each child its own instead: the brand block is `self-stretch` so its
  box always exactly fills the row's height, nav buttons get `my-2` in
  place of the header's old `py-2`, the refresh button gets `mr-2` in
  place of `px-4`. Nothing lines up via cancellation anymore, so there's
  no seam left to round away.
* **2026-09-30 (later) — 首頁暫不顯示近期異常.** Now that `/anomalies`
  covers every device's alarms in one place, 首頁's per-device 近期異常
  section duplicated the same underlying data one device at a time.
  Removed the section (state keys, the refreshable, its metric/date
  filters, the card in the layout) along with its `refresh_all` wiring.
  Updated the admin page's threshold-save note and `/anomalies`'s
  docstring, which both still pointed at the now-removed section.
* **2026-09-30 (later) — 首頁移除詳細檢視裝置卡片,裝置選擇改放到歷史
  趨勢.** 裝置總覽 already showed each device's online status, last-seen
  time, and live temperature/humidity in one table. The "詳細檢視裝置"
  card below it (a device select + a duplicate online/last-seen line +
  duplicate metric cards) had become pure repetition of the same three
  data points. Removed it along with the now-unused
  `status_section`/`metrics_section`/`load_latest`, and moved its device
  select into 歷史趨勢 instead, since that's the only remaining section
  that still needs one — 裝置總覽's row click keeps it in sync either
  way.
* **2026-09-30 (later) — 首頁「裝置總覽」更名為「即時資料總表」.**
* **2026-09-30 (later) — 24h 歷史趨勢圖 x 軸刻度改為每 3 小時一標.** Was
  every 6 hours (00/06/12/18); tightened to every 3 (00/03/06/.../21),
  still anchored to midnight so ticks land on the same clock times
  regardless of when the 24h window happens to start.
* **2026-09-30 (later) — 異常警戒說明文字更新為實際運作方式.** Old copy
  ("跨裝置混合列表,依時間排序,不受任何單一裝置選擇影響") only described
  the table's own sort/filter behavior. New copy explains the full
  picture: filtered by device + date, and that a breach also pushes a
  LINE broadcast (`worker/ingest.py`'s `notify_pending_threshold_alerts`),
  capped to one push per device/metric/hour by
  `aqua_check_thresholds()`'s own hourly bucketing — verified against the
  worker code before changing the copy.
* **2026-09-30 (later) — 異常警戒表格標題列加上底色.** Plain `ui.table`
  rendered a white header, blending into the card behind it. Set each
  column's Quasar `headerClasses` to `bg-amber-500 text-white` — a
  genuine QTable column prop, not a NiceGUI one, and the only way to
  color a plain ui.table's header at all — matching this page's existing
  orange theme (nav highlight, toggle-color).
* **2026-09-30 (later) — 異常警戒的橘色調降低彩度.** `bg-amber-500` (nav
  highlight, table header) and `toggle-color=orange` read as too
  bright/glaring. Darkened both to `amber-600` / `orange-9` — same hue,
  less saturated-looking, still clearly distinct from the sky-blue theme
  everywhere else.
* **2026-09-30 (later) — AI 預測頁重整.** Removed the standalone
  "檢視裝置" card and the AI 預測 card's 2x2 champion/challenger value
  cards + "模型:...產生於..." caption line — 上次預測 vs 實際 is the
  section's real point, and the value cards had become one more thing to
  scroll past (same reasoning as 裝置總覽 replacing the old per-device
  detail cards). Moved device selection into the 日期/模型 filter row
  instead (same layout pattern as `/anomalies`'s 裝置/日期 filters), and
  gave the eval table's header row a green background via Quasar
  `headerClasses`, the same technique already used on `/anomalies`'s
  table.
* **2026-09-30 (later) — AI預測頁補說明文字、切換鈕改綠色、加兩種模型
  說明.** Added a description line under the AI 預測 heading (依裝置、
  日期、模型顯示 AI 預測值(30分後)，並與實際量測值比較，評估誤差及命中
  率), changed the 溫度/濕度/溫溼度 toggle's selected color to green to
  match the table header, dropped the now-redundant "上次預測 vs 實際"
  label, and added an explanation of the two models above the table —
  matched against `analysis/baseline.py`'s actual implementation (EWMA +
  linear drift extrapolation vs. a gradient-boosted tree trained on 14
  days of history with time-of-day features), not written from scratch
  as marketing copy.
* **2026-09-30 (later) — AI預測頁模型說明改精簡,前方加上*.** Shortened
  the two model explanations from two sentences each to one line each,
  kept the same core facts, each now prefixed with `*`.
* **2026-09-30 (later) — AI 預測頁新增「AI 預測總表」跨裝置摘要.** Added
  a fleet-wide table above the existing per-device section: one row per
  (device, model), showing that combo's single latest forecast/actual
  pair plus its aggregate 平均誤差/命中率 — the same computation already
  done per (metric, model) in forecast_section's caption loop, rolled up
  across every device instead of one device's own detail table. No
  device selector, matching `/anomalies`'s fleet-wide table — the point
  is to read across devices at a glance. The original "AI 預測" card
  (per-device drill-down with its own 裝置/日期/模型 filters) renamed to
  "AI預測資料查詢" to distinguish it from the new summary above. Also
  unified both tables' headers and both toggles onto Quasar's own
  `bg-green` / `toggle-color=green` — the earlier `bg-green-600`
  (Tailwind) on one table's header didn't actually match `toggle-
  color=green`'s rendered shade, so the two greens on the page looked
  slightly different; both now reference the same Quasar color.
* **2026-09-30 (later) — AI 預測總表加上模型選擇、項目欄位.** Added a
  「模型」select (全部/ewma+drift/gbm, options built dynamically from the
  actual cross-device data) next to the metric toggle, matching AI預測
  資料查詢's own model filter. Added a 項目 (氣溫/濕度) column — the
  summary previously aggregated by (device, model) alone, which mixed
  both metrics' latest records into one row with no way to tell which
  metric it was; now aggregates by (device, metric, model), so 溫溼度
  correctly shows one row per metric per device per model. Also updated
  both cards' description text (AI 預測總表's now matches the fuller
  依裝置、溫/溼度、模型...評估誤差及命中率 wording; AI預測資料查詢's
  shortened to 依裝置、日期、模型查詢AI預測資料), and extended the
  ewma+drift explanation with 當環境變異大能快速抓到新趨勢 — its short
  lookback window + drift extrapolation reacts to a sudden trend change
  faster than gbm's longer training window.
* **2026-09-30 (later) — redacted a real Supabase URL ahead of going
  public.** `dashboard/.env.example` had the actual project hostname
  committed (`worker/.env.example`/`analysis/.env.example` both already
  used a generic `xxxxxxxx.supabase.co` placeholder). No key was exposed
  — `SUPABASE_SERVICE_KEY` there was already a placeholder — but the repo
  was about to switch from private to public, so this shouldn't sit in
  tracked history. Checked first for anything else that would matter:
  `include/secrets.h`/`.env` are gitignored and untracked, `render.yaml`
  keeps every real secret as `sync: false` (set manually in Render's
  dashboard, never in the file).
* **2026-09-30 (later) — 異常警戒加上超出範圍/統計偏離說明,「方法」欄
  改名「警示類型」.** Explanation matched against the actual
  implementation: 超出範圍 is `aqua_check_thresholds()`'s simple min/max
  band check, 統計偏離 is `baseline.py`'s `detect_univariate()` rolling
  z-score deviation (can fire even when the value is within the
  configured band).
* **2026-09-30 (later) — 異常警戒說明文字改格式.** Merged the previously
  separate "每個整點最多一筆" note and the 警示類型 explanation into one
  opening line followed by two `*`-prefixed bullets, matching AI 預測頁's
  ewma+drift/gbm model explanations' layout.
* **2026-09-30 (later) — AI預測資料查詢隱藏下方命中率說明文字.** Its
  per-(metric, model) caption's 命中率/平均誤差 was scoped to whatever
  date filter is currently selected there, reading differently from AI
  預測總表's hit rate above (a fixed, unfiltered window) — the two
  numbers not matching was confusing. User's actual goal (comparing
  ewma+drift vs gbm) only needs the total table's fixed-window figure,
  so removed the caption rather than trying to reconcile the two
  windows.
* **2026-09-30 (later) — AI 預測總表預設顯示溫度.** Changed
  `state["summary_metric"]`'s default from 溫溼度 to 溫度; AI預測資料
  查詢's own `fc_metric` default untouched, the two toggles stay
  independent.
* **2026-09-30 (later) — 後台設定區塊順序改成警戒設定、推播設定、顯示
  設定.** Was 推播設定/顯示設定/警戒設定.
* **2026-09-30 (later) — 即時資料總表 heading dropped its
  "（點列切換下方詳細檢視）" suffix.** The 歷史趨勢 card's device
  selector moved out of the (now removed) 首頁「詳細檢視裝置」card
  earlier in the session, so 即時資料總表's rows no longer drive that
  card's selection — the hint text describing that old behavior was
  stale and removed along with it.
* **2026-09-30 (later) — LINE 推播改成全域預設 + 個別裝置可覆寫.**
  推播設定 was a pure global on/off switch (`aqua_settings
  .line_push_paused`). Changed to a global default + optional per-device
  override, matching the layering Grafana/PagerDuty-style alerting
  systems use — a default policy with per-target overrides — so a
  single device under maintenance can be force-paused without touching
  every other device's notifications. Added a nullable
  `aqua_devices.line_push_paused` column (`sql/08_notify_pause_device
  .sql`): NULL means "no override, follow the global default"; true/
  false forces that device's push on/off regardless of the global
  switch. `worker/ingest.py`'s `line_push_paused()` now takes
  `device_id`, checks the device override first and falls back to the
  global setting, keeping the existing fail-open-to-not-paused behavior
  on any DB error. 警戒設定/顯示設定 stayed pure per-device, unchanged —
  only 推播設定 got the hybrid treatment, since it was the one setting
  users plausibly want to reason about both per-device and fleet-wide
  at once.
* **2026-09-30 (later) — fixed 後台設定 breaking when
  `aqua_devices.line_push_paused` doesn't exist yet.** After the above
  shipped, the production DB hadn't run `sql/08_notify_pause_device
  .sql` yet, so `load_device_line_paused()`'s unhandled PostgREST
  "column does not exist" error broke rendering of everything after it
  in `notify_section()` — including the entire 顯示設定 card below it.
  Now fails open to "no override" like the rest of this feature's DB
  reads, matching `worker/ingest.py`'s existing fail-open pattern;
  `set_device_line_paused()`'s call site also now shows an error
  notification instead of raising unhandled. Confirmed with a mock
  Supabase client that simulates the missing-column error.
* **2026-09-30 (later) — 推播設定 wording and layout passes.** Several
  small UX refinements to the same admin-page section, each shipped
  separately: (1) the global switch's semantics flipped from "打開＝
  暫停" (colored = paused, backwards) to "打開＝開啟推播" (colored =
  pushing enabled), matching how a toggle's color state is normally
  read; (2) 顯示設定 renamed to 裝置面板顯示設定 with an explanation
  added under the heading and its old bottom caption ("與雲端「警戒
  設定」告警無關") removed; (3) 推播設定 got its own heading
  explanation ("開啟或關閉LINE之警戒推播"), and the switch's old static
  caption below it was removed as redundant; (4) confirmed with the
  user that decoupling the OLED pet's sweat/shiver thresholds from the
  real alert thresholds is a legitimate, common pattern (dashboard
  display thresholds vs. paging/alerting thresholds are routinely kept
  separate in observability tooling, e.g. Grafana panel color
  thresholds vs. its alert rules) — so 裝置面板顯示設定 got a
  clarifying line ("僅影響面板寵物表情，非異常警戒門檻") instead of
  merging the two; (5) the global switch's own label text now reads
  已開啟/已關閉 based on live state, replacing a static "開啟 LINE
  推播" label that didn't change when toggled off.
* **2026-09-30 (later) — fixed the global LINE-push switch being
  silently ignored when the device-override column is missing.** User
  report: turned the global switch off, pushes kept arriving.
  `worker/ingest.py`'s `line_push_paused()` wrapped BOTH the
  device-override read and the global `aqua_settings` read in one
  try/except; when the device-override query failed (production hasn't
  run `sql/08_notify_pause_device.sql` yet), the exception was caught
  and the function returned `False` immediately, never reaching the
  global check at all — so the global switch had no effect whenever
  that per-device query errored, which on the unmigrated production DB
  was every single call. Split into two try/excepts: a failed
  device-override read now falls back to the global check instead of
  skipping it; only a failure of BOTH checks still fails open to "not
  paused". This is the worker-side twin of the dashboard-side fix
  earlier today — same missing-migration trigger, but there the bug
  broke page rendering, here it silently broke the feature's actual
  purpose. Added a regression test reproducing the exact failure
  (missing-column error on the device query, global set to paused)
  asserting the global setting is honored.
* **2026-09-30 (later) — nav bar switched to horizontal scroll instead
  of wrapping on narrow screens.** 品牌區塊 + 4 nav buttons didn't all
  fit on one line on a phone; the plain `ui.row()` let them wrap to a
  second line, which looked broken. `flex-nowrap` + `overflow-x-auto`
  on the row (plus `shrink-0` on every child so buttons keep normal
  width instead of squeezing) keeps it a single scrollable row at any
  width.
* **2026-10-01 — AI 預測總表: gbm sorted above ewma+drift within each
  device.** Was alphabetical (`sorted(models)`), which put ewma+drift
  first ("e" < "g") — not the ordering the user wanted to see the
  stronger challenger model's row first. Added a fixed `MODEL_ORDER`
  priority used as the sort key instead; any future model name not in
  that list still sorts alphabetically after both.
* **2026-10-01 — background cache-warming loop for faster page
  switches.** User reported pages feeling slow to display after
  navigating. Root cause: each `@ui.page` is a full server-side
  re-render, and on a cold `@cached()` entry that chains several
  blocking per-device Supabase calls — worst is `load_forecast_eval()`,
  which pages through telemetry to match it against forecasts and can
  take multiple round trips per device on a wide date range. Since the
  dashboard runs as an always-on Render instance (not spun up per
  request), added a background `asyncio` loop that keeps every
  `load_*()`'s shared cache warm continuously, fetching every device
  concurrently via `run.io_bound()` + `asyncio.gather()` rather than
  the page code's own sequential per-device loops. The interval (25s)
  sits under every cache TTL (30s; 60s for `load_forecast_eval`), so a
  page visit almost always finds data already warm instead of paying
  the full chain of round trips on click. Registered via
  `app.on_startup()` with the loop function itself (not a
  pre-created task) so NiceGUI's own `background_tasks.create()`
  manages it — same exception routing and clean shutdown cancellation
  as any other NiceGUI background task; a failed warm cycle is caught
  and logged, never kills the loop. Considered and explained to the
  user as an alternative to a DB-side materialized/precomputed table
  (the heavier, larger-scale version of the same idea) — deferred
  until device count grows enough to justify the extra schema and
  worker-side plumbing.
* **2026-10-01 — AI 預測總表: grouped by model instead of by device.**
  Was device-outer/model-inner (gbm above ewma+drift within each
  device's block); user wanted all gbm rows together ahead of all
  ewma+drift rows, so it's now a single stable sort on the already-
  built row list by `_model_sort_key` alone — device/metric order
  within each model group falls out of the original build order for
  free since Python's sort is stable.
* **2026-10-01 — tables scroll bounded on mobile instead of bleeding
  past their card.** AI 預測總表 (9 cols), AI預測資料查詢 (7 cols) and
  異常警戒 (6 cols) don't fit a phone width; without any wrapper a
  `ui.table()` just overflows past its card's right border with no
  scroll affordance, which read as broken layout. Wrapped each in a
  plain `overflow-x-auto` div so the overflow is contained and
  scrollable within the card, with the browser's native scrollbar as
  the visible hint.
* **2026-10-01 — fixed the refresh button landing on its own stranded
  line on narrow phones.** The 2026-09-30 nav-bar fix (`flex-nowrap` +
  `overflow-x-auto`) only put `flex-nowrap` on the *inner* row (brand +
  nav buttons); the outer `ui.header()` — whose children are that row
  plus the refresh button — still had default flex-wrap, so on a
  narrow enough screen the header itself wrapped, pushing the refresh
  button down onto an isolated second line. Added `flex-nowrap` to the
  header too; the inner row's own `overflow-x-auto` already handles its
  own overflow, so nothing needs to wrap at either level.
* **2026-10-01 — nav bar reworked again: back to two full rows instead
  of one scrolling row.** The single-row + `overflow-x-auto` design
  (2026-09-30) didn't break layout, but on a phone the nav buttons were
  easy to miss (had to notice and swipe to find them) and the tap
  targets were cramped. Reverted to two rows: brand + refresh on top,
  the 4 nav buttons on their own full-width row below, centered and
  wrapping if needed — nothing to scroll to find, bigger tap targets.
  Row 1 also got a follow-up pass: the brand label's own darker
  `bg-sky-800` chip box, self-stretched to the row's full height, left
  a visually heavy block on the left with the lone refresh icon
  stranded in a large empty gap on the right. Dropped the chip in favor
  of one flat `bg-sky-600` band with matching padding on both ends —
  calmer and more balanced than the two-tone split.
* **2026-10-01 (later) — visual polish phase 1: gradient header, card
  shadows, mobile bottom tab bar.** User shared a ChatGPT-generated
  design mockup and asked to work toward it in stages. Phase 1 (pure
  styling + mobile nav structure, no new features like a notification
  bell, avatar, or CSV export — those need real backend semantics this
  app doesn't have yet, e.g. no per-user identity, no read/unread
  state): header background switched from flat `bg-sky-600` to a
  `from-sky-500 to-blue-700` gradient; `SECTION_CARD_CLASSES` (the one
  constant every page's cards share) switched from a flat hard border
  to `rounded-xl shadow-md` for a softer, more modern look everywhere
  at once; `NAV_LINKS` gained a third tuple element (Material icon
  name) used on both nav renderings; mobile now gets a real bottom tab
  bar (`ui.footer()`, icon + label per item) instead of reusing the
  desktop header's horizontal row — the thumb-reachable, app-style
  convention, and it stops the header needing to fit a second row of
  buttons on a narrow screen at all. Desktop keeps the existing header
  row.
  **Pitfall**: toggling which nav (header row vs. footer) is visible
  per viewport was first tried as `hidden md:flex` (hidden by default,
  a wider-screen variant un-hides it) — this measurably stayed
  `display:none` at 1200px (confirmed via `getComputedStyle` in a real
  browser, not just visual inspection). Root cause not fully isolated,
  but switching to a single-direction `max-md:hidden` (visible by
  default, only a small-screen variant hides it — no second utility
  class competing to win back `display:flex`) fixed it immediately,
  verified the same way at both widths. Worth remembering for any
  future responsive show/hide in this codebase: prefer the
  single-direction variant over a `hidden` + override pair.
* **2026-10-01 (later) — switchable theme (經典藍 / 科技感) + lighter
  classic background.** User shared a reference mockup and asked for a
  dark "tech" theme that can be switched on, with more themes addable
  later, plus a light gray page background behind the classic theme's
  white cards. Implemented as ONE global CSS block (`THEME_CSS`,
  injected once via `ui.add_head_html`), scoped under a `theme-tech`
  class `nav_bar()` toggles on `<body>` via `ui.query("body").classes(...)`
  — not by threading a second set of theme-aware Tailwind classes
  through every individual `ui.label()`/`ui.card()` call site (hundreds
  of them, most with no explicit color class to begin with). The CSS
  overrides the small, consistent set of classes this app actually
  reuses everywhere: `.q-card`, the handful of `text-gray-*`/
  `border-gray-*` shades, `.bg-sky-50`/`.bg-sky-100`/`.text-sky-600`/
  `.text-sky-700`, and Quasar's form-field/table classes. Adding a
  future theme means adding another `theme-<name>` block here, not
  touching every page function. The choice persists per-browser via
  `app.storage.user` (a signed cookie — added `STORAGE_SECRET` and
  `ui.run(storage_secret=...)`, both required for `app.storage.user` to
  work at all); switching reloads the page (`ui.navigate.reload()`)
  since this is a traditional multi-page server-rendered app with no
  client-side state to patch in place. Every override rule uses
  `!important`, continuing the policy from the `max-md:hidden` pitfall
  above: this NiceGUI version's bundled Tailwind runtime doesn't
  reliably resolve same-specificity utility competition by source order
  alone.
  **Pitfall**: a handful of elements (the mobile bottom tab bar, the
  active-page nav pill, one device-table row background) used the
  literal `bg-white` Tailwind class, and no `!important` override of
  `.bg-white` — regardless of added specificity — would turn them dark.
  Root-caused via Chrome DevTools Protocol (`CSS.getMatchedStylesForNode`,
  since `document.styleSheets` iteration alone doesn't surface Tailwind
  v4's `@layer`-wrapped rules): NiceGUI's own base stylesheet carries a
  `.bg-white { background: #fff !important; }` rule inside a CSS layer.
  Per the CSS Cascade Layers spec, layer priority *reverses* for
  `!important` declarations, and unlayered styles are treated as the
  *lowest*-priority layer in that reversed order — so a layered
  `!important` rule beats an unlayered `!important` rule no matter how
  much higher its selector's specificity is. Renamed the 3 call sites
  from `bg-white` to `bg-gray-50` (visually identical in the classic
  theme, not specially forced) instead of fighting the framework's own
  layered rule.
* **2026-10-02 — sidebar/nav polish batch (#119-#123).** Five small,
  independently-reported visual fixes to the nav/sidebar and threshold
  UI: sidebar nav buttons overflowing their row on narrower widths;
  sidebar text using a color that lost contrast under the tech theme;
  threshold rows' label/switch pairs sitting too close together;
  the theme-picker dropdown menu being hard to read (menu background
  vs. text color clash) under the tech theme; and the mobile bottom
  tab bar not making the active tab visually obvious enough. Each was
  a scoped Tailwind class change at its own call site, not a shared
  root cause — no structural changes.
* **2026-10-02 — de-block `admin_page()`'s event loop (#124).** Users
  reported a recurring "連線問題" (connection issue) when switching
  pages, on both desktop and mobile, that self-resolved on retry.
  Root cause: NiceGUI runs the whole app on ONE shared asyncio event
  loop serving every connected client's websocket. `admin_page()` was
  calling `load_global_line_paused()`/`load_device_line_paused()`
  synchronously inside the page-render coroutine — each one a direct,
  uncached Supabase network call. A blocking call there doesn't just
  slow down the visiting client; it stalls the shared loop for EVERY
  client connected at that moment. Fixed by converting `admin_page()`,
  `notify_section()`, `gate_or_content()`, and their toggle/override
  handlers to `async def`, with the Supabase calls moved behind
  `run.io_bound(...)` so they run in a worker thread instead of on the
  shared loop. Also converted `main_page`/`forecast_page`/
  `anomalies_page`'s own `load_devices()` call the same way, since they
  had the identical pattern.
* **2026-10-02 — 「即將到來的預測」table, and its launch bug (#125,
  #126).** User pointed out that the AI 預測 page's existing accuracy
  table only makes sense for *past* forecast targets (it joins each
  forecast against the actual reading that arrived later) — so a user
  looking at "now" has no way to see what the model expects *next*.
  Added a separate "即將到來的預測" section covering only forecasts
  whose target time hasn't passed yet, with no actual/hit columns.
  Shipped in #125; immediately reported back as always empty (#126).
  Root cause: `aqua_forecasts.metric` stores the raw English key
  exactly as `baseline.py` writes it (`"temperature"`/`"humidity"`),
  and `load_forecasts()` returns that raw value unconverted — but the
  new section's filter compared it against the Chinese `LABEL` text,
  which never matches. `load_forecast_eval()` does the Chinese
  conversion internally, so the existing accuracy table never hit this.
  Fixed by filtering/grouping on the raw key throughout and converting
  to `LABEL.get(m, m)` only at display time.
  **Pitfall**: the local Playwright mock server's fixture data had
  (incorrectly) used the Chinese label for `metric`, matching the
  buggy code and hiding the bug through local testing entirely — it
  only surfaced in production. Fixed the mock's fixture to use the raw
  key too, so this class of mismatch is caught locally next time.
* **2026-10-02 — AI 預測 page reliability arc: five production
  incidents, one underlying pattern (#127-#131).** Adding real
  concurrency to the forecast page (prior entries above) traded one
  bug for a sequence of new ones, each reported by the user from
  production within hours of the previous fix shipping:
  - **#127 — 500, "response_timeout of 10.0 seconds exceeded."**
    Per-device Supabase fetches were `await`ed sequentially in a
    for-loop; this stopped blocking *other* clients (per #124's fix)
    but summed every device's wait time onto this page's own build
    time, which then exceeded `response_timeout` itself. Fixed with
    `asyncio.gather()` to run every device's fetch concurrently, and
    raised `response_timeout` 3.0 → 10.0 as margin.
  - **#128 — the accuracy card going blank for every device at once**
    whenever any single device's query failed. Plain `asyncio.gather()`
    re-raises the first exception and discards every other result, so
    one bad per-device call took the entire section down, not just
    that device. Fixed with a shared `_gather_per_device()` helper
    using `asyncio.gather(..., return_exceptions=True)`, substituting
    an empty DataFrame (and a log line) for any device whose call
    raised. Verified locally with a mock server that always raises for
    one of two devices.
  - **#129 — a bare 500, `httpx.RemoteProtocolError: Server
    disconnected`.** A genuinely transient fault (Supabase/httpx
    pooled connections occasionally get closed server-side between
    requests), not a logic bug, propagating unhandled into NiceGUI's
    page handler. Fixed with a single retry on `httpx.TransportError`
    (connection-level failures only — a real 4xx/5xx HTTP response is
    a different exception class and still raises immediately) inside
    the shared `cached()` decorator and the one uncached call site that
    needed it too.
  - **#130 — the #127 timeout came back, now at 10.0s.** Root cause
    was deeper than #127's fix addressed: `load_forecast_eval()` scans
    all telemetry between the oldest and newest forecast's target time
    to nearest-match each one against an actual reading, paginated
    1000 rows at a time — a cost proportional to accumulated telemetry
    volume in that window, which only grows as the deployment keeps
    running. Mitigated (not architecturally fixed) by shrinking
    `FORECAST_EVAL_LOOKBACK_ROWS` from 7 days to 3 days of lookback,
    plus raising `response_timeout` further to 20.0 as defense-in-depth.
    **Trade-off made unilaterally**: the accuracy table's date range is
    now shorter than before; a proper fix (concurrent pagination, or a
    narrower per-target-time query) was considered but not attempted
    without a way to verify it against live data from this sandbox.
  - **#131 — one device's data consistently missing from fleet-wide
    sections, the other always fine**, even with screenshots confirming
    both devices online with fresh telemetry (ruling out an offline
    device). The suspiciously stable "first device, every time" pattern
    pointed at concurrency rather than data. Root cause: a single
    global `_sb` Supabase client object, now being called concurrently
    from multiple worker threads (via `asyncio.gather()` +
    `run.io_bound()`, introduced across #126-#128) — not documented as
    safe for that usage. Fixed with `threading.local()` so each worker
    thread gets its own lazily-created client instance, eliminating any
    shared mutable state to race on.
    **Pitfall / unverified**: this diagnosis is reasoned from the
    symptom pattern and code-path timing, not confirmed against the
    live Supabase project — this sandbox has no network access to it,
    and the local mock server bypasses `sb()` entirely (it monkeypatches
    `load_*` functions directly), so this entire class of bug is
    invisible to local testing by construction. Flagged to the user to
    confirm by observation after deploy, same as the #126 mock gap
    above — any future bug that is consistent per-device/per-thread but
    invisible locally should be suspected of the same root cause.
* **2026-11-02 — AI 問答 (`/ask`), LLM Tool Calling.** New
  `dashboard/ask/` package (`tools.py`, `agent.py`) + `/ask` page; full
  design writeup in §8. Chose manual (not the SDK's automatic) Gemini
  function calling specifically so the agent loop can enforce its own
  4-round cap and give-up message. Caught during its own test-writing: the
  first draft of `get_stats`'s `hours>48` branch was unreachable dead code
  — an early `metric not in df.columns` guard checked for the raw column
  name (`temperature`) even on the hourly-rollup path, where only the
  suffixed `temperature_avg`/`_max`/`_min` columns exist, so every >48h
  query silently fell through to `{"rows": 0}`. A test built from the real
  hourly-rollup column shape (not just the raw-window shape) caught it
  before merge. `requirements-dev.txt` previously only pulled in
  `worker`+`analysis` requirements — `dashboard/requirements.txt` was never
  installed in CI and `tests/` had zero dashboard coverage; both fixed
  alongside this (dashboard/requirements.txt now in requirements-dev.txt,
  `dashboard/` added to conftest.py's sys.path) so `pytest -q` actually
  exercises `ask/` going forward. 80/80 tests pass (41 pre-existing + 39
  new), ruff clean.
* **2026-11-02 (later) — fixed first live question failing:
  `400 INVALID_ARGUMENT`, "Function call is missing a thought_signature".**
  Found via the user's own Render logs on the very first real question
  asked after deploying with a real `GEMINI_API_KEY` — nothing in this
  sandbox could reproduce it (no real key, no network to the real API), so
  this was only diagnosable from production logs. Root cause: when a
  Gemini model with "thinking" enabled returns a function-call `Part`, that
  `Part` also carries an opaque `thought_signature` the API requires back
  unchanged on the next turn. `GeminiLLMClient._to_content()`'s "model"
  branch was rebuilding that `Part` from scratch
  (`Part.from_function_call(name=..., args=...)`) using only the plain
  `{"name", "args"}` dict `ModelTurn`/the agent loop carry — which drops
  `thought_signature` entirely, since it was never captured in the first
  place. Fixed by giving `ModelTurn` an opaque `raw` field: `generate()`
  stashes `response.candidates[0].content` (the real `Content` object,
  signature intact) there, `answer_question()` carries it through
  unchanged on the resulting "model" message's own `"raw"` key (the agent
  loop never reads or interprets it — pure passthrough, keeping the
  LLM-agnostic message-dict design for everything else), and
  `_to_content()` resends that object byte-for-byte when present instead
  of reconstructing one. Two new tests lock this in: one confirms `raw`
  survives the full `answer_question()` round trip unchanged, the other
  confirms `_to_content()` returns the original `Content` object (and its
  `thought_signature`) rather than a rebuilt one. 83/83 tests pass, ruff
  clean.
* **2026-11-02 (later still) — raised `DEFAULT_TIMEOUT_MS` 20s → 60s.**
  Second live failure, different question: "最近8小時有幾筆異常，請依裝置及
  項目統計數量給我" (group/count anomalies by device+metric — real
  reasoning over the tool's result, not a single-value lookup like the
  first successful question). Render log: `ask page: generate failed: The
  read operation timed out`. The thinking-enabled model (same one
  `thought_signature` above is about) legitimately needs more than 20s for
  a question requiring actual reasoning, not just a slow network — 20s was
  a guess made without live data to calibrate against; 60s is still a
  per-round budget (one `generate_content` HTTP call), not a total for the
  whole up-to-4-round loop, so a worst-case question can still take a few
  minutes server-side. No test added — this is a plain constant with no
  behavior to assert beyond "the value changed"; verifying it actually
  fixes the timeout needs another live re-test, same as both /ask fixes
  above.
* **2026-11-02 (later still) — `get_anomalies` gains an `hours` filter.**
  Noted as a known limitation while debugging the timeout above: the tool
  could only do "most recent N" with no time bound, so a question like
  "最近8小時有幾筆異常" had no way to actually scope to 8 hours — the model
  could only guess from whatever the default `limit` happened to return.
  New optional `hours` param (same 1-168 clamp as `get_stats`); when given,
  the loader is asked for `ANOMALY_FETCH_CAP=500` rows (not just
  `limit`) so the returned `rows` count reflects the TRUE total within the
  window rather than being silently capped at the user-facing `limit` —
  `limit` now only caps the `anomalies` detail list, a distinction spelled
  out in the tool's own schema description since the model needs to know
  `rows` can exceed `len(anomalies)`. 500 as the fetch cap leans on
  anomalies being rare by design (§7: at most one per device/metric/hour)
  — comfortably covers even the full 168h window without a second
  network round trip to Supabase. 8 new tests (window filtering, the
  rows-vs-limit distinction, the fetch-size difference with/without
  `hours`, clamping) — 91/91 total, ruff clean.
* **2026-11-02 (later still) — `HOURS_MAX` 168h → 720h (30 days), new
  `get_daily_stats` tool.** User asked "告訴我最近一周每日的最高最低溫"
  (each day's high/low this week) — `get_stats` structurally can't answer
  that (it only ever returns one aggregate for its whole `hours` window);
  the model correctly said so rather than guessing, but that's still a
  real gap. Two independent asks, both done together: (1) raised the
  shared `HOURS_MIN`/`HOURS_MAX` clamp (used by both `get_stats` and
  `get_anomalies`) from 168h to 720h, matching the dashboard's own longest
  history view (`RANGE_HOURS`'s "30 天" option in app.py) instead of an
  arbitrary shorter cap; (2) new `get_daily_stats(device_id, metric,
  days)` tool — same avg/max/min-with-when shape as `get_stats`, but one
  entry per calendar day via `.groupby(index.date)` instead of one
  aggregate. Reuses `get_stats`'s exact raw-vs-hourly-rollup branching
  (same `hours<=48` boundary, same "`_max`/`_min` columns' own extremes,
  never the `_avg` column's max/min" rule — see that tool's own entry
  above), just grouped by day afterwards; the index is already Asia/Taipei
  wall-clock in both branches (this module's docstring), so grouping by
  `.date` needs no further tz handling. For the hourly-rollup branch,
  `dropna()` runs on all three `_avg`/`_max`/`_min` columns together before
  grouping (not per-column) to keep each day's rows aligned — the hourly
  rollup writes all three from one pass per bucket, so in practice they're
  never null independently, and grouping one pre-aligned frame is simpler
  than reconciling three separately-grouped Series either way. Both tools'
  schema descriptions now cross-reference each other (`get_stats`: "for
  each day separately, use get_daily_stats instead") so the model picks
  the right one proactively instead of calling `get_stats` and then
  apologizing for a limitation it could have avoided. `ANOMALY_FETCH_CAP`
  also raised 500 → 3000: a live demo had already shown ~2 anomalies/hour
  across 2 devices while a threshold was actively tripped, and the old cap
  was sized to "comfortably cover 168h" — with `hours` now reaching 720h,
  the theoretical worst case (every device/metric/hour triggering) could
  exceed it. 10 new tests, 101/101 total, ruff clean.
* **2026-11-05** — **Pre-compute 「預測 vs 實際」 instead of matching it on
  every `/forecast` view.** The dashboard's `load_forecast_eval()` used to
  page through days of raw `aqua_telemetry` (sequential, PostgREST-capped
  at ~1000 rows/request) on every page load just to find the actual
  reading nearest each due forecast's `ts_target` — the reason
  `FORECAST_EVAL_LOOKBACK_ROWS` had already been shrunk 7→3 days once
  (2026-10-02). Moved that match-and-compare into
  `analysis/baseline.py`'s new `settle_due_forecasts()`, which runs every
  30 min (same schedule the forecast job already has) and reuses the
  telemetry it already loaded for forecasting — no extra Supabase round
  trip. It fills in three new nullable `aqua_forecasts` columns
  (`actual`/`err`/`hit`; `sql/09_forecast_eval_columns.sql`) once a
  forecast's target time has passed and a real reading is found within 15
  min (same tolerance as before); a forecast whose target passes without
  ever getting a close-enough reading just stays unsettled past
  `SETTLE_MAX_AGE_H` (= `LOOKBACK_H`, 72h) rather than being retried
  forever. `load_forecast_eval()` is now a single `select ... where hit is
  not null` — no telemetry fetch, no nearest-timestamp matching, at
  request time at all. `FORECAST_EVAL_LOOKBACK_ROWS` is now purely a
  "how much history to show" knob, not a performance one (could be widened
  back past 3 days without reintroducing the old timeout risk). 4 new
  tests, 109/109 total, ruff clean.
* **2026-11-05** — **Moved the AI forecast job off GitHub Actions'
  `schedule` trigger, into the Render ingest worker's own internal timer.**
  Checked the real run history (`gh api .../actions/workflows/forecast.yml/runs`)
  across two weeks: runs meant to fire every 30 min (`cron: "7,37 * * * *"`,
  itself an earlier fix for the same symptom) were actually landing
  anywhere from 3 to 8 hours apart. GitHub's `schedule` trigger is
  documented as best-effort and silently drops ticks under load — the
  earlier offset-off-:00/:30 fix only reduced collisions with other repos'
  crons, it never addressed the platform dropping ticks outright.
  `worker/ingest.py` (`aquaponics-ingest`, already a paid, always-on Render
  service for MQTT) now `import baseline`s directly and runs
  `run_forecast_loop()` — `run_forecast_cycle()` (→ `baseline.main()`)
  immediately, then every `FORECAST_INTERVAL_S` (1800s) — in the main
  thread, while `client.loop_start()` moves the MQTT network loop to its
  own background thread instead of blocking on `loop_forever()`. No new
  Render service, no new cost: this worker was already running
  continuously, so its own timer can't have ticks silently dropped by an
  external scheduler. `.github/workflows/forecast.yml` dropped its
  `schedule:` trigger, kept only `workflow_dispatch` for ad-hoc manual
  testing against the real database. `worker/requirements.txt` gained
  `pandas`/`numpy`/`scikit-learn` (baseline.py's deps). 3 new tests
  (`run_forecast_cycle`/`run_forecast_loop`, with an injectable `sleep` —
  same pattern as `GeminiLLMClient`'s retry backoff — to test the
  otherwise-infinite loop deterministically), 112/112 total, ruff clean.
* **2026-11-06** — **Publish interval 60 s → 120 s** (`PUBLISH_MS` in
  `src/main.cpp`), trading a bit of smoothing for ~half the Supabase row
  growth (≈1440 → ≈720 rows/day). Checked every consumer that assumes a
  cadence before changing it: `analysis/baseline.py` resamples everything
  to 5-min buckets regardless of raw publish rate, so the AI forecast's
  training-row counts (`LOOKBACK_H`/`GBM_LOOKBACK_H`) are unaffected;
  the dashboard's online/offline badge (`last_seen` < 300 s) still has a
  2.5× margin at 120 s, so no change needed there. A 300 s interval was
  considered and rejected for this reason — it would sit right on that
  300 s threshold and flicker the badge on ordinary network jitter, and
  would also make the 24h trend chart's 10-min-bin resample (`dashboard/
  app.py`, `load_history`) drop to ~2 raw points per bin, risking a
  false "device offline" gap in the line on a single dropped packet.
* **2026-11-11** — **`/admin` and `/ask` login hardened: bcrypt password
  hash + brute-force lockout.** `DASH_PASSWORD` (plaintext env var) →
  `DASH_PASSWORD_HASH` (bcrypt hash, verified with `bcrypt.checkpw`) —
  a misconfigured/malformed hash fails closed, never falls back to a
  plaintext comparison. New `dashboard/auth.py` (`check_password`,
  `LoginLockout`) holds this logic separately from `app.py` on purpose,
  mirroring why `ask/tools.py`/`ask/agent.py` are their own files:
  `tests/conftest.py` deliberately never imports `dashboard.app` (it'd
  trigger ~900 lines of NiceGUI `@ui.page` registration), so anything
  meant to be unit-tested has to live outside it. Lockout: 5 failed
  attempts from one browser (`LOGIN_MAX_ATTEMPTS`) or 20 site-wide
  (`LOGIN_SITE_MAX_ATTEMPTS`, catches an attacker clearing cookies to
  dodge the per-browser cap) locks login for 15 min
  (`LOGIN_LOCKOUT_SECONDS`) — same in-process-memory tradeoff as `/ask`'s
  `RateLimiter` (resets on redeploy), same reasoning: a single-instance
  personal dashboard, not a multi-tenant product. 12 new tests
  (`tests/test_auth.py`), 124/124 total, ruff clean.
* **2026-11-11 (later)** — **Dashboard's own reads switched to the `anon`
  key.** Found while reviewing the schema's own §6 comment ("anon key —
  public dashboard — is read-only"): `dashboard/app.py`'s `sb()` used
  `SUPABASE_SERVICE_KEY` for *everything*, reads included, so the anon
  read-only RLS policies were never actually exercised by any real client
  — dead-code-as-a-security-boundary. New `sb_read()` uses
  `SUPABASE_ANON_KEY` for the 9 `load_*` query call sites; `set_*`/
  `save_*` (writes) stay on `sb()` (`service_role`, bypasses RLS by
  design). One deliberate exception: `load_all_latest()` stays on `sb()`
  too — it queries `aqua_latest`, a plain view with no RLS policy or
  explicit anon grant of its own (unlike every base table it's built on),
  and this could not be verified against a live Supabase project from
  this session, so it was left on the already-working client rather than
  risk silently breaking the fleet overview page. `sb_read()` falls back
  to `sb()` whenever `SUPABASE_ANON_KEY` is unset, so this is safe to
  deploy before that env var exists. No test changes — `sb()`/`sb_read()`
  are thread-local connection-factory glue, consistent with `sb()` itself
  never having had its own unit test either.
* **2026-11-11 (later still)** — **ESP32 firmware now validates HiveMQ's
  TLS certificate** instead of `netClient.setInsecure()`. HiveMQ Cloud's
  servers are hosted on AWS, so their certs chain to Amazon's public
  roots; pinned `src/main.cpp`'s new `HIVEMQ_ROOT_CA` (§1-8) to the exact,
  unmodified text of Amazon Root CA 1, fetched straight from Amazon's own
  trust repository (`https://www.amazontrust.com/repository/AmazonRootCA1.pem`)
  and verified as a valid, correctly self-signed root (`openssl x509
  -noout -subject -issuer`: both read "Amazon Root CA 1") rather than
  typed from memory, since a single wrong byte in a certificate breaks
  every device's MQTT connection with no easy remote fix. Added
  `.github/dependabot.yml` the same day (weekly `pip` scans for every
  `requirements*.txt`, plus `github-actions`) — the combination closes
  the two items (OWASP #2 and #6) left over from the earlier security
  pass, alongside the `anon`-key read switch and the login hardening
  above.
* **2026-11-11 (correction)** — **Fixed the pinned CA: ISRG Root X1, not
  Amazon Root CA 1.** The entry above assumed HiveMQ Cloud's certificates
  chain to Amazon because the clusters run on AWS. That was wrong, and it
  broke the flashed device: the serial monitor looped on
  `[MQTT] failed, rc=-2` / `X509 - Certificate verification failed`
  (mbedTLS -9984) and no telemetry reached Supabase. Checked against the
  live cluster with `openssl s_client -showcerts`: the chain is
  `*.s1.eu.hivemq.cloud` ← Let's Encrypt `YR1` ← `ISRG Root YR` ←
  **`ISRG Root X1`**, so Amazon's root can never validate it
  (`unable to get local issuer certificate`, reproduced with `-CAfile`
  holding only the old pin). Now pinned to ISRG Root X1 (SHA-256
  `96:BC:EC:06:26:49:76:F3:74:60:77:9A:CF:28:C5:A7:CF:E8:A3:C0:AA:E1:1A:8F:FC:EE:05:C0:BD:DF:08:C6`,
  valid to 2035-06-04), taken from the system trust store and checked
  against that published fingerprint; `openssl s_client -CAfile` with only
  this one certificate verifies the live cluster (`Verify return code: 0`).
  The root is what's pinned, not the 90-day leaf or the intermediates, so
  Let's Encrypt's routine renewals don't break devices. **Lesson:** verify
  a pinned CA against the real server's chain before shipping it — a
  firmware change like this needs a reflash of every board to take effect,
  and a wrong pin silently takes the device offline.
* **2026-11-11 (later still)** — **Added a real login history / audit
  log** (`sql/10_auth_log.sql`, `aqua_auth_log`). Triggered by catching an
  overclaim: a draft write-up of this project's security work said login
  failures "都有留存" (are all retained), but nothing actually logged them
  — only `worker/ingest.py`'s write-status prints existed. Rather than
  soften the claim, implemented the real thing: every `/admin`/`/ask`
  login attempt (`success`/`failed`/`blocked`) now writes a row via a new
  `_log_auth_event()`, called from both pages' `try_unlock()` closures
  right where `LoginLockout` already decides the outcome. Deliberately
  scoped down from the first draft (store IP? add a logout button?) to
  just timestamp + attempted username + outcome — no IP, no logout
  feature; both were judged not worth the extra exposure/complexity for a
  single-admin personal dashboard. RLS is enabled on `aqua_auth_log` with
  **no policy at all** (not even `anon` SELECT) — an audit log like this
  is more useful to an attacker than to a public reader, so it's read
  only via `sb()` (`service_role`), the one deliberate exception alongside
  `aqua_latest` to this project's anon-key-for-reads rule. New
  `load_auth_log()` renders the latest 100 rows as a table at the bottom
  of `/admin`; `aqua_prune_auth_log()` (pg_cron, `20 3 * * *`, offset from
  `aqua_prune_raw`'s `10 3 * * *`) keeps 30 days. The insert itself is
  try/except-wrapped — a DB hiccup here must never block an actual login.
* **2026-11-11 (later still) — `/ask` fixed: `gemini-flash-latest` had
  stopped resolving.** Live bug report: every question on `/ask` returned
  "發生錯誤，請稍後再試。" (the generic `except Exception` fallback in
  `app.py`'s `send()`). `agent.py`/`tools.py` were unchanged and ruled out
  first — `pytest` passes, and the google-genai SDK (3.1.0, installed via
  this repo's unpinned `google-genai>=1.0`) still exposes
  `models.generate_content`/`GenerateContentConfig`/
  `FunctionDeclaration(parameters_json_schema=...)`/
  `AutomaticFunctionCallingConfig` exactly as `GeminiLLMClient` uses them —
  no SDK-shape break. Checked Google's own current docs instead
  (`https://ai.google.dev/gemini-api/docs/deprecations`): `gemini-2.0-flash`
  — the model `DEFAULT_MODEL = "gemini-flash-latest"` had been resolving
  to — was shut down **2026-06-01**. The "latest" alias is documented to
  get "hot-swapped" onto a new model with 2 weeks' notice, so it's meant to
  never go stale on its own, but that depends on someone actually rotating
  it before the model behind it is retired — here nobody did, so the alias
  itself started 404ing. Fixed by pinning `DEFAULT_MODEL` to
  `gemini-3.8-flash`, today's docs-confirmed "Default general-purpose"
  model, rather than picking another alias — the current docs' own naming
  guide is explicit that production apps should use a *stable* model id,
  not a rolling "latest" one, which is the opposite of the reasoning
  `DEFAULT_MODEL`'s original comment gave for choosing an alias in the
  first place. `GEMINI_MODEL` (env var) still always overrides this if set
  — if it was ever set in Render to an old model name, it needs updating
  there too, independent of this code change. README/`.env.example`
  updated with the same guidance. No test changes: the model string itself
  is never exercised against the real API in `tests/test_ask_agent.py`
  (all mocked/scripted), so nothing there needed updating.
* **2026-11-17 — `/ask` gains RAG (`search_manual`).** Motivated by job
  postings listing RAG as a desired skill; designed as a genuine addition,
  not a resume-padding stub — it fills a real gap, since every existing
  tool only ever answers "what's the current/past value", and has nothing
  to say to "how do I reset Wi-Fi" or "what are the lockout numbers".
  Built as one more tool on the existing Tool Calling agent rather than a
  separate feature: `search_manual(query)` embeds the question (Gemini
  `gemini-embedding-2`, 768 dims — its own "recommended" tier, plenty for
  a few dozen short entries) and returns the closest matches from a new
  `aqua_kb` table (`sql/11_knowledge_base.sql`, `pgvector`, cosine
  distance via a `match_aqua_kb()` Postgres function — supabase-py's query
  builder has no "order by vector distance" method of its own, so this is
  the standard Supabase+pgvector shape). `gemini-embedding-2` has no
  `task_type` config field (unlike the older `gemini-embedding-001`) —
  Google's docs say to write the task into the text itself instead, so
  `tools/build_kb_embeddings.py` prefixes every corpus entry with
  `title: ... | text: ...` and `app.py`'s `search_kb()` prefixes the
  query with `task: search result | query: ...`; the two have to agree or
  retrieval quality degrades silently, with no error to catch it.
  `aqua_kb` gets a real anon SELECT policy (unlike `aqua_auth_log`) — this
  is public FAQ text, nothing sensitive. FAQ content itself
  (`tools/kb_content.py`, 17 entries) is hand-written from verified facts
  already established elsewhere in this codebase/log (wiring, WiFiManager's
  BOOT-button reset, the 300s offline threshold, lockout numbers, the two
  forecast models, ...), not generated from scratch — same standard this
  project has held content to since the auth-log overclaim incident.
  Embedding is a one-off, run-by-hand script
  (`tools/build_kb_embeddings.py`), never something the deployed app does
  itself — re-run it only when the FAQ content changes. Cost impact checked
  against Gemini's own pricing page before building: embedding has a free
  tier (text input), and even on the paid tier is $0.20/1M tokens — the
  one-time corpus embedding and each question's own query embedding both
  round to a fraction of a cent. No new pip dependency (reuses `google-genai`
  and `supabase`, both already present). Tests cover `GeminiLLMClient.embed()`
  (mocked SDK call, confirms model/dimension/plain-list-of-floats shape) and
  `AskTools.search_manual()` (empty-query short-circuit before the real
  embedding+DB call, result formatting, query-length clamp) — `search_kb()`
  itself (app.py) stays untested directly, consistent with this project's
  existing rule that `dashboard/app.py` is never imported in tests.
* **2026-11-17 (later) — RAG verified live.** Ran `sql/11_knowledge_base.sql`
  in the Supabase SQL editor and `tools/build_kb_embeddings.py` against the
  real deploy, then asked `/ask` a spread of real questions covering every
  FAQ topic (Wi-Fi reset, pet skin, sensor wiring, login lockout, the two
  forecast models, the offline threshold), a couple of ordinary data
  questions (latest reading, recent anomalies), and one off-topic question
  (weather) to confirm the existing refusal behavior still holds. All
  answered correctly from the knowledge base with a 資料來源 line naming
  `search_manual`, and the pre-existing data tools were unaffected. Closes
  the one unchecked item in PR #198's test plan.
* **2026-11-17 (later still) — Dropped the `aqua_kb` ivfflat index.** Calling
  `match_aqua_kb()` directly with varied phrasings (rather than the
  FAQ-title-shaped questions used above) showed it returning 0 or 1 rows
  instead of 5 for several questions, e.g. 「裝置多久傳一次資料」 found nothing
  even though 「裝置多久上傳一次資料」 is an entry. Cause: `sql/11`'s
  `ivfflat (lists = 10)` index on a 17-row table — ivfflat searches only
  `ivfflat.probes` (default 1) of its lists, and with this few rows most
  lists are empty or hold a single row, so the true nearest neighbour is
  often in a list that never gets searched. Fix: `drop index
  aqua_kb_embedding_idx` (run once in the Supabase SQL editor); after it, 6/6
  test questions returned 5 rows with the right entry first. For a table
  this small an exact sequential scan is both correct and instant, so
  `sql/11_knowledge_base.sql` no longer creates the index and instead drops
  it if present, which keeps the migration safe to re-run (re-running the old
  version would have silently brought the bug back). Re-add an index only if
  the table reaches hundreds of rows, with `lists` and `ivfflat.probes`
  re-tuned. Other failing examples: 「螢幕沒有顯示怎麼辦」 returned 1 row,
  「登入被鎖住」 returned 0. Why the earlier live check missed it (inferred,
  not verified): it used FAQ-title-shaped questions that happened to land in
  a searched list, and it judged "did the AI answer" rather than counting
  rows — the AI can paper over a miss. Likely contributing factor: the
  migration built the index on an empty table, and ivfflat computes its list
  centres at index-build time, so they never reflected the FAQ vectors
  loaded afterwards. **Lesson:** retrieval checks should use paraphrased
  questions and assert on the row *count*, not just that an answer came
  back; and when a database is fixed by hand, fix the migration file in the
  same change so re-running it can't undo the fix.
* **2026-11-17 (later still) — Added an MCP server at `/mcp`.** Motivated
  by job postings listing MCP as a desired skill. `dashboard/mcp_server.py`
  wraps the exact same `AskTools` instance `/ask` already uses as one MCP
  tool per `ask/tools.py` `TOOL_SCHEMAS` entry (`build_mcp_server()` reuses
  those names/descriptions directly — one source of truth, not a second
  hand-written copy that could drift). Mounted on the *same* NiceGUI/Render
  service via `app.mount("/mcp", ...)` — explicitly chosen over a second
  Render service to add $0 to the deploy cost; MCP serving itself makes no
  LLM API calls either (it just returns tool results over a standard
  protocol — whichever client connects brings its own model/key), so this
  adds nothing to the Gemini bill either.

  Used the official `mcp` SDK, pinned `>=2.0` after discovering mid-build
  that `pip install mcp` installs 2.x by default and 1.x's `FastMCP` class
  was renamed to `MCPServer` (`mcp.server.mcpserver`) — a real API break,
  not just new features; the error message on `import
  mcp.server.fastmcp` names the exact migration guide. Checked this live
  (installed the package, inspected `MCPServer`'s actual signatures) rather
  than coding from memory, same discipline as the earlier Gemini-model and
  Gemini-embedding work — training-data knowledge of fast-moving SDKs goes
  stale within months.

  Two non-obvious integration bugs, found only by driving a real MCP
  `initialize` → `tools/list` → `tools/call` sequence over
  `httpx.ASGITransport` before writing any application code, not by reading
  the SDK's docs:
  1. `app.mount()`-ing `MCPServer.streamable_http_app()` does **not**
     propagate that sub-app's lifespan into the parent app (Starlette
     `Mount` doesn't auto-chain lifespans) — every real request 500'd with
     "Task group is not initialized. Make sure to use run()." until the
     session manager's lifecycle was entered/exited by hand via
     `start_mcp_session()`/`stop_mcp_session()`, wired into NiceGUI's own
     `app.on_startup`/`app.on_shutdown` (the same hook `_warm_cache_loop`
     already uses).
  2. The MCP SDK's own DNS-rebinding protection rejects any request whose
     `Host` header isn't on an explicit allowlist (421 "Invalid Host
     header") — `MCP_ALLOWED_HOSTS` defaults to Render's own
     `RENDER_EXTERNAL_HOSTNAME` (set automatically, no manual Render config
     needed) or `localhost,127.0.0.1` locally, independent of the API-key
     check below.

  Auth: a fixed bearer token (`MCP_API_KEY`, compared by a small
  `RequireApiKey` ASGI middleware wrapping the mounted sub-app) rather than
  MCP's spec-recommended OAuth 2.1 — same env-var-shared-secret pattern as
  `GEMINI_API_KEY`/`DASH_PASSWORD_HASH` elsewhere in this project. A real
  multi-tenant product would want OAuth; a single-reader portfolio demo
  doesn't need that infrastructure. `MCP_API_KEY` unset → `/mcp` isn't
  mounted at all, same "missing secret = feature off" pattern as
  `GEMINI_API_KEY`. 8 new tests (`tests/test_mcp_server.py`): tool
  registration/description parity with `TOOL_SCHEMAS`, a real dispatch
  check (not just registration), `RequireApiKey`'s four cases, and one
  full protocol round-trip over `httpx.ASGITransport` that would have
  caught either integration bug above. 140/140 total, ruff clean.
* **2026-11-17 (later still) — MCP server verified live.** Set `MCP_API_KEY`
  in Render, redeployed, confirmed `/mcp` requires it (an unauthenticated
  `curl -X POST .../mcp/` returned `401 Unauthorized` — proves both that the
  route is actually mounted and that the auth gate is live, since a missing
  `MCP_API_KEY` would instead leave `/mcp` unmounted entirely, a 404). Then
  tested with a real third-party MCP client (not this session's own
  protocol-level test): `get_latest` returned both devices' real current
  readings; `search_manual` correctly answered "如何重設wifi" from
  `tools/kb_content.py`'s FAQ entry, matching the firmware's actual
  BOOT-button captive-portal flow; a combined "異常+預測" question chained
  3 tool calls (`get_anomalies` twice, `get_forecast`) and noticed on its
  own that `esp32-aqua-02`'s humidity reading was higher than
  `esp32-aqua-01`'s flagged one without itself being flagged — a real
  multi-tool reasoning result, not a canned response. Closes the one
  unchecked item in PR #202's test plan.
* **2026-11-18 — MCP/RAG polish: relevance threshold, read-only hints,
  isError, FAQ gap, trailing slash.** Prompted by a round of real testing
  against the live deploy that turned up 5 concrete issues, not a design
  review — each one fixed with the smallest change that actually closes it.
  1. **`search_manual` had no relevance floor.** `match_aqua_kb()` always
     returns its `match_count` nearest rows, however far away the nearest
     one actually is — confirmed live: genuinely relevant questions scored
     0.72-0.82, a clearly unrelated one ("今天天氣如何") still came back
     with 5 rows at 0.63-0.66. Added `SIMILARITY_THRESHOLD = 0.70`
     (`ask/tools.py`, with the measured numbers in its own comment) and
     filter below it before results reach the model; an all-filtered call
     now reports `{"rows": 0, "results": [], "note": "知識庫沒有相關資訊"}`
     instead of 5 irrelevant rows the model might try to answer from. Lives
     in `AskTools.search_manual()` itself, so `/ask` and the MCP tool share
     one behaviour by construction, not by keeping two copies in sync.
     Also added a line to `TOOL_SCHEMAS`' `search_manual` description
     telling the model to say plainly when the knowledge base has nothing,
     not fill the gap itself — read by both call sites for the same reason.
  2. **MCP tools had no safety annotations.** All 7 are pure Supabase
     reads — none writes, none is unsafe to repeat, none reaches outside
     this system's own data — so `mcp_server.py` now registers every tool
     with `ToolAnnotations(read_only_hint=True, destructive_hint=False,
     idempotent_hint=True, open_world_hint=False)`, checked against the
     installed SDK's actual field names (`readOnlyHint`/etc. on the wire)
     rather than assumed.
  3. **Tool errors never set `isError`.** `AskTools` methods are designed
     to never raise (`{"error": ...}` is a normal return value `/ask`'s
     Gemini loop depends on) — but the MCP spec gives a client its own
     `isError` signal for exactly this, and nothing set it. Tried raising
     an exception first; the SDK always prefixes a raised message with
     `"Error executing tool <name>: "`, losing the exact original text.
     Fixed by having `mcp_server.py`'s new `_wrap_as_mcp_tool()` check the
     dict for an `"error"` key and, if present, return a
     `CallToolResult(isError=True, content=[...])` directly instead of the
     plain dict — `AskTools` itself is completely unchanged, so `/ask`
     still gets the same dict it always has.
  4. **The Wi-Fi-reset FAQ never named the setup hotspot.** Checked
     `src/main.cpp` rather than assume: `AP_NAME` is `"AquaGuardian-Setup"`,
     `AP_PASSWORD` is `"aquaguardian"` (also shown live on the OLED during
     setup). Added both to that entry in `tools/kb_content.py`. Not
     re-embedded in this change — `tools/build_kb_embeddings.py` needs
     `SUPABASE_SERVICE_KEY` to write, so that's a manual follow-up step for
     whoever has it, same as every other `kb_content.py` edit.
  5. **Bare `/mcp` 307-redirects to `/mcp/`.** Confirmed live and root-
     caused: Starlette's `Mount("/mcp", ...)` compiles a regex that only
     ever matches `/mcp/` plus whatever follows, never the bare prefix with
     zero trailing characters — so the *outer* app's own redirect-slash
     fallback is what answers the bare case, not the mount. Tried three
     ways to make the bare path respond directly (disabling
     `redirect_slashes` on the whole shared FastAPI app NiceGUI owns;
     nesting a nested `Router`; a hand-rolled raw-ASGI route for just that
     path) — the first changes every other route's trailing-slash
     behaviour for a cosmetic gain, the others got progressively hackier
     without fully working. Chose documentation over code: README now
     says `/mcp/` (trailing slash) everywhere a client config is shown,
     which never redirects, and explains why the code-level fix wasn't
     worth it.

  4 new tests (`tests/test_ask_tools.py`: threshold keeps/drops/all-dropped;
  `tests/test_mcp_server.py`: every tool's annotations, `isError` with the
  exact original message on two different error shapes). 144/144 total,
  ruff clean.
* **2026-11-18** — **Backlog (not implemented yet)**: tested asking `/ask`
  "裝置的溫溼度警戒值是多少" (what are the device's temp/humidity alert
  thresholds) — no tool can answer this. The existing tool set (`list_devices`,
  `get_latest`, `get_stats`, `get_daily_stats`, `get_anomalies`, `get_forecast`,
  `search_manual`) covers live readings, stats, anomaly history, forecasts,
  and the FAQ, but none reads the *currently configured* threshold values
  stored per device (`/admin`'s 警戒門檻設定, written via MQTT retained
  config) — `search_manual` can only surface the FAQ entry on *how* to
  change them, not the live numbers. Not a bug in this round's fixes; a gap
  in what the tool set was ever designed to cover. If wanted later: a
  read-only `get_thresholds(device_id)` tool in `ask/tools.py`, registered
  in `TOOL_SCHEMAS` the same way as the other 7 so both `/ask` and the MCP
  server pick it up automatically.
* **2026-11-18** — **Supabase Security Advisor findings triaged.** The
  Supabase project backing this app is literally named `auto-stock-picker`
  — it's the user's pre-existing, unrelated stock-picker app's project,
  reused here (free tier's 2-project cap) with the `aqua_` table prefix as
  the only isolation (see schema.sql's own "Shared-DB-safe" header
  comment). So when the advisor flagged `RLS Disabled in Public` on
  `alert_push`/`watchlist`/`appearance`, checked this repo first rather
  than guess: none of those three names appear anywhere in this codebase,
  confirming they belong to the other app, not this one. Wrote no RLS
  policy for them — guessing a schema/ownership model for tables this repo
  can't see would risk writing an actively wrong policy (locking out that
  app's real users, or worse, an `auth.uid()`-based policy that silently
  passes everything because that app turned out not to use Supabase Auth
  at all — `watchlist.username` is a plain `text` column, not a
  Supabase-Auth `uuid`). User fixed those three directly in the
  stock-picker project.
  The one finding that *was* this repo's: `Security Definer View` on
  `aqua_latest`. Root cause: Postgres views run with their owner's
  privileges by default, bypassing the underlying table's RLS, unless
  `security_invoker` is turned on. Checked whether `aqua_latest` actually
  needs that elevated privilege — it doesn't (it's a plain `distinct on`
  over `aqua_telemetry`, and `aqua_telemetry`'s own RLS already lets `anon`
  read every row), so the fix changes nothing about what's visible, only
  which privilege level does the reading. Fix in
  `sql/12_aqua_latest_security_invoker.sql`.
  General lesson captured as a project skill
  (`.claude/skills/supabase-security-triage/SKILL.md`) so a future advisor
  alert gets the same "check which tables are actually this repo's before
  writing any policy" triage automatically.
* **2026-11-18 (later)** — **Second Security Advisor pass**: 6 more
  warnings, all `aqua_*` or pgvector-related — confirmed every one is this
  repo's this time (no repeat of the shared-project guessing problem).
  - **Function Search Path Mutable** (5x): `aqua_rollup_hourly`,
    `aqua_prune_raw`, `aqua_check_thresholds`, `aqua_prune_auth_log`,
    `match_aqua_kb` all had no `SET search_path` — meaning each resolved
    unqualified object names using whatever search_path the *calling*
    session had, not a fixed one. Read each function's actual body before
    deciding the fix (not assumed): the first four fully-qualify every
    table reference already (`public.aqua_*`), so they're locked to an
    **empty** search_path — the strictest option, nothing unqualified can
    resolve, and nothing in their bodies needs to. `match_aqua_kb` is
    different — it uses pgvector's `<=>` operator and `vector` type
    unqualified — so it needs `public`/`extensions` still in its path;
    see the extension fix below for why.
  - **Extension in Public**: pgvector (`sql/11_knowledge_base.sql`) was
    installed into `public` with no SCHEMA clause, Postgres/Supabase's
    default. Moved it to Supabase's standard `extensions` schema instead
    (`alter extension vector set schema extensions;`) — this only
    relocates pgvector's own objects; `aqua_kb.embedding`'s column type is
    tracked by OID internally, not by schema-qualified name, so the table
    itself is unaffected, and `match_aqua_kb()` itself stays in `public`
    (PostgREST only exposes RPCs from there). Updated its search_path to
    `extensions, public, pg_catalog` to match where pgvector's operator now
    lives.
  - Fix in `sql/13_function_search_path.sql`. Not yet applied against the
    live DB at the time of this entry — needs the user to run it in the
    SQL editor and re-test `/ask`'s `search_manual` (the one feature that
    actually depends on `match_aqua_kb`/pgvector) afterward, since this is
    the first time this project has moved an installed extension's schema
    and it can't be verified without a live DB connection.
* **2026-11-18 (later still) — piggybacked a different app's scheduled
  job onto this worker.** The user's separate `auto-stock-picker` repo
  (github.com/Bonny-sun/auto-stock-picker — a stock watchlist/screener,
  unrelated app, sharing this project's Supabase project for the free-
  tier 2-project-cap reason already on record above) has its own
  twice-daily "5日均線跌破警示" job, currently a GitHub Actions `schedule`
  workflow — and that repo's own script comments already note it's
  unreliable, in almost identical terms to the reason this worker's own
  AI forecast job got moved off GitHub Actions earlier (see `ingest.py`'s
  module docstring). Rather than pay for a second Render worker just to
  get a reliable clock for that other app, ported the job's logic into
  `worker/stock_alerts.py` and run it in its own thread inside this
  already-paid, always-on worker (`threading.Thread(...).start()` in
  `main()`, alongside the existing MQTT-loop thread and the main-thread
  forecast loop).
  Read the source repo's actual code before porting anything (not
  assumed): `scripts/check_price_alerts.py`, `modules/database.py`.
  Two things had to change, not just move:
  - **DB connection**: that repo's own `DATABASE_URL` is the direct
    `db.<ref>.supabase.co:5432` host (works fine from GitHub Actions
    runners, which have outbound IPv6) — but this worker's own module
    docstring already documents that Render has NO outbound IPv6, which
    is exactly why this worker uses REST (supabase-py) for its own
    tables instead of psycopg2. `stock_alerts.py` needs a NEW env var,
    `STOCK_DATABASE_URL`, set to Supabase's connection-**pooler** string
    (IPv4) instead — same fix pattern that docstring already names,
    applied to a second codebase hitting the identical Render/IPv6 wall.
  - **LINE token**: a separate `STOCK_LINE_CHANNEL_ACCESS_TOKEN`, not the
    aquaponics system's own `LINE_CHANNEL_TOKEN` — two unrelated apps,
    two different LINE Official Accounts, would otherwise cross-push to
    the wrong audience.
  Deliberately did NOT call that other app's `init_db()` (schema
  migration) from here — this worker doesn't own the `watchlist`/
  `alert_push_log` tables, so it only ever reads/writes rows, assuming
  the schema already exists (it does, in production). Deliberately did
  NOT disable the other repo's GitHub Actions workflow either — its own
  `claim_alert_slot()`/`alert_push_log` dedup mechanism (which that
  repo's own script comments show was already written anticipating
  exactly this "add a second scheduler as backup" scenario) means a late
  or coincident GitHub Actions firing costs one cheap DB row-insert
  attempt, not a duplicate yfinance scan or a duplicate LINE push — kept
  as a free backup rather than removed.
  `worker/requirements.txt` gained `yfinance`, `psycopg2-binary`.
  Not yet deployed/tested live at the time of this entry — needs
  `STOCK_DATABASE_URL` (pooler string) and `STOCK_LINE_CHANNEL_ACCESS_
  TOKEN` set in the Render dashboard before this actually does anything;
  until then it's a no-op (same "missing env var = feature off" pattern
  as every other optional feature in this worker).
* **2026-11-18 (later still)** — User set `STOCK_DATABASE_URL` and
  `STOCK_LINE_CHANNEL_ACCESS_TOKEN` in the Render dashboard for
  `aquaponics-ingest`, and added a cross-repo note in `auto-stock-picker`
  itself (`scripts/check_price_alerts.py`'s header comment and
  `.github/workflows/price_alert.yml`'s top) explaining that repo's
  GitHub Actions schedule is now a backup, not the primary — so this
  worker's `worker/stock_alerts.py` isn't a silent surprise to anyone who
  opens that other repo in isolation later. Live behavior not yet
  separately confirmed from Render's own logs at the time of this entry.
* **2026-11-19 — manual test caught a real bug: NaN close silently read
  as "no alert".** User ran the new `python stock_alerts.py` CLI entry
  point (just after midnight Taipei time) to test live. The push said all
  6 tracked tickers were fine — but 2330 (台積電) was visibly well below
  its 5-day MA on a live chart at the same moment (close 2175 vs MA5
  2250). Terminal output showed why: every ticker printed
  `close nan >= MA5 nan`.
  Root cause: `_fetch_close_and_ma5()`'s `end` date is deliberately set
  one day past "today" (`datetime.today() + timedelta(days=1)`, inherited
  verbatim from auto-stock-picker's own `fetch_close_and_ma5()`) so
  yfinance's exclusive `end` doesn't cut off today's own bar. But right
  after midnight, "today" hasn't traded yet — and yfinance doesn't omit
  that day's row, it returns one with NaN OHLC. Plain `.iloc[-1]` (what
  both this port and the original auto-stock-picker script did) picks up
  that NaN row as "the latest close". In Python, `nan < x` and `nan >= x`
  are BOTH `False` — so the close<MA5 breach check silently resolved to
  "not breached" instead of erroring loudly, exactly backwards from safe
  failure. This is the same bug in the original script too (ported
  verbatim); it likely goes unnoticed there only because its GitHub
  Actions schedule always fires well after both the US/UTC day boundary
  and Taipei market hours, never during this window.
  Fixed `_fetch_close_and_ma5()` to `df["Close"].dropna()` before reading
  the latest close and averaging the last 5 — so both values always come
  from the last REAL trade, whatever row index that ends up being, not
  whatever `.iloc[-1]` happens to be. 3 new tests in
  `tests/test_stock_alerts.py` reproduce the exact trailing-NaN-row shape
  seen live (mocking `yf.Ticker` directly, no real yfinance call) and
  assert the breach is now caught correctly. 162/162 total, ruff clean.
  Not yet re-verified live — the user will re-run the manual CLI entry
  point once this is deployed.
* **2026-11-19 (later)** — The same trailing-NaN-row bug (see entry just
  above) is present in `auto-stock-picker`'s own, unported
  `scripts/check_price_alerts.py` — it's where this worker's
  `_fetch_close_and_ma5()` was originally copied from, and the bug was
  copied along with it. Handed the user a plain-language bug
  description (root cause, live repro evidence, why that repo's own
  GitHub Actions schedule never happened to trigger it) to pass to that
  repo for its own fix, without a ready-made patch — deliberately left
  out of scope for this repo, since `auto-stock-picker` is a separate
  project this repo doesn't own or maintain code in.
* **2026-12-10 — Power BI reporting access.** User wants a one-page Power
  BI dashboard built from this system's sensor data as a portfolio piece
  for BI/data-analyst job applications. Power BI Desktop is Windows-only
  and can't be run from this session — the actual report is built by the
  user on their own machine; this repo's part is just the data-access
  layer.
  Added `sql/14_powerbi_reporting_role.sql`: a dedicated `powerbi_reader`
  Postgres role for Power BI's native-Postgres-protocol connection to use,
  instead of handing a desktop BI tool the `service_role` key (which
  bypasses RLS entirely) or the raw superuser connection string.
  `powerbi_reader` holds no privileges of its own — it's just made a
  member of the existing `anon` role, so it automatically inherits
  anon's GRANTs and satisfies every `for select to anon` RLS policy,
  meaning it can see exactly what the public dashboard's anon key can
  see (and, by the same mechanism, NOT `aqua_auth_log`, which has no
  anon-read policy) — without re-deriving or duplicating that access
  list by hand.
  Proposed one-page dashboard content: 4 KPI cards (online device count,
  latest temperature/humidity, this week's anomaly count), a
  temperature/humidity trend line chart off `aqua_telemetry_hourly`
  (pre-aggregated, not the raw table), an anomaly-count bar chart, and a
  recent-anomalies detail table — all from tables/views this role can
  already read. Not yet built in Power BI itself; that's the user's own
  next step, on their own machine.
* **2026-12-10 — Added a real `/spc` page (not just the Power BI
  mockup).** User is also targeting IE/manufacturing-quality job
  applications (prompted by reviewing an actual 104.com.tw posting for an
  "IE助理工程師(智慧製造專案推動)" role) and wanted the same SPC framing
  (control chart, Cpk, Pareto) not just as a static Power BI demo but as a
  genuinely live page on the deployed dashboard — a stronger interview
  story ("I shipped this, not just mocked it up").
  Deliberately a separate page from `/anomalies`, not folded into it:
  `/anomalies` is the fleet-wide alarm log (what happened, when);
  `/spc` is a statistical lens on one device+metric at a time (is this
  behaving like a stable process, how much headroom is left). `/spc`
  links to `/anomalies` for the full detail table rather than
  duplicating it.
  No schema change — reuses `aqua_telemetry_hourly` (for the control
  chart; same `col = m if m in hist.columns else f"{m}_avg"` fallback
  `history_section()` on the main page already uses, so it works
  whether `load_history()` picked the raw or hourly table),
  `aqua_anomalies` (grouped by `ts.dt.hour` for the Pareto chart), and
  `aqua_thresholds` (as USL/LSL for Cpk — same table `/admin` already
  writes, read the same way `load_thresholds()` already does for the
  main page's threshold overlay).
  Control limits (CL/UCL/LCL) and Cpk are computed from whatever window
  the existing 24h/7d/30d range toggle currently shows, not a
  separately-pinned "baseline" period — flagged honestly in a caption
  under the chart, not silently overstated, matching the same caveat
  already written onto the Power BI mockup's chart.
  Pareto chart: bars show each hour's % of that metric's total anomaly
  count (not raw count, which would need a second y-axis) with the raw
  count folded into each category's own label instead — same
  single-axis design already used for the Power BI mockup, carried into
  this real implementation for the same reason (a second y-scale reads
  worse and isn't needed here).
  Nav order: 首頁 → 異常警戒 → **SPC製程管制** → AI預測 → AI問答 →
  後台設定 (user's own choice, between 異常警戒 and AI預測).
* **2026-12-10 (later) — Two rounds of real-phone-screenshot fixes on
  `/spc`.** The page above rendered fine in this session's own checks but
  broke in three concrete ways on an actual phone, caught only because
  the user tested it there and sent screenshots each time.
  Round 1 (3 screenshots, right after the page shipped):
  1. **Nav label too long.** `SPC製程管制` (5 chars) squeezed the mobile
     footer tab bar next to 4-char siblings. Offered 3 shorter options;
     user picked **`SPC管制`**.
  2. **Control chart x-axis labels overlapping.** Fixed by reusing the
     exact same tick-thinning `tick_formatter` the main page's own
     `history_section()` already uses (show a label only at clean
     interval boundaries), instead of relying on `hideOverlap` alone,
     which wasn't enough at phone width.
  3. **Pareto chart unreadable** — 24 hour-of-day categories plus a
     cumulative-% label on every point, all colliding. Fixed by capping
     to the top 8 hours + a folded "其他" bucket, and only labelling the
     cumulative line at its 80%-crossing point and its final point (plus
     an 80% reference `markLine`), not every point.
  Round 2 (2 more screenshots, after Round 1 shipped): the legend was
  still colliding with chart content on both charts — root cause was the
  legend's default (unset) position rendering near the bottom of a short
  (`h-64`) chart instead of a clearly separated top position. Fixed by
  explicitly pinning `"legend": {"top": 0}` on both charts, widening the
  grid's top/bottom margins, moving the control chart's `markLine` labels
  from `insideEndTop` to `insideStartTop` (the right-side position was
  colliding with the chart's own most-recent/right-edge breach markers),
  shrinking the breach-marker `symbolSize` from 10 to 7, and growing both
  charts from `h-64` to `h-72` to fit the larger margins without
  squeezing the plot area. Could not verify either round live in this
  session (no browser/NiceGUI rendering available here) — said so plainly
  both times; the user re-checked on their own phone after each deploy.
* **2026-12-10 (later still) — Fixed a real contradiction the user spotted on
  `/spc`, not just a wording nit.** After the layout fixes (above), the
  user asked "is this design OK, anywhere contradictory?" — a fair
  question, and the answer was yes, on two counts:
  1. **Scope mismatch between the two charts.** The control chart
     honours the page's 24h/7d/30d range toggle; `pareto_section()`
     didn't — it called `load_anomalies(device_id)` with no date filter
     at all (that function's own contract is "most recent up to `limit`
     rows", nothing about a time window), so selecting "7 天" only
     narrowed the chart above it, while the Pareto chart below kept
     showing however far back its 1000-row cap happened to reach. Two
     charts sharing one visible toggle silently disagreeing about what
     window it meant. Fixed: `pareto_section()` now filters by the same
     `hours` the toggle sets, with the row limit raised to 5000 so a
     busy device's 30-day window isn't truncated by `load_anomalies()`'s
     own default cap before the date filter gets applied.
  2. **Two different meanings of "異常" on one page, not distinguished.**
     The control chart's "管制外點數" is a statistical breach of CL/UCL/
     LCL computed from the device's own recent data; the Pareto chart's
     counts are `/admin`'s manually-set threshold breaches
     (`aqua_anomalies`) — a completely different, absolute definition.
     Live example that surfaced this: 0 control-chart breaches alongside
     500 Pareto-chart "anomalies" for the same device/metric/window,
     which reads as contradictory unless that difference is stated. The
     Pareto section's own caption previously even said "管制外讀值次數"
     (borrowing the control chart's own term for a different thing).
     Fixed: reworded to "警戒觸發次數", and added an explicit caption
     under it saying plainly that the two counts use different criteria
     and won't match — not a bug when they don't.
  Also incidentally useful: once Cpk and the Pareto chart were both read
  together on a live device, they told a consistent, correct story —
  low Cpk (warning band narrower than natural variation) and anomalies
  spread evenly across all hours of the day (no single time-of-day
  pattern) both point the same way: the configured threshold is likely
  tighter than this device's real environment, not a recurring
  time-of-day problem. Told to the user as a candidate's instinct worth
  having confirmed, not asserted on sight.
* **2026-12-10 (yet later) — Fixed a real statistical bug on `/spc`: Cpk was
  actually Ppk, and the Pareto chart's "其他" bucket usually won.** Caught
  by an outside technical review the user asked us to evaluate before
  acting on it; both points checked out as genuine, not nitpicking.
  1. **Cpk/Ppk conflation.** `control_chart_section()` used one sigma —
     `series.std(ddof=0)`, the overall/population stdev — for both the
     UCL/LCL control limits and the capability number labelled "Cpk".
     Temperature has a real, slow diurnal drift, and overall sigma
     includes that drift, so the limits came out drift-inflated (wide
     enough that a live device showed 0 out-of-control points) and the
     capability number was, by standard SPC/AIAG definition, actually
     **Ppk** (long-term/overall variation), not Cpk (short-term/within
     variation) — mislabelled, not just imprecise. Fixed by computing
     both sigmas properly: `sigma_within` from the average absolute
     moving range divided by the individuals-chart constant d2=1.128
     (control limits + Cpk use this — blind to slow drift on purpose),
     and `sigma_overall` from the plain sample stdev, `ddof=1` (a new,
     separate Ppk card uses this). A real gap between the two numbers
     (Cpk high, Ppk low) is the textbook-correct signal for "stable
     short-term, drifting long-term" — not a bug, and now visible
     instead of hidden behind one mislabelled number.
  2. **Visual-density risk from fix #1, not in the original review.**
     Switching control limits to the tighter `sigma_within` was expected
     to turn near-zero out-of-control points into a much larger
     fraction on some devices — confirmed once implemented, the "管制外
     點數" KPI now also shows the percentage alongside the count. Full-
     size opaque scatter dots for every one of those points would have
     turned the chart into a solid red smear, so the out-of-control
     marker's `symbolSize` was shrunk (7→5) and given `opacity: 0.55`
     ahead of shipping, rather than waiting for a screenshot to catch it.
  3. **Pareto "其他" bucket dominating.** Grouping anomalies by individual
     hour-of-day (up to 24 categories) spread counts thin enough that
     the folded "其他" tail was typically the single biggest bar —
     defeating a Pareto chart's actual purpose of naming a concentrated
     "vital few". Fixed by grouping into 4-hour blocks (6 categories
     instead of up to 24) — still tells a time-of-day story, but each
     bar now holds enough real counts that there's no long tail left to
     fold away.
  Not independently re-verified against the live device beyond the repo's
  own lint/test suite — no browser/NiceGUI rendering available in this
  session, same limitation as the earlier phone-screenshot rounds above.
* **2026-12-11 — Two more real-phone-screenshot layout fixes on `/spc`,**
  caught right after the Cpk/Ppk change above shipped (same pattern as the
  earlier rounds: looks fine in this session's own checks, breaks on an
  actual phone, caught only because the user tested it there).
  1. **CL/UCL/LCL labels colliding with the data line itself.** The
     previous round moved these inline markLine labels from
     `insideEndTop` to `insideStartTop` to dodge a collision with the
     most-recent (right-edge) readings. That assumed the data mostly
     sat away from the left edge — wrong assumption: a process whose
     readings spend a lot of time near its own control limits (which is
     normal, not a bug) will drift back through the left side of the
     chart too, and a user screenshot showed exactly that — the orange
     line and the "UCL/CL/LCL" text overlapping into unreadable mush
     around 12-05 to 12-07. There is no *fixed* inline position
     (left or right) immune to this, since the data isn't confined to
     either edge. Fixed by removing the inline labels entirely (the
     dashed coloured lines stay) and adding a single `graphic` text
     element in a fixed *screen* position (top-right corner of the
     canvas, not data coordinates) listing all three values together —
     a position that can't ever collide with the data because it isn't
     anchored to it.
  2. **Pareto chart's 4-hour-block x-axis labels overlapping.** The
     4-hour rebinning (above) fixed the "其他"-dominates problem but
     introduced a new one: 6 labels like `00-04時`, unrotated
     (`rotate: 0`) at mobile width, were each roughly as wide as their
     own bar's slot, so adjacent labels ran into each other — visible
     as the illegible row of overlapping text in a user screenshot.
     Fixed by rotating the labels 40° and shrinking to 10px font, with
     the grid's bottom margin widened (55→70) to fit the now-diagonal
     text without clipping it.
  Not independently re-verified live in this session (no browser/NiceGUI
  rendering available here, same limitation as every prior phone-screenshot
  round) — the user will re-check on their own phone after this deploys.
* **2026-12-11 — Real device testing (temperature + humidity, all three
  ranges) on `/spc` surfaced five more issues**, this time via a technical
  review the user ran the live page through and asked us to evaluate first
  rather than just implement. Four were clear, scoped fixes; the fifth
  (control limits too tight to be useful — see below) was flagged but
  deliberately **not** acted on without the user's own call, since every
  fix for it is a real methodology change, not a bug fix.
  1. **Cpk's "良好" badge reads as "no problem" even when Ppk says
     otherwise.** Real example: Cpk 2.52 "良好" right next to Ppk 0.27
     "不足" on the same screen — a viewer who only glances at the colour
     sees green and stops there. Fixed: when Cpk's own badge would be
     green *and* Ppk's badge is red, Cpk's badge is overridden to "僅短期
     穩定" (amber) instead of a plain "良好" — flagging that specific
     contradiction rather than changing the textbook Cpk thresholds
     themselves.
  2. **The chart never showed the spec limits Cpk is actually computed
     against.** CL/UCL/LCL were drawn, but USL/LSL (the `/admin` threshold
     band Cpk/Ppk compare the center line to) weren't on the chart at all
     — no way to see where those numbers in the KPI cards actually came
     from. Fixed: added USL/LSL as green dotted markLines (when the
     device has a threshold configured), visually distinct from the red
     UCL/LCL and grey CL.
  3. **CL/UCL/LCL labels still collided with the data**, differently from
     the layout fix above. That fix moved the labels into one fixed
     corner text block specifically so they couldn't land on the data —
     but that also broke the complaint behind *this* round: the labels no
     longer lined up with their own dashed lines, which is a real
     usability loss on its own, not just cosmetic. Fixed properly this
     time: per-line labels again, each positioned at its own line's right
     end (`position: "end"`), with the chart's right margin widened
     specifically to give them room — so a label still sits next to its
     own line, but the data itself is confined to the grid's interior and
     can never reach into that margin to collide with it.
  4. **Pareto chart's 6 category bars left most of the chart blank.**
     Root cause: bars and the cumulative line shared one 0-100% axis, but
     with only 6 categories a single bar rarely passes ~20%, so most of
     the chart's height above the bars was empty space with nothing but
     the diagonal cumulative line passing through it. Fixed by giving the
     bars their own auto-scaled axis (0 to whatever the data actually
     reaches) and keeping the cumulative line on its own fixed 0-100%
     axis — the textbook two-axis Pareto chart layout. The 80% reference
     line/label moved to the cumulative line's own axis along with it.
     Also fixed a stale caption left over from the earlier hour→4-hour
     rebinning: it still said "依小時分組" after the grouping had already
     changed to 4-hour blocks.
  5. **Out-of-control scatter dots were barely visible** after the
     previous round shrank them (size 7→5, opacity 1→0.55) to avoid a
     "red smear" once sigma_within could flag a large fraction of points
     — overcorrected the other way. Bumped back up to size 7 / opacity
     0.65 as a middle ground; noted in the code that this is a judgment
     call, not a fix guaranteed to read well at every out-of-control
     percentage.
  **Not acted on — needs the user's own call, not a unilateral fix:**
  the review's most significant point was that control limits computed
  from sigma_within are currently so tight (UCL/LCL roughly ±0.6°C)
  relative to this device's real daily swings (which include step changes
  of several degrees, not just a smooth cycle) that 67-79% of points in a
  7-day window land "out of control" — a control chart is supposed to
  flag the rare exception, not the majority of readings, so this currently
  undercuts the chart's own point. Every real fix (computing limits from
  a fixed calibration/baseline period instead of whatever range is
  currently selected; detrending the diurnal cycle before charting;
  switching to EWMA/CUSUM, which are built for drifting processes) is a
  genuine methodology decision with real trade-offs, not a bug with one
  obviously-correct fix — left to the user to decide which direction (if
  any) they want, rather than picking one unasked.
* **2026-12-11 (later) — Decided the out-of-control-% question above: a
  prominent inline warning, not a methodology change.** Asked for a
  recommendation, given the real options were (a) a warning note only,
  (b) a fixed calibration/baseline period, (c) EWMA/CUSUM. Went with (a):
  (b) needs a real answer to "what counts as a stable baseline period"
  for a metric with a genuine daily cycle and occasional step changes —
  not an obvious one, and picking one unilaterally for a portfolio demo
  would overstate confidence in that choice; (c) is a bigger rebuild of
  the chart's own logic and still doesn't resolve the real issue (a
  deterministic daily cycle isn't the kind of drift EWMA/CUSUM are built
  to detect — they're for shifts in an otherwise-stationary process).
  (a) is proportionate to what this page actually is (a demonstration of
  SPC technique on environmental data, already caveated as such), fixes
  the "loses judgement power" complaint honestly without overclaiming a
  method, and is reversible if the user later wants (b) or (c) instead.
  Implemented: when the out-of-control percentage exceeds 20%, an amber
  banner now explains plainly that this usually means the window's own
  real movement (day/night cycle, a step change) exceeds the point-to-
  point noise control limits are based on — i.e. the chart is flagging
  the window's trend, not dozens of independent anomalies — rather than
  leaving a wall of red dots to speak for itself.
  The Pareto grouping question (4-hour blocks vs. over/under-threshold
  type) was left as-is: a flat distribution across time blocks is itself
  a valid, already-logged diagnostic conclusion (no time-of-day pattern,
  points at the threshold being too tight generally), and the only
  alternative grouping the schema supports is a 2-category split that
  wouldn't obviously carry more information — not changed without a
  specific reason to prefer it over the existing reading.
* **2026-12-11 (yet later) — Real-device screenshot showed the new USL/
  LSL lines (above) stretching the control chart's y-axis far wider than
  the data needs.** This device's real numbers: USL 31 / LSL 22, but the
  actual readings (and CL/UCL/LCL) never leave roughly 26-33 — a real
  capability margin, consistent with its Cpk being 2.5. Drawing LSL
  unconditionally forced the axis open all the way down to 22, squashing
  the actual data into the top ~60% of the chart with a big dead zone
  below it — the same kind of wasted-space problem the Pareto dual-axis
  fix solved a few entries up, just reintroduced from a different cause
  this time. Fixed: the axis now only stretches to include a spec limit
  if it's within a modest reach (25% of the data's own span) of the
  existing range; past that, the spec line is left to simply not render
  rather than dragging the whole chart's resolution down with it — which
  is itself informationally correct (a spec limit that far from the
  actual readings isn't a near-term concern) rather than a loss.
* **2026-12-11 (still later) — Pareto chart's cumulative line looked
  wrong against its own first bar, from the dual-axis fix above.** The
  user (again going through a technical review before acting) flagged
  that the cumulative line's first point looked like it read ~5% while
  the first bar read 20.8%, when by construction (verified: cum_data[0]
  is literally pct_data[0], the running sum starts at the first value)
  those two numbers are always equal. Not a calculation bug — the real
  cause is the two y-axes rendering at different scales on the same
  physical chart height: the bar axis auto-scales to the data (so a
  20.8% bar can reach ~83% up the chart on a 0-25%-ish axis), while the
  cumulative axis stays fixed 0-100% (so the same 20.8% value sits at
  only 20.8% up the chart). With both axes' gridlines drawn, a reader
  can easily reference the wrong axis's gridlines for the cumulative
  line and conclude the two numbers disagree. Fixed by hiding the bar
  axis's own gridlines, leaving only the cumulative axis's fixed
  0/20/40/60/80/100% gridlines as the chart's one visual reference grid
  — bars are still read via their own on-bar value labels, which were
  already there regardless.
  Two more points from the same review, evaluated and intentionally left
  for later / not changed:
  - **"The warning banner still makes the page look broken."** Real
    concern, but the actual fix (a fixed calibration/baseline period,
    e.g. "treat the first 3 days of the window as the baseline") is the
    same methodology decision flagged a few entries up, now with a
    concrete proposal from the user — worth doing, but still needs a
    real answer for what a shorter-than-3-days window (e.g. the 24h
    view) falls back to, so left as a follow-up rather than done
    unprompted here.
  - **"Blank space below the charts."** Plausible (the rotated-label
    bottom margins were sized generously in an earlier round, from real
    phone screenshots, and could plausibly have room to spare now), but
    not acted on without a screenshot showing how much is actually left
    — guessing a pixel value here risks re-opening the exact label-
    clipping problem those margins were originally sized to fix.
* **2026-12-11 — `/spc` page's top subtitle still only mentioned Cpk,**
  left over from before Ppk existed on the page at all. Updated to
  "Cpk、Ppk 評估短期與長期表現跟警戒門檻的餘裕" so the one-line summary
  at the top matches what the KPI cards below it actually show.
* **2026-12-12 — HiveMQ Cloud Serverless (incl. Pay-As-You-Go) retires**
  **31 Dec 2026** (HiveMQ's own email, 2026-10-01): the existing broker
  stops working after that date and does not auto-migrate to any
  replacement — a new broker has to be stood up and both the ESP32s and
  the worker repointed at it before then. Not done yet; planned approach
  once a replacement is chosen:
  1. Sign up for the new broker (leaning EMQX Cloud Serverless — closest
     like-for-like replacement, generous free tier, no new infra to run;
     HiveMQ's own free replacement for Serverless needs self-hosting on
     a box with a public TCP/TLS port, which nothing in this stack has —
     Render's Web Services are HTTPS-only).
  2. Check the new broker's TLS chain with `openssl s_client -showcerts`
     before touching anything else — this is exactly the mistake from
     the 2026-11-11 CA-pinning entry above (assumed Amazon, was actually
     ISRG Root X1). If it also chains to ISRG Root X1, `HIVEMQ_ROOT_CA`
     in `src/main.cpp` needs no change; otherwise the new root has to be
     added and both boards reflashed over USB.
  3. If the CA doesn't need to change, no reflash is needed at all —
     `g_mqttHost`/`g_mqttPort`/MQTT user/pass are already runtime-
     configurable via the on-device WiFiManager captive portal (hold
     BOOT 3 s), stored in NVS. Just update both boards through the
     portal.
  4. Update `include/secrets.h` and `worker/.env` (local defaults), and
     the `MQTT_HOST`/`MQTT_USER`/`MQTT_PASS` secrets in both Render
     services' Environment tab (`sync: false` in `render.yaml` — they
     live only in Render's dashboard, not the repo). `MQTT_PORT` stays
     8883 if the new broker also uses the standard port.
  5. Verify: worker logs show telemetry still landing in Supabase, no
     TLS handshake errors on either board's serial monitor, dashboard
     pages keep updating.
* **2026-12-21 — HiveMQ → EMQX Cloud migration, in progress.** New broker
  signed up: EMQX Cloud Serverless, Asia-Pacific region, address
  `vc0161fd.aka.ap-southeast-1.emqxsl.com:8883`. Checked the new broker's
  TLS chain as step 2 above said to — **it does NOT chain to ISRG Root
  X1** (confirmed against the server's actual certificate: subject
  "DigiCert Global Root CA", valid to 2031-11-10, SHA-256 fingerprint
  `43:48:A0:E9:44:4C:78:CB:26:5E:05:8D:5E:89:44:B4:D8:4F:96:62:BD:26:DB:
  25:7F:89:34:A4:43:C7:01:61`), so the CA-pinned path applies. Done so far:
  - `src/main.cpp`: renamed `HIVEMQ_ROOT_CA` → `MQTT_ROOT_CA`, pinned
    cert swapped to DigiCert Global Root CA (§1-8); compile-time
    fallback `MQTT_HOST`/`MQTT_PORT` defaults updated to the new broker.
  - `include/secrets.h.example` and `worker/.env.example`: `MQTT_HOST`
    sample value updated (template/doc only — these aren't the real
    per-machine `secrets.h`/`.env`, which are git-ignored).
  - `worker/ingest.py`, `worker/test_publish.py`: comments/docstrings
    de-HiveMQ'd. No code change needed on the Python side — paho-mqtt's
    `tls_set()` here has no pinned `ca_certs`, so it validates against
    the OS's default CA trust store, which already trusts DigiCert
    Global Root CA.
  Still manual, not done from this session (needs the physical boards
  and the Render/EMQX dashboards). Do in this order:
  - [x] `git pull`, then fill real `MQTT_USER`/`MQTT_PASS` into the local
    `include/secrets.h` (git-ignored — stays on this machine only).
  - [x] Reflash both boards over USB via PlatformIO — a CA change needs a
    rebuild, the WiFiManager portal can't patch that in. Do NOT use
    Erase Flash (it would also wipe each board's device ID and Wi-Fi).
  - [x] **Then, on each board, overwrite the stored MQTT settings through
    the setup portal** (hold BOOT within 3 s of power-up → join
    `AquaGuardian-Setup` → `192.168.4.1` → the 設定 Wi-Fi button — this
    firmware has no separate params page, WiFiManager's default menu is
    just wifi/info/exit/update and the custom MQTT fields sit on the same
    page as the Wi-Fi form). Fill the new MQTT host, port 8883, new
    account, and re-type the password (blank means "keep unchanged",
    which would keep the old HiveMQ one). **Leave the Wi-Fi network and
    Wi-Fi password blank**: with an empty SSID `handleWifiSave()` saves
    only the custom params ("設定已儲存") and the board comes back up on
    the already-saved Wi-Fi; typing a Wi-Fi password without choosing a
    network is treated as a password change for the current network.
    Without this step
    the reflash alone is not enough: `loadMqttConfig()` reads NVS first
    and only falls back to `secrets.h` when nothing was ever saved, and
    both boards had HiveMQ host/user saved through the portal earlier.
    Check each board's Serial Monitor: the `[BOOT] setup done` line shows
    the new host, then `[MQTT] connected`, no
    `X509 Certificate verification failed`, and `publish OK` about every
    120 s.
  - [x] Update `MQTT_HOST`/`MQTT_USER`/`MQTT_PASS` in **both** Render
    services' Environment tabs (`aquaponics-ingest` and
    `aquaponics-dashboard` — the dashboard also publishes pet-skin
    commands over MQTT, see `render.yaml`). Render redeploys each
    automatically on save. **Status 2026-12-22: `aquaponics-ingest` done
    and verified in its log (`connecting to vc0161fd…emqxsl.com:8883`,
    `connected; subscribed to aquaponics/+/+/telemetry`);
    `aquaponics-dashboard` env vars updated too, per the owner (not
    independently verified from here — the proof is the pet-skin buttons
    below).**
  - [ ] Verify: `aquaponics-ingest`'s Render logs keep showing telemetry
    with no TLS errors, Supabase tables keep getting new rows, and the
    dashboard page's values and pet-skin buttons still work. **Status
    2026-12-22: telemetry for both boards is landing in Supabase every 120 s
    via the new broker; the pet-skin buttons have not been re-tested.**
  Independently re-checked before merging (not just trusting the entry
  above): `openssl s_client -showcerts` against the new host shows
  `*.aka.ap-southeast-1.emqxsl.com` ← DigiCert `Encryption Everywhere DV
  TLS CA - G2` ← `DigiCert Global Root G2` ← `DigiCert Global Root CA`;
  `-CAfile` with only the pinned DigiCert Global Root CA verifies it
  (`Verify return code: 0`) while the old ISRG Root X1 pin does not
  (`unable to get local issuer certificate`) — confirming a reflash is
  required. The branch also builds with `pio run`. Two dates to remember:
  the server certificate expires 2027-07-07 (renewed by the provider, no
  board change needed) and the pinned root expires 2031-11-10, when the
  boards will need one more reflash.
* **2026-12-22 — a reflash alone now migrates a board off HiveMQ.** The
  portal step above exists only because `loadMqttConfig()` prefers the
  host/user/password saved in NVS over the `secrets.h` defaults. Rather
  than make every board go through the portal, `loadMqttConfig()` now
  checks the saved host: if it ends in `.hivemq.cloud` it forgets the saved
  host, port, user **and** password together (a stale HiveMQ password must
  not be sent to the new broker) and uses the `secrets.h` values instead.
  So: fill the new `MQTT_HOST/USER/PASS` into the local `include/secrets.h`,
  reflash, done — Wi-Fi, device ID and pet skin are untouched because only
  those four keys are removed. A board whose saved host is already the new
  broker is unaffected, and a board with nothing saved already used
  `secrets.h`. It is deliberately one-time migration code: delete it once
  every board is confirmed on the new broker. Checked by compiling
  (`pio run`) only; not exercised on hardware, since both boards were
  already moved through the portal. To test it, save the old HiveMQ host
  through the portal on a board, reflash, and look for the
  `[CFG] saved MQTT host … is a retired HiveMQ Cloud broker` line in the
  serial monitor. **Gotcha found while building it:** a `secrets.h` line
  written `#define MQTT_HOST = "…"` (with an `=`) does not compile — the
  `=` becomes part of the macro; write `#define MQTT_HOST "…"`.
* **2026-12-22 (later) — HiveMQ → EMQX cutover done, 9 days before the
  deadline.** Timeline (Asia/Taipei): board `esp32-aqua-01` flashed and
  connected to EMQX at 00:56; the `aquaponics-ingest` worker switched at
  01:02; both boards were then delivering through the new broker
  (`esp32-aqua-02` from 01:12). The Supabase tables did not need any
  change — only the broker in the middle moved. The telemetry gap is
  roughly 00:35–01:03 for board 1 and 01:03–01:12 for board 2, and it
  cannot be backfilled (the boards publish with `retain = false` and the
  worker had no subscriber on the new broker yet). What got in the way,
  so the next migration is quicker:
  - **A reflash was not enough** — see the portal step above (and the
    one-time `loadMqttConfig()` workaround that makes it unnecessary for any
    board still carrying a saved `*.hivemq.cloud` host).
  - **The setup portal has no 系統設定 button**; the MQTT fields are on the
    設定 Wi-Fi page (leave the Wi-Fi fields blank). An earlier version of
    this checklist said otherwise and was corrected.
  - **`Upload FAILED` with no COM port in Windows was the USB cable** (a
    bad or charge-only one), not the code. Also: hold nothing on the board while
    the serial monitor opens — opening it resets the board, and a held BOOT
    button at that moment drops it into the ROM download mode (`waiting for
    download`).
  - **Right after the resets a board can take 15–30 s per MQTT attempt
    (`rc=-1` / `rc=-4`) before connecting** — most likely a slow TLS
    handshake over a weak or briefly congested link, not a credential or
    certificate problem (those show up as `rc=4/5` or `X509 …
    verification failed` straight away; the broker itself answered in
    ~2.4 s from a PC). It recovered once left alone; piling on resets
    probably makes it worse (cause inferred, not proven).
  Still open at that point: re-test the dashboard's pet-skin buttons
  against the new broker (the one thing not yet exercised end to end), and
  delete the temporary `*.hivemq.cloud` migration code in
  `loadMqttConfig()` once nothing needs it (done, see the next entry).
  HiveMQ's account expires by itself on 2026-12-31; nothing to clean up
  there.
* **2026-12-22 (end) — removed the temporary HiveMQ migration code.** With
  both boards confirmed on EMQX, the `*.hivemq.cloud` check in
  `loadMqttConfig()` (added a few entries up) is gone, and so is the
  "(例外：…)" note on its 【4-1】 heading. `loadMqttConfig()` is back to the
  plain rule: NVS value if one was saved, else the `secrets.h` default.
  Nothing needs reflashing for this: on a board that is already on EMQX the
  removed block never triggered (its saved host does not end in
  `.hivemq.cloud`), so the boards already running the previous firmware
  behave identically; the change only shows up the next time a board is
  flashed. **Caveat for any board that is not yet migrated** (a spare, or a
  new one that once had a HiveMQ host saved through the portal): without this
  block a reflash alone no longer clears the stale host/user/password, so go
  through the setup portal (設定 Wi-Fi page, leave the Wi-Fi fields blank,
  re-type the MQTT password) — or Erase Flash and set Wi-Fi and device ID
  again. Git history (`a39cfb7`) has the old block if it is ever needed
  again.
  **Reconnect behaviour, for the record** (asked right after the cutover):
  neither a dropped link nor a power cycle can send a board back to HiveMQ.
  A dropped Wi-Fi/MQTT link is retried from the host/user/password already
  in RAM (`tickMqtt()`, every `MQTT_RETRY_MS` = 3 s, after `tickWiFi()`
  brings Wi-Fi back); a reboot re-reads NVS and falls back to the compiled
  `secrets.h` defaults, and both now point at EMQX. What does **not** heal
  itself: changed EMQX credentials (update through the portal or reflash),
  and Wi-Fi down for more than 2 minutes, which opens the setup portal and
  waits for someone. Cheapest real test: unplug a board for ~10 s, plug it
  back in without opening the serial monitor (that resets the board again),
  wait ~3 minutes and look for new rows from that device in Supabase.
* **2026-12-28 — Piggybacked a third auto-stock-picker job onto this
  worker: `worker/e_screener_push.py`** ("E主力法人營收" three-line-
  resonance screener — weekly MACD golden cross + institutional net-buy +
  revenue growth), same reasoning as `worker/stock_alerts.py` (GitHub
  Actions' own `schedule` trigger for this job, `.github/workflows/
  e_screener_push.yml` in that repo, has been commented out by the user in
  favor of this worker being the one real trigger — only its
  `workflow_dispatch` is kept as a manual/free backup, so unlike
  stock_alerts.py there's no second automatic source to race against, and
  no slot-claim dedup was needed).
  - Unlike stock_alerts.py, this feature needs **no database** — it's a
    stateless on-demand scan (yfinance + FinMind + TWSE/TPEx open data),
    so no new Supabase tables.
  - Fires once on weekdays, ~09:20 Asia/Taipei (`_E_SCREENER_TIMES` in
    that file), matching that repo's own disabled cron exactly.
  - Reuses `STOCK_LINE_CHANNEL_ACCESS_TOKEN` (not a new token) — same LINE
    OA as the 5-day-MA alert. Disabled entirely if that's unset.
  - New optional env var: `FINMIND_TOKEN` (added to `aquaponics-ingest` in
    `render.yaml`, read directly by the vendored `data_fetcher.py` via
    `os.getenv`). Without it, FinMind falls back to its free anonymous
    tier (~300 req/hour) and screening may be incomplete on this pool
    size — same tradeoff that repo's own script already documented.
  - Since Render only builds this repo (not auto-stock-picker), the
    screening logic itself (`config.py`, `modules/combo_screener.py`,
    `modules/week_screener.py`, `modules/data_fetcher.py`,
    `modules/market_universe.py`, `modules/indicators.py`) is vendored
    unmodified under `worker/stock_screener/` — see that folder's
    `VENDORED_FROM.md` for the exact source commit and how to re-sync by
    hand if the upstream logic ever changes. `streamlit` was added to
    `worker/requirements.txt` purely for those modules'
    `@st.cache_data` decorator (no real Streamlit server runs here;
    confirmed by import-testing `e_screener_push.py` directly — it only
    prints "No runtime found, using MemoryCacheStorageManager" warnings
    and falls back to an in-memory cache, exactly as expected).
  - Wired into `ingest.py` as a fourth daemon thread (alongside MQTT,
    stock_alerts, and the AI forecast loop), spawned in `main()` right
    after `stock_alerts.run_stock_alert_loop`.
  - Still manual: paste the same `FINMIND_TOKEN` value already used in
    auto-stock-picker's own GitHub Actions secrets into
    `aquaponics-ingest`'s Render Environment tab (`STOCK_LINE_CHANNEL_
    ACCESS_TOKEN` is already set there from the stock_alerts.py rollout,
    nothing new needed for that one).
  Merged via #230. **Status 2026-12-29: `FINMIND_TOKEN` set by the owner,
  then end-to-end verified with a manual run** (Render Shell,
  `aquaponics-ingest` -> `python e_screener_push.py`, bypasses the
  weekday/09:20 time check but not the dedup-free design, so it's safe to
  re-run): scanned the pool, found qualifying tickers, and the formatted
  LINE push arrived correctly on the shared stock-alert OA (七檔，依量能
  由高到低排序). The weekday 09:20 Asia/Taipei schedule itself has not
  been observed firing on its own yet — this only confirms the scan +
  push logic, not the scheduler's own timing.
* **2026-12-31 — Added each ticker's category (類別) to the E-screener LINE
  message, right after its name.** `_build_message()` in
  `worker/e_screener_push.py` now also prints `r["類別"]` — the field
  `combo_screener.py`'s own `analyze_combo()` already computes (category
  + leader label from `config.py`'s `STOCK_CATEGORY`/`STOCK_LEADER`, or
  `"🔥爆量股"` for a today's-volume-surge ticker not in the fixed pool,
  set by `_build_extra_pool()` before the scan runs). No new data fetch
  needed — purely a formatting change. Verified with a local call to
  `_build_message()` against fake rows.
* **2026-12-31 (later) — Mark a "hot sector" in the E-screener LINE
  message with 🟡, since LINE's plain-text broadcast has no font color.**
  The owner asked for yellow text on any line whose stock shares a
  category with another on the same day's list, to flag a sector getting
  multiple hits at once. `_build_message()` now counts each row's base
  category (`STOCK_CATEGORY[ticker]`, ignoring the "龍頭"/"前三大" leader
  suffix so two leader/non-leader stocks in the same sector still count
  as the same category, and ignoring unknown `"-"` categories, which
  aren't a real sector) and prefixes `🟡` on any line whose category
  appears 2+ times. Verified with a local call to `_build_message()`
  against fake rows covering: two same-category stocks (with different
  leader labels), one distinct-category stock, and one unknown-category
  stock — only the first two got marked.
* **2026-12-31 (later still) — Moved the 🟡 hot-sector mark to right
  before the category, not the start of the line.** Was `🟡(1) 2330 台積電
  AI半導體 龍頭`; now `(1) 2330 台積電 🟡AI半導體 龍頭` — the owner wanted
  it reading as "this category" rather than "this whole line."
* **2026-12-31 (end) — Known limitation, deliberately deferred: a
  volume-surge candidate ("🔥爆量股") can't show its real industry
  category too.** The owner asked; investigated and explained, no code
  changed. `"🔥爆量股"` (set by `_build_extra_pool()` in
  `worker/e_screener_push.py`) *replaces* the category field rather than
  supplementing it, because there's no real category to supplement it
  with: `get_volume_surge_candidates()`'s data source
  (`fetch_twse_snapshot()`/`fetch_tpex_snapshot()` in
  `worker/stock_screener/modules/market_universe.py`, vendored from
  auto-stock-picker) is TWSE/TPEx's daily full-market snapshot, which
  only has ticker/name/market/close/pct_change/volume/amount — no
  industry field at all. Showing both would need a new data source (e.g.
  TWSE's open-data company-industry API) wired into `market_universe.py`
  upstream in auto-stock-picker, then re-vendored here — out of scope for
  now; the owner has been told and is tracking it on that project's own
  side if it's ever picked up.
