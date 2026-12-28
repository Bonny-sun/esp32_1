# ============================================================
# data_fetcher.py
# ============================================================

import os
import time
import yfinance as yf
import pandas as pd
import requests
from datetime import datetime, timedelta
import streamlit as st
from config import STOCK_POOL, STOCK_NAMES, HISTORY_PERIOD, DATA_CACHE_TTL, PRICE_CACHE_TTL

_RATE_LIMIT_RETRIES = 3
_RATE_LIMIT_BACKOFF_SEC = 3  # 第 N 次重試前等待 N * 這個值秒


def _is_rate_limit_error(e: Exception) -> bool:
    msg = str(e)
    return "Too Many Requests" in msg or "Rate limited" in msg or "429" in msg


@st.cache_data(ttl=PRICE_CACHE_TTL, show_spinner=False)
def _fetch_price_data_core(ticker: str) -> pd.DataFrame:
    """實際打 yfinance 抓資料。日K資料一天頂多變一次，成功結果快取久一點
    （PRICE_CACHE_TTL），減少使用者連續切換 A/B/C/D 頁時重複打 API 的次數。
    重試後仍失敗的暫時性錯誤（連線、限流）直接往外拋例外——st.cache_data
    遇到例外不會快取，下次呼叫會立刻重打，不會被卡在舊的失敗結果裡太久。"""
    last_err = None
    for attempt in range(_RATE_LIMIT_RETRIES):
        try:
            stock  = yf.Ticker(ticker)
            end    = datetime.today() + timedelta(days=1)          # 明天，確保含今日
            start  = end - timedelta(days=400)                     # 約1年3個月
            df = stock.history(start=start.strftime("%Y-%m-%d"),
                               end=end.strftime("%Y-%m-%d"),
                               auto_adjust=True)
            if df.empty:
                return pd.DataFrame()
            df.index = pd.to_datetime(df.index).tz_localize(None)
            df = df.dropna(subset=["Close"])
            return df
        except Exception as e:
            last_err = e
            if _is_rate_limit_error(e) and attempt < _RATE_LIMIT_RETRIES - 1:
                time.sleep(_RATE_LIMIT_BACKOFF_SEC * (attempt + 1))
                continue
            raise last_err


def fetch_price_data(ticker: str) -> pd.DataFrame:
    try:
        return _fetch_price_data_core(ticker)
    except Exception as e:
        st.warning(f"⚠️ 無法抓取 {ticker} 價格資料：{e}")
        return pd.DataFrame()


@st.cache_data(ttl=DATA_CACHE_TTL, show_spinner=False)
def fetch_all_price_data() -> dict:
    result = {}
    for ticker in STOCK_POOL:
        df = fetch_price_data(ticker)
        if not df.empty:
            result[ticker] = df
    return result


@st.cache_data(ttl=DATA_CACHE_TTL * 24, show_spinner=False)
def fetch_fundamental(ticker: str) -> dict:
    for attempt in range(_RATE_LIMIT_RETRIES):
        try:
            stock = yf.Ticker(ticker)
            info = stock.info
            return {
                "eps":        info.get("trailingEps"),
                "pe":         info.get("trailingPE"),
                "eps_growth": info.get("earningsGrowth"),
                "market_cap": info.get("marketCap"),
            }
        except Exception as e:
            if _is_rate_limit_error(e) and attempt < _RATE_LIMIT_RETRIES - 1:
                time.sleep(_RATE_LIMIT_BACKOFF_SEC * (attempt + 1))
                continue
            break
    return {"eps": None, "pe": None, "eps_growth": None, "market_cap": None}


def _get_finmind_token() -> str | None:
    token = os.getenv("FINMIND_TOKEN")
    if not token:
        try:
            token = st.secrets.get("FINMIND_TOKEN")
        except Exception:
            pass
    return token


