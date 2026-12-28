# ============================================================
# indicators.py — 技術指標運算模組
# 計算 MA / MACD / KD / BIAS / 底部型態
# ============================================================

import pandas as pd
import numpy as np
from config import MA_PERIODS, MACD_FAST, MACD_SLOW, MACD_SIGNAL, KD_PERIOD, KD_SMOOTH, RSI_PERIOD
from config import BOTTOM_DROP_MIN, BOTTOM_RECOVERY_MIN


def calc_moving_averages(df: pd.DataFrame) -> pd.DataFrame:
    for period in MA_PERIODS:
        df[f"MA{period}"] = df["Close"].rolling(window=period).mean()
    return df


def calc_macd(df: pd.DataFrame) -> pd.DataFrame:
    ema_fast = df["Close"].ewm(span=MACD_FAST, adjust=False).mean()
    ema_slow = df["Close"].ewm(span=MACD_SLOW, adjust=False).mean()
    df["MACD"] = ema_fast - ema_slow
    df["MACD_Signal"] = df["MACD"].ewm(span=MACD_SIGNAL, adjust=False).mean()
    df["MACD_Hist"] = df["MACD"] - df["MACD_Signal"]
    return df


def calc_kd(df: pd.DataFrame) -> pd.DataFrame:
    low_n  = df["Low"].rolling(window=KD_PERIOD).min()
    high_n = df["High"].rolling(window=KD_PERIOD).max()
    denom  = (high_n - low_n).replace(0, np.nan)
    rsv    = (df["Close"] - low_n) / denom * 100

    k_values, d_values = [], []
    k_prev, d_prev = 50.0, 50.0
    for rsv_val in rsv:
        if pd.isna(rsv_val):
            k_values.append(np.nan)
            d_values.append(np.nan)
        else:
            k = k_prev * (1 - 1 / KD_SMOOTH) + rsv_val * (1 / KD_SMOOTH)
            d = d_prev * (1 - 1 / KD_SMOOTH) + k * (1 / KD_SMOOTH)
            k_values.append(k)
            d_values.append(d)
            k_prev, d_prev = k, d

    df["K"] = k_values
    df["D"] = d_values
    return df


def calc_rsi(df: pd.DataFrame, period: int = RSI_PERIOD) -> pd.DataFrame:
    """RSI（相對強弱指標），用 Wilder's smoothing（跟 MACD 的 ewm 手法一致）。"""
    delta = df["Close"].diff()
    gain  = delta.clip(lower=0)
    loss  = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    df["RSI"] = 100 - (100 / (1 + rs))
    df.loc[avg_loss == 0, "RSI"] = 100
    return df


def calc_bias(df: pd.DataFrame) -> pd.DataFrame:
    if "MA20" not in df.columns:
        df = calc_moving_averages(df)
    df["BIAS_20"] = (df["Close"] - df["MA20"]) / df["MA20"] * 100
    return df


def calc_volume_ma(df: pd.DataFrame) -> pd.DataFrame:
    df["Volume_MA5"]  = df["Volume"].rolling(window=5).mean()
    df["Volume_MA20"] = df["Volume"].rolling(window=20).mean()
    df["Volume_MA60"] = df["Volume"].rolling(window=60).mean()
    return df


def calc_bottom_pattern(df: pd.DataFrame) -> pd.DataFrame:
    """
    底部型態偵測：
    1. 近60日有明顯底部（跌幅 >= 12%）
    2. 從低點回升 >= 8%（且 < 50%，剛起漲）
    3. KD 黃金交叉（近10日，K < 50）
    4. MACD 柱狀圖由負轉正（近15日）
    5. MA5 剛上穿 MA20（近10日）
    """
    df["bottom_score"] = 0.0
    df["is_bottom"]    = False

    if len(df) < 65:
        return df

    last = len(df) - 1
    window_60 = df.iloc[max(0, last - 60): last + 1]
    high_60 = window_60["High"].max()
    low_60  = window_60["Low"].min()
    close   = df["Close"].iloc[last]

    if high_60 <= 0:
        return df

    drop_ratio = (high_60 - low_60) / high_60
    recovery   = (close - low_60) / low_60 if low_60 > 0 else 0

    score = 0.0
    if drop_ratio >= BOTTOM_DROP_MIN:
        score += 1.0
    if recovery >= BOTTOM_RECOVERY_MIN and recovery < 0.5:
        score += 1.0

    # KD 黃金交叉（近10日，K < 50）
    kd_cross = False
    for i in range(max(1, last - 9), last + 1):
        k_cur = df["K"].iloc[i]
        d_cur = df["D"].iloc[i]
        k_prv = df["K"].iloc[i - 1]
        d_prv = df["D"].iloc[i - 1]
        if (not pd.isna(k_cur) and not pd.isna(d_cur)
                and k_prv <= d_prv and k_cur > d_cur and k_cur < 50):
            kd_cross = True
            break
    if kd_cross:
        score += 2.0

    # MACD 柱狀圖由負轉正（近15日）
    macd_turn = False
    hist = df["MACD_Hist"].iloc[max(0, last - 14): last + 1].dropna()
    if len(hist) >= 2:
        if (hist.iloc[:-1] < 0).any() and hist.iloc[-1] > 0:
            macd_turn = True
    if macd_turn:
        score += 2.0

    # MA5 剛上穿 MA20（近10日）
    ma5_cross_ma20 = False
    for i in range(max(1, last - 9), last + 1):
        m5c  = df["MA5"].iloc[i]
        m20c = df["MA20"].iloc[i]
        m5p  = df["MA5"].iloc[i - 1]
        m20p = df["MA20"].iloc[i - 1]
        if (not pd.isna(m5c) and not pd.isna(m20c)
                and m5p <= m20p and m5c > m20c):
            ma5_cross_ma20 = True
            break
    if ma5_cross_ma20:
        score += 1.0

    df.at[df.index[last], "bottom_score"] = score
    df.at[df.index[last], "is_bottom"]    = (score >= 3.0)
    return df


