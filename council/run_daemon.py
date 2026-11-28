"""Continuous 24/7 Runner cho Hội đồng Giao dịch Đa-Agent (D:\trading-ai) — Post-Audit Hardened v2.

Bảo vệ vận hành 24/7:
- Single-instance lockfile (`state/daemon.lock` với `msvcrt` Windows lock) chống chạy 2 cửa sổ đồng thời!
- Nếu `--mode mt5-demo` hoặc kết nối MT5 Demo thật (`is_live_mt5=True`): dùng đúng `ten_ma_broker`,
  hiệu chỉnh lệch giờ máy chủ broker so với UTC, và TUYỆT ĐỐI KHÔNG rơi nhầm xuống giá giả lập!
- Ở chế độ `paper-live`: tách file CSV mô phỏng (`*_d1_paper.csv`) khỏi CSV MT5 thật, luôn đồng bộ
  `PaperMT5Adapter.set_tick()` theo nến đóng mới nhất, dùng seed tất định `zlib.crc32`, và lấy nến đóng
  BTCUSD thật 24/7 từ Binance Public API.
- Bọc `try/except Exception` trong vòng lặp để lỗi mạng tạm thời không bao giờ làm chết tiến trình 24/7.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import data_audit, execution_mt5
from core.pre_trade_gates import atomic_write_text, strict_json_loads
from core.telegram_gate import LocalMockApprovalGate, TelegramApprovalGate, redact_secrets
from council import auditor_agent3
from council.pipeline import ZeroTrustCouncil
from strategies import proven_d1_suite as strat


class SingleInstanceLock:
    """Khóa độc quyền 1 tiến trình trên Windows (`msvcrt`) chống TOCTOU khi vô tình mở 2 cửa sổ daemon."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fh = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.lock_path.open("a+", encoding="utf-8")
        if os.name == "nt":
            import msvcrt

            try:
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                self._fh.close()
                self._fh = None
                raise SystemExit(
                    f"FAIL-CLOSED: Đã có một tiến trình Council Daemon khác đang giữ khóa {self.lock_path}!"
                ) from exc
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(f"pid={os.getpid()} started={datetime.now(timezone.utc).isoformat()}\n")
        self._fh.flush()

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            self._fh.close()
        finally:
            self._fh = None


def _estimate_mt5_server_offset_hours(mt5_mod: Any, broker_symbol: str) -> int:
    """Ước lượng độ lệch giờ máy chủ broker MT5 so với UTC thực (thường +2h đông / +3h hè)."""
    tick = mt5_mod.symbol_info_tick(broker_symbol)
    if tick is None or not getattr(tick, "time", 0):
        return 0
    diff_hours = round((float(tick.time) - time.time()) / 3600.0)
    return diff_hours if -12 <= diff_hours <= 14 else 0


def _sync_paper_tick(mt5_adapter: Any, sym: str, close_price: float) -> None:
    if isinstance(mt5_adapter, execution_mt5.PaperMT5Adapter):
        spread_half = {
            "XAUUSD": 0.15,
            "USOIL": 0.015,
            "BTCUSD": 12.0,
            "GBPUSD": 0.00008,
            "EURUSD": 0.00006,
        }.get(sym, 0.01)
        mt5_adapter.set_tick(sym, close_price - spread_half, close_price + spread_half)


