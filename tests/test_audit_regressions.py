"""Bộ test hồi quy (Regression Suite) khóa cứng toàn bộ lỗ hổng Critical/High đã tìm thấy trong Adversarial Audit."""
from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from core import (
    data_audit,
    execution_mt5,
    portfolio_risk as pr,
    pre_trade_gates,
    reconciler,
    telegram_gate,
)
from core.telegram_gate import LocalMockApprovalGate
from council.pipeline import (
    ZeroTrustCouncil,
    is_traditional_market_open_utc,
    max_stale_hours_for_symbol,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_council(tmp_path: Path, muc: int = 1, responses: list[str] | None = None):
    cfg_dst = tmp_path / "config"
    shutil.copytree(REPO_ROOT / "config", cfg_dst)
    ng = json.loads((cfg_dst / "nguong.json").read_text(encoding="utf-8-sig"))
    ng["muc"] = muc
    ng["ten_ma_broker"] = {k: k for k in ng.get("ten_ma_broker", {})}
    ng["khung_gian_spread_vn"] = []
    ng["khung_tranh_tin_ict"] = []
    (cfg_dst / "nguong.json").write_text(json.dumps(ng, ensure_ascii=False, indent=2), encoding="utf-8")
    mt5 = execution_mt5.PaperMT5Adapter(balance=10_000.0, is_demo=True)
    gate = LocalMockApprovalGate(responses=responses or [], stop_file=tmp_path / "STOP")
    return ZeroTrustCouncil(root_dir=tmp_path, mt5_adapter=mt5, approval_gate=gate), mt5, gate


def _prop(now_utc: datetime, **overrides) -> dict:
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
        "ly_do_ngan": "Regression test proposal",
    }
    base.update(overrides)
    return base


def _write_raw(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / "de_xuat" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_audit_muc_0_and_invalid_muc_are_fail_closed(tmp_path):
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)

    # muc == 0 phải ở SHADOW_OK, tuyệt đối không rơi xuống order_send!
    c0, mt5_0, _ = _make_council(tmp_path / "m0", muc=0)
    p0 = _write_raw(tmp_path / "m0", "p0.json", json.dumps(_prop(now)))
    r0 = c0.process_proposal_file(p0, now_utc=now)
    assert r0["status"] == "SHADOW_OK"
    assert mt5_0.order_send_calls == 0

    # muc == 99 (ngoài 0..3) phải FAIL-CLOSED + kích hoạt STOP
    c99, mt5_99, _ = _make_council(tmp_path / "m99", muc=99)
    p99 = _write_raw(tmp_path / "m99", "p99.json", json.dumps(_prop(now)))
    r99 = c99.process_proposal_file(p99, now_utc=now)
    assert r99["status"] == "CHAN"
    assert (tmp_path / "m99" / "STOP").exists()
    assert mt5_99.order_send_calls == 0


def test_audit_nan_and_infinity_rejected_by_strict_json(tmp_path):
    council, mt5, _ = _make_council(tmp_path, muc=2, responses=["DUYET"])
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
    bad_json = (
        '{"ma":"XAUUSD","khung":"D1","thoi_diem_utc":"2026-11-25T10:00:00Z",'
        '"hanh_dong":"MUA","entry":2650.3,"sl":NaN,"tp":Infinity,"phien_ban_prompt":"v1"}'
    )
    p = _write_raw(tmp_path, "nan_attack.json", bad_json)
    res = council.process_proposal_file(p, now_utc=now)
    assert res["status"] == "CHAN"
    assert mt5.order_send_calls == 0


def test_audit_dung_ngoai_cannot_smuggle_lot_or_non_null_entry(tmp_path):
    council, mt5, _ = _make_council(tmp_path, muc=2)
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)

    p_lot = _write_raw(
        tmp_path,
        "dn_lot.json",
        json.dumps(_prop(now, hanh_dong="DUNG_NGOAI", entry=None, sl=None, tp=None, lot=0.5)),
    )
    r1 = council.process_proposal_file(p_lot, now_utc=now)
    assert r1["status"] == "CHAN"
    assert "trường không cho phép" in r1["reason"]

    p_entry = _write_raw(
        tmp_path,
        "dn_entry.json",
        json.dumps(_prop(now + timedelta(minutes=1), hanh_dong="DUNG_NGOAI", entry=2650.0, sl=None, tp=None)),
    )
    r2 = council.process_proposal_file(p_entry, now_utc=now)
    assert r2["status"] == "CHAN"
    assert "null" in r2["reason"]
    assert mt5.order_send_calls == 0


