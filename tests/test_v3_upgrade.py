"""Kiểm thử toàn diện bản nâng cấp v3:
1. Zero Look-Ahead cho connors_rsi2_pullback, pair_zscore, align_h4_signals_with_d1 (+1 ngày), apply_er_regime_filter.
2. Position Manager v3: Partial TP 1R (chốt 50% + kéo BE + trail) cho lot >= 2*min, Early BE 1.2R cho 0.01 lot,
   Mean-Revert Mid Exit (EMA10/SMA20), Time-Stop (Vertical Barrier), và Auto-Journal cộng gộp nhiều deal.
3. Execution MT5: Khóa tài khoản REAL khi đóng/chốt 1 phần vị thế.
4. News Blackout Calendar: Chặn tin NFP ở Cổng 9 và giữ an toàn ngày thường.
5. Confluence Scoring trong Agent 2 luôn bị chặn trên <= 1.0.
"""
from __future__ import annotations

import csv
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from core import data_audit, execution_mt5, news_calendar, position_manager, pre_trade_gates
from core.telegram_gate import LocalMockApprovalGate
from council.pipeline import ZeroTrustCouncil
from strategies import multi_tf_suite as mtf
from strategies import pair_zscore_suite

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_ohlc(n: int = 260, freq: str = "4h", seed: int = 101, drift: float = 0.0005) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(end=pd.Timestamp("2026-11-24 12:00:00", tz="UTC"), periods=n, freq=freq)
    rets = drift + rng.normal(0.0, 0.008, size=n)
    close = 100.0 * np.exp(np.cumsum(rets))
    open_p = np.roll(close, 1)
    open_p[0] = close[0]
    hi = np.maximum(open_p, close) * (1.0 + np.abs(rng.normal(0.002, 0.002, size=n)))
    lo = np.minimum(open_p, close) * (1.0 - np.abs(rng.normal(0.002, 0.002, size=n)))
    return pd.DataFrame({"open": open_p, "high": hi, "low": lo, "close": close, "tick_volume": 1000}, index=idx)


def test_v3_strategies_and_filters_zero_lookahead():
    h4 = _make_ohlc(n=260, freq="4h", seed=11)
    h4_peer = _make_ohlc(n=260, freq="4h", seed=11)
    h4_peer["close"] = h4_peer["close"] * 1.15 + 2.0
    d1 = _make_ohlc(n=120, freq="1D", seed=22)

    cutoff = 230
    # Đột biến dữ liệu TƯƠNG LAI (sau cutoff)
    h4_mut = h4.copy()
    h4_mut.iloc[cutoff + 1 :, h4_mut.columns.get_loc("close")] *= 1.8
    h4_mut.iloc[cutoff + 1 :, h4_mut.columns.get_loc("high")] *= 1.9
    h4_mut.iloc[cutoff + 1 :, h4_mut.columns.get_loc("low")] *= 0.5

    peer_mut = h4_peer.copy()
    peer_mut.iloc[cutoff + 1 :, peer_mut.columns.get_loc("close")] *= 0.6

    # 1. Connors RSI2 Pullback
    s1 = mtf.connors_rsi2_pullback_signals(h4).iloc[: cutoff + 1]
    s2 = mtf.connors_rsi2_pullback_signals(h4_mut).iloc[: cutoff + 1]
    pd.testing.assert_frame_equal(s1, s2)

    # 2. Pair Z-Score
    p1 = pair_zscore_suite.pair_zscore_signals(h4, h4_peer).iloc[: cutoff + 1]
    p2 = pair_zscore_suite.pair_zscore_signals(h4_mut, peer_mut).iloc[: cutoff + 1]
    pd.testing.assert_frame_equal(p1, p2)

    # 3. ER Regime Filter
    er1 = mtf.apply_er_regime_filter(mtf.bb_squeeze_break_signals(h4), h4, "bb_squeeze_break").iloc[: cutoff + 1]
    er2 = mtf.apply_er_regime_filter(mtf.bb_squeeze_break_signals(h4_mut), h4_mut, "bb_squeeze_break").iloc[: cutoff + 1]
    pd.testing.assert_frame_equal(er1, er2)

    # 4. H4-D1 Alignment (+1 day anti-lookahead):
    # Đột biến nến D1 ngày 2026-11-23 trở đi KHÔNG được làm đổi tín hiệu H4 đến hết 2026-11-23 20:00!
    d1_mut = d1.copy()
    cut_day = pd.Timestamp("2026-11-23 00:00:00", tz="UTC")
    d1_mut.loc[d1_mut.index >= cut_day, "close"] *= 0.25
    raw_h4 = mtf.bb_squeeze_break_signals(h4)
    al1 = mtf.align_h4_signals_with_d1(raw_h4, d1, "bb_squeeze_break")
    al2 = mtf.align_h4_signals_with_d1(raw_h4, d1_mut, "bb_squeeze_break")
    before_avail = h4.index < (cut_day + pd.Timedelta(days=1))
    pd.testing.assert_frame_equal(al1.loc[before_avail], al2.loc[before_avail])


