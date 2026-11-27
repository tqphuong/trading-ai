"""Bộ chiến lược khung lớn (D1/H4) đã được kiểm chứng sống sót trên Trade Lab (100% nhân quả, không look-ahead).

Chỉ giữ các họ chiến lược vượt qua thực chứng chi phí 8 năm BID/ASK:
1. QM-02: TSMOM Inverse-Vol + Volatility Targeting (XAUUSD · USOIL · BTCUSD, D1 tái cân bằng cuối tháng)
2. PA-D1-EMA: Pullback EMA8/21 trên D1 (duy nhất dương 5/5 thị trường với exit be-2r)
3. PA-D1-INSIDE: Mother + Inside Bar phá biên thuận EMA8/21 trên D1 (dương 4/5 thị trường, XAUUSD 7/8 năm dương)
4. XAU-12 / QM-03: Donchian 55/20 Breakout + ATR Stop trên D1 (XAU Playbook #1: PF 3.39)
5. KT-ICHIMOKU: Tenkan9/Kijun26 giao ngoài mây Kumo trên D1 (không dùng Chikou hồi tố)
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def _atr(ohlc: pd.DataFrame, period: int = 14) -> pd.Series:
    prev_c = ohlc["close"].shift(1)
    tr = pd.concat(
        [
            ohlc["high"] - ohlc["low"],
            (ohlc["high"] - prev_c).abs(),
            (ohlc["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    # Wilder smoothing (hoàn toàn nhân quả)
    return tr.ewm(alpha=1.0 / period, adjust=False).mean()


# ==============================================================================
# 1. QM-02: TSMOM Inverse-Vol + Volatility Targeting (Portfolio Multi-Asset D1)
# ==============================================================================
def qm02_tsmom_invvol(
    prices: pd.DataFrame,
    lookback: int = 120,
    vol_window: int = 60,
    rebalance_monthly: bool = True,
) -> pd.DataFrame:
    """Trả về ma trận trọng số mục tiêu thuần nhân quả (chưa shift — backtest engine tự áp shift(1)).
    Lưu ý chống look-ahead ở mốc cuối tháng: KHÔNG dùng shift(-1) trên index để kiểm tra cuối tháng vì
    khi cắt ngắn dữ liệu tương lai, ngày cuối chuỗi giả lập sẽ bị đổi cờ! Thay vào đó tái cân bằng
    khi sang tháng mới (ngày đầu tiên tháng mới dùng dữ liệu đóng cửa của chính ngày đó — 100% nhân quả!).
    """
    mom = prices / prices.shift(lookback) - 1.0
    vol = prices.pct_change().rolling(vol_window).std(ddof=1)
    raw = (mom > 0.0).astype(float) / vol.replace(0.0, np.nan)
    row_sum = raw.sum(axis=1).replace(0.0, np.nan)
    daily_w = raw.div(row_sum, axis=0).fillna(0.0)

    if not rebalance_monthly:
        return daily_w

    # 100% nhân quả: phát hiện đổi tháng bằng shift(+1), KHÔNG BAO GIỜ dùng shift(-1)!
    idx_naive = prices.index.tz_localize(None) if prices.index.tz is not None else prices.index
    ym = pd.Series(idx_naive.year * 100 + idx_naive.month, index=prices.index)
    is_new_month = ym != ym.shift(1)
    monthly_w = daily_w.where(is_new_month).ffill().fillna(0.0)
    return monthly_w


def apply_vol_target(
    weights: pd.DataFrame,
    prices: pd.DataFrame,
    target_vol: float = 0.12,
    vol_window: int = 30,
    max_leverage: float = 1.0,
    periods_per_year: int = 252,
) -> pd.DataFrame:
    """Tầng 3: Co giãn tỷ trọng danh mục theo biến động thực tế (thuần nhân quả)."""
    rets = prices.pct_change().fillna(0.0)
    port_ret = (weights.shift(1).fillna(0.0) * rets).sum(axis=1)
    realized = port_ret.rolling(vol_window).std(ddof=1) * np.sqrt(periods_per_year)
    scale = (target_vol / realized).clip(lower=0.0, upper=max_leverage).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    return weights.mul(scale, axis=0)


def qm02_tsmom_invvol_voltarget(
    prices: pd.DataFrame,
    lookback: int = 120,
    vol_window: int = 60,
    target_vol: float = 0.12,
    max_leverage: float = 1.0,
    periods_per_year: int = 252,
) -> pd.DataFrame:
    """Bản chuẩn đầy đủ QM-02 + Tầng 3 Volatility Targeting 12%/năm (trần đòn bẩy 1.0×)."""
    base_w = qm02_tsmom_invvol(prices, lookback=lookback, vol_window=vol_window, rebalance_monthly=True)
    return apply_vol_target(
        base_w,
        prices,
        target_vol=target_vol,
        vol_window=min(30, vol_window),
        max_leverage=max_leverage,
        periods_per_year=periods_per_year,
    )


# ==============================================================================
# 2. QM-03 / XAU-12: Donchian 55/20 Breakout (Portfolio & Single-Asset D1)
# ==============================================================================
def donchian_55_20_weights(prices: pd.DataFrame, enter: int = 55, exit_bars: int = 20) -> pd.DataFrame:
    """Kênh Donchian 55/20 thuần nhân quả: biên tính trên các nến TRƯỚC ĐÓ (.shift(1))."""
    hi = prices.rolling(enter).max().shift(1)
    lo = prices.rolling(exit_bars).min().shift(1)
    state = pd.DataFrame(np.nan, index=prices.index, columns=prices.columns)
    state[prices > hi] = 1.0
    state[prices < lo] = 0.0
    on = state.ffill().fillna(0.0)
    k = on.sum(axis=1).replace(0.0, np.nan)
    return on.div(k, axis=0).fillna(0.0)


def donchian_55_20_d1_signals(ohlc: pd.DataFrame, enter: int = 55, exit_bars: int = 20, atr_sl_mult: float = 2.0) -> pd.DataFrame:
    """Phát tín hiệu D1 Donchian 55/20 (XAU-12) kèm SL cứng = 2×ATR14, TP = 3×risk (hoặc exit kênh 20)."""
    hi = ohlc["high"].rolling(enter).max().shift(1)
    lo = ohlc["low"].rolling(enter).min().shift(1)
    atr14 = _atr(ohlc, 14)

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    for i in range(len(ohlc)):
        c = float(ohlc["close"].iloc[i])
        a = float(atr14.iloc[i]) if not pd.isna(atr14.iloc[i]) else np.nan
        h_prev = hi.iloc[i]
        l_prev = lo.iloc[i]
        if i < enter or pd.isna(a) or a <= 0 or pd.isna(h_prev):
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        prev_c = float(ohlc["close"].iloc[i - 1])
        prev_h = hi.iloc[i - 1]
        prev_l = lo.iloc[i - 1]
        if c > h_prev and (pd.isna(prev_h) or prev_c <= prev_h):
            sl = c - atr_sl_mult * a
            tp = c + 3.0 * (c - sl)
            sides.append("BUY"); sls.append(sl); tps.append(tp)
            notes.append(f"XAU-12 Donchian55 breakout BUY: Close {c:.2f} > H55 {h_prev:.2f}, ATR14={a:.2f}")
        elif c < l_prev and (pd.isna(prev_l) or prev_c >= prev_l):
            sl = c + atr_sl_mult * a
            tp = c - 3.0 * (sl - c)
            sides.append("SELL"); sls.append(sl); tps.append(tp)
            notes.append(f"XAU-12 Donchian55 breakout SELL: Close {c:.2f} < L55 {l_prev:.2f}, ATR14={a:.2f}")
        else:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame({"side": sides, "sl": sls, "tp": tps, "atr14": atr14.values, "note": notes}, index=ohlc.index)


# ==============================================================================
# 3. PA-D1-EMA: Pullback EMA21 thuận EMA8/21 (5/5 Thị trường dương trên Trade Lab!)
# ==============================================================================
def pa_d1_ema_pullback_signals(ohlc: pd.DataFrame) -> pd.DataFrame:
    """Quy tắc chính xác của `pa8-ema-pullback` (D1):
    - Long: EMA8 > EMA21, Close[t-1] > EMA21[t-1], Low[t] <= EMA21[t], Close[t] > EMA21[t], Close[t] > Open[t]
    - Short: đối xứng
    - SL: ngoài cực trị nến tín hiệu + 0.15 * ATR14; TP tham chiếu 3R (tối ưu với exit `be-2r` / `day-trail`).
    """
    ema8 = _ema(ohlc["close"], 8)
    ema21 = _ema(ohlc["close"], 21)
    atr14 = _atr(ohlc, 14)

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    for i in range(len(ohlc)):
        if i < 30 or pd.isna(atr14.iloc[i]) or float(atr14.iloc[i]) <= 0:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        o = float(ohlc["open"].iloc[i])
        h = float(ohlc["high"].iloc[i])
        l = float(ohlc["low"].iloc[i])
        c = float(ohlc["close"].iloc[i])
        e8, e21 = float(ema8.iloc[i]), float(ema21.iloc[i])
        c_prev, e21_prev = float(ohlc["close"].iloc[i - 1]), float(ema21.iloc[i - 1])
        a = float(atr14.iloc[i])

        if e8 > e21 and c_prev > e21_prev and l <= e21 and c > e21 and c > o:
            sl = l - 0.15 * a
            risk = c - sl
            if risk > 0:
                sides.append("BUY"); sls.append(sl); tps.append(c + 3.0 * risk)
                notes.append(f"PA-D1 EMA21 Pullback BUY: EMA8({e8:.2f})>EMA21({e21:.2f}), Low chạm EMA21 & đóng tăng")
                continue
        elif e8 < e21 and c_prev < e21_prev and h >= e21 and c < e21 and c < o:
            sl = h + 0.15 * a
            risk = sl - c
            if risk > 0:
                sides.append("SELL"); sls.append(sl); tps.append(c - 3.0 * risk)
                notes.append(f"PA-D1 EMA21 Pullback SELL: EMA8({e8:.2f})<EMA21({e21:.2f}), High chạm EMA21 & đóng giảm")
                continue

        sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame({"side": sides, "sl": sls, "tp": tps, "atr14": atr14.values, "note": notes}, index=ohlc.index)


# ==============================================================================
# 4. PA-D1-INSIDE-CLOSE: Mother + Inside Bar strict -> Close phá biên thuận EMA8/21
# ==============================================================================
def pa_d1_inside_close_signals(ohlc: pd.DataFrame) -> pd.DataFrame:
    """Quy tắc chính xác của `pa8-inside-close` (D1 — dương 4/5 thị trường, XAUUSD 7/8 năm dương, PF 1.81):
    - Nến [i-2] là Mother bar, nến [i-1] nằm strict trong Mother (H[i-1] < H[i-2] và L[i-1] > L[i-2])
    - Nến [i] đóng vượt biên Mother thuận hướng EMA8/EMA21 -> vào Market Open kế tiếp.
    """
    ema8 = _ema(ohlc["close"], 8)
    ema21 = _ema(ohlc["close"], 21)
    atr14 = _atr(ohlc, 14)

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    for i in range(len(ohlc)):
        if i < 30 or pd.isna(atr14.iloc[i]) or float(atr14.iloc[i]) <= 0:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        mh, ml = float(ohlc["high"].iloc[i - 2]), float(ohlc["low"].iloc[i - 2])
        ih, il = float(ohlc["high"].iloc[i - 1]), float(ohlc["low"].iloc[i - 1])
        c = float(ohlc["close"].iloc[i])
        e8, e21, a = float(ema8.iloc[i]), float(ema21.iloc[i]), float(atr14.iloc[i])

        is_inside = (ih < mh) and (il > ml)
        if is_inside and e8 > e21 and c > mh:
            sl = min(ml, float(ohlc["low"].iloc[i])) - 0.10 * a
            risk = c - sl
            if risk > 0:
                sides.append("BUY"); sls.append(sl); tps.append(c + 3.0 * risk)
                notes.append(f"PA-D1 Inside-Close BUY: Close {c:.2f} phá đỉnh Mother {mh:.2f} thuận EMA8/21")
                continue
        elif is_inside and e8 < e21 and c < ml:
            sl = max(mh, float(ohlc["high"].iloc[i])) + 0.10 * a
            risk = sl - c
            if risk > 0:
                sides.append("SELL"); sls.append(sl); tps.append(c - 3.0 * risk)
                notes.append(f"PA-D1 Inside-Close SELL: Close {c:.2f} phá đáy Mother {ml:.2f} thuận EMA8/21")
                continue

        sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame({"side": sides, "sl": sls, "tp": tps, "atr14": atr14.values, "note": notes}, index=ohlc.index)


# ==============================================================================
# 5. KT-ICHIMOKU-CROSS (D1): Tenkan9/Kijun26 giao ngoài mây (KHÔNG dùng Chikou hồi tố)
# ==============================================================================
def kt_ichimoku_cross_d1_signals(ohlc: pd.DataFrame) -> pd.DataFrame:
    """Quy tắc Ichimoku D1 chuẩn nhân quả: Span A/B dịch tiến đúng 26 phiên (shift(+26))."""
    tenkan = (ohlc["high"].rolling(9).max() + ohlc["low"].rolling(9).min()) / 2.0
    kijun = (ohlc["high"].rolling(26).max() + ohlc["low"].rolling(26).min()) / 2.0
    span_a = ((tenkan + kijun) / 2.0).shift(26)
    span_b = ((ohlc["high"].rolling(52).max() + ohlc["low"].rolling(52).min()) / 2.0).shift(26)
    atr14 = _atr(ohlc, 14)

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    for i in range(len(ohlc)):
        if i < 80 or pd.isna(span_b.iloc[i]) or pd.isna(atr14.iloc[i]) or float(atr14.iloc[i]) <= 0:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue
        t_now, k_now = float(tenkan.iloc[i]), float(kijun.iloc[i])
        t_prev, k_prev = float(tenkan.iloc[i - 1]), float(kijun.iloc[i - 1])
        c = float(ohlc["close"].iloc[i])
        kumo_top = max(float(span_a.iloc[i]), float(span_b.iloc[i]))
        kumo_bot = min(float(span_a.iloc[i]), float(span_b.iloc[i]))
        a = float(atr14.iloc[i])

        if t_prev <= k_prev and t_now > k_now and c > kumo_top:
            sl = min(k_now, float(ohlc["low"].iloc[i])) - 0.25 * a
            risk = c - sl
            if risk > 0:
                sides.append("BUY"); sls.append(sl); tps.append(c + 3.0 * risk)
                notes.append(f"Ichimoku D1 Cross BUY: Tenkan({t_now:.2f})>Kijun({k_now:.2f}) trên mây {kumo_top:.2f}")
                continue
        elif t_prev >= k_prev and t_now < k_now and c < kumo_bot:
            sl = max(k_now, float(ohlc["high"].iloc[i])) + 0.25 * a
            risk = sl - c
            if risk > 0:
                sides.append("SELL"); sls.append(sl); tps.append(c - 3.0 * risk)
                notes.append(f"Ichimoku D1 Cross SELL: Tenkan({t_now:.2f})<Kijun({k_now:.2f}) dưới mây {kumo_bot:.2f}")
                continue

        sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame({"side": sides, "sl": sls, "tp": tps, "atr14": atr14.values, "note": notes}, index=ohlc.index)


PROVEN_SCANNER_REGISTRY = {
    "pa_d1_ema_pullback": pa_d1_ema_pullback_signals,
    "pa_d1_inside_close": pa_d1_inside_close_signals,
    "xau12_donchian_55_20": donchian_55_20_d1_signals,
    "kt_ichimoku_cross_d1": kt_ichimoku_cross_d1_signals,
}
