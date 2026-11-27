"""Kiểm định chống nhìn trước tương lai (Future-Change Test), shift(1), Point-in-Time macro, Random-Walk & Agent 3 Audit."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from core import backtest_engine as bt, data_audit
from council import auditor_agent3
from strategies import proven_d1_suite as st


def test_future_change_no_lookahead_portfolio_strategies():
    px = data_audit.simulate_tcu_prices(days=500, seed=11)
    for fn in (st.qm02_tsmom_invvol, st.qm02_tsmom_invvol_voltarget, st.donchian_55_20_weights):
        ok, msg = bt.future_change_test(px, fn, split_idx=300, factor=0.5)
        assert ok, f"{fn.__name__} bị rò rỉ tương lai: {msg}"


def test_future_change_no_lookahead_d1_signal_strategies():
    px = data_audit.simulate_tcu_prices(days=350, seed=19)
    ohlc = data_audit.simulate_ohlc_from_close(px["XAUUSD"], seed=19)
    cut = 220
    ohlc_mod = ohlc.copy()
    for col in ("open", "high", "low", "close"):
        ohlc_mod.iloc[cut:, ohlc_mod.columns.get_loc(col)] *= 0.5

    for name, fn in st.PROVEN_SCANNER_REGISTRY.items():
        s1 = fn(ohlc).iloc[:cut]
        s2 = fn(ohlc_mod).iloc[:cut]
        pd.testing.assert_frame_equal(s1, s2, check_exact=False, atol=1e-12, rtol=1e-12, obj=name)


def test_backtest_enforces_shift_1_and_costs_and_swap():
    idx = pd.bdate_range("2025-01-01", periods=4, tz="UTC")
    px = pd.DataFrame({"XAUUSD": [2000.0, 2000.0, 2200.0, 2200.0]}, index=idx)
    w = pd.DataFrame({"XAUUSD": [0.0, 1.0, 1.0, 0.0]}, index=idx)
    res = bt.run_portfolio_backtest(px, w, cost_bps=10.0, swap_bps_per_day=1.0)
    # Ngày index 2 (iloc[1] của net_returns): dùng weight ngày index 1 (=1.0) -> gross +10%, trừ turnover 10bp & swap 1bp
    assert math.isclose(res.gross_returns.iloc[1], 0.10, rel_tol=1e-6)
    assert math.isclose(res.net_returns.iloc[1], 0.10 - 0.0010 - 0.0001, rel_tol=1e-6)


def test_macro_point_in_time_no_future_leak():
    idx = pd.bdate_range("2025-01-01", periods=60, tz="UTC")
    px = pd.DataFrame({"close": np.linspace(2600, 2700, 60)}, index=idx)
    macro_orig = pd.DataFrame({
        "available_at": pd.to_datetime(["2025-01-15T13:30:00Z", "2025-02-15T13:30:00Z"]),
        "cpi_yoy": [2.9, 3.1],
    })
    macro_changed_future = macro_orig.copy()
    macro_changed_future.loc[1, "cpi_yoy"] = 9.9  # Sửa số tương lai

    m1 = data_audit.merge_macro_point_in_time(px, macro_orig)
    m2 = data_audit.merge_macro_point_in_time(px, macro_changed_future)
    # Trước 2025-02-15, giá trị ghép PHẢI giống hệt nhau
    before = idx < pd.Timestamp("2025-02-15", tz="UTC")
    pd.testing.assert_series_equal(m1.loc[before, "cpi_yoy"], m2.loc[before, "cpi_yoy"])
    # Trước 2025-01-15 chưa công bố -> phải là NaN (không được nhìn trước bản 15/01!)
    assert m1.loc[idx < pd.Timestamp("2025-01-15", tz="UTC"), "cpi_yoy"].isna().all()


def test_purged_embargo_splits_have_no_leak_gap():
    horizon, embargo = 5, 10
    for tr, te in bt.purged_embargo_splits(250, k=5, horizon=horizon, embargo=embargo):
        assert len(set(tr).intersection(set(te))) == 0
        t_start, t_end = int(te.min()), int(te.max())
        # Không có mẫu train nào nằm trong [t_start - horizon, t_end + embargo]
        forbidden = set(range(max(0, t_start - horizon), min(250, t_end + embargo + 1)))
        assert len(set(tr).intersection(forbidden)) == 0


def test_agent3_random_walk_and_full_7_gate_audit_trust_and_reject(tmp_path):
    # 1. Chiến lược trung thực (TSMOM + VolTarget 12%) trên dữ liệu có xu hướng rõ -> Đạt đủ 7 cổng & TRUST
    idx = pd.bdate_range("2021-01-04", periods=800, tz="UTC")
    rng = np.random.default_rng(7)
    # Mô phỏng chu kỳ vĩ mô tăng/giảm có quán tính để kiểm đầy đủ luồng TRUST
    t = np.arange(800)
    px = pd.DataFrame({
        "XAUUSD": 2000.0 * np.exp(0.0005 * t + 0.08 * np.sin(t / 90.0) + np.cumsum(rng.normal(0, 0.005, 800))),
        "USOIL": 70.0 * np.exp(0.0002 * t + 0.15 * np.cos(t / 70.0) + np.cumsum(rng.normal(0, 0.010, 800))),
        "BTCUSD": 40000.0 * np.exp(0.0008 * t + 0.20 * np.sin(t / 110.0) + np.cumsum(rng.normal(0, 0.015, 800))),
    }, index=idx)
    verdict_ok = auditor_agent3.audit_portfolio_strategy(
        strategy_name="qm02_tsmom_invvol_voltarget",
        weight_fn=st.qm02_tsmom_invvol_voltarget,
        prices=px,
        param_grid={"lookback": [90, 120], "vol_window": [30, 60]},
        kills_it_min_wf_sharpe=0.10,
        trials_m=4,
        registry_csv=tmp_path / "registry.csv",
    )
    assert len(verdict_ok.gates) == 7
    assert verdict_ok.gates[0].status == "DAT"  # Future-Change Test
    assert verdict_ok.gates[1].status == "DAT"  # Random-Walk Test
    assert verdict_ok.verdict == "TRUST"
    assert (tmp_path / "registry.csv").exists()

    # 2. Cố tình phá hoại chiến lược bằng lỗi nhìn trước tương lai (shift(-1)) -> Agent 3 BẮT BUỘC REJECT!
    def leaky_cheater(prices: pd.DataFrame, lookback: int = 10) -> pd.DataFrame:
        future_ret = prices.shift(-1) / prices - 1.0
        on = (future_ret > 0).astype(float)
        return on.div(on.sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)

    verdict_bad = auditor_agent3.audit_portfolio_strategy(
        strategy_name="leaky_cheater",
        weight_fn=leaky_cheater,
        prices=px,
        param_grid={"lookback": [10]},
        kills_it_min_wf_sharpe=0.0,
        trials_m=1,
    )
    assert verdict_bad.gates[0].status == "KHONG_DAT"  # Bắt tại trận Future-Change!
    assert verdict_bad.gates[1].status == "KHONG_DAT"  # Bắt tại trận Random-Walk!
    assert verdict_bad.verdict == "REJECT"