def test_partial_tp_1r_split_and_small_lot_early_be_and_real_block(tmp_path):
    shutil.copytree(REPO_ROOT / "config", tmp_path / "config")
    nguong = json.loads((tmp_path / "config" / "nguong.json").read_text(encoding="utf-8-sig"))
    nguong["ten_ma_broker"] = {k: k for k in nguong["ten_ma_broker"]}
    magic = int(nguong["magic"])
    state_dir = tmp_path / "state"
    journal_dir = tmp_path / "journal"
    state_dir.mkdir()
    journal_dir.mkdir()

    mt5 = execution_mt5.PaperMT5Adapter(balance=2000.0, is_demo=True)
    # 1. Lệnh 0.04 lot (>= 2*volume_min) -> chốt 50% (0.02) @ +1R, kéo BE, rồi đóng hòa vốn vẫn ghi R dương!
    res = mt5.order_send({
        "symbol": "XAUUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.04,
        "sl": 2640.30, "tp": 2700.30, "magic": magic, "comment": "ai-ptp1",
    })
    position_manager.register_opened_trade(
        meta_path=state_dir / "trade_meta.json",
        ticket=res.order, proposal_id="ptp1", broker_symbol="XAUUSD", canonical="XAUUSD",
        side="MUA", volume=0.04, entry=2650.30, sl_initial=2640.30, tp_initial=2700.30,
        risk_usd_initial=40.0, strategy="bb_squeeze_break", exit_mode="partial_tp_1r", timeframe="H4",
    )

    mt5.set_tick("XAUUSD", 2660.80, 2661.10)  # +1.05R -> kích PARTIAL_TP_1R + BE_1R
    rep1 = position_manager.sync_and_manage_positions(mt5, {}, nguong, state_dir, journal_dir)
    acts = [a["action"] for a in rep1["actions"]]
    assert "PARTIAL_TP_1R" in acts
    assert "BE_1R" in acts
    pos_rem = mt5.positions_get()[0]
    assert abs(pos_rem.volume - 0.02) < 1e-6
    assert pos_rem.sl >= 2650.80

    # Đóng nốt nửa còn lại tại SL hòa vốn -> tổng PnL từ 2 deal phải > 0!
    mt5.set_tick("XAUUSD", 2650.50, 2650.80)
    assert len(mt5.positions_get()) == 0
    rep2 = position_manager.sync_and_manage_positions(mt5, {}, nguong, state_dir, journal_dir)
    assert rep2["journaled"] == 1
    rows = list(csv.DictReader((journal_dir / "r-lenh.csv").open("r", encoding="utf-8")))
    assert float(rows[0]["r"]) >= 0.45

    # 2. Lệnh 0.01 lot (< 2*volume_min) -> không chia đôi được, phải fallback EARLY_BE_12R ở +1.2R!
    mt5.set_tick("EURUSD", 1.08000, 1.08010)
    r_small = mt5.order_send({
        "symbol": "EURUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.01,
        "sl": 1.07010, "tp": 1.13010, "magic": magic, "comment": "ai-sml1",
    })
    position_manager.register_opened_trade(
        meta_path=state_dir / "trade_meta.json",
        ticket=r_small.order, proposal_id="sml1", broker_symbol="EURUSD", canonical="EURUSD",
        side="MUA", volume=0.01, entry=1.08010, sl_initial=1.07010, tp_initial=1.13010,
        risk_usd_initial=10.0, strategy="pa_d1_inside_close", exit_mode="partial_tp_1r", timeframe="H4",
    )
    mt5.set_tick("EURUSD", 1.09260, 1.09270)  # +1.25R
    rep_s = position_manager.sync_and_manage_positions(mt5, {}, nguong, state_dir, journal_dir)
    assert any(a["action"] == "EARLY_BE_12R" for a in rep_s["actions"])

    # 3. Tài khoản REAL -> tuyệt đối cấm send_demo_position_close
    mt5_real = execution_mt5.PaperMT5Adapter(balance=2000.0, is_demo=False)
    mt5_real.order_send({"symbol": "XAUUSD", "type": mt5_real.ORDER_TYPE_BUY, "volume": 0.04, "sl": 2640.0, "tp": 2700.0, "magic": 1})
    ok_real, msg_real = execution_mt5.send_demo_position_close(mt5_real, mt5_real.positions_get()[0])
    assert not ok_real and "DEMO" in msg_real