def _finmind_params(dataset: str, stock_id: str, start_date: str, end_date: str) -> dict:
    """組FinMind API請求參數。法人買賣超／月營收這兩個資料集官方文件列在
    免費方案可用範圍內，沒有token一樣能查（只是匿名額度比較低，約每小時
    300次），所以token拿不到時不直接放棄查詢，改成不帶token打過去——
    之前的寫法是沒token就直接回傳空結果，完全不會真的打API，等於只要
    沒設定Token（例如GitHub Actions沒另外設FINMIND_TOKEN這個secret），
    法人買超跟營收成長這兩個條件永遠查不到資料、永遠被當成「沒有符合」，
    跟「有查但真的不符合門檻」混在一起分不出來。"""
    params = {
        "dataset":    dataset,
        "data_id":    stock_id,
        "start_date": start_date,
        "end_date":   end_date,
    }
    token = _get_finmind_token()
    if token:
        params["token"] = token
    return params


@st.cache_data(ttl=DATA_CACHE_TTL, show_spinner=False)
def fetch_institutional_data(ticker: str, days: int = 10) -> pd.DataFrame:
    """
    從 FinMind 抓取三大法人買賣超資料
    - 優先取「合計」或「三大法人」列
    - 若無合計列，則將自營商+投信+外資加總
    """
    stock_id   = ticker.replace(".TWO", "").replace(".TW", "")
    start_date = (datetime.now() - timedelta(days=days + 15)).strftime("%Y-%m-%d")
    end_date   = datetime.now().strftime("%Y-%m-%d")

    try:
        resp = requests.get(
            "https://api.finmindtrade.com/api/v4/data",
            params=_finmind_params("TaiwanStockInstitutionalInvestorsBuySell", stock_id, start_date, end_date),
            timeout=10,
        )
        data = resp.json()

        if data.get("status") != 200 or not data.get("data"):
            return pd.DataFrame()

        df = pd.DataFrame(data["data"])

        # 確保 buy/sell 為數值。FinMind原始資料是「股」為單位，台股慣例買賣超
        # 都用「張」（1張=1000股）顯示，這裡統一換算成張，後面算出來的diff/
        # net_5d/net_20d等才是正確量級（換算前，像聯電這種股本的買超20日
        # 合計會顯示成上億「張」，明顯是單位錯誤）。
        df["buy"]  = pd.to_numeric(df.get("buy",  0), errors="coerce").fillna(0) / 1000
        df["sell"] = pd.to_numeric(df.get("sell", 0), errors="coerce").fillna(0) / 1000
        df["date"] = pd.to_datetime(df["date"])

        # 優先找「合計」或「三大法人」
        total_names = ["合計", "三大法人", "Total"]
        df_total = df[df["name"].isin(total_names)]

        if df_total.empty:
            # 排除已有合計列的 name，將剩餘所有法人加總
            df_total = (
                df.groupby("date")[["buy", "sell"]]
                .sum()
                .reset_index()
            )
        else:
            df_total = df_total.groupby("date")[["buy", "sell"]].sum().reset_index()

        df_total = df_total.sort_values("date").tail(days)
        df_total["diff"] = df_total["buy"] - df_total["sell"]
        return df_total[["date", "buy", "sell", "diff"]].reset_index(drop=True)

    except Exception:
        return pd.DataFrame()


def get_chip_signal(ticker: str) -> dict:
    """
    籌碼面訊號：
    - recent_5d_net > 0：近5日法人合計買超
    - recent_1d_net > 0：最近1日買超
    """
    df = fetch_institutional_data(ticker, days=10)
    if df.empty:
        return {
            "has_data":      False,
            "recent_5d_net": None,
            "recent_1d_net": None,
            "chip_score":    0,
        }

    recent_5d_net = int(df["diff"].tail(5).sum())
    recent_1d_net = int(df["diff"].iloc[-1]) if len(df) >= 1 else 0

    chip_score = 0.0
    if recent_5d_net > 0:
        chip_score += 0.5
    if recent_1d_net > 0:
        chip_score += 0.5

    return {
        "has_data":      True,
        "recent_5d_net": recent_5d_net,
        "recent_1d_net": recent_1d_net,
        "chip_score":    chip_score,
    }


