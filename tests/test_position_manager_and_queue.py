"""Kiểm thử toàn diện cho Position Manager (Ratchet 1 chiều, BE-2R, Day-Trail, Auto-Journal r-lenh.csv),
Hàng đợi duyệt Telegram song song (non-blocking) & Ma trận Chiến lược 8 năm Exness."""
from __future__ import annotations

import csv
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from core import data_audit, execution_mt5, position_manager
from core.telegram_gate import LocalMockApprovalGate
from council.pipeline import ZeroTrustCouncil

REPO_ROOT = Path(__file__).resolve().parents[1]


def _setup_council(tmp_path: Path, muc: int = 2, queued_cmds=None):
    shutil.copytree(REPO_ROOT / "config", tmp_path / "config")
    ng_p = tmp_path / "config" / "nguong.json"
    ng = json.loads(ng_p.read_text(encoding="utf-8-sig"))
    ng["muc"] = muc
    ng["risk_mode"] = "pct_equity"
    ng["ten_ma_broker"] = {k: k for k in ng["ten_ma_broker"]}
    ng["khung_gian_spread_vn"] = []
    ng["khung_tranh_tin_ict"] = []
    ng_p.write_text(json.dumps(ng, ensure_ascii=False, indent=2), encoding="utf-8")

    mt5 = execution_mt5.PaperMT5Adapter(balance=10_000.0, is_demo=True)
    gate = LocalMockApprovalGate(queued_commands=queued_cmds or [], stop_file=tmp_path / "STOP")
    council = ZeroTrustCouncil(root_dir=tmp_path, mt5_adapter=mt5, approval_gate=gate)
    return council, mt5, gate