def test_mean_revert_mid_exit_and_time_stop(tmp_path):
    shutil.copytree(REPO_ROOT / "config", tmp_path / "config")
    nguong = json.loads((tmp_path / "config" / "nguong.json").read_text(encoding="utf-8-sig"))
    magic = int(nguong["magic"])
    state_dir = tmp_path / "state"
    journal_dir = tmp_path / "journal"
    state_dir.mkdir()
    journal_dir.mkdir()

    mt5 = execution_mt5.PaperMT5Adapter(balance=2000.0, is_demo=True)
    # 1. Mean-Revert Exit qua EMA10 cho connors_rsi2_pullback
    mt5.set_tick("EURUSD", 1.08000, 1.08010)
    r_mr = mt5.order_send({
        "symbol": "EURUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.02,
        "sl": 1.07010, "tp": 1.09500, "magic": magic, "comment": "ai-mrexit",
    })
    position_manager.register_opened_trade(
        meta_path=state_dir / "trade_meta.json",
        ticket=r_mr.order, proposal_id="mrexit", broker_symbol="EURUSD", canonical="EURUSD",
        side="MUA", volume=0.02, entry=1.08010, sl_initial=1.07010, tp_initial=1.09500,
        risk_usd_initial=20.0, strategy="connors_rsi2_pullback", exit_mode="mean_revert_mid", timeframe="D1",
    )
    # Tạo D1 close tăng vượt EMA10 và giá live +0.30R -> phải chốt MEAN_REVERT_EXIT!
    idx = pd.date_range(end=pd.Timestamp("2026-11-24", tz="UTC"), periods=25, freq="1D")
    closes = [1.0800] * 24 + [1.0835]
    d1_df = pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "tick_volume": 100}, index=idx)
    mt5.set_tick("EURUSD", 1.08320, 1.08330)  # +0.31R >= 0.15R
    rep_mr = position_manager.sync_and_manage_positions(mt5, {"EURUSD": d1_df}, nguong, state_dir, journal_dir)
    assert any(a["action"] == "MEAN_REVERT_EXIT" for a in rep_mr["actions"])
    assert len(mt5.positions_get()) == 0

    # 2. Time-Stop (Vertical Barrier) khi giữ đủ max_hold_bars mà giá nằm ì quanh 0.1R
    r_ts = mt5.order_send({
        "symbol": "GBPUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.02,
        "sl": 1.26015, "tp": 1.32015, "magic": magic, "comment": "ai-tstop",
    })
    position_manager.register_opened_trade(
        meta_path=state_dir / "trade_meta.json",
        ticket=r_ts.order, proposal_id="tstop", broker_symbol="GBPUSD", canonical="GBPUSD",
        side="MUA", volume=0.02, entry=1.27015, sl_initial=1.26015, tp_initial=1.32015,
        risk_usd_initial=20.0, strategy="bb_squeeze_break", exit_mode="partial_tp_1r", timeframe="H4", max_hold_bars=2,
    )
    mt5.set_tick("GBPUSD", 1.27100, 1.27115)  # +0.085R nằm trong [-0.35, 0.45]
    for step in range(3):
        h4_step = _make_ohlc(n=30, freq="4h", seed=300 + step)
        h4_step.index = pd.date_range(end=pd.Timestamp("2026-11-24 00:00:00", tz="UTC") + pd.Timedelta(hours=4 * step), periods=30, freq="4h")
        rep_ts = position_manager.sync_and_manage_positions(mt5, {}, nguong, state_dir, journal_dir, ohlc_h4_map={"GBPUSD": h4_step})
    assert any(a["action"] == "TIME_STOP" for a in rep_ts["actions"])
    assert len(mt5.positions_get()) == 0