@st.cache_data(ttl=DATA_CACHE_TTL, show_spinner=False)
def fetch_margin_data(ticker: str, days: int = 60) -> pd.DataFrame:
    """
    從 FinMind 抓取融資餘額資料（TaiwanStockMarginPurchaseShortSale）
    回傳欄位：date, balance（今日融資餘額,張）, diff（較昨日增減,張）,
    limit（融資限額,張）, usage_pct（融資使用率%，餘額/限額）
    """
    stock_id   = ticker.replace(".TWO", "").replace(".TW", "")
    start_date = (datetime.now() - timedelta(days=days + 15)).strftime("%Y-%m-%d")
    end_date   = datetime.now().strftime("%Y-%m-%d")

    try:
        resp = requests.get(
            "https://api.finmindtrade.com/api/v4/data",
            params=_finmind_params("TaiwanStockMarginPurchaseShortSale", stock_id, start_date, end_date),
            timeout=10,
        )
        data = resp.json()

        if data.get("status") != 200 or not data.get("data"):
            return pd.DataFrame()

        df = pd.DataFrame(data["data"])
        df["date"]         = pd.to_datetime(df["date"])
        df["balance"]      = pd.to_numeric(df.get("MarginPurchaseTodayBalance", 0), errors="coerce").fillna(0)
        df["prev_balance"] = pd.to_numeric(df.get("MarginPurchaseYesterdayBalance", 0), errors="coerce").fillna(0)
        df["limit"]        = pd.to_numeric(df.get("MarginPurchaseLimit", 0), errors="coerce").fillna(0)
        df["diff"]         = df["balance"] - df["prev_balance"]
        df["usage_pct"]    = df.apply(
            lambda r: (r["balance"] / r["limit"] * 100) if r["limit"] > 0 else float("nan"), axis=1
        )

        df = df.sort_values("date").tail(days).reset_index(drop=True)
        return df[["date", "balance", "diff", "limit", "usage_pct"]]

    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=DATA_CACHE_TTL, show_spinner=False)
def fetch_monthly_revenue(ticker: str, months: int = 15) -> pd.DataFrame:
    """
    從 FinMind 抓取月營收資料（TaiwanStockMonthRevenue）。
    回傳欄位：revenue_year, revenue_month, revenue（當月營收，元），
    依年月由舊到新排序。months 預設抓15個月，是為了算近3個月的
    年增率時，還能往回抓到去年同月的對照資料。
    """
    stock_id   = ticker.replace(".TWO", "").replace(".TW", "")
    start_date = (datetime.now() - timedelta(days=months * 31 + 31)).strftime("%Y-%m-%d")
    end_date   = datetime.now().strftime("%Y-%m-%d")

    try:
        resp = requests.get(
            "https://api.finmindtrade.com/api/v4/data",
            params=_finmind_params("TaiwanStockMonthRevenue", stock_id, start_date, end_date),
            timeout=10,
        )
        data = resp.json()

        if data.get("status") != 200 or not data.get("data"):
            return pd.DataFrame()

        df = pd.DataFrame(data["data"])
        df["revenue"]       = pd.to_numeric(df.get("revenue", 0), errors="coerce").fillna(0)
        df["revenue_year"]  = pd.to_numeric(df.get("revenue_year", 0), errors="coerce").fillna(0).astype(int)
        df["revenue_month"] = pd.to_numeric(df.get("revenue_month", 0), errors="coerce").fillna(0).astype(int)
        df = df.sort_values(["revenue_year", "revenue_month"]).reset_index(drop=True)
        return df[["revenue_year", "revenue_month", "revenue"]]

    except Exception:
        return pd.DataFrame()


