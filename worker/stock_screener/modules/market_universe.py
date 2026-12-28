# ============================================================
# market_universe.py — 動態股票池：每日爆量候選股
#
# 解決 STOCK_POOL 是固定清單、選不到「池子外」股票的問題（例如非主流
# 產業、原本沒被列進去的中小型股，卻在當天爆量噴出）。
#
# 做法（避免用 yfinance 逐檔掃全市場，資源撐不住）：
# 1. TWSE / TPEx 官方 OpenAPI 各打一次，一次拿回「全市場」當日收盤、
#    漲跌、成交量值（不需要 API Key，免費方案就能打）。
# 2. 純本地用 pandas 篩選：用「成交值」排名（避免低價股用股數灌爆
#    排名）、只留「上漲爆量」（排除出貨/利空造成的下跌爆量）、
#    設流動性門檻濾掉太冷門的股票。
# 3. 篩出的候選代碼清單可以直接跟 STOCK_POOL 聯集，交給既有的
#    d20_screener / week_screener / breakout_screener / screener 等
#    模組做細部技術分析，不需要另外改動它們的篩選邏輯。
#
# 注意：這一階段只用「當天」的排行做粗篩，還沒有歷史資料可以算
# 「量能相對自己平均的倍數」，精準度不如細部技術分析；候選名單本來
# 就該被視為「多看一眼」的名單，最終還是要靠後續的 Phase 1/2 濾網
# 把雜訊濾掉。
# ============================================================

import re
import pandas as pd
import requests
import streamlit as st
from config import UNIVERSE_CACHE_TTL, SURGE_TOP_N, SURGE_MIN_AMOUNT, SURGE_MIN_PCT

_TWSE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
_TPEX_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
_HEADERS  = {"User-Agent": "Mozilla/5.0 (compatible; auto-stock-picker/1.0)"}
_TIMEOUT  = 20

# 一般個股代碼為 4 碼、開頭 1~9；00 開頭是 ETF、5 碼以上多為權證/存託憑證等，排除
_STOCK_CODE_RE = re.compile(r"^[1-9]\d{3}$")
# ETF代碼：00開頭，後面2~4碼數字，可能再加1個英文字尾（槓桿/反向/債券/主動式
# ETF常見），涵蓋 0050（4碼）、00878（5碼）、006208（6碼）、00635U／00992A
# （5碼+字尾）；原本只到3碼數字漏掉006208這種6碼格式，2026-11使用者回報修正
_ETF_CODE_RE = re.compile(r"^00\d{2,4}[A-Z]?$")