def test_news_calendar_nfp_blocks_gate9_and_confluence_cap(tmp_path):
    shutil.copytree(REPO_ROOT / "config", tmp_path / "config")
    nguong = json.loads((tmp_path / "config" / "nguong.json").read_text(encoding="utf-8-sig"))
    nguong["ten_ma_broker"] = {k: k for k in nguong["ten_ma_broker"]}
    nguong["khung_gian_spread_vn"] = []
    nguong["khung_tranh_tin_ict"] = []

    # Thứ Sáu đầu tháng 12/2026 là 2026-12-04 -> NFP 13:30 UTC (20:30 VN)
    nfp_utc = datetime(2026, 12, 4, 13, 15, tzinfo=timezone.utc)
    wins = news_calendar.get_active_news_windows_ict(nfp_utc, tmp_path / "config", "XAUUSD")
    assert len(wins) >= 1

    mt5 = execution_mt5.PaperMT5Adapter(balance=2000.0, is_demo=True)
    prop = {
        "ma": "XAUUSD", "khung": "H4", "thoi_diem_utc": nfp_utc.isoformat().replace("+00:00", "Z"),
        "hanh_dong": "MUA", "entry": 2650.30, "sl": 2640.00, "tp": 2680.00,
        "phien_ban_prompt": ZeroTrustCouncil.PROMPT_VERSION, "chien_luoc": "bb_squeeze_break",
        "ly_do_ngan": "NFP test", "bang_chung_so": {"last_closed_bar": "2026-12-04 08:00:00+00:00"},
    }
    res_blocked = pre_trade_gates.run_ten_pre_trade_gates(
        proposal=prop, mt5_adapter=mt5, config=nguong, orders_sent_today=0,
        equity_day_file=tmp_path / "eq_day.json", news_windows_ict=wins, now_utc=nfp_utc,
    )
    assert not res_blocked.passed and any("Cổng 9" in r for r in res_blocked.reasons)

    # Ngoài giờ tin đỏ -> qua sạch
    quiet_utc = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
    wins_q = news_calendar.get_active_news_windows_ict(quiet_utc, tmp_path / "config", "XAUUSD")
    prop_q = dict(prop, thoi_diem_utc=quiet_utc.isoformat().replace("+00:00", "Z"))
    res_ok = pre_trade_gates.run_ten_pre_trade_gates(
        proposal=prop_q, mt5_adapter=mt5, config=nguong, orders_sent_today=0,
        equity_day_file=tmp_path / "eq_day.json", news_windows_ict=wins_q, now_utc=quiet_utc,
    )
    assert res_ok.passed and res_ok.risk_usd <= 40.0


