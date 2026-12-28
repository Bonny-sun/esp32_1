# ============================================================
# week_screener.py -- Page D: Weekly K-line golden cross strategy
# ============================================================

import time
import pandas as pd
import yfinance as yf
import streamlit as st
from datetime import datetime, timedelta
from config import STOCK_POOL, STOCK_NAMES, STOCK_CATEGORY, STOCK_LEADER, PRICE_CACHE_TTL
from modules.indicators import calc_vol_direction
from modules.data_fetcher import _is_rate_limit_error, _RATE_LIMIT_RETRIES, _RATE_LIMIT_BACKOFF_SEC


@st.cache_data(ttl=PRICE_CACHE_TTL, show_spinner=False)
def _fetch_weekly_price_data_core(ticker: str) -> pd.DataFrame:
    """實際打 yfinance 抓週K資料。成功結果快取久一點（PRICE_CACHE_TTL），
    C/D頁（週K波段、站上週20ma、長底噴量突破共用這份資料）連續切換時不用
    重複打API。重試後仍失敗的暫時性錯誤直接往外拋，不會被 st.cache_data
    快取，下次呼叫會立刻重打。"""
    end   = datetime.today() + timedelta(days=7)
    start = end - timedelta(days=900)
    for attempt in range(_RATE_LIMIT_RETRIES):
        try:
            tk = yf.Ticker(ticker)
            df = tk.history(
                start=start.strftime("%Y-%m-%d"),
                end=end.strftime("%Y-%m-%d"),
                interval="1wk",
                auto_adjust=True,
            )
            if df.empty:
                return pd.DataFrame()
            df.index = pd.to_datetime(df.index).tz_localize(None)
            return df.dropna(subset=["Close"])
        except Exception as e:
            if _is_rate_limit_error(e) and attempt < _RATE_LIMIT_RETRIES - 1:
                time.sleep(_RATE_LIMIT_BACKOFF_SEC * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"{ticker} 週K資料重試後仍失敗")


def _fetch_weekly_price_data(ticker: str) -> pd.DataFrame:
    try:
        return _fetch_weekly_price_data_core(ticker)
    except Exception:
        return pd.DataFrame()


def check_market_week() -> dict:
    for ticker, label in [("^TWII", "加權指數"), ("0050.TW", "台灣50")]:
        try:
            end   = datetime.today() + timedelta(days=7)
            start = end - timedelta(days=900)
            df = yf.download(
                ticker,
                start=start.strftime("%Y-%m-%d"),
                end=end.strftime("%Y-%m-%d"),
                interval="1wk", progress=False, auto_adjust=True,
            )
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df = df.dropna(subset=["Close"])
            if len(df) < 100:
                continue
            close   = float(df["Close"].iloc[-1])
            ma20w   = float(df["Close"].rolling(20).mean().iloc[-1])
            ma100w  = float(df["Close"].rolling(100).mean().iloc[-1])
            gap_pct = (ma20w - ma100w) / ma100w * 100
            return {
                "is_healthy":  ma20w > ma100w,
                "index_close": close,
                "ma20w":       round(ma20w, 1),
                "ma100w":      round(ma100w, 1),
                "gap_pct":     round(gap_pct, 1),
                "source":      label,
            }
        except Exception:
            continue
    return {
        "is_healthy": True, "index_close": None,
        "ma20w": None, "ma100w": None, "gap_pct": None, "source": None,
    }


