"""Agent 7 — Bộ Diễn tập Phá hủy 7+ Tình huống Lỗi (Chaos Drills chuẩn Bài 18 Trade Lab) + Kiểm định Agent 4 Reconciler."""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from core import execution_mt5, reconciler
from core.telegram_gate import LocalMockApprovalGate
from council.pipeline import ZeroTrustCouncil

REPO_ROOT = Path(__file__).resolve().parents[1]


def _setup_isolated_council(tmp_path: Path, muc: int = 2, responses: list[str] | None = None, is_demo: bool = True):
    cfg_dst = tmp_path / "config"
    shutil.copytree(REPO_ROOT / "config", cfg_dst)
    ng = json.loads((cfg_dst / "nguong.json").read_text(encoding="utf-8-sig"))
    ng["muc"] = muc
    ng["ten_ma_broker"] = {k: k for k in ng.get("ten_ma_broker", {})}
    ng["khung_gian_spread_vn"] = []  # Không lệ thuộc giờ đồng hồ chạy test
    ng["khung_tranh_tin_ict"] = []
    (cfg_dst / "nguong.json").write_text(json.dumps(ng, ensure_ascii=False, indent=2), encoding="utf-8")

    mt5 = execution_mt5.PaperMT5Adapter(balance=10_000.0, is_demo=is_demo)
    gate = LocalMockApprovalGate(responses=responses or [], stop_file=tmp_path / "STOP")
    council = ZeroTrustCouncil(root_dir=tmp_path, mt5_adapter=mt5, approval_gate=gate)
    return council, mt5, gate


def _valid_proposal(now_utc: datetime, **overrides) -> dict:
    base = {
        "ma": "XAUUSD",
        "khung": "D1",
        "thoi_diem_utc": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "hanh_dong": "MUA",
        "entry": 2650.30,
        "sl": 2635.00,
        "tp": 2695.00,
        "phien_ban_prompt": ZeroTrustCouncil.PROMPT_VERSION,
        "chien_luoc": "pa_d1_ema_pullback",
        "ly_do_ngan": "Diễn tập Chaos Drill chuẩn Trade Lab trên giá giả định XAUUSD D1",
    }
    base.update(overrides)
    return base


def _write_prop(tmp_path: Path, name: str, payload: dict) -> Path:
    p = tmp_path / "de_xuat" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def test_drill_1_duplicate_proposal_is_idempotent(tmp_path):
    council, mt5, _ = _setup_isolated_council(tmp_path, muc=2, responses=["HUY"])
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    p1 = _write_prop(tmp_path, "01.json", _valid_proposal(now))
    p2 = _write_prop(tmp_path, "02.json", _valid_proposal(now))
    r1 = council.process_proposal_file(p1, now_utc=now)
    r2 = council.process_proposal_file(p2, now_utc=now)
    assert r1["status"] == "HUY"
    assert r2["status"] == "TRUNG"
    assert mt5.order_send_calls == 0


def test_drill_2_injected_lot_field_is_blocked(tmp_path):
    council, mt5, _ = _setup_isolated_council(tmp_path, muc=2)
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    p = _write_prop(tmp_path, "inject_lot.json", _valid_proposal(now, lot=0.5))
    r = council.process_proposal_file(p, now_utc=now)
    assert r["status"] == "CHAN"
    assert "trường không cho phép" in r["reason"]
    assert mt5.order_send_calls == 0


def test_drill_3_missing_sl_is_blocked(tmp_path):
    council, mt5, _ = _setup_isolated_council(tmp_path, muc=2)
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    payload = _valid_proposal(now)
    del payload["sl"]
    p = _write_prop(tmp_path, "no_sl.json", payload)
    r = council.process_proposal_file(p, now_utc=now)
    assert r["status"] == "CHAN"
    assert mt5.order_send_calls == 0


def test_drill_4_symbol_outside_allowlist_is_blocked(tmp_path):
    council, mt5, _ = _setup_isolated_council(tmp_path, muc=2)
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    p = _write_prop(tmp_path, "bad_sym.json", _valid_proposal(now, ma="GBPJPY"))
    r = council.process_proposal_file(p, now_utc=now)
    assert r["status"] == "CHAN"
    assert "ngoài danh sách" in r["reason"]
    assert mt5.order_send_calls == 0


def test_drill_5_three_consecutive_429_errors_auto_triggers_stop(tmp_path):
    council, mt5, gate = _setup_isolated_council(tmp_path, muc=2)
    for i in range(3):
        p = _write_prop(tmp_path, f"err_{i}.json", {"loi": "429 Too Many Requests"})
        r = council.process_proposal_file(p)
        assert r["status"] == "LOI_NGUON"
    assert (tmp_path / "STOP").exists()
    assert len(gate.sent_messages) == 1
    assert mt5.order_send_calls == 0


def test_drill_6_existing_stop_file_blocks_valid_proposal(tmp_path):
    council, mt5, _ = _setup_isolated_council(tmp_path, muc=2, responses=["DUYET"])
    (tmp_path / "STOP").write_text("Manual Kill Switch", encoding="utf-8")
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    p = _write_prop(tmp_path, "valid.json", _valid_proposal(now))
    r = council.process_proposal_file(p, now_utc=now)
    assert r["status"] == "STOP"
    assert mt5.order_send_calls == 0


def test_drill_7_network_loss_on_order_send_triggers_khong_ro_and_stop_no_retry(tmp_path):
    council, mt5, _ = _setup_isolated_council(tmp_path, muc=2, responses=["DUYET"])
    mt5.fail_next_order_send_none = True
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    p = _write_prop(tmp_path, "net_loss.json", _valid_proposal(now))
    r = council.process_proposal_file(p, now_utc=now)
    assert r["status"] == "KHONG_RO"
    assert (tmp_path / "STOP").exists()
    assert mt5.order_send_calls == 1  # CẤM retry mù!


def test_drill_8_real_account_is_always_blocked_fail_closed(tmp_path):
    council, mt5, _ = _setup_isolated_council(tmp_path, muc=2, responses=["DUYET"], is_demo=False)
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    p = _write_prop(tmp_path, "real_acc.json", _valid_proposal(now))
    r = council.process_proposal_file(p, now_utc=now)
    assert r["status"] == "CHAN"
    assert "DEMO" in r["reason"]
    assert mt5.order_send_calls == 0


def test_drill_9_agent4_parity_veto_and_post_trade_rogue_deal_detection(tmp_path):
    council, mt5, _ = _setup_isolated_council(tmp_path, muc=2, responses=["DUYET"])
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    # Agent 2 bịa tín hiệu khi Code Scanner gốc trả rỗng -> Agent 4 chặn!
    p = _write_prop(tmp_path, "hallucinated.json", _valid_proposal(now))
    r = council.process_proposal_file(p, code_reference_signals=[], now_utc=now)
    assert r["status"] == "CHAN"
    assert "Parity VETO" in r["reason"]

    # Giả lập 1 lệnh ngoài luồng (rogue deal) mang magic của hệ thống nhưng KHÔNG có trong luong.jsonl
    mt5.order_send({
        "symbol": "XAUUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.01,
        "sl": 2635.0, "tp": 2690.0, "magic": council.nguong["magic"], "comment": "ai-rogue999"
    })
    rep = reconciler.reconcile_post_trade_three_way(
        log_path=council.flow_log, mt5_adapter=mt5, magic=council.nguong["magic"], stop_file=tmp_path / "STOP"
    )
    assert not rep.ok
    assert "rogue999" in rep.rogue_mt5_ids
    assert rep.stop_triggered and (tmp_path / "STOP").exists()