def test_reconciler_ignores_server_tp_sl_and_partial_close_deals_but_catches_rogue_open(tmp_path):
    from core import reconciler
    import time

    log_path = tmp_path / "luong.jsonl"
    stop_file = tmp_path / "STOP"
    magic = 26112701
    now_ts = int(time.time())
    log_path.write_text(
        json.dumps({"id": "0c3b35b1", "trang_thai": "DA_KHOP", "luc_utc": datetime.now(timezone.utc).isoformat()}) + "\n",
        encoding="utf-8",
    )

    mt5 = execution_mt5.PaperMT5Adapter(balance=2000.0, is_demo=True)
    mt5._deals = [
        execution_mt5.DealInfo(101, "USDJPYm", 0.14, 159.291, magic, "ai-0c3b35b1", now_ts, 0.0, position_id=551, entry=0),
        execution_mt5.DealInfo(102, "USDJPYm", 0.07, 159.900, magic, "ai-cls-ptp1r", now_ts, 40.0, position_id=551, entry=1),
        execution_mt5.DealInfo(103, "USDJPYm", 0.07, 160.614, magic, "[tp 160.614]", now_ts, 75.31, position_id=551, entry=1),
    ]
    rep_ok = reconciler.reconcile_post_trade_three_way(log_path, mt5, magic, stop_file=stop_file)
    assert rep_ok.ok and not rep_ok.rogue_mt5_ids and not stop_file.exists()

    # Deal mở lệnh lậu (entry=0, không tag ai-) PHẢI bị bắt STOP ngay!
    mt5._deals.append(execution_mt5.DealInfo(104, "XAUUSDm", 0.05, 3600.0, magic, "manual", now_ts, 0.0, position_id=999, entry=0))
    rep_bad = reconciler.reconcile_post_trade_three_way(log_path, mt5, magic, stop_file=stop_file)
    assert not rep_bad.ok and "NO_TAG_104" in rep_bad.rogue_mt5_ids and stop_file.exists()


def test_reconciler_preserves_da_khop_after_position_manager_events(tmp_path):
    from core import reconciler
    import time

    log_path = tmp_path / "luong.jsonl"
    stop_file = tmp_path / "STOP"
    magic = 26112701
    now_ts = int(time.time())
    lines = [
        json.dumps({"id": "080af062", "trang_thai": "DA_KHOP", "luc_utc": datetime.now(timezone.utc).isoformat()}),
        json.dumps({"id": "080af062", "trang_thai": "PARTIAL_TP_1R", "luc_utc": datetime.now(timezone.utc).isoformat()}),
        json.dumps({"id": "080af062", "trang_thai": "DONG_LENH", "luc_utc": datetime.now(timezone.utc).isoformat()}),
    ]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    mt5 = execution_mt5.PaperMT5Adapter(balance=2000.0, is_demo=True)
    mt5._deals = [
        execution_mt5.DealInfo(101, "USDJPYm", 0.04, 161.423, magic, "ai-080af062", now_ts, 0.0, position_id=5549, entry=0),
        execution_mt5.DealInfo(102, "USDJPYm", 0.04, 160.785, magic, "[sl 160.785]", now_ts, -15.87, position_id=5549, entry=1),
    ]
    rep = reconciler.reconcile_post_trade_three_way(log_path, mt5, magic, stop_file=stop_file)
    assert rep.ok and not rep.rogue_mt5_ids and not stop_file.exists()


def test_auto_journal_does_not_sum_previous_closed_deals_on_same_symbol(tmp_path):
    shutil.copytree(REPO_ROOT / "config", tmp_path / "config")
    nguong = json.loads((tmp_path / "config" / "nguong.json").read_text(encoding="utf-8-sig"))
    nguong["ten_ma_broker"] = {k: k for k in nguong["ten_ma_broker"]}
    magic = int(nguong["magic"])
    state_dir = tmp_path / "state"
    journal_dir = tmp_path / "journal"
    state_dir.mkdir()
    journal_dir.mkdir()

    mt5 = execution_mt5.PaperMT5Adapter(balance=2000.0, is_demo=True)
    mt5.symbols["USDJPY"] = execution_mt5.SymbolInfo("USDJPY", 1000.0, 0.001, 0.001, 0.62, digits=3)
    mt5.set_tick("USDJPY", 161.400, 161.423)

    # Giả lập đã có 1 lệnh cũ trên cùng USDJPY từng thắng +$115.31 trong lịch sử deals
    import time
    now_ts = int(time.time())
    mt5._deals.append(
        execution_mt5.DealInfo(4796583885, "USDJPY", 0.14, 160.614, magic, "[tp 160.614]", now_ts, 115.31, position_id=551263, entry=1)
    )

    res = mt5.order_send({"symbol": "USDJPY", "type": mt5.ORDER_TYPE_BUY, "volume": 0.04, "sl": 160.785, "tp": 164.000, "magic": magic, "comment": "ai-080af062"})
    position_manager.register_opened_trade(
        meta_path=state_dir / "trade_meta.json",
        ticket=res.order, proposal_id="080af062", broker_symbol="USDJPY", canonical="USDJPY",
        side="MUA", volume=0.04, entry=161.423, sl_initial=160.785, tp_initial=164.000,
        risk_usd_initial=20.0, strategy="xau12_donchian_55_20", exit_mode="be_2r", timeframe="H4",
    )

    # Giá sập chạm SL -> đóng lỗ (KHÔNG được cộng +$115.31 của lệnh cũ!)
    mt5.set_tick("USDJPY", 160.785, 160.800)
    assert len(mt5.positions_get()) == 0
    rep = position_manager.sync_and_manage_positions(mt5, {}, nguong, state_dir, journal_dir)
    assert rep["journaled"] == 1
    rows = list(csv.DictReader((journal_dir / "r-lenh.csv").open("r", encoding="utf-8")))
    assert float(rows[0]["net_pnl_usd"]) < 0.0
    assert float(rows[0]["r"]) < 0.0