def calc_all_indicators(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or len(df) < 65:
        return df
    df = calc_moving_averages(df)
    df = calc_macd(df)
    df = calc_kd(df)
    df = calc_rsi(df)
    df = calc_bias(df)
    df = calc_volume_ma(df)
    df = calc_bottom_pattern(df)
    return df


def get_latest_values(df: pd.DataFrame) -> dict:
    if df.empty:
        return {}
    latest = df.iloc[-1]

    vol_ma5  = df["Volume_MA5"].iloc[-1]  if "Volume_MA5"  in df.columns else None
    vol_ma60 = df["Volume_MA60"].iloc[-1] if "Volume_MA60" in df.columns else None

    # MA60 斜率：最新 vs 10個交易日前，判斷長期趨勢方向
    ma60_now = df["MA60"].iloc[-1]  if "MA60" in df.columns else None
    ma60_10d = df["MA60"].iloc[-11] if ("MA60" in df.columns and len(df) > 11) else None
    if ma60_now is not None and ma60_10d is not None and float(ma60_10d) > 0:
        ma60_rising = float(ma60_now) > float(ma60_10d)
    else:
        ma60_rising = True  # 資料不足時不排除

    return {
        "close":        latest.get("Close"),
        "volume":       latest.get("Volume"),
        "volume_ma5":   vol_ma5,
        "volume_ma20":  latest.get("Volume_MA20"),
        "volume_ma60":  vol_ma60,
        "ma5":          latest.get("MA5"),
        "ma10":         latest.get("MA10"),
        "ma20":         latest.get("MA20"),
        "ma60":         latest.get("MA60"),
        "ma60_rising":  ma60_rising,
        "macd":         latest.get("MACD"),
        "macd_signal":  latest.get("MACD_Signal"),
        "macd_hist":    latest.get("MACD_Hist"),
        "k":            latest.get("K"),
        "d":            latest.get("D"),
        "rsi":          latest.get("RSI"),
        "bias_20":      latest.get("BIAS_20"),
        "high_60d":     df["High"].tail(60).max(),
        "low_60d":      df["Low"].tail(60).min(),
        "bottom_score": latest.get("bottom_score", 0),
        "is_bottom":    latest.get("is_bottom", False),
    }


def calc_vol_direction(
    df: pd.DataFrame,
    lookback: int   = 10,
    surge_ratio: float = 1.5,
) -> dict:
    """
    分析近期大量日（> surge_ratio × 20日均量）的買賣方向。
    以蠟燭方向作為代理指標：
      - 收紅（close > open）= 買進量
      - 收黑（close < open）= 賣出量

    Returns dict:
      direction : "bull" | "bear" | "neutral" | "no_surge"
      up_days   : 大量日中收紅天數
      down_days : 大量日中收黑天數
      total_surge: 大量日總數
      label     : 人類可讀說明
    """
    try:
        if len(df) < 22:
            return {"direction": "neutral", "up_days": 0, "down_days": 0,
                    "total_surge": 0, "label": "資料不足"}

        recent  = df.tail(lookback).copy()
        vol_ma20 = float(df["Volume"].rolling(20).mean().iloc[-1])
        if vol_ma20 <= 0:
            return {"direction": "neutral", "up_days": 0, "down_days": 0,
                    "total_surge": 0, "label": "均量異常"}

        threshold = vol_ma20 * surge_ratio
        surge_days = recent[recent["Volume"] >= threshold]

        if surge_days.empty:
            return {"direction": "no_surge", "up_days": 0, "down_days": 0,
                    "total_surge": 0, "label": "近期無大量"}

        up   = int((surge_days["Close"] > surge_days["Open"]).sum())
        down = int((surge_days["Close"] < surge_days["Open"]).sum())
        total = len(surge_days)
        up_ratio = up / total if total > 0 else 0.5

        if up_ratio >= 0.6:
            direction = "bull"
            label = f"大量買盤 {up}/{total} 日收紅 🔴"
        elif up_ratio <= 0.4:
            direction = "bear"
            label = f"大量賣壓 {down}/{total} 日收黑 🟢"
        else:
            direction = "neutral"
            label = f"大量方向不明 {up}紅/{down}黑"

        return {
            "direction":   direction,
            "up_days":     up,
            "down_days":   down,
            "total_surge": total,
            "label":       label,
        }
    except Exception:
        return {"direction": "neutral", "up_days": 0, "down_days": 0,
                "total_surge": 0, "label": "計算失敗"}
