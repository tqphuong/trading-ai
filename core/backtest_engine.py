"""Động cơ Backtest trung thực chuẩn Trade Lab: bắt buộc shift(1), phí 1x/2x + swap, Future-Change, Random-Walk & Purged Walk-Forward."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Callable

import numpy as np
import pandas as pd

from . import data_audit, stats_lab


@dataclass
class BacktestResult:
    net_returns: pd.Series
    gross_returns: pd.Series
    held_weights: pd.DataFrame
    turnover: pd.Series
    cost_bps: float
    swap_bps_per_day: float
    periods_per_year: int = stats_lab.DAYS_TRADITIONAL

    def stats(self, trials_m: int = 1) -> pd.Series:
        s = stats_lab.summary_metrics(
            self.net_returns, periods_per_year=self.periods_per_year, trials_m=trials_m
        )
        s["Avg yearly turnover"] = float(self.turnover.mean() * self.periods_per_year)
        return s


def run_portfolio_backtest(
    prices: pd.DataFrame,
    target_weights: pd.DataFrame,
    cost_bps: float = 15.0,
    swap_bps_per_day: float = 0.0,
    periods_per_year: int = stats_lab.DAYS_TRADITIONAL,
) -> BacktestResult:
    """Chạy mô phỏng danh mục trung thực.
    - BẮT BUỘC `target_weights.shift(1)`: tín hiệu nến đóng hôm qua mới ăn lợi suất hôm nay.
    - Trừ chi phí theo turnover (`cost_bps`) và phí qua đêm (`swap_bps_per_day`) trên tổng phơi nhiễm giữ vị thế.
    """
    rets = prices.pct_change().fillna(0.0)
    w = target_weights.reindex(prices.index).fillna(0.0).shift(1).fillna(0.0)
    gross = (w * rets).sum(axis=1)
    turnover = w.diff().abs().sum(axis=1).fillna(w.abs().sum(axis=1))
    carry_cost = w.abs().sum(axis=1) * (swap_bps_per_day / 10_000.0)
    net = gross - turnover * (cost_bps / 10_000.0) - carry_cost
    return BacktestResult(
        net_returns=net.iloc[1:],
        gross_returns=gross.iloc[1:],
        held_weights=w.iloc[1:],
        turnover=turnover.iloc[1:],
        cost_bps=cost_bps,
        swap_bps_per_day=swap_bps_per_day,
        periods_per_year=periods_per_year,
    )


def buy_and_hold_equal(prices: pd.DataFrame, periods_per_year: int = stats_lab.DAYS_TRADITIONAL) -> BacktestResult:
    w = pd.DataFrame(1.0 / prices.shape[1], index=prices.index, columns=prices.columns)
    return run_portfolio_backtest(prices, w, cost_bps=0.0, swap_bps_per_day=0.0, periods_per_year=periods_per_year)


def future_change_test(
    prices: pd.DataFrame,
    weight_fn: Callable[[pd.DataFrame], pd.DataFrame],
    split_idx: int | None = None,
    factor: float = 0.5,
) -> tuple[bool, str]:
    """Cổng Hủy Diệt #1 (Agent 3): Nhân giá tương lai sau ngày D với `factor` (0.5).
    Nếu trọng số từ 0..D-1 thay đổi dù 1e-12 -> phát hiện LỖI NHÌN TRƯỚC TƯƠNG LAI!
    """
    cut = split_idx if split_idx is not None else int(len(prices) * 0.65)
    w1 = weight_fn(prices)
    px_mod = prices.copy()
    px_mod.iloc[cut:] = px_mod.iloc[cut:] * factor
    w2 = weight_fn(px_mod)
    try:
        pd.testing.assert_frame_equal(w1.iloc[:cut], w2.iloc[:cut], check_exact=False, atol=1e-12, rtol=1e-12)
        return True, f"ĐẠT: Trọng số trước mốc {cut} khớp tuyệt đối 100% khi thay đổi giá tương lai {factor}×."
    except AssertionError as exc:
        return False, f"KHÔNG ĐẠT (LOOK-AHEAD LEAK): Trọng số quá khứ bị thay đổi! {exc}"


def random_walk_sanity_test(
    weight_fn: Callable[[pd.DataFrame], pd.DataFrame],
    n_seeds: int = 20,
    days: int = 900,
    cost_bps: float = 15.0,
    max_wins_allowed: int = 14,
) -> dict[str, object]:
    """Cổng Hủy Diệt #2 (Agent 3): Chạy chiến lược trên 20 chuỗi bước ngẫu nhiên.
    Thắng Buy & Hold >= 15/20 lần trên nhiễu ngẫu nhiên là dấu hiệu code ăn gian tương lai!
    """
    wins = 0
    diffs: list[float] = []
    for seed in range(100, 100 + n_seeds):
        px = data_audit.simulate_tcu_prices(days=days, seed=seed)
        strat = run_portfolio_backtest(px, weight_fn(px), cost_bps=cost_bps)
        bh = buy_and_hold_equal(px)
        diff = stats_lab.sharpe(strat.net_returns) - stats_lab.sharpe(bh.net_returns)
        diffs.append(diff)
        wins += int(diff > 0)
    passed = wins <= max_wins_allowed
    return {
        "passed": passed,
        "wins_vs_bh": wins,
        "n_seeds": n_seeds,
        "avg_sharpe_diff": round(float(np.mean(diffs)), 4),
        "verdict": "ĐẠT (hành xử bình thường trên nhiễu)" if passed else f"NGHI LỖI RÒ RỈ ({wins}/{n_seeds} thắng trên nhiễu!)",
    }


def purged_embargo_splits(n: int, k: int = 5, horizon: int = 5, embargo: int = 10):
    """Chia k tập theo thời gian, cắt bỏ vùng chồng lấn nhãn (purge) trước tập test và đệm (embargo) sau tập test."""
    edges = np.linspace(0, n, k + 1, dtype=int)
    for start, end in zip(edges[:-1], edges[1:]):
        test_idx = np.arange(start, end)
        keep_train = np.ones(n, dtype=bool)
        keep_train[max(0, start - horizon) : min(n, end + embargo)] = False
        yield np.where(keep_train)[0], test_idx


def walk_forward_validate(
    prices: pd.DataFrame,
    make_weights: Callable[..., pd.DataFrame],
    grid: dict[str, list],
    train_days: int = 504,
    test_days: int = 126,
    embargo_days: int = 10,
    warmup_days: int | None = None,
    cost_bps: float = 15.0,
    swap_bps_per_day: float = 0.0,
    periods_per_year: int = stats_lab.DAYS_TRADITIONAL,
) -> tuple[pd.Series, list[dict]]:
    """Kiểm định cuốn chiếu Walk-Forward có khoảng đệm embargo: chọn tham số trên train, ghép duy nhất đoạn OOS."""
    keys = list(grid.keys())
    combos = [dict(zip(keys, vals)) for vals in product(*grid.values())]
    # Tự tính warmup đủ dài cho tham số lớn nhất trong grid để tránh NaN đầu mỗi fold OOS
    max_num_param = max(
        (int(v) for vals in grid.values() for v in vals if isinstance(v, (int, float))),
        default=120,
    )
    eff_warmup = warmup_days if warmup_days is not None else max(150, max_num_param + 65)
    oos_chunks: list[pd.Series] = []
    picks: list[dict] = []
    start = 0
    while start + train_days + embargo_days + test_days <= len(prices):
        train_end = start + train_days
        test_start = train_end + embargo_days
        test_end = test_start + test_days

        train_px = prices.iloc[start:train_end]
        warm_start = max(0, test_start - eff_warmup)
        test_slice = prices.iloc[warm_start:test_end]

        best_cfg = max(
            combos,
            key=lambda cfg: stats_lab.sharpe(
                run_portfolio_backtest(
                    train_px,
                    make_weights(train_px, **cfg),
                    cost_bps=cost_bps,
                    swap_bps_per_day=swap_bps_per_day,
                    periods_per_year=periods_per_year,
                ).net_returns,
                periods_per_year=periods_per_year,
            ),
        )
        res = run_portfolio_backtest(
            test_slice,
            make_weights(test_slice, **best_cfg),
            cost_bps=cost_bps,
            swap_bps_per_day=swap_bps_per_day,
            periods_per_year=periods_per_year,
        )
        oos = res.net_returns[res.net_returns.index >= prices.index[test_start]]
        oos_chunks.append(oos)
        picks.append({"test_start": str(prices.index[test_start].date()), **best_cfg})
        start += test_days

    return (pd.concat(oos_chunks) if oos_chunks else pd.Series(dtype=float)), picks


@dataclass
class TradeRecord:
    signal_time: str
    entry_time: str
    exit_time: str
    side: str
    entry_price: float
    sl_price: float
    exit_price: float
    exit_reason: str
    r_net: float
    bars_held: int


def run_trade_level_backtest(
    ohlc: pd.DataFrame,
    signals: pd.DataFrame,
    exit_policy: str = "be-2r",
    cost_r: float = 0.015,
    swap_r_per_bar: float = 0.002,
    max_hold_bars: int = 30,
) -> list[TradeRecord]:
    """Mô phỏng từng lệnh trên OHLC D1/H4 chuẩn Trade Lab (vào tại Open nến kế tiếp sau tín hiệu, giải quyết SL trước TP bảo thủ).
    `signals` phải chứa cột `side` ('BUY'/'SELL'/None) và `sl` (giá SL khóa lúc đóng nến tín hiệu).
    Hỗ trợ các Exit Policy đã kiểm chứng: `be-2r`, `day-trail`, `be-1r`, `fixed-2r`, `fixed-3r`.
    """
    trades: list[TradeRecord] = []
    aligned_signals = signals.reindex(ohlc.index)
    n = len(ohlc)
    i = 0
    while i < n - 1:
        sig = aligned_signals.iloc[i]
        side = sig.get("side")
        sl_init = sig.get("sl")
        if side not in ("BUY", "SELL") or pd.isna(sl_init):
            i += 1
            continue

        # Khớp lệnh ở giá MỞ CỬA của nến kế tiếp (i + 1) -> chống look-ahead tuyệt đối
        entry_idx = i + 1
        entry_bar = ohlc.iloc[entry_idx]
        entry_price = float(entry_bar["open"])
        sl = float(sl_init)
        risk = (entry_price - sl) if side == "BUY" else (sl - entry_price)
        if risk <= 0:
            i += 1
            continue

        tp_mult = 2.0 if exit_policy == "fixed-2r" else (3.0 if exit_policy in ("fixed-3r", "be-1r") else 4.0)
        tp = (entry_price + tp_mult * risk) if side == "BUY" else (entry_price - tp_mult * risk)
        if exit_policy == "day-trail":
            tp = float("inf") if side == "BUY" else float("-inf")

        curr_sl = sl
        exit_idx = min(n - 1, entry_idx + max_hold_bars - 1)
        exit_price = float(ohlc.iloc[exit_idx]["close"])
        exit_reason = "timeout"

        for j in range(entry_idx, min(n, entry_idx + max_hold_bars)):
            bar = ohlc.iloc[j]
            hi, lo, cl = float(bar["high"]), float(bar["low"]), float(bar["close"])
            if side == "BUY":
                # Kiểm SL trước TP để luôn bảo thủ khi cả hai nằm trong cùng một nến
                if lo <= curr_sl:
                    exit_idx, exit_price, exit_reason = j, min(float(bar["open"]), curr_sl), "sl"
                    break
                if hi >= tp:
                    exit_idx, exit_price, exit_reason = j, tp, "tp"
                    break
                # Cập nhật quản lý sau khi nến j ĐÃ ĐÓNG (chỉ có hiệu lực từ nến j+1)
                if exit_policy == "be-1r" and cl >= entry_price + 1.0 * risk:
                    curr_sl = max(curr_sl, entry_price)
                elif exit_policy == "be-2r" and cl >= entry_price + 2.0 * risk:
                    curr_sl = max(curr_sl, entry_price)
                elif exit_policy == "day-trail":
                    curr_sl = max(curr_sl, lo)
            else:
                if hi >= curr_sl:
                    exit_idx, exit_price, exit_reason = j, max(float(bar["open"]), curr_sl), "sl"
                    break
                if lo <= tp:
                    exit_idx, exit_price, exit_reason = j, tp, "tp"
                    break
                if exit_policy == "be-1r" and cl <= entry_price - 1.0 * risk:
                    curr_sl = min(curr_sl, entry_price)
                elif exit_policy == "be-2r" and cl <= entry_price - 2.0 * risk:
                    curr_sl = min(curr_sl, entry_price)
                elif exit_policy == "day-trail":
                    curr_sl = min(curr_sl, hi)

        bars_held = exit_idx - entry_idx + 1
        raw_r = ((exit_price - entry_price) / risk) if side == "BUY" else ((entry_price - exit_price) / risk)
        net_r = raw_r - cost_r - swap_r_per_bar * bars_held
        trades.append(
            TradeRecord(
                signal_time=str(ohlc.index[i]),
                entry_time=str(ohlc.index[entry_idx]),
                exit_time=str(ohlc.index[exit_idx]),
                side=side,
                entry_price=round(entry_price, 5),
                sl_price=round(sl, 5),
                exit_price=round(exit_price, 5),
                exit_reason=exit_reason,
                r_net=round(net_r, 4),
                bars_held=bars_held,
            )
        )
        i = exit_idx + 1  # Tối đa 1 vị thế mỗi mã tại một thời điểm (chuẩn Lab)
    return trades