def test_audit_reconciler_trung_preserves_khong_ro_and_catches_chan_rogue_and_old_deals(tmp_path):
    log_p = tmp_path / "luong.jsonl"
    stop_p = tmp_path / "STOP"
    mt5 = execution_mt5.PaperMT5Adapter(balance=10_000.0)
    magic = 20260701

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    old_iso = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(timespec="seconds")

    records = [
        # 1. KHONG_RO theo sau bởi TRUNG -> PHẢI giữ nguyên KHONG_RO!
        {"luc_utc": now_iso, "id": "unk11111", "trang_thai": "KHONG_RO", "chi_tiet": "timeout"},
        {"luc_utc": now_iso, "id": "unk11111", "trang_thai": "TRUNG", "chi_tiet": "dup"},
        # 2. Lệnh bị CHAN trong log nhưng lại có deal khớp trên MT5 -> PHẢI bắt là rogue_mt5_ids!
        {"luc_utc": now_iso, "id": "blk22222", "trang_thai": "CHAN", "chi_tiet": "blocked"},
        # 3. Lệnh DA_KHOP từ 10 ngày trước ngoài lookback 3 ngày -> KHÔNG báo missing giả!
        {"luc_utc": old_iso, "id": "old33333", "trang_thai": "DA_KHOP", "chi_tiet": "old deal"},
    ]
    log_p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    # Tiêm deal khớp lậu mang comment của lệnh đã bị CHAN
    mt5.order_send({
        "symbol": "XAUUSD",
        "type": mt5.ORDER_TYPE_BUY,
        "volume": 0.01,
        "sl": 2635.0,
        "tp": 2690.0,
        "magic": magic,
        "comment": "ai-blk22222",
    })

    rep = reconciler.reconcile_post_trade_three_way(log_p, mt5, magic=magic, stop_file=stop_p, lookback_days=3)
    assert not rep.ok
    assert "unk11111" in rep.unknown_state_ids
    assert "blk22222" in rep.rogue_mt5_ids
    assert "old33333" not in rep.missing_mt5_ids
    assert rep.stop_triggered and stop_p.exists()


def test_audit_per_bar_deduplication_prevents_24x7_loop_spam(tmp_path):
    council, _, _ = _make_council(tmp_path, muc=1)
    # Thứ Tư 10:00 UTC -> thị trường T2-T6 đang mở
    wed_utc = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
    px = data_audit.simulate_tcu_prices(days=150, seed=7, symbols=["XAUUSD", "BTCUSD"])
    px.index = pd.date_range(end=pd.Timestamp("2026-11-24", tz="UTC"), periods=len(px), freq="D")
    ohlc_map = {
        "XAUUSD": data_audit.simulate_ohlc_from_close(px["XAUUSD"], seed=11),
        "BTCUSD": data_audit.simulate_ohlc_from_close(px["BTCUSD"], seed=12),
    }

    s1 = council.run_cycle(ohlc_map, now_utc=wed_utc)
    assert s1["agent2_new_bar_proposals"] == 2
    assert not s1["stop_active"]
    assert s1["agent4_reconcile_ok"]

    # Chu kỳ 2 sau 5 phút trên CÙNG cây nến đóng D1 -> PHẢI deduplicate (0 đề xuất mới, không STOP!)
    s2 = council.run_cycle(ohlc_map, now_utc=wed_utc + timedelta(minutes=5))
    assert s2["agent2_new_bar_proposals"] == 0
    assert not s2["stop_active"]
    assert s2["agent4_reconcile_ok"]