def analyze_week(
    ticker: str,
    min_vol_k: int       = 500,
    gap_max: float       = 25.0,
    cross_weeks_max: int = 52,    # 交叉發生距今最多幾週；None = 不限制
    vol_ratio_min: float = 1.0,
    min_dist_pct: float  = -100.0,
    max_dist_pct: float  = 100.0,
    require_positive_week: bool = False,
) -> dict | None:
    """
    Phase 1 filters:
    1. weekly_20ma > weekly_100ma  (golden cross)
    2. gap_pct <= gap_max          (freshness gate -- smaller = earlier entry)
    3. weekly_20ma positive slope (3-week)
    4. weekly_100ma positive slope (5-week)
    5. dist_20w (close 距週20ma%) 落在 [min_dist_pct, max_dist_pct] 區間內
       （正值=已站上、負值=還在下方逼近中，不再強制要求已經站上）
    6. 3-week avg vol / 20-week avg vol >= vol_ratio_min
    7. estimated daily vol >= min_vol_k lots
    8. weeks_since_cross <= cross_weeks_max (交叉週數上限)
    9. weekly_chg_pct > 0，若 require_positive_week=True（本週不能是下跌）

    Phase 2 scoring (0~10):
    - Freshness  (smaller gap = higher score)  0~3
    - Slope 20w                                0~2
    - Slope 100w                               0~2
    - Volume ratio                             0~3
    """
    try:
        df = _fetch_weekly_price_data(ticker)
        if df.empty or len(df) < 105:
            return None

        close      = float(df["Close"].iloc[-1])
        prev_close = float(df["Close"].iloc[-2])
        weekly_chg_pct = (close - prev_close) / prev_close * 100 if prev_close > 0 else 0.0

        df["MA20w"]  = df["Close"].rolling(20).mean()
        df["MA100w"] = df["Close"].rolling(100).mean()

        ma20w      = float(df["MA20w"].iloc[-1])
        ma100w     = float(df["MA100w"].iloc[-1])
        ma20w_3wk  = float(df["MA20w"].iloc[-4])
        ma100w_5wk = float(df["MA100w"].iloc[-6])

        gap_pct  = (ma20w - ma100w) / ma100w * 100
        dist_20w = (close - ma20w) / ma20w * 100

        vol_3w_avg     = float(df["Volume"].iloc[-3:].mean())
        vol_20w_avg    = float(df["Volume"].iloc[-20:].mean())
        vol_ratio      = vol_3w_avg / vol_20w_avg if vol_20w_avg > 0 else 0
        vol_5w_daily_k = float(df["Volume"].iloc[-5:].sum()) / 25 / 1000

        # Phase 1
        if ma20w <= ma100w:
            return None
        if gap_pct > gap_max:
            return None
        if ma20w <= ma20w_3wk:
            return None
        if ma100w <= ma100w_5wk:
            return None
        if not (min_dist_pct <= dist_20w <= max_dist_pct):
            return None
        if vol_ratio < vol_ratio_min:
            return None
        if vol_5w_daily_k < min_vol_k:
            return None
        if require_positive_week and weekly_chg_pct <= 0:
            return None

        # Estimate weeks since cross
        weeks_since_cross = None
        for i in range(1, min(60, len(df) - 100)):
            past_20  = float(df["MA20w"].iloc[-(i + 1)])
            past_100 = float(df["MA100w"].iloc[-(i + 1)])
            if past_20 <= past_100:
                weeks_since_cross = i
                break
        cross_label = f"約{weeks_since_cross}週前" if weeks_since_cross else "超過60週前"

        # 8. 交叉週數上限：超過設定值或無法確認（>60週）直接排除
        if cross_weeks_max is not None:
            if weeks_since_cross is None or weeks_since_cross > cross_weeks_max:
                return None

        # Phase 2 scoring
        score = 0.0
        score_detail = {}

        # Freshness: smaller gap = higher score
        s_gap = max(0.0, 3.0 * (1.0 - gap_pct / max(gap_max, 1.0)))
        score += s_gap
        score_detail["交叉新鮮度"] = round(s_gap, 1)

        slope_20 = (ma20w - ma20w_3wk) / ma20w_3wk * 100
        s_s20    = min(2.0, slope_20 * 8.0)
        score   += s_s20
        score_detail["週20斜率"] = round(s_s20, 1)

        slope_100 = (ma100w - ma100w_5wk) / ma100w_5wk * 100
        s_s100    = min(2.0, slope_100 * 20.0)
        score    += s_s100
        score_detail["週100斜率"] = round(s_s100, 1)

        # 週K量能：基礎分 + 買賣方向修正
        s_vol = min(3.0, (vol_ratio - 1.0) * 3.0)
        vol_dir = calc_vol_direction(df, lookback=8, surge_ratio=1.5)
        vol_direction = vol_dir.get("direction", "neutral")
        if vol_direction == "bull":
            s_vol = min(3.0, s_vol + 0.5)
        elif vol_direction == "bear":
            s_vol = max(0.0, s_vol - 1.0)
        score += s_vol
        score_detail["量能"] = round(s_vol, 1)

        # Traffic light
        if dist_20w < 0:
            traffic, traffic_label = "🔵", "接近中（尚未站上）"
        elif dist_20w > 30:
            traffic, traffic_label = "🔴", "短線過熱"
        elif vol_ratio >= 1.5 and dist_20w <= 20:
            traffic, traffic_label = "🟢", "量價齊揚"
        else:
            traffic, traffic_label = "🟡", "整理觀察"

        stop_pct = (close - ma20w) / ma20w * 100
        stop_ref = f"{ma20w:.1f} / {stop_pct:+.1f}%"
        bias_100w = (close - ma100w) / ma100w * 100

        ticker_code = ticker.replace(".TWO", "").replace(".TW", "")
        name      = STOCK_NAMES.get(ticker, ticker_code)
        cat       = STOCK_CATEGORY.get(ticker, "-")
        leader    = STOCK_LEADER.get(ticker, "")
        cat_label = cat + (" " + leader if leader else "")

        return {
            "ticker":            ticker,
            "display":           ticker_code + " " + name,
            "name":              name,
            "類別":              cat_label,
            "close":             close,
            "weekly_chg_pct":    round(weekly_chg_pct, 1),
            "ma20w":             round(ma20w, 2),
            "ma100w":            round(ma100w, 2),
            "gap_pct":           round(gap_pct, 1),
            "dist_20w":          round(dist_20w, 1),
            "bias_100w":         round(bias_100w, 1),
            "vol_ratio":         round(vol_ratio, 2),
            "vol_5w_daily_k":    round(vol_5w_daily_k, 0),
            "slope_20":          round(slope_20, 2),
            "slope_100":         round(slope_100, 2),
            "weeks_since_cross": weeks_since_cross,
            "cross_label":       cross_label,
            "stop_ref":          stop_ref,
            "stop_pct":          round(stop_pct, 1),
            "traffic":           traffic,
            "traffic_label":     traffic_label,
            "vol_direction":     vol_direction,
            "vol_dir_label":     vol_dir.get("label", ""),
            "total_score":       round(score, 1),
            "score_detail":      score_detail,
        }

    except Exception:
        return None


