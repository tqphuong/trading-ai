"""Kiểm thử Hệ thống v2:
1. Capped Broker Collateral ($500 trên sàn MT5, Bankroll thực $2,000, SL cố định $20/lệnh <= 2% Bankroll).
2. Free Margin Guard chống cháy margin khi ký quỹ trên sàn mỏng ($500).
3. Kiểm định Zero Look-Ahead (future_change_test) cho toàn bộ họ chiến lược mới trong multi_tf_suite.py.
4. Dual-TF H4 + D1 Scanning & Deduplication trong ZeroTrustCouncil.run_cycle().
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from core import backtest_engine, execution_mt5, sizing
from core.telegram_gate import LocalMockApprovalGate
from council.pipeline import ZeroTrustCouncil
from strategies import multi_tf_suite as mtf

REPO_ROOT = Path(__file__).resolve().parents[1]


def _setup_v2_council(
    tmp_path: Path,
    balance: float = 500.0,
    bankroll: float = 2000.0,
    fixed_usd: float = 20.0,
    max_coll_pct: float = 8.0,
    muc: int = 3,
    leverage: int = 200,
):
    cfg_dst = tmp_path / "config"
    shutil.copytree(REPO_ROOT / "config", cfg_dst)
    ng = json.loads((cfg_dst / "nguong.json").read_text(encoding="utf-8-sig"))
    ng["muc"] = muc
    ng["risk_mode"] = "fixed_usd"
    ng["risk_per_trade_usd"] = fixed_usd
    ng["virtual_bankroll_usd"] = bankroll
    ng["max_collateral_risk_pct"] = max_coll_pct
    ng["min_free_margin_multiplier"] = 2.0
    ng["ten_ma_broker"] = {k: k for k in ng.get("ten_ma_broker", {})}
    ng["khung_gian_spread_vn"] = []
    ng["khung_tranh_tin_ict"] = []
    (cfg_dst / "nguong.json").write_text(json.dumps(ng, ensure_ascii=False, indent=2), encoding="utf-8")

    mt5 = execution_mt5.PaperMT5Adapter(balance=balance, is_demo=True)
    mt5.account.leverage = leverage
    mt5.symbols["CHFJPY"] = execution_mt5.SymbolInfo(
        "CHFJPY", 100000.0, 0.001, 0.001, 0.65, digits=3, volume_min=0.01, volume_step=0.01
    )
    mt5.symbols["AUDJPY"] = execution_mt5.SymbolInfo(
        "AUDJPY", 100000.0, 0.001, 0.001, 0.65, digits=3, volume_min=0.01, volume_step=0.01
    )
    mt5.symbols["GBPAUD"] = execution_mt5.SymbolInfo(
        "GBPAUD", 100000.0, 0.00001, 0.00001, 0.65, digits=5, volume_min=0.01, volume_step=0.01
    )
    mt5.set_tick("EURUSD", 1.08495, 1.08505)
    mt5.set_tick("CHFJPY", 173.990, 174.010)
    mt5.set_tick("XAUUSD", 2650.20, 2650.40)

    gate = LocalMockApprovalGate(responses=["DUYET"], stop_file=tmp_path / "STOP")
    council = ZeroTrustCouncil(root_dir=tmp_path, mt5_adapter=mt5, approval_gate=gate)
    return council, mt5


def _make_ohlc(n: int = 260, freq: str = "4h", seed: int = 2026) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq=freq, tz="UTC")
    rets = rng.normal(0.0002, 0.005, size=n)
    close = 1.10 * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    spread = np.abs(rng.normal(0.003, 0.001, size=n))
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "tick_volume": rng.integers(500, 3000, size=n)},
        index=idx,
    )


def test_capped_collateral_500_allows_fixed_20_usd_and_blocks_constitutional_violation():
    cfg = {
        "risk_mode": "fixed_usd",
        "risk_per_trade_usd": 20.0,
        "virtual_bankroll_usd": 2000.0,
        "max_collateral_risk_pct": 8.0,
    }
    budget, bankroll, err = sizing.resolve_risk_budget(500.0, 500.0, cfg, cro_risk_multiplier=1.0, symbol="EURUSD")
    assert err is None
    assert budget == 20.0
    assert bankroll == 2000.0

    # Phương án 2: XAUUSD/BTCUSD có trần riêng $40, USOIL $30 (<= 2% * $2,000 = $40 và <= 8% * $500 = $40)
    cfg_xau = {
        **cfg,
        "risk_per_trade_usd_by_symbol": {"XAUUSD": 40.0, "BTCUSD": 40.0, "USOIL": 30.0},
    }
    b_xau, _, err_xau = sizing.resolve_risk_budget(500.0, 500.0, cfg_xau, cro_risk_multiplier=1.0, symbol="XAUUSD")
    b_btc, _, err_btc = sizing.resolve_risk_budget(500.0, 500.0, cfg_xau, cro_risk_multiplier=1.0, symbol="BTCUSD")
    b_oil, _, err_oil = sizing.resolve_risk_budget(500.0, 500.0, cfg_xau, cro_risk_multiplier=1.0, symbol="USOIL")
    b_eur, _, err_eur = sizing.resolve_risk_budget(500.0, 500.0, cfg_xau, cro_risk_multiplier=1.0, symbol="EURUSD")
    assert err_xau is None and b_xau == 40.0
    assert err_btc is None and b_btc == 40.0
    assert err_oil is None and b_oil == 30.0
    assert err_eur is None and b_eur == 20.0

    # Vượt 2% Bankroll ($25 > 2% * $1,000 = $20) phải bị khóa Hiến pháp!
    bad_cfg = {
        "risk_mode": "fixed_usd",
        "risk_per_trade_usd": 25.0,
        "virtual_bankroll_usd": 1000.0,
        "max_collateral_risk_pct": 8.0,
    }
    budget_bad, _, err_bad = sizing.resolve_risk_budget(500.0, 500.0, bad_cfg)
    assert budget_bad == 0.0
    assert err_bad is not None and "2%" in err_bad

    # Khi fixed_usd = $20 + realized_vol = 55% (ETH/BTC), CRO KHÔNG bóp kép xuống $4.38
    from core import portfolio_risk as pr
    pol = json.loads((REPO_ROOT / "config" / "risk_policy.json").read_text(encoding="utf-8-sig"))
    cro_res = pr.evaluate_cro_verdict(
        "ETHUSD", "MUA", 1707.0, 1648.6, 500.0, 2000.0, 0.0, [], pol,
        realized_vol_annual=0.55, risk_usd_override=20.0, bankroll_usd=2000.0,
    )
    assert cro_res.decision == "APPROVE"
    assert cro_res.risk_multiplier == 1.0


def test_xauusd_option2_40usd_executes_on_500_collateral(tmp_path):
    now_utc = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    council, mt5 = _setup_v2_council(tmp_path, balance=500.0, bankroll=2000.0, fixed_usd=20.0, leverage=200)
    mt5.set_tick("XAUUSD", 3605.00, 3605.20)
    p = {
        "ma": "XAUUSD",
        "khung": "H4",
        "thoi_diem_utc": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "hanh_dong": "BAN",
        "entry": 3605.00,
        "sl": 3635.00,  # 30 USD/oz -> 0.01 lot tốn $30.20 (vượt $20 chung, nhưng ĐẠT <= $40 riêng XAUUSD!)
        "tp": 3530.00,
        "phien_ban_prompt": ZeroTrustCouncil.PROMPT_VERSION,
        "chien_luoc": "session_break_h4",
        "bang_chung_so": {"exit_mode": "be_2r"},
        "ly_do_ngan": "Test Phương án 2 XAUUSD trần riêng $40 trên vốn sàn $500",
    }
    pf = tmp_path / "de_xuat" / "xau_40.json"
    pf.write_text(json.dumps(p), encoding="utf-8")
    res = council.process_proposal_file(pf, now_utc=now_utc)
    assert res["status"] == "DA_KHOP", f"Expected XAUUSD DA_KHOP with $40 limit, got {res}"
    assert res["lot"] == 0.01


def test_500_collateral_fixed_20_executes_valid_fx_h4_and_enforces_free_margin_guard(tmp_path):
    now_utc = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    council, mt5 = _setup_v2_council(tmp_path, balance=500.0, bankroll=2000.0, fixed_usd=20.0, leverage=200)

    # 1. Vốn sàn chỉ $500 nhưng vẫn đánh được lệnh EURUSD H4 với SL cố định <= $20 (free margin dồi dào ở đòn bẩy 1:200)
    p1 = {
        "ma": "EURUSD",
        "khung": "H4",
        "thoi_diem_utc": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "hanh_dong": "MUA",
        "entry": 1.08505,
        "sl": 1.08105,  # 40 pips => $4/pip trên 0.04 lot = $16.0 <= $20
        "tp": 1.09705,
        "phien_ban_prompt": ZeroTrustCouncil.PROMPT_VERSION,
        "chien_luoc": "kt_ichimoku_cross_d1",
        "bang_chung_so": {"exit_mode": "be_2r"},
        "ly_do_ngan": "Test Capped Collateral $500 đánh EURUSD H4 SL $20",
    }
    f1 = tmp_path / "de_xuat" / "p1.json"
    f1.write_text(json.dumps(p1), encoding="utf-8")
    res1 = council.process_proposal_file(f1, now_utc=now_utc)
    assert res1["status"] == "DA_KHOP", f"Expected DA_KHOP on $500 collateral, got {res1}"
    assert 0.01 <= res1["lot"] <= 0.05
    meta = json.loads((tmp_path / "state" / "trade_meta.json").read_text(encoding="utf-8"))
    pos_tks = [str(p.ticket) for p in mt5.positions_get()]
    assert len(pos_tks) == 1
    assert 0.0 < meta[pos_tks[0]]["risk_usd_initial"] <= 20.0

    # 2. Giả lập Free Margin cạn còn $15 -> Gate 10b PHẢI CHẶN ngay lệnh mới để chống cháy margin trên sàn!
    mt5.account.margin = 485.0
    mt5.account.margin_free = 15.0
    p2 = {
        "ma": "GBPUSD",
        "khung": "H4",
        "thoi_diem_utc": (now_utc + timedelta(minutes=5)).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "hanh_dong": "MUA",
        "entry": 1.27015,
        "sl": 1.26615,
        "tp": 1.28215,
        "phien_ban_prompt": ZeroTrustCouncil.PROMPT_VERSION,
        "chien_luoc": "pa_d1_inside_close",
        "bang_chung_so": {"exit_mode": "be_2r"},
        "ly_do_ngan": "Test Free Margin Guard trên vốn sàn $500",
    }
    f2 = tmp_path / "de_xuat" / "p2.json"
    f2.write_text(json.dumps(p2), encoding="utf-8")
    res2 = council.process_proposal_file(f2, now_utc=now_utc + timedelta(minutes=5))
    assert res2["status"] == "CHAN"
    assert "Free Margin" in res2.get("reason", "")


def test_new_multi_tf_strategies_zero_lookahead():
    df_h4 = _make_ohlc(n=260, freq="4h", seed=101)
    cut = 180
    df_mod = df_h4.copy()
    for col in ("open", "high", "low", "close"):
        df_mod.iloc[cut:, df_mod.columns.get_loc(col)] = df_mod.iloc[cut:, df_mod.columns.get_loc(col)] * 1.45

    for name in ("bb_squeeze_break", "adx_rsi_reversion", "session_break_h4"):
        fn = mtf.MULTI_TF_SCANNER_REGISTRY[name]
        s1 = fn(df_h4).iloc[:cut]
        s2 = fn(df_mod).iloc[:cut]
        pd.testing.assert_frame_equal(s1[["side", "sl", "tp", "atr14"]], s2[["side", "sl", "tp", "atr14"]])


def test_dual_tf_cycle_deduplicates_d1_and_h4_independently(tmp_path):
    now_utc = datetime(2026, 12, 1, 12, 5, tzinfo=timezone.utc)
    council, mt5 = _setup_v2_council(tmp_path, balance=500.0, bankroll=2000.0, fixed_usd=20.0, muc=1)

    # Tạo 180 nến D1 (kết thúc 00:00 UTC) + 220 nến H4 (kết thúc 08:00 UTC hôm nay) cho các mã đang audit pass
    d1_map = {}
    h4_map = {}
    for sym in ("EURUSD", "CHFJPY", "GBPUSD", "AUDJPY", "GBPAUD"):
        d1 = _make_ohlc(n=180, freq="1D", seed=hash(sym) % 1000)
        d1.index = pd.date_range(end=pd.Timestamp("2026-12-01 00:00:00", tz="UTC"), periods=len(d1), freq="1D")
        h4 = _make_ohlc(n=220, freq="4h", seed=(hash(sym) + 7) % 1000)
        h4.index = pd.date_range(end=pd.Timestamp("2026-12-01 08:00:00", tz="UTC"), periods=len(h4), freq="4h")
        d1_map[sym] = d1
        h4_map[sym] = h4
        c_px = float(h4["close"].iloc[-1])
        mt5.set_tick(sym, c_px * 0.9999, c_px * 1.0001)

    s1 = council.run_cycle(d1_map, now_utc=now_utc, ohlc_h4_map=h4_map)
    stop_txt = (tmp_path / "STOP").read_text(encoding="utf-8") if (tmp_path / "STOP").exists() else ""
    assert s1["stop_active"] is False, f"Unexpected STOP: {stop_txt}"
    assert s1["agent1_data_safe"] is True
    last_bars = json.loads((tmp_path / "state" / "last_processed_bar.json").read_text(encoding="utf-8"))
    # Khóa chống quét trùng ghi tách riêng EURUSD (D1) và EURUSD:H4 (H4)!
    assert "EURUSD" in last_bars
    assert "EURUSD:H4" in last_bars
    assert last_bars["EURUSD"] != last_bars["EURUSD:H4"]