def _load_market_feeds(
    root: Path,
    mt5_adapter: Any,
    nguong: dict[str, Any],
    is_live_mt5: bool,
) -> dict[str, pd.DataFrame]:
    """Đọc nến D1 ĐÃ ĐÓNG cho 5 mã.
    - Khi `is_live_mt5=True`: CHỈ đọc từ MT5 Demo qua `ten_ma_broker`, hiệu chỉnh offset giờ server -> UTC,
      TUYỆT ĐỐI KHÔNG rơi sang dữ liệu giả lập nếu MT5 trả rỗng!
    - Khi Paper-Live: đọc CSV MT5 thật (nếu có) + Binance Public API 24/7 cho BTCUSD + bộ mô phỏng tách tên riêng
      `*_d1_paper.csv`, luôn đồng bộ `PaperMT5Adapter.set_tick()` để không bao giờ lệch giá khi restart!
    """
    data_dir = root / "data"
    data_dir.mkdir(exist_ok=True)
    broker_map: dict[str, str] = nguong.get("ten_ma_broker", {})
    symbols = list(broker_map.keys()) or ["XAUUSD", "USOIL", "BTCUSD", "GBPUSD", "EURUSD"]
    ohlc_map: dict[str, pd.DataFrame] = {}

    if is_live_mt5:
        import MetaTrader5 as mt5

        for sym in symbols:
            b_sym = broker_map.get(sym, sym)
            mt5.symbol_select(b_sym, True)
            # Bắt đầu từ vị trí 1 để BỎ CÂY NẾN ĐANG CHẠY (chống repaint tuyệt đối!)
            rates = mt5.copy_rates_from_pos(b_sym, mt5.TIMEFRAME_D1, 1, 300)
            if rates is not None and len(rates) > 0:
                offset_h = _estimate_mt5_server_offset_hours(mt5, b_sym)
                df = pd.DataFrame(rates)
                df["time_utc"] = pd.to_datetime(df["time"] - offset_h * 3600, unit="s", utc=True)
                df = df.set_index("time_utc")[["open", "high", "low", "close", "tick_volume"]]
                df.to_csv(data_dir / f"{sym.lower()}_d1_mt5.csv")
                ohlc_map[sym] = df
        # Fail-Closed: tuyệt đối không rơi xuống giả lập khi đang ở chế độ MT5 Demo thật!
        return ohlc_map

    # Chế độ Paper-Live: ưu tiên BTCUSD thật từ Binance Public API 24/7
    if "BTCUSD" in symbols:
        try:
            btc_df = data_audit.fetch_binance_public_ohlc("BTCUSDT", interval="1d", limit=250)
            if not btc_df.empty:
                btc_df.to_csv(data_dir / "btcusd_d1_live_public.csv")
                ohlc_map["BTCUSD"] = btc_df
                _sync_paper_tick(mt5_adapter, "BTCUSD", float(btc_df["close"].iloc[-1]))
        except Exception:
            pass

    # Đọc CSV MT5 thật nếu người dùng đã xuất vào data/*_d1_mt5.csv
    for sym in symbols:
        if sym in ohlc_map:
            continue
        csv_p = data_dir / f"{sym.lower()}_d1_mt5.csv"
        if csv_p.exists():
            try:
                df_csv = data_audit.load_mt5_csv(csv_p)
                if not df_csv.empty:
                    ohlc_map[sym] = df_csv
                    _sync_paper_tick(mt5_adapter, sym, float(df_csv["close"].iloc[-1]))
            except Exception:
                pass

    # Điền các mã hàng hóa/FX còn thiếu bằng dữ liệu paper tách riêng (seed tất định zlib.crc32, cập nhật tới hôm qua UTC)
    missing_syms = [s for s in symbols if s not in ohlc_map]
    if missing_syms:
        sim_px = data_audit.simulate_tcu_prices(days=300, seed=20261127, symbols=missing_syms)
        end_day = pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(days=1)
        sim_px.index = pd.bdate_range(end=end_day, periods=len(sim_px), tz="UTC")
        for sym in missing_syms:
            det_seed = zlib.crc32(sym.encode("utf-8")) % 100000
            df_ohlc = data_audit.simulate_ohlc_from_close(sim_px[sym], seed=det_seed)
            ohlc_map[sym] = df_ohlc
            # Ghi ra *_d1_paper.csv (KHÔNG đè lên file thật *_d1_mt5.csv!)
            if sym == "XAUUSD":
                df_ohlc.to_csv(data_dir / "xauusd_d1_paper.csv")
            _sync_paper_tick(mt5_adapter, sym, float(df_ohlc["close"].iloc[-1]))

    return ohlc_map


