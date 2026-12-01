"""Chiến lược Statistical Pair Trading / Spread Z-Score v3 (100% Nhân quả, Zero Look-Ahead, SL cứng).

Học từ Precise Pair Trading Pro (không grid/martingale) kết hợp kiểm soát decoupling:
- Tính hedge ratio beta và tương quan lợi suất trượt trên cửa sổ 60 nến (không rò rỉ tương lai).
- Tự động khóa tín hiệu nếu tương quan trượt < min_corr (tránh bẫy mất đồng liên kết).
- Đánh hồi tụ khi Z-Score vừa cắt qua ±2.0 với SL cứng 1.5*ATR14 và TP 1.3R / mid_target SMA(20).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from strategies import proven_d1_suite as d1_base

PAIR_BASKETS: dict[str, str] = {
    "XAUUSD": "XAGUSD",
    "XAGUSD": "XAUUSD",
    "EURUSD": "GBPUSD",
    "GBPUSD": "EURUSD",
    "AUDJPY": "CADJPY",
    "CADJPY": "AUDJPY",
    "BTCUSD": "ETHUSD",
    "ETHUSD": "BTCUSD",
}


def pair_zscore_signals(
    ohlc_target: pd.DataFrame,
    ohlc_peer: pd.DataFrame | None,
    window: int = 60,
    entry_z: float = 2.0,
    min_corr: float = 0.65,
) -> pd.DataFrame:
    """Sinh tín hiệu Pair Trading hồi tụ Z-Score cho `ohlc_target` đối chiếu với `ohlc_peer`."""
    n = len(ohlc_target)
    if ohlc_peer is None or len(ohlc_peer) < window + 15 or n < window + 15:
        return pd.DataFrame(
            {
                "side": [None] * n,
                "sl": [np.nan] * n,
                "tp": [np.nan] * n,
                "atr14": [np.nan] * n,
                "note": [""] * n,
                "zscore": [np.nan] * n,
                "corr": [np.nan] * n,
                "mid_target": [np.nan] * n,
            },
            index=ohlc_target.index,
        )

    c_tgt = ohlc_target["close"].astype(float)
    peer_close = ohlc_peer["close"].astype(float).reindex(ohlc_target.index, method="ffill", limit=1)

    y = np.log(c_tgt.replace(0.0, np.nan))
    x = np.log(peer_close.replace(0.0, np.nan))

    cov_yx = y.rolling(window).cov(x)
    var_x = x.rolling(window).var()
    beta = (cov_yx / var_x.replace(0.0, np.nan)).clip(lower=0.1, upper=5.0)
    corr = y.diff().rolling(window).corr(x.diff())

    spread = y - beta * x
    sp_mean = spread.rolling(window).mean()
    sp_sd = spread.rolling(window).std(ddof=1).replace(0.0, np.nan)
    z = (spread - sp_mean) / sp_sd

    atr14 = d1_base._atr(ohlc_target, 14)
    mid_target = c_tgt.rolling(20).mean()

    sides: list[str | None] = []
    sls: list[float] = []
    tps: list[float] = []
    notes: list[str] = []

    for i in range(n):
        if (
            i < window + 15
            or pd.isna(z.iloc[i])
            or pd.isna(z.iloc[i - 1])
            or pd.isna(corr.iloc[i])
            or pd.isna(atr14.iloc[i])
        ):
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue

        a = float(atr14.iloc[i])
        c_now = float(c_tgt.iloc[i])
        z_now = float(z.iloc[i])
        z_prev = float(z.iloc[i - 1])
        corr_now = float(corr.iloc[i])

        if a <= 0 or c_now <= 0 or corr_now < min_corr:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")
            continue

        if z_now <= -entry_z and z_prev > -entry_z:
            sl = c_now - 1.5 * a
            tp = c_now + 1.3 * (c_now - sl)
            sides.append("BUY"); sls.append(sl); tps.append(tp)
            notes.append(f"Pair Z-Score BUY: Z={z_now:.2f}<=-{entry_z:.1f}, corr={corr_now:.2f}")
        elif z_now >= entry_z and z_prev < entry_z:
            sl = c_now + 1.5 * a
            tp = c_now - 1.3 * (sl - c_now)
            sides.append("SELL"); sls.append(sl); tps.append(tp)
            notes.append(f"Pair Z-Score SELL: Z={z_now:.2f}>=+{entry_z:.1f}, corr={corr_now:.2f}")
        else:
            sides.append(None); sls.append(np.nan); tps.append(np.nan); notes.append("")

    return pd.DataFrame(
        {
            "side": sides,
            "sl": sls,
            "tp": tps,
            "atr14": atr14.values,
            "note": notes,
            "zscore": z.values,
            "corr": corr.values,
            "mid_target": mid_target.values,
        },
        index=ohlc_target.index,
    )