def run_week_screener(
    progress_callback=None,
    min_vol_k: int       = 500,
    gap_max: float       = 25.0,
    cross_weeks_max: int = 52,
    vol_ratio_min: float = 1.0,
    min_dist_pct: float  = -100.0,
    max_dist_pct: float  = 100.0,
    require_positive_week: bool = False,
    top_n: int           = 15,
    extra_pool: list     = None,
) -> pd.DataFrame:
    """extra_pool: 額外併入的候選代碼（例如每日爆量候選股），跟 STOCK_POOL 聯集後一起掃描。"""
    pool = list(STOCK_POOL)
    if extra_pool:
        pool += [t for t in extra_pool if t not in pool]

    results = []
    total   = len(pool)
    for i, ticker in enumerate(pool):
        if progress_callback:
            progress_callback(i, total)
        if i > 0:
            time.sleep(0.3)  # 節流：避免瞬間對 yfinance 發出大量請求被 Yahoo 限流
        r = analyze_week(ticker, min_vol_k=min_vol_k, gap_max=gap_max,
                         cross_weeks_max=cross_weeks_max, vol_ratio_min=vol_ratio_min,
                         min_dist_pct=min_dist_pct, max_dist_pct=max_dist_pct,
                         require_positive_week=require_positive_week)
        if r:
            results.append(r)
    if not results:
        return pd.DataFrame()
    df = pd.DataFrame(results)
    df = df.sort_values("total_score", ascending=False).head(top_n).reset_index(drop=True)
    return df