def test_audit_dual_schedule_weekend_btc_only_and_stale_limits(tmp_path):
    sat_utc = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)  # Thứ Bảy UTC
    wed_utc = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)  # Thứ Tư UTC
    assert not is_traditional_market_open_utc(sat_utc)
    assert is_traditional_market_open_utc(wed_utc)
    assert max_stale_hours_for_symbol("BTCUSD", sat_utc) == 52.0
    assert max_stale_hours_for_symbol("XAUUSD", sat_utc) == 108.0
    assert max_stale_hours_for_symbol("XAUUSD", wed_utc) == 56.0

    council, _, _ = _make_council(tmp_path, muc=1)
    px = data_audit.simulate_tcu_prices(days=150, seed=9, symbols=["XAUUSD", "BTCUSD"])
    px.index = pd.date_range(end=pd.Timestamp("2026-11-27", tz="UTC"), periods=len(px), freq="D")
    ohlc_map = {
        "XAUUSD": data_audit.simulate_ohlc_from_close(px["XAUUSD"], seed=21),
        "BTCUSD": data_audit.simulate_ohlc_from_close(px["BTCUSD"], seed=22),
    }
    s_sat = council.run_cycle(ohlc_map, now_utc=sat_utc)
    assert not s_sat["trad_market_open"]
    assert s_sat["agent2_new_bar_proposals"] == 1
    assert s_sat["outcomes"][0]["file"].endswith("_BTCUSD_D1.json")


def test_audit_corrupt_state_files_fail_closed_with_stop(tmp_path):
    # Corrupt equity_dau_ngay.json -> phải raise + tạo STOP, không âm thầm reset
    c1, _, _ = _make_council(tmp_path / "eq", muc=1)
    (c1.logs_dir / "equity_dau_ngay.json").write_text("{corrupt json", encoding="utf-8")
    ok1, msg1 = c1._enforce_cycle_account_guards(datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc))
    assert not ok1 and "FAIL-CLOSED" in msg1
    assert (tmp_path / "eq" / "STOP").exists()

    # Corrupt high_water_mark.json -> phải raise + tạo STOP, không xóa drawdown lịch sử
    c2, _, _ = _make_council(tmp_path / "hwm", muc=1)
    c2.hwm_file.write_text('{"hwm": -50}', encoding="utf-8")
    ok2, msg2 = c2._enforce_cycle_account_guards(datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc))
    assert not ok2 and "FAIL-CLOSED" in msg2
    assert (tmp_path / "hwm" / "STOP").exists()


def test_audit_pass2_reruns_cro_after_telegram_wait(tmp_path):
    """Mô phỏng tài khoản bị sụt lỗ ngày > -2% trong lúc chờ con người gõ /duyet -> Pass 2 CRO phải chặn!"""
    council, mt5, _ = _make_council(tmp_path, muc=2)
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)

    class EquityDropDuringWaitGate(LocalMockApprovalGate):
        def wait_approval(self, proposal_id: str, timeout_sec: int) -> str:
            mt5.account.equity = 9_750.0  # Lỗ -2.5% xảy ra trong lúc chờ duyệt!
            return "DUYET"

    council.approval = EquityDropDuringWaitGate(stop_file=tmp_path / "STOP")
    p = _write_raw(tmp_path, "wait_drop.json", json.dumps(_prop(now)))
    res = council.process_proposal_file(p, now_utc=now)
    assert res["status"] == "CHAN"
    assert "CRO lần 2" in res["reason"] or "KILL SWITCH" in res["reason"]
    assert mt5.order_send_calls == 0
    assert (tmp_path / "STOP").exists()


def test_audit_price_normalization_filling_mode_and_tp_stops_level(tmp_path):
    mt5 = execution_mt5.PaperMT5Adapter()
    eur_info = mt5.symbol_info("EURUSD")
    assert execution_mt5.normalize_price(1.08123456, eur_info) == 1.08123

    # Broker chỉ hỗ trợ IOC (bit 2) dù config thích RETURN (bit 4) -> tự chọn IOC
    ioc_only = execution_mt5.SymbolInfo("XAUUSD", 100.0, 0.01, 0.01, 1.0, digits=2, filling_mode=2)
    assert execution_mt5.resolve_filling_mode(mt5, ioc_only, preferred="RETURN") == mt5.ORDER_FILLING_IOC
    fok_only = execution_mt5.SymbolInfo("XAUUSD", 100.0, 0.01, 0.01, 1.0, digits=2, filling_mode=1)
    assert execution_mt5.resolve_filling_mode(mt5, fok_only, preferred="RETURN") == mt5.ORDER_FILLING_FOK

    # Gate 6 chặn TP đặt quá gần (< trade_stops_level = 10 * 0.01 = 0.10)
    ng = json.loads((REPO_ROOT / "config" / "nguong.json").read_text(encoding="utf-8-sig"))
    ng["ten_ma_broker"] = {k: k for k in ng.get("ten_ma_broker", {})}
    ng["khung_gian_spread_vn"] = []
    ng["khung_tranh_tin_ict"] = []
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
    bad_tp_prop = _prop(now, tp=2650.35)  # live ask=2650.30, khoảng cách TP chỉ 0.05 < 0.10
    g = pre_trade_gates.run_ten_pre_trade_gates(
        bad_tp_prop, mt5, ng, orders_sent_today=0, equity_day_file=tmp_path / "eq_day.json", now_utc=now
    )
    assert not g.passed
    assert any("TP gần hơn" in r for r in g.reasons)