def _run_startup_agent3_audit(root: Path) -> dict:
    """Agent 3 chạy kiểm toán 7 Cổng Hủy Diệt lúc khởi động — ƯU TIÊN DỮ LIỆU THẬT 8 NĂM EXNESS!"""
    data_dir = root / "data"
    real_cols: dict[str, pd.Series] = {}
    for sym in ("XAUUSD", "BTCUSD", "GBPUSD"):
        p = data_dir / f"{sym.lower()}_d1_exness_8y.csv"
        if p.exists():
            try:
                df_r = data_audit.load_mt5_csv(p)
                if len(df_r) >= 800:
                    real_cols[sym] = df_r["close"]
            except Exception:
                pass
    if len(real_cols) == 3:
        px = pd.DataFrame(real_cols).ffill().dropna()
        data_source = f"EXNESS_REAL_8Y ({len(px)} bars: {str(px.index[0])[:10]} -> {str(px.index[-1])[:10]})"
        min_wf = 0.25
    else:
        px = data_audit.simulate_tcu_prices(days=1000, seed=42, symbols=["XAUUSD", "USOIL", "BTCUSD"])
        data_source = "SIMULATED_FALLBACK"
        min_wf = -0.20

    verdict = auditor_agent3.audit_portfolio_strategy(
        strategy_name="qm02_tsmom_invvol_voltarget",
        weight_fn=strat.qm02_tsmom_invvol_voltarget,
        prices=px,
        param_grid={"lookback": [90, 120, 180], "vol_window": [30, 60]},
        kills_it_min_wf_sharpe=min_wf,
        cost_bps_1x=15.0,
        swap_bps_per_day=0.5,
        trials_m=6,
        registry_csv=root / "logs" / "experiments_registry.csv",
    )
    out_path = root / "reports" / "agent3_startup_audit.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "strategy_name": verdict.strategy_name,
        "data_source": data_source,
        "code_sha256": verdict.code_sha256,
        "audited_at_utc": verdict.audited_at_utc,
        "verdict": verdict.verdict,
        "gates": [{"id": g.gate_id, "name": g.name, "status": g.status, "evidence": g.evidence} for g in verdict.gates],
        "metrics_1x": verdict.metrics_1x,
        "metrics_2x": verdict.metrics_2x,
    }
    atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="TCU Zero-Trust 7-Agent Trading & Cross-Audit Council Daemon")
    parser.add_argument("--mode", choices=["auto", "mt5-demo", "paper-live"], default="auto")
    parser.add_argument("--interval", type=int, default=300, help="Chu kỳ lặp tính bằng giây (mặc định 300s = 5 phút)")
    parser.add_argument("--once", action="store_true", help="Chạy 1 chu kỳ rồi dừng")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    nguong = strict_json_loads((ROOT / "config" / "nguong.json").read_text(encoding="utf-8-sig"))

    # Khóa độc quyền 1 tiến trình (chống chạy trùng 2 cửa sổ gây race condition!)
    lock = SingleInstanceLock(ROOT / "state" / "daemon.lock")
    lock.acquire()

    mt5_adapter: Any = None
    try:
        is_live_mt5 = False
        expected_dir = nguong.get("thu_muc_terminal_demo")
        if args.mode in ("auto", "mt5-demo"):
            try:
                live = execution_mt5.LiveMT5Adapter(expected_terminal_dir=expected_dir if args.mode == "mt5-demo" else None)
                if live.initialize():
                    mt5_adapter = live
                    is_live_mt5 = True
                    print("[COUNCIL] Đã kết nối Terminal MT5 DEMO thật (Verified ACCOUNT_TRADE_MODE_DEMO).")
                elif args.mode == "mt5-demo":
                    raise SystemExit("FAIL-CLOSED: Không khởi tạo được Terminal MT5 Demo. Hãy mở MT5 Demo trước.")
                else:
                    mt5_adapter = execution_mt5.PaperMT5Adapter(state_file=ROOT / "state" / "paper_mt5_state.json")
                    print("[COUNCIL] Chưa thấy Terminal MT5 Demo đang mở -> chuyển sang Paper-MT5 Demo + Live Public Feed (Shadow Mode).")
            except Exception as exc:
                if args.mode == "mt5-demo":
                    raise SystemExit(f"FAIL-CLOSED MT5 Demo: {exc}")
                mt5_adapter = execution_mt5.PaperMT5Adapter(state_file=ROOT / "state" / "paper_mt5_state.json")
                print(f"[COUNCIL] Chuyển sang Paper-MT5 Demo + Live Public Feed ({type(exc).__name__}).")
        else:
            mt5_adapter = execution_mt5.PaperMT5Adapter(state_file=ROOT / "state" / "paper_mt5_state.json")
            print("[COUNCIL] Khởi chạy chế độ Paper-MT5 Demo + Live Public Feed.")

        tok = os.environ.get("TL_BOT_TOKEN", "").strip()
        cid = os.environ.get("TL_CHAT_ID", "").strip()
        if tok and cid and "YOUR_" not in tok and "YOUR_" not in cid:
            gate = TelegramApprovalGate(stop_file=ROOT / "STOP")
            try:
                gate.startup_drain()
            except Exception as exc:
                print(f"[Telegram] Cảnh báo startup_drain: {type(exc).__name__}")
        else:
            gate = LocalMockApprovalGate(stop_file=ROOT / "STOP")

        a3 = _run_startup_agent3_audit(ROOT)
        print(f"[AGENT 3 STARTUP AUDIT] strategy={a3['strategy_name']} verdict={a3['verdict']} sha={a3['code_sha256']}")

        council = ZeroTrustCouncil(root_dir=ROOT, mt5_adapter=mt5_adapter, approval_gate=gate)
        heartbeat_file = ROOT / "state" / "daemon_heartbeat.json"

        cycle_num = 0
        while True:
            cycle_num += 1
            now_utc = datetime.now(timezone.utc)
            try:
                if is_live_mt5 and hasattr(mt5_adapter, "ensure_connected"):
                    reconn_ok = mt5_adapter.ensure_connected()
                    if not reconn_ok:
                        print(f"[CYCLE #{cycle_num}] Cảnh báo: MT5 Demo tạm ngắt kết nối (đang chờ nối lại)...", flush=True)
                ohlc_map = _load_market_feeds(ROOT, mt5_adapter, nguong, is_live_mt5)
                summary = council.run_cycle(ohlc_map, now_utc=now_utc)
                heartbeat = {
                    "pid": os.getpid(),
                    "mode": "MT5_DEMO_LIVE" if is_live_mt5 else "PAPER_MT5_LIVE_SHADOW",
                    "cycle": cycle_num,
                    "last_cycle_utc": summary["timestamp_utc"],
                    "last_cycle_vn": summary["timestamp_vn"],
                    "stop_active": summary["stop_active"],
                    "drift_status": summary["agent6_drift_status"],
                    "reconcile_ok": summary["agent4_reconcile_ok"],
                    "symbols_loaded": sorted(ohlc_map.keys()),
                    "new_bar_proposals": summary["agent2_new_bar_proposals"],
                    "interval_sec": args.interval,
                    "last_error": None,
                }
                atomic_write_text(heartbeat_file, json.dumps(heartbeat, ensure_ascii=False, indent=2))
                print(
                    f"[CYCLE #{cycle_num} | {summary['timestamp_vn']}] mode={heartbeat['mode']} | "
                    f"data_safe={summary['agent1_data_safe']} | new_proposals={summary['agent2_new_bar_proposals']} | "
                    f"reconcile={summary['agent4_reconcile_ok']} | drift={summary['agent6_drift_status']} | "
                    f"STOP={summary['stop_active']}",
                    flush=True,
                )
            except Exception as exc:
                err_safe = redact_secrets(f"{type(exc).__name__}: {exc}")
                print(f"[CYCLE #{cycle_num} ERROR] {err_safe}", flush=True)
                atomic_write_text(
                    heartbeat_file,
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "cycle": cycle_num,
                            "last_cycle_utc": now_utc.isoformat(timespec="seconds"),
                            "last_error": err_safe,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
            if args.once:
                break
            # Ngủ tiết kiệm CPU; nhưng nếu đang có kèo chờ /duyet trên Telegram thì poll nhanh mỗi 5 giây!
            sleep_total = max(10, args.interval)
            slept = 0
            while slept < sleep_total:
                step = 5 if council.has_pending_approvals() else min(30, sleep_total - slept)
                time.sleep(step)
                slept += step
                if council.has_pending_approvals():
                    try:
                        if is_live_mt5 and hasattr(mt5_adapter, "ensure_connected"):
                            mt5_adapter.ensure_connected()
                        p_res = council.process_pending_approvals(now_utc=datetime.now(timezone.utc))
                        if p_res:
                            print(f"[TELEGRAM QUEUE] Đã xử lý {len(p_res)} lệnh duyệt song song: {p_res}", flush=True)
                    except Exception as p_exc:
                        print(f"[TELEGRAM QUEUE WARN] {type(p_exc).__name__}", flush=True)
    except KeyboardInterrupt:
        print("[COUNCIL] Dừng an toàn theo tín hiệu KeyboardInterrupt.")
    finally:
        if mt5_adapter is not None:
            mt5_adapter.shutdown()
        lock.release()


if __name__ == "__main__":
    main()
