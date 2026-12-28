# ============================================================
# combo_screener.py — Page E：週線MACD黃金交叉 + 法人買超 + 營收成長 三線共振
#
# 使用者需求的三個條件：
#   1. DIF值向上突破MACD（週）         → 週K算MACD，DIF上穿訊號線（黃金交叉）
#   2. 近20日券商主力買超大於200張      → 改用三大法人合計買超代替（券商分點
#                                         資料需要FinMind付費sponsor方案，
#                                         三大法人買賣超是免費方案已有的資料，
#                                         概念上同樣代表「大錢是否在買」）
#   3. 近3個月平均營收成長率大於1%      → FinMind月營收資料，算年增率平均
#
# 條件依序檢查、前面沒過直接跳過，盡量少打FinMind API（避免117支股票
# 都打兩次FinMind造成速率限制）。
# ============================================================

import time
import pandas as pd
from config import STOCK_POOL, STOCK_NAMES, STOCK_CATEGORY, STOCK_LEADER
from modules.indicators import calc_macd
from modules.week_screener import _fetch_weekly_price_data
from modules.data_fetcher import fetch_institutional_data, get_revenue_growth


def analyze_combo(
    ticker: str,
    net_institutional_min: float = 200.0,
    revenue_growth_min: float    = 1.0,
    macd_cross_weeks_max: int    = 8,
    include_near_cross: bool     = False,
) -> dict | None:
    """
    Phase 1 硬濾網（全部通過才會回傳結果，任一不符直接排除）：
    1a. 週線 DIF 向上突破 MACD訊號線（黃金交叉），且交叉發生在近
        macd_cross_weeks_max 週內、現在仍維持在訊號線之上（還沒死叉回去）
        —— 或者（include_near_cross=True 時才檢查）——
    1b. 即將交叉：還沒黃金交叉，但柱狀圖（DIF−訊號線）連續2週收斂
        （絕對值縮小、負值往0靠近，使用者說的「綠柱縮短即將轉為紅柱」），
        屬於比1a更早期、還沒confirmed的訊號
    2. 近20個交易日三大法人合計買超 > net_institutional_min 張
    3. 近3個月月營收年增率平均 > revenue_growth_min %

    Phase 2 評分（0~10）：
    - MACD交叉新鮮度   0~4（已確認交叉按新鮮度給分；即將交叉固定給2.0，
                           因為訊號還沒真的成立，分數刻意壓低）
    - 法人買超強度     0~3（超過門檻越多分越高）
    - 營收成長強度     0~3（超過門檻越多分越高）
    """
    try:
        df = _fetch_weekly_price_data(ticker)
        if df.empty or len(df) < 40:
            return None

        df = calc_macd(df)
        dif    = df["MACD"]
        signal = df["MACD_Signal"]
        last   = len(df) - 1

        # 1a. 找近 macd_cross_weeks_max 週內最近一次黃金交叉
        weeks_since_cross = None
        for i in range(0, min(macd_cross_weeks_max, last) + 1):
            idx = last - i
            if idx < 1:
                break
            if pd.isna(dif.iloc[idx - 1]) or pd.isna(signal.iloc[idx - 1]):
                continue
            if dif.iloc[idx - 1] <= signal.iloc[idx - 1] and dif.iloc[idx] > signal.iloc[idx]:
                weeks_since_cross = i
                break

        is_near_cross = False
        if weeks_since_cross is None:
            # 1b. 沒有confirmed的黃金交叉，看是不是「即將交叉」
            if not include_near_cross or last < 2:
                return None
            osc = dif - signal
            if pd.isna(osc.iloc[last]) or pd.isna(osc.iloc[last - 1]) or pd.isna(osc.iloc[last - 2]):
                return None
            # 還沒翻正（尚未交叉）、且連續2週柱狀圖收斂（負值往0靠近）
            if not (osc.iloc[last] < 0 and osc.iloc[last] > osc.iloc[last - 1] > osc.iloc[last - 2]):
                return None
            is_near_cross = True
        else:
            if pd.isna(dif.iloc[last]) or pd.isna(signal.iloc[last]) or dif.iloc[last] <= signal.iloc[last]:
                return None  # 交叉後又死叉回去了，不算數

        close = float(df["Close"].iloc[last])

        # 量能放大倍數（本週量 / 近8週均量，不含本週，跟D頁算法一致）
        # 純粹顯示用、不影響篩選結果；沿用週K資料裡現成的Volume欄位，不額外打API
        vol_this   = float(df["Volume"].iloc[last])
        vol_8w_avg = float(df["Volume"].iloc[max(0, last - 8):last].mean()) if last >= 1 else 0
        vol_ratio  = vol_this / vol_8w_avg if vol_8w_avg > 0 else 0.0

        # 2. 近20個交易日三大法人合計買超（張）
        inst_df = fetch_institutional_data(ticker, days=20)
        if inst_df.empty:
            return None
        net_20d = float(inst_df["diff"].tail(20).sum())
        if net_20d <= net_institutional_min:
            return None

        # 3. 近3個月月營收年增率平均
        rev = get_revenue_growth(ticker, recent_months=3)
        if not rev["has_data"] or rev["avg_growth_pct"] is None or rev["avg_growth_pct"] <= revenue_growth_min:
            return None

        # ── Phase 2 評分 ──
        score = 0.0
        score_detail = {}

        if is_near_cross:
            s_fresh = 2.0  # 訊號還沒真的成立，固定給比滿分低的分數
        else:
            s_fresh = max(0.0, 4.0 * (1 - weeks_since_cross / max(macd_cross_weeks_max, 1)))
        score += s_fresh
        score_detail["MACD新鮮度"] = round(s_fresh, 1)

        s_inst = min(3.0, max(0.0, (net_20d - net_institutional_min) / max(net_institutional_min, 1) * 3.0))
        score += s_inst
        score_detail["法人買超"] = round(s_inst, 1)

        s_rev = min(3.0, max(0.0, (rev["avg_growth_pct"] - revenue_growth_min) / max(revenue_growth_min, 0.1) * 3.0))
        score += s_rev
        score_detail["營收成長"] = round(s_rev, 1)

        if score >= 7.0:
            traffic, traffic_label = "🟢", "三線齊揚"
        elif score >= 4.0:
            traffic, traffic_label = "🟡", "條件達標"
        else:
            traffic, traffic_label = "🔵", "剛好達標"
        if is_near_cross and traffic == "🟢":
            # MACD還沒真的交叉，即使法人/營收夠強也不給最高燈號，避免誤判成已確認的強訊號
            traffic, traffic_label = "🟡", "即將轉強（MACD尚未交叉）"

        ticker_code = ticker.replace(".TWO", "").replace(".TW", "")
        name   = STOCK_NAMES.get(ticker, ticker_code)
        cat    = STOCK_CATEGORY.get(ticker, "-")
        leader = STOCK_LEADER.get(ticker, "")
        cat_label = cat + (" " + leader if leader else "")

        return {
            "ticker":             ticker,
            "display":            ticker_code + " " + name,
            "name":               name,
            "類別":               cat_label,
            "close":              round(close, 2),
            "weeks_since_cross":  weeks_since_cross,
            "is_near_cross":      is_near_cross,
            "cross_label":        ("⏳即將交叉" if is_near_cross else
                                    (f"{weeks_since_cross}週前" if weeks_since_cross > 0 else "本週剛交叉")),
            "net_20d":            round(net_20d, 0),
            "vol_ratio":          round(vol_ratio, 2),
            "revenue_growth_pct": rev["avg_growth_pct"],
            "monthly_growth":     rev["monthly_growth"],
            "traffic":            traffic,
            "traffic_label":      traffic_label,
            "total_score":        round(score, 1),
            "score_detail":       score_detail,
        }

    except Exception:
        return None