def get_revenue_growth(ticker: str, recent_months: int = 3) -> dict:
    """
    計算近N個月（預設3個月）月營收「年增率」的平均值。
    年增率 = (當月營收 - 去年同月營收) / 去年同月營收 * 100
    回傳 {"has_data": bool, "avg_growth_pct": float|None, "monthly_growth": list}
    任一個月缺去年同月對照資料就跳過該月，全部都缺資料則 has_data=False。
    """
    df = fetch_monthly_revenue(ticker, months=recent_months + 13)
    if df.empty or len(df) < recent_months + 12:
        return {"has_data": False, "avg_growth_pct": None, "monthly_growth": []}

    growth_list = []
    for i in range(1, recent_months + 1):
        cur = df.iloc[-i]
        prev_year = df[
            (df["revenue_year"] == cur["revenue_year"] - 1) &
            (df["revenue_month"] == cur["revenue_month"])
        ]
        if prev_year.empty or prev_year.iloc[0]["revenue"] <= 0:
            continue
        prev_revenue = prev_year.iloc[0]["revenue"]
        growth = (cur["revenue"] - prev_revenue) / prev_revenue * 100
        growth_list.append(round(growth, 1))

    if not growth_list:
        return {"has_data": False, "avg_growth_pct": None, "monthly_growth": []}

    avg_growth = sum(growth_list) / len(growth_list)
    return {"has_data": True, "avg_growth_pct": round(avg_growth, 1), "monthly_growth": growth_list}


def get_margin_streak(ticker: str) -> dict:
    """
    計算融資餘額連續增加或減少天數（比照 get_chip_streak() 的邏輯）。
    streak > 0 = 連續增加 N 日；streak < 0 = 連續減少 N 日
    """
    df = fetch_margin_data(ticker, days=20)
    if df.empty:
        return {
            "has_data":       False,
            "streak":         0,
            "streak_label":   "無資料",
            "latest_balance": None,
            "latest_diff":    None,
            "net_5d":         None,
            "usage_pct":      None,
        }

    diffs = df["diff"].tolist()
    last  = diffs[-1]

    if last == 0:
        streak = 0
    elif last > 0:
        streak = 0
        for d in reversed(diffs):
            if d > 0:
                streak += 1
            else:
                break
    else:
        streak = 0
        for d in reversed(diffs):
            if d < 0:
                streak += 1
            else:
                break
        streak = -streak

    if streak > 0:
        streak_label = f"連增 {streak} 日 📈"
    elif streak < 0:
        streak_label = f"連減 {abs(streak)} 日 📉"
    else:
        streak_label = "增減不明"

    usage_last = df["usage_pct"].iloc[-1]

    return {
        "has_data":       True,
        "streak":         streak,
        "streak_label":   streak_label,
        "latest_balance": int(df["balance"].iloc[-1]),
        "latest_diff":    int(last),
        "net_5d":         int(df["diff"].tail(5).sum()),
        "usage_pct":      float(usage_last) if pd.notna(usage_last) else None,
    }


def get_chip_streak(ticker: str) -> dict:
    """
    計算三大法人連續買超或賣超天數。
    往回數，遇到方向反轉即停止。
    streak > 0 = 連續買超 N 日
    streak < 0 = 連續賣超 N 日
    streak = 0 = 最新一日為 0（無法判斷）
    """
    df = fetch_institutional_data(ticker, days=20)
    if df.empty or len(df) < 1:
        return {
            "has_data":    False,
            "streak":      0,
            "streak_label": "無資料",
            "recent_net":  None,
            "net_5d":      None,
        }

    diffs = df["diff"].tolist()
    last  = diffs[-1]

    if last == 0:
        streak = 0
    elif last > 0:
        streak = sum(1 for d in reversed(diffs) if d > 0)
        # 從最後往前，遇到 ≤0 停止
        streak = 0
        for d in reversed(diffs):
            if d > 0:
                streak += 1
            else:
                break
    else:
        streak = 0
        for d in reversed(diffs):
            if d < 0:
                streak += 1
            else:
                break
        streak = -streak

    if streak > 0:
        streak_label = f"連買 {streak} 日 📈"
    elif streak < 0:
        streak_label = f"連賣 {abs(streak)} 日 📉"
    else:
        streak_label = "方向不明"

    return {
        "has_data":     True,
        "streak":       streak,
        "streak_label": streak_label,
        "recent_net":   int(last),
        "net_5d":       int(df["diff"].tail(5).sum()),
    }