def test_audit_multi_position_mtm_redact_secrets_and_effective_leverage():
    # 1. Multi-position MTM: cập nhật tick BTCUSD không được xóa lãi/lỗ thả nổi của XAUUSD!
    mt5 = execution_mt5.PaperMT5Adapter(balance=10_000.0)
    mt5.order_send({"symbol": "XAUUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.10, "sl": 2600.0, "tp": 2750.0, "magic": 1})
    mt5.order_send({"symbol": "BTCUSD", "type": mt5.ORDER_TYPE_BUY, "volume": 0.05, "sl": 80000.0, "tp": 100000.0, "magic": 1})
    # XAUUSD tăng +10 USD (+100 USD lãi nổi), đồng thời BTCUSD đang mang spread mở (-25 * 0.05 = -1.25 USD)
    mt5.set_tick("XAUUSD", 2660.30, 2660.60)
    assert mt5.account.equity == 10_098.75
    # Sau đó cập nhật tick BTCUSD tăng +200 USD (ask ban đầu 90025 -> bid 90225 => +10 USD lãi nổi)
    mt5.set_tick("BTCUSD", 90225.0, 90250.0)
    # Tổng equity PHẢI cộng cả 2 vị thế (+100 + +10 = 10,110)
    assert mt5.account.equity == 10_110.0

    # 2. Redact secrets che sạch Telegram URL, token & sk- key
    dirty = "Error at https://api.telegram.org/bot123456789:AAFakeSecretToken_1234567890abcdef/getUpdates key=sk-proj1234567890abcdefghij"
    clean = telegram_gate.redact_secrets(dirty)
    assert "123456789:AAFake" not in clean
    assert "sk-proj1234567890" not in clean
    assert "<REDACTED>" in clean

    # 3. CRO Tầng 4 chặn đòn bẩy hiệu dụng > 3.0× (SL siêu chặt 2 USD trên XAUUSD 2650 -> notional 13.25×)
    policy = json.loads((REPO_ROOT / "config" / "risk_policy.json").read_text(encoding="utf-8-sig"))
    v_lev = pr.evaluate_cro_verdict("XAUUSD", "MUA", 2650.0, 2648.0, 10_000, 10_000, 0.0, [], policy)
    assert v_lev.decision == "VETO"
    assert any("đòn bẩy hiệu dụng" in r for r in v_lev.reasons)

    # 4. EWMA Volatility thuần nhân quả: đổi lợi suất ở t=50 KHÔNG làm đổi vol ở t=0..50!
    rng = np.random.default_rng(123)
    r1 = pd.Series(rng.normal(0.0, 0.01, 100))
    r2 = r1.copy()
    r2.iloc[50:] = 0.25  # cú sốc khổng lồ ở tương lai
    v1 = pr.ewma_volatility(r1)
    v2 = pr.ewma_volatility(r2)
    assert np.allclose(v1.iloc[:51].values, v2.iloc[:51].values, atol=1e-12)


def test_audit_usd_base_fx_sizing_usdjpy_and_usdcad():
    from core import sizing

    # USDJPY tại 159.34, SL 157.84 (dist=1.50 JPY), equity=$5,000, risk=1% ($50)
    # tick_size=0.001, tick_value_loss=0.627589 USD -> loss/lot = 1500 * 0.627589 = $941.38 -> 0.05 lot (~$47.07)
    lot, risk = sizing.calc_dual_conservative_lot(
        equity_usd=5_000.0,
        risk_pct=0.01,
        entry_live=159.34,
        stop=157.84,
        contract_size=100_000.0,
        tick_size=0.001,
        tick_value_loss=0.627589,
        max_lot_cap=0.20,
        quote_to_usd=1.0 / 157.84,
    )
    assert lot == 0.05
    assert 45.0 <= risk <= 50.0


def test_audit_stop_reason_dedup_and_mt5_ensure_connected(tmp_path):
    # 1. append_stop_reason không spam lặp cùng 1 lý do liên tiếp, nhưng vẫn nối thêm lý do mới khác biệt
    stop_p = tmp_path / "STOP"
    pre_trade_gates.append_stop_reason(stop_p, "MT5 mất kết nối")
    pre_trade_gates.append_stop_reason(stop_p, "MT5 mất kết nối")
    pre_trade_gates.append_stop_reason(stop_p, "MT5 mất kết nối")
    pre_trade_gates.append_stop_reason(stop_p, "Lỗ ngày vượt -2%")
    lines = [ln for ln in stop_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    assert "MT5 mất kết nối" in lines[0]
    assert "Lỗ ngày vượt -2%" in lines[1]

    # 2. LiveMT5Adapter.ensure_connected() tự shutdown + initialize khi ống IPC đứt (positions_get trả None)
    class _FakeBrokenMT5:
        ACCOUNT_TRADE_MODE_DEMO = 0
        def __init__(self):
            self.reinit_calls = 0
            self.connected_now = False
        def initialize(self, path=None):
            self.reinit_calls += 1
            self.connected_now = True
            return True
        def shutdown(self):
            self.connected_now = False
        def terminal_info(self):
            return execution_mt5.TerminalInfo(path="C:/MT5", connected=self.connected_now)
        def account_info(self):
            return execution_mt5.AccountInfo(trade_mode=0, balance=5000.0, equity=5000.0) if self.connected_now else None
        def positions_get(self):
            return [] if self.connected_now else None

    adapter = execution_mt5.LiveMT5Adapter.__new__(execution_mt5.LiveMT5Adapter)
    adapter._mt5 = _FakeBrokenMT5()
    adapter.expected_terminal_dir = None
    adapter._last_init_path = None
    assert adapter.ensure_connected() is True
    assert adapter._mt5.reinit_calls == 1
    # Gọi lần 2 khi đã nối ổn -> không re-initialize thừa
    assert adapter.ensure_connected() is True
    assert adapter._mt5.reinit_calls == 1


def test_audit_fx_cross_and_global_index_multi_currency_sizing():
    from core import sizing

    # 1. EURJPY (quote=JPY): entry=174.46, SL=172.96 (1.50 JPY), tick=0.001/0.62675 USD -> ~0.05 lot
    lot_ej, risk_ej = sizing.calc_dual_conservative_lot(
        equity_usd=5_000.0, risk_pct=0.01, entry_live=174.46, stop=172.96,
        contract_size=100_000.0, tick_size=0.001, tick_value_loss=0.62675,
        max_lot_cap=0.20, quote_to_usd=0.62675 / 100.0,
    )
    assert lot_ej == 0.05
    assert 45.0 <= risk_ej <= 50.0

    # 2. JP225 (Nikkei 225, quote=JPY, cs=1, vmin=3.0): entry=58896, SL=58016 (880 pts), tick=0.1/0.00063 -> ~9.0 lot
    lot_jp, risk_jp = sizing.calc_dual_conservative_lot(
        equity_usd=5_000.0, risk_pct=0.01, entry_live=58896.0, stop=58016.0,
        contract_size=1.0, tick_size=0.1, tick_value_loss=0.00063,
        max_lot_cap=25.0, volume_step=0.01, volume_min=3.0, quote_to_usd=0.00063 / 0.1,
    )
    assert lot_jp >= 3.0 and risk_jp <= 50.0

    # 3. DE30 (DAX, quote=EUR, cs=1, vmin=0.07): entry=25498, SL=25198 (300 pts), tick=0.1/0.10935 -> 0.15 lot
    lot_de, risk_de = sizing.calc_dual_conservative_lot(
        equity_usd=5_000.0, risk_pct=0.01, entry_live=25498.0, stop=25198.0,
        contract_size=1.0, tick_size=0.1, tick_value_loss=0.10935,
        max_lot_cap=1.0, volume_step=0.01, volume_min=0.07, quote_to_usd=0.10935 / 0.1,
    )
    assert lot_de == 0.15
    assert 45.0 <= risk_de <= 50.0