def _enrich_today_avg_price(df: pd.DataFrame) -> pd.DataFrame:
    """幫結果補上「今日現價 vs 當日均價」的標示欄位，純粹用於表格顯示，
    不影響篩選/評分。當日均價 = 當日成交值 ÷ 當日成交量（TWSE/TPEx官方
    快照，跟動態股票池同一個資料來源 modules.market_universe），現價
    沿用週K最後一根的收盤（本週尚未收完時，yfinance週K最後一根即為
    即時價，等同今日現價）。快照抓不到或抓失敗時，該檔位 avg_price_today
    會是 NaN、above_avg_price 預設 False，不影響其餘欄位。"""
    try:
        from modules.market_universe import fetch_market_snapshot
        snap = fetch_market_snapshot()
    except Exception:
        snap = pd.DataFrame()

    avg_map = {}
    if not snap.empty:
        for _, r in snap.iterrows():
            vol = r.get("volume") or 0
            amt = r.get("amount") or 0
            if vol > 0:
                avg_map[r["ticker"]] = amt / vol

    df["avg_price_today"] = df["ticker"].map(avg_map)
    df["above_avg_price"] = df.apply(
        lambda r: bool(pd.notna(r["avg_price_today"]) and r["close"] > r["avg_price_today"]),
        axis=1,
    )
    return df


def run_combo_screener(
    progress_callback=None,
    net_institutional_min: float = 200.0,
    revenue_growth_min: float    = 1.0,
    macd_cross_weeks_max: int    = 8,
    top_n: int                   = 15,
    extra_pool: list | None      = None,
    include_near_cross: bool     = False,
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
            time.sleep(0.3)  # 節流：避免瞬間對 yfinance/FinMind 發出大量請求被限流
        r = analyze_combo(
            ticker,
            net_institutional_min=net_institutional_min,
            revenue_growth_min=revenue_growth_min,
            macd_cross_weeks_max=macd_cross_weeks_max,
            include_near_cross=include_near_cross,
        )
        if r:
            results.append(r)
    if not results:
        return pd.DataFrame()
    df = pd.DataFrame(results)
    df = df.sort_values("total_score", ascending=False).head(top_n).reset_index(drop=True)
    df = _enrich_today_avg_price(df)
    return df