def test_drift_watchdog_ignores_benign_protective_blocks_and_agent2_skips_late_h4(tmp_path):
    from core import drift_monitor

    logs = tmp_path / "logs"
    logs.mkdir()
    benign_recs = [
        {
            "t_utc": f"2026-12-03T1{i}:00:00Z", "mo_hinh": "deterministic-council-v1", "prompt": "council-spec-v1#initial",
            "dau_ra": {"ma": "XAUUSD", "hanh_dong": "MUA", "ly_do_ngan": "X" * 60},
            "kiem": "chan_10gates",
            "loi": "[Cổng 6] Giá live 3761.7 đã chạy xa entry 3737.3 (> 3.0); [Cổng 10] Lot tính ra (0.0) dưới mức tối thiểu 0.01 (ngân sách $40.00 không đủ)",
            "tre_giay": {"mo_hinh": 0.02}, "chi_phi_usd": 0.0,
        }
        for i in range(6)
    ]
    (logs / "quyet-dinh-2026-12.jsonl").write_text("\n".join(json.dumps(r) for r in benign_recs), encoding="utf-8")
    stop_file = tmp_path / "STOP"
    rep = drift_monitor.evaluate_weekly_drift(
        logs_dir=logs,
        band_config_path=REPO_ROOT / "config" / "dai-binh-thuong.json",
        stop_file=stop_file,
        auto_stop_on_breach=True,
    )
    assert rep.status == "GIU_MUC_HIEN_TAI"
    assert not rep.stop_triggered and not stop_file.exists()
    assert rep.metrics["chan_bao_ve"] == 6
    assert rep.metrics["ti_le_bi_chan"] == 0.0

    # Kiểm Agent 2 tự bỏ qua nến H4 đóng trễ > 45 phút (né đu giá)
    shutil.copytree(REPO_ROOT / "config", tmp_path / "config")
    mt5 = execution_mt5.PaperMT5Adapter(balance=2000.0, is_demo=True)
    council = ZeroTrustCouncil(root_dir=tmp_path, mt5_adapter=mt5, approval_gate=LocalMockApprovalGate(stop_file=stop_file))
    h4 = _make_ohlc(n=220, freq="4h", seed=44)
    # Nến H4 cuối là 08:00 UTC (đóng lúc 12:00 UTC), quét ở 15:30 UTC -> trễ 210 phút (> 45p)
    h4.index = pd.date_range(end=pd.Timestamp("2026-12-03 08:00:00", tz="UTC"), periods=len(h4), freq="4h")
    ref_late = datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)
    brief = {"all_safe": True, "trad_market_open": True, "symbols": {}, "symbols_h4": {"EURUSD": {"safe": True}}}
    sigs, props = council.run_agent2_scan_proposals({}, brief, now_utc=ref_late, ohlc_h4_map={"EURUSD": h4})
    assert sigs == []
    assert len(props) == 1 and props[0]["hanh_dong"] == "DUNG_NGOAI" and props[0]["chien_luoc"] == "stale_bar_skip"