def _to_float(raw) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw or "").replace(",", "").strip()
    if not s or s in ("--", "-", "X", "N/A"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _parse_change(raw) -> float:
    """TWSE/TPEx 漲跌欄位常帶符號字串（+1.00／-0.50／X0.00），統一轉成 float。"""
    m = re.search(r"-?\d+\.?\d*", str(raw or ""))
    return float(m.group()) if m else 0.0


def _pick(d: dict, *keys, default=None):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return default


@st.cache_data(ttl=UNIVERSE_CACHE_TTL, show_spinner=False)
def fetch_twse_snapshot() -> pd.DataFrame:
    """上市（TWSE）全市場當日快照，一次請求拿回全部個股。"""
    try:
        resp = requests.get(_TWSE_URL, headers=_HEADERS, timeout=_TIMEOUT)
        resp.raise_for_status()
        raw = resp.json()
    except Exception:
        return pd.DataFrame()

    rows = []
    for item in raw:
        code = str(_pick(item, "Code", "code", default="")).strip()
        if not _STOCK_CODE_RE.match(code):
            continue
        close = _to_float(_pick(item, "ClosingPrice"))
        if close <= 0:
            continue
        change = _parse_change(_pick(item, "Change"))
        prev_close = close - change
        pct_change = (change / prev_close * 100) if prev_close > 0 else 0.0
        rows.append({
            "ticker":     f"{code}.TW",
            "name":       str(_pick(item, "Name", "name", default=code)).strip(),
            "market":     "TWSE",
            "close":      close,
            "pct_change": round(pct_change, 2),
            "volume":     _to_float(_pick(item, "TradeVolume")),
            "amount":     _to_float(_pick(item, "TradeValue")),
        })
    return pd.DataFrame(rows)


@st.cache_data(ttl=UNIVERSE_CACHE_TTL, show_spinner=False)
def fetch_tpex_snapshot() -> pd.DataFrame:
    """上櫃（TPEx）全市場當日快照，一次請求拿回全部個股。"""
    try:
        resp = requests.get(_TPEX_URL, headers=_HEADERS, timeout=_TIMEOUT)
        resp.raise_for_status()
        raw = resp.json()
    except Exception:
        return pd.DataFrame()

    rows = []
    for item in raw:
        code = str(_pick(item, "SecuritiesCompanyCode", "Code", "code", default="")).strip()
        if not _STOCK_CODE_RE.match(code):
            continue
        close = _to_float(_pick(item, "Close", "ClosingPrice"))
        if close <= 0:
            continue
        change = _parse_change(_pick(item, "Change"))
        prev_close = close - change
        pct_change = (change / prev_close * 100) if prev_close > 0 else 0.0
        rows.append({
            "ticker":     f"{code}.TWO",
            "name":       str(_pick(item, "CompanyName", "Name", "name", default=code)).strip(),
            "market":     "TPEx",
            "close":      close,
            "pct_change": round(pct_change, 2),
            "volume":     _to_float(_pick(item, "TradingShares", "Volume")),
            "amount":     _to_float(_pick(item, "TransactionAmount", "Amount")),
        })
    return pd.DataFrame(rows)


@st.cache_data(ttl=UNIVERSE_CACHE_TTL, show_spinner=False)
def fetch_market_snapshot() -> pd.DataFrame:
    """合併上市+上櫃全市場當日快照；任一邊抓取失敗不影響另一邊。"""
    dfs = [df for df in (fetch_twse_snapshot(), fetch_tpex_snapshot()) if not df.empty]
    if not dfs:
        return pd.DataFrame()
    return pd.concat(dfs, ignore_index=True)


@st.cache_data(ttl=UNIVERSE_CACHE_TTL, show_spinner=False)
def fetch_twse_etf_snapshot() -> pd.DataFrame:
    """上市ETF當日快照——跟 fetch_twse_snapshot() 打同一個TWSE端點，只是改用
    _ETF_CODE_RE 篩選（原本那支刻意排除00開頭的ETF，見上面註解），純粹為了
    補ETF的中文名稱／現價，不影響既有的個股篩選流程，所以獨立寫一份、
    不去改動 fetch_twse_snapshot() 本身。"""
    try:
        resp = requests.get(_TWSE_URL, headers=_HEADERS, timeout=_TIMEOUT)
        resp.raise_for_status()
        raw = resp.json()
    except Exception:
        return pd.DataFrame()

    rows = []
    for item in raw:
        code = str(_pick(item, "Code", "code", default="")).strip()
        if not _ETF_CODE_RE.match(code):
            continue
        close = _to_float(_pick(item, "ClosingPrice"))
        if close <= 0:
            continue
        rows.append({
            "ticker": f"{code}.TW",
            "name":   str(_pick(item, "Name", "name", default=code)).strip(),
            "close":  close,
        })
    return pd.DataFrame(rows)


@st.cache_data(ttl=UNIVERSE_CACHE_TTL, show_spinner=False)
def fetch_tpex_etf_snapshot() -> pd.DataFrame:
    """上櫃ETF當日快照，邏輯同 fetch_twse_etf_snapshot()。"""
    try:
        resp = requests.get(_TPEX_URL, headers=_HEADERS, timeout=_TIMEOUT)
        resp.raise_for_status()
        raw = resp.json()
    except Exception:
        return pd.DataFrame()

    rows = []
    for item in raw:
        code = str(_pick(item, "SecuritiesCompanyCode", "Code", "code", default="")).strip()
        if not _ETF_CODE_RE.match(code):
            continue
        close = _to_float(_pick(item, "Close", "ClosingPrice"))
        if close <= 0:
            continue
        rows.append({
            "ticker": f"{code}.TWO",
            "name":   str(_pick(item, "CompanyName", "Name", "name", default=code)).strip(),
            "close":  close,
        })
    return pd.DataFrame(rows)


@st.cache_data(ttl=UNIVERSE_CACHE_TTL, show_spinner=False)
def fetch_etf_snapshot() -> pd.DataFrame:
    """合併上市+上櫃ETF當日快照；任一邊抓取失敗不影響另一邊。
    給追蹤清單ETF分頁補中文名稱用（見 pages/6），不用於選股流程。"""
    dfs = [df for df in (fetch_twse_etf_snapshot(), fetch_tpex_etf_snapshot()) if not df.empty]
    if not dfs:
        return pd.DataFrame()
    return pd.concat(dfs, ignore_index=True)


def get_volume_surge_candidates(
    top_n: int = SURGE_TOP_N,
    min_amount: float = SURGE_MIN_AMOUNT,
    min_pct_change: float = SURGE_MIN_PCT,
    exclude_tickers: set | None = None,
) -> pd.DataFrame:
    """
    每日爆量候選名單：
    - 用成交值（金額）排名，避免低價股用股數灌爆排名
    - 只留上漲爆量（pct_change >= min_pct_change），排除出貨/恐慌造成的下跌爆量
    - min_amount 是流動性門檻，濾掉太冷門的股票
    回傳欄位：ticker, name, market, close, pct_change, volume, amount
    """
    df = fetch_market_snapshot()
    if df.empty:
        return df

    exclude_tickers = exclude_tickers or set()
    cand = df[
        (df["amount"] >= min_amount)
        & (df["pct_change"] >= min_pct_change)
        & (~df["ticker"].isin(exclude_tickers))
    ].copy()
    cand = cand.sort_values("amount", ascending=False).head(top_n).reset_index(drop=True)
    return cand


def get_dynamic_pool(top_n: int = SURGE_TOP_N, exclude_tickers: set | None = None) -> list[str]:
    """回傳可直接併入 STOCK_POOL 的候選股代碼清單，給各 screener 使用。"""
    cand = get_volume_surge_candidates(top_n=top_n, exclude_tickers=exclude_tickers)
    return cand["ticker"].tolist() if not cand.empty else []
