"""Bộ Chiến lược Đa-Khung & Đa-Họ v2 (100% Nhân quả, Zero Look-Ahead):
Phủ đủ 4 họ chiến lược khác bản chất để cả thị trường có xu hướng lẫn đi ngang đều có cạnh tranh lành mạnh:
1. Trend Following (EMA Pullback, Inside-Bar Breakout, Donchian 55/20, Ichimoku Kumo Cross)
2. Volatility Squeeze Breakout (BB Squeeze + EMA50 Trend Slope)
3. Regime-Filtered Mean Reversion (Wilder ADX < 22 + RSI5 + Bollinger Band Reversion)
4. Session Breakout H4 (Phá biên tích lũy Á sang phiên Âu/Mỹ)
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from strategies import proven_d1_suite as d1_base


def _ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def _atr(ohlc: pd.DataFrame, period: int = 14) -> pd.Series:
    return d1_base._atr(ohlc, period=period)


def _rsi(close: pd.Series, period: int = 5) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def _adx(ohlc: pd.DataFrame, period: int = 14) -> pd.Series:
    """Wilder ADX(14) thuần nhân quả đo độ mạnh xu hướng."""
    hi, lo, prev_c = ohlc["high"], ohlc["low"], ohlc["close"].shift(1)
    up_move = hi - hi.shift(1)
    down_move = lo.shift(1) - lo
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    tr = pd.concat([hi - lo, (hi - prev_c).abs(), (lo - prev_c).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1.0 / period, adjust=False).mean().replace(0.0, np.nan)
    plus_di = 100.0 * pd.Series(plus_dm, index=ohlc.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr
    minus_di = 100.0 * pd.Series(minus_dm, index=ohlc.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=1.0 / period, adjust=False).mean().fillna(25.0)


def bb_squeeze_break_signals(ohlc: pd.DataFrame) -> pd.DataFrame:
    """Họ Volatility Compression Breakout (H4/D1):
    Khi độ rộng BB(20, 2.0) ở nến trước thuộc nhóm 35% hẹp nhất trong 100 nến gần nhất
    và giá đóng cửa phá biên BB thuận dốc EMA(50) -> kỳ vọng mở sóng mới!
    """
    c = ohlc["close"]
    mid = c.rolling(20).mean()
    sd = c.rolling(20).std(ddof=1)
    upper = mid + 2.0 * sd
    lower = mid - 2.0 * sd
    bb_width = ((upper - lower) / mid.replace(0.0, np.nan)).replace([np.inf, -np.inf], np.nan)
    squeeze_thresh = bb_width.rolling(100).quantile(0.35).shift(1)
    ema50 = _ema(c, 50)
    atr14 = _atr(ohlc, 14)

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    for i in range(len(ohlc)):
        if i < 125 or pd.isna(atr14.iloc[i]) or pd.isna(squeeze_thresh.iloc[i]) or pd.isna(upper.iloc[i]):
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        a = float(atr14.iloc[i])
        if a <= 0:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue

        was_squeezed = float(bb_width.iloc[i - 1]) <= float(squeeze_thresh.iloc[i])
        c_now = float(c.iloc[i])
        c_prev = float(c.iloc[i - 1])
        u_now, l_now = float(upper.iloc[i]), float(lower.iloc[i])
        u_prev, l_prev = float(upper.iloc[i - 1]), float(lower.iloc[i - 1])
        e50_now, e50_prev5 = float(ema50.iloc[i]), float(ema50.iloc[i - 5])

        if was_squeezed and e50_now > e50_prev5 and c_now > u_now and c_prev <= u_prev:
            sl = c_now - 1.5 * a
            tp = c_now + 3.0 * (c_now - sl)
            sides.append("BUY"); sls.append(sl); tps.append(tp)
            notes.append(f"BB-Squeeze Breakout BUY: nén {float(bb_width.iloc[i-1]):.4f} phá Upper {u_now:.4f} thuận EMA50")
        elif was_squeezed and e50_now < e50_prev5 and c_now < l_now and c_prev >= l_prev:
            sl = c_now + 1.5 * a
            tp = c_now - 3.0 * (sl - c_now)
            sides.append("SELL"); sls.append(sl); tps.append(tp)
            notes.append(f"BB-Squeeze Breakout SELL: nén {float(bb_width.iloc[i-1]):.4f} phá Lower {l_now:.4f} thuận EMA50")
        else:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame({"side": sides, "sl": sls, "tp": tps, "atr14": atr14.values, "note": notes}, index=ohlc.index)


def adx_rsi_reversion_signals(ohlc: pd.DataFrame) -> pd.DataFrame:
    """Họ Mean-Reversion có bộ lọc chế độ thị trường (ADX < 22 — chuyên trị các cặp FX đi ngang):
    - Điều kiện: ADX(14) < 22 (xác nhận sideway, CẤM bắt đáy khi có bão xu hướng ADX >= 22!)
    - Quá bán: Close <= BB_Lower(20, 2.0) và RSI(5) < 25 -> BUY SL=1.5*ATR14, TP=2.0R
    - Quá mua: Close >= BB_Upper(20, 2.0) và RSI(5) > 75 -> SELL SL=1.5*ATR14, TP=2.0R
    """
    c = ohlc["close"]
    mid = c.rolling(20).mean()
    sd = c.rolling(20).std(ddof=1)
    upper = mid + 2.0 * sd
    lower = mid - 2.0 * sd
    rsi5 = _rsi(c, 5)
    adx14 = _adx(ohlc, 14)
    atr14 = _atr(ohlc, 14)

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    for i in range(len(ohlc)):
        if i < 40 or pd.isna(atr14.iloc[i]) or pd.isna(upper.iloc[i]):
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        a = float(atr14.iloc[i])
        if a <= 0:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue

        adx_val = float(adx14.iloc[i])
        r_val = float(rsi5.iloc[i])
        c_now = float(c.iloc[i])
        u_now, l_now = float(upper.iloc[i]), float(lower.iloc[i])

        if adx_val < 22.0 and c_now <= l_now and r_val < 25.0:
            sl = c_now - 1.5 * a
            tp = c_now + 2.0 * (c_now - sl)
            sides.append("BUY"); sls.append(sl); tps.append(tp)
            notes.append(f"Range Mean-Reversion BUY: ADX={adx_val:.1f}<22, RSI5={r_val:.1f}<25 dưới BB {l_now:.4f}")
        elif adx_val < 22.0 and c_now >= u_now and r_val > 75.0:
            sl = c_now + 1.5 * a
            tp = c_now - 2.0 * (sl - c_now)
            sides.append("SELL"); sls.append(sl); tps.append(tp)
            notes.append(f"Range Mean-Reversion SELL: ADX={adx_val:.1f}<22, RSI5={r_val:.1f}>75 trên BB {u_now:.4f}")
        else:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame({"side": sides, "sl": sls, "tp": tps, "atr14": atr14.values, "note": notes, "mid_target": mid.values}, index=ohlc.index)


def session_break_h4_signals(ohlc: pd.DataFrame) -> pd.DataFrame:
    """Họ Session Breakout trên H4 (chỉ kích hoạt ở cây H4 mở đầu phiên Âu/Mỹ 08:00 hoặc 12:00 UTC):
    - Đo biên tích lũy 2 cây H4 phiên Á trước đó (00:00–08:00 UTC).
    - Nếu biên Á nén gọn (<= 1.6×ATR14) và cây 08:00 hoặc 12:00 UTC phá biên thuận EMA(50) -> vào lệnh!
    """
    c = ohlc["close"]
    ema50 = _ema(c, 50)
    atr14 = _atr(ohlc, 14)

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    idx = pd.to_datetime(ohlc.index, utc=True)
    for i in range(len(ohlc)):
        if i < 60 or pd.isna(atr14.iloc[i]) or pd.isna(ema50.iloc[i]):
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        hr = int(idx[i].hour)
        if hr not in (8, 12):
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        a = float(atr14.iloc[i])
        if a <= 0:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue

        asia_hi = float(ohlc["high"].iloc[i - 2 : i].max())
        asia_lo = float(ohlc["low"].iloc[i - 2 : i].min())
        rng = asia_hi - asia_lo
        if rng <= 0 or rng > 1.6 * a:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue

        c_now = float(c.iloc[i])
        e50 = float(ema50.iloc[i])
        if c_now > asia_hi and c_now > e50:
            sl = max(asia_lo - 0.1 * a, c_now - 1.8 * a)
            tp = c_now + 2.5 * (c_now - sl)
            sides.append("BUY"); sls.append(sl); tps.append(tp)
            notes.append(f"London/NY Session Break H4 BUY: Close phá đỉnh Á {asia_hi:.4f} trên EMA50")
        elif c_now < asia_lo and c_now < e50:
            sl = min(asia_hi + 0.1 * a, c_now + 1.8 * a)
            tp = c_now - 2.5 * (sl - c_now)
            sides.append("SELL"); sls.append(sl); tps.append(tp)
            notes.append(f"London/NY Session Break H4 SELL: Close phá đáy Á {asia_lo:.4f} dưới EMA50")
        else:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame({"side": sides, "sl": sls, "tp": tps, "atr14": atr14.values, "note": notes}, index=ohlc.index)


def kaufman_er(close: pd.Series, period: int = 20) -> pd.Series:
    """Kaufman Efficiency Ratio (ER) thuần nhân quả đo độ mượt của xu hướng (0 = nhiễu, 1 = thẳng)."""
    change = (close - close.shift(period)).abs()
    volatility = close.diff().abs().rolling(period).sum()
    return (change / volatility.replace(0.0, np.nan)).clip(0.0, 1.0).fillna(0.0)


def connors_rsi2_pullback_signals(ohlc: pd.DataFrame) -> pd.DataFrame:
    """Họ Trend-Aligned Mean Reversion (Larry Connors RSI(2) Pullback, 100% nhân quả):
    - Chỉ BUY khi Close > EMA200 (xu hướng lớn tăng) + RSI(2) < 10 + Close < EMA10 (kéo ngược quá bán).
    - Chỉ SELL khi Close < EMA200 (xu hướng lớn giảm) + RSI(2) > 90 + Close > EMA10 (hồi quá mua).
    - Chốt mục tiêu tại đường trung bình ngắn hạn EMA10 (`mid_target`) hoặc 1.2R, SL = 1.5*ATR14.
    """
    c = ohlc["close"]
    ema200 = _ema(c, 200)
    ema10 = _ema(c, 10)
    rsi2 = _rsi(c, 2)
    atr14 = _atr(ohlc, 14)

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    for i in range(len(ohlc)):
        if i < 205 or pd.isna(atr14.iloc[i]) or pd.isna(ema200.iloc[i]) or pd.isna(ema10.iloc[i]):
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        a = float(atr14.iloc[i])
        if a <= 0:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue

        c_now = float(c.iloc[i])
        e200 = float(ema200.iloc[i])
        e10 = float(ema10.iloc[i])
        r2 = float(rsi2.iloc[i])

        if c_now > e200 and r2 < 10.0 and c_now < e10:
            sl = c_now - 1.5 * a
            tp = c_now + 1.2 * (c_now - sl)
            sides.append("BUY"); sls.append(sl); tps.append(tp)
            notes.append(f"Connors RSI2 Pullback BUY: Close>{e200:.4f} (EMA200), RSI2={r2:.1f}<10 dưới EMA10 {e10:.4f}")
        elif c_now < e200 and r2 > 90.0 and c_now > e10:
            sl = c_now + 1.5 * a
            tp = c_now - 1.2 * (sl - c_now)
            sides.append("SELL"); sls.append(sl); tps.append(tp)
            notes.append(f"Connors RSI2 Pullback SELL: Close<{e200:.4f} (EMA200), RSI2={r2:.1f}>90 trên EMA10 {e10:.4f}")
        else:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame(
        {"side": sides, "sl": sls, "tp": tps, "atr14": atr14.values, "note": notes, "mid_target": ema10.values},
        index=ohlc.index,
    )


TREND_BREAKOUT_STRATEGIES = {
    "pa_d1_ema_pullback",
    "pa_d1_inside_close",
    "xau12_donchian_55_20",
    "kt_ichimoku_cross_d1",
    "bb_squeeze_break",
    "session_break_h4",
}

MEAN_REVERSION_STRATEGIES = {
    "adx_rsi_reversion",
    "connors_rsi2_pullback",
    "pair_zscore",
}


def align_h4_signals_with_d1(
    sig_h4: pd.DataFrame,
    ohlc_d1: pd.DataFrame | None,
    strategy_name: str,
) -> pd.DataFrame:
    """Khóa đồng pha H4 thuận xu hướng D1 đã ĐÓNG hoàn toàn (100% Zero Look-Ahead):
    - Chỉ áp dụng cho các chiến lược Trend/Breakout.
    - Nến D1 có timestamp D 00:00 UTC chỉ kết thúc vào D+1 00:00 UTC, nên chỉ khả dụng cho H4 từ D+1 00:00 UTC.
    """
    if strategy_name not in TREND_BREAKOUT_STRATEGIES or ohlc_d1 is None or len(ohlc_d1) < 55 or sig_h4.empty:
        return sig_h4

    c_d1 = ohlc_d1["close"]
    ema50_d1 = _ema(c_d1, 50)
    raw_trend = np.where(c_d1 > ema50_d1, 1, np.where(c_d1 < ema50_d1, -1, 0))
    raw_trend[:55] = 0

    d1_idx = pd.to_datetime(ohlc_d1.index, utc=True) + pd.Timedelta(days=1)
    d1_df = pd.DataFrame({"avail_ts": d1_idx, "d1_trend": raw_trend}).sort_values("avail_ts")

    h4_ts = pd.DataFrame({"h4_ts": pd.to_datetime(sig_h4.index, utc=True)})
    h4_sorted = h4_ts.sort_values("h4_ts")
    merged = pd.merge_asof(h4_sorted, d1_df, left_on="h4_ts", right_on="avail_ts", direction="backward")
    merged.index = h4_sorted.index
    trend_aligned = merged.reindex(h4_ts.index)["d1_trend"].fillna(0).astype(int).values

    out = sig_h4.copy()
    sides = out["side"].values.copy()
    sls = out["sl"].values.copy()
    tps = out["tp"].values.copy()
    notes = out["note"].values.copy()
    for i, s in enumerate(sides):
        t_dir = int(trend_aligned[i])
        if (s == "BUY" and t_dir != 1) or (s == "SELL" and t_dir != -1):
            sides[i] = None
            sls[i] = np.nan
            tps[i] = np.nan
            notes[i] = ""
    out["side"] = sides
    out["sl"] = sls
    out["tp"] = tps
    out["note"] = notes
    return out


def apply_er_regime_filter(
    sig_df: pd.DataFrame,
    ohlc: pd.DataFrame,
    strategy_name: str,
    er_period: int = 20,
    trend_min_er: float = 0.22,
    mr_max_er: float = 0.35,
) -> pd.DataFrame:
    """Bộ lọc chế độ thị trường bằng Kaufman Efficiency Ratio (ER) thuần nhân quả."""
    if sig_df.empty or len(ohlc) < er_period + 5:
        return sig_df

    er = kaufman_er(ohlc["close"], period=er_period).reindex(sig_df.index).fillna(0.0).values
    out = sig_df.copy()
    sides = out["side"].values.copy()
    sls = out["sl"].values.copy()
    tps = out["tp"].values.copy()
    notes = out["note"].values.copy()

    is_trend = strategy_name in TREND_BREAKOUT_STRATEGIES
    is_mr = strategy_name in MEAN_REVERSION_STRATEGIES
    mr_cap = 0.65 if strategy_name == "connors_rsi2_pullback" else mr_max_er

    for i, s in enumerate(sides):
        if s not in ("BUY", "SELL"):
            continue
        er_val = float(er[i])
        drop = (is_trend and er_val < trend_min_er) or (is_mr and er_val > mr_cap)
        if drop:
            sides[i] = None
            sls[i] = np.nan
            tps[i] = np.nan
            notes[i] = ""

    out["side"] = sides
    out["sl"] = sls
    out["tp"] = tps
    out["note"] = notes
    return out


# Hợp nhất toàn bộ Registry Đa-Họ & Đa-Khung (tương thích hoàn toàn với scanner D1 cũ + H4 mới!)
MULTI_TF_SCANNER_REGISTRY = {
    "pa_d1_ema_pullback": d1_base.pa_d1_ema_pullback_signals,
    "pa_d1_inside_close": d1_base.pa_d1_inside_close_signals,
    "xau12_donchian_55_20": d1_base.donchian_55_20_d1_signals,
    "kt_ichimoku_cross_d1": d1_base.kt_ichimoku_cross_d1_signals,
    "bb_squeeze_break": bb_squeeze_break_signals,
    "adx_rsi_reversion": adx_rsi_reversion_signals,
    "session_break_h4": session_break_h4_signals,
    "connors_rsi2_pullback": connors_rsi2_pullback_signals,
}