def test_ratchet_one_way_lock_refuses_widening_sl_and_real_account():
    # 1. Cấm nới rộng SL trên lệnh MUA (SL cũ 2635 -> thử dời xuống 2620 PHẢI BỊ CHẶN!)
    mt5 = execution_mt5.PaperMT5Adapter(balance=10_000.0, is_demo=True)
    res = mt5.order_send({"symbol": "XAUUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.05, "sl": 2635.0, "tp": 2700.0, "magic": 1})
    pos = mt5.positions_get()[0]
    mt5.set_tick("XAUUSD", 2680.0, 2680.3)

    ok_widen, msg_widen = execution_mt5.send_demo_sltp_modify(mt5, pos, new_sl=2620.0)
    assert not ok_widen and "RATCHET BLOCK" in msg_widen

    # Dời chặt SL lên 2652.0 (khóa lời) -> PHẢI ĐẠT!
    ok_tight, _ = execution_mt5.send_demo_sltp_modify(mt5, pos, new_sl=2652.0)
    assert ok_tight
    assert mt5.positions_get()[0].sl == 2652.0

    # 2. Tài khoản REAL -> tuyệt đối cấm sửa SL/TP
    mt5_real = execution_mt5.PaperMT5Adapter(balance=10_000.0, is_demo=False)
    mt5_real.order_send({"symbol": "XAUUSD", "type": mt5_real.ORDER_TYPE_BUY, "volume": 0.05, "sl": 2635.0, "tp": 2700.0, "magic": 1})
    ok_real, msg_real = execution_mt5.send_demo_sltp_modify(mt5_real, mt5_real.positions_get()[0], new_sl=2650.0)
    assert not ok_real and "DEMO" in msg_real


def test_position_manager_be_2r_day_trail_and_auto_r_journal(tmp_path):
    council, mt5, _ = _setup_council(tmp_path, muc=2)
    magic = int(council.nguong["magic"])

    # Mở lệnh XAUUSD MUA tại ask=2650.30, SL=2635.30 (1R = 15.0 USD, risk ~$75 trên 0.05 lot)
    r_open = mt5.order_send({
        "symbol": "XAUUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.05,
        "sl": 2635.30, "tp": 2725.30, "magic": magic, "comment": "ai-be2rtest",
    })
    position_manager.register_opened_trade(
        meta_path=council.state_dir / "trade_meta.json",
        ticket=r_open.order, proposal_id="be2rtest", broker_symbol="XAUUSD", canonical="XAUUSD",
        side="MUA", volume=0.05, entry=2650.30, sl_initial=2635.30, tp_initial=2725.30,
        risk_usd_initial=75.0, strategy="pa_d1_ema_pullback", exit_mode="be_2r",
    )

    # Giá tăng lên +2.1R (2650.30 + 31.5 = 2681.80) -> Position Manager PHẢI kích BE-2R dời SL về ~2651.05!
    mt5.set_tick("XAUUSD", 2681.80, 2682.10)
    rep1 = position_manager.sync_and_manage_positions(
        mt5, {}, council.nguong, council.state_dir, council.journal_dir
    )
    assert rep1["ok"] and len(rep1["actions"]) == 1
    assert rep1["actions"][0]["action"] == "BE_2R"
    assert mt5.positions_get()[0].sl >= 2651.0

    # Giá quay đầu chạm đúng SL hòa vốn mới -> vị thế đóng -> chu kỳ kế tự ghi journal/r-lenh.csv!
    mt5.set_tick("XAUUSD", 2650.90, 2651.20)
    assert len(mt5.positions_get()) == 0
    rep2 = position_manager.sync_and_manage_positions(
        mt5, {}, council.nguong, council.state_dir, council.journal_dir
    )
    assert rep2["journaled"] == 1
    j_csv = council.journal_dir / "r-lenh.csv"
    assert j_csv.exists()
    rows = list(csv.DictReader(j_csv.open("r", encoding="utf-8")))
    assert len(rows) == 1
    assert rows[0]["symbol"] == "XAUUSD"
    assert float(rows[0]["r"]) >= 0.0  # Hòa vốn dương nhờ BE-2R!


def test_non_blocking_parallel_telegram_approval_queue(tmp_path):
    council, mt5, gate = _setup_council(tmp_path, muc=2)
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)

    # Hai kèo đồng thời (XAUUSD và BTCUSD) -> đều vào hàng đợi song song KHÔNG CHẶN nhau!
    p1_data = {
        "ma": "XAUUSD", "khung": "D1", "thoi_diem_utc": now.isoformat().replace("+00:00", "Z"),
        "hanh_dong": "MUA", "entry": 2650.30, "sl": 2635.00, "tp": 2695.00,
        "phien_ban_prompt": council.PROMPT_VERSION, "chien_luoc": "pa_d1_inside_close",
        "ly_do_ngan": "Test parallel 1", "bang_chung_so": {"last_closed_bar": "2026-11-24", "exit_mode": "be_2r"},
    }
    p2_data = {
        "ma": "BTCUSD", "khung": "D1", "thoi_diem_utc": now.isoformat().replace("+00:00", "Z"),
        "hanh_dong": "MUA", "entry": 90025.00, "sl": 87000.00, "tp": 99100.00,
        "phien_ban_prompt": council.PROMPT_VERSION, "chien_luoc": "xau12_donchian_55_20",
        "ly_do_ngan": "Test parallel 2", "bang_chung_so": {"last_closed_bar": "2026-11-24", "exit_mode": "day_trail"},
    }
    f1 = tmp_path / "de_xuat" / "01.json"
    f2 = tmp_path / "de_xuat" / "02.json"
    f1.write_text(json.dumps(p1_data), encoding="utf-8")
    f2.write_text(json.dumps(p2_data), encoding="utf-8")

    r1 = council.process_proposal_file(f1, now_utc=now, non_blocking_approval=True)
    r2 = council.process_proposal_file(f2, now_utc=now, non_blocking_approval=True)
    assert r1["status"] == "CHO_DUYET" and r2["status"] == "CHO_DUYET"
    assert council.has_pending_approvals()
    assert mt5.order_send_calls == 0

    # Người dùng duyệt kèo #2 trước, hủy kèo #1 sau!
    gate.queued_commands = [("DUYET", r2["id"]), ("HUY", r1["id"])]
    out = council.process_pending_approvals(now_utc=now + timedelta(minutes=2))
    by_id = {x["id"]: x["status"] for x in out}
    assert by_id[r2["id"]] == "DA_KHOP"
    assert by_id[r1["id"]] == "HUY"
    assert not council.has_pending_approvals()
    assert len(mt5.positions_get()) == 1
    assert mt5.positions_get()[0].symbol == "BTCUSD"


def test_strategy_matrix_locks_unproven_symbols(tmp_path):
    council, _, _ = _setup_council(tmp_path, muc=1)
    wed_utc = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
    px = data_audit.simulate_tcu_prices(days=150, seed=77, symbols=["NZDUSD", "XAUUSD"])
    px.index = pd.date_range(end=pd.Timestamp("2026-11-24", tz="UTC"), periods=len(px), freq="D")
    ohlc = {
        "NZDUSD": data_audit.simulate_ohlc_from_close(px["NZDUSD"], seed=31),
        "XAUUSD": data_audit.simulate_ohlc_from_close(px["XAUUSD"], seed=32),
    }
    brief = council.run_agent1_data_audit(ohlc, now_utc=wed_utc)
    _, props = council.run_agent2_scan_proposals(ohlc, brief, now_utc=wed_utc)
    by_sym = {p["ma"]: p for p in props}
    # NZDUSD bị khóa trong config/strategy_matrix.json (0 tổ hợp đạt chuẩn 8 năm Exness) -> PHẢI DUNG_NGOAI!
    assert by_sym["NZDUSD"]["hanh_dong"] == "DUNG_NGOAI"
    assert by_sym["NZDUSD"]["chien_luoc"] == "locked_by_8y_audit"
