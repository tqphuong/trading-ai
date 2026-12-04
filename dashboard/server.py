"""TCU Zero-Trust Council — Localhost View & Control Dashboard Server (127.0.0.1:8765).

Bảo mật Zero-Trust:
- Chỉ lắng nghe trên 127.0.0.1 (không mở ra mạng ngoài).
- Kiểm tra Host/Origin chặt trên mọi lệnh POST để chống CSRF.
- KHÔNG BAO GIỜ gọi order_send trực tiếp (mọi lệnh vẫn đi qua 7 Agent + 10 Cổng Firewall).
- KHÔNG BAO GIỜ đọc hoặc trả bí mật từ `.env`; mọi log đi qua `redact_secrets()`.
- Mọi thay đổi cấu hình đều khóa trần Hiến pháp (risk <= 1.0%, lỗ ngày <= 2.0%, ghi nguyên tử).
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.pre_trade_gates import ICT, append_stop_reason, atomic_write_text, strict_json_loads
from core.telegram_gate import TelegramApprovalGate, redact_secrets
from council.pipeline import is_traditional_market_open_utc

_MT5_LOCK = threading.Lock()
_MT5_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_PYTEST_STATE: dict[str, Any] = {"running": False, "last_run_vn": None, "passed": None, "summary": "Chưa chạy từ dashboard", "output": ""}
_PYTEST_LOCK = threading.Lock()


def _is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok and code.value == STILL_ACTIVE)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _read_json_safe(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def _read_daemon_pid(root: Path) -> int | None:
    lock_p = root / "state" / "daemon.lock"
    if lock_p.exists():
        try:
            txt = lock_p.read_text(encoding="utf-8", errors="ignore")
            for tok in txt.split():
                if tok.startswith("pid="):
                    pid = int(tok.split("=", 1)[1])
                    if _is_pid_alive(pid):
                        return pid
        except Exception:
            pass
    hb = _read_json_safe(root / "state" / "daemon_heartbeat.json", {})
    if isinstance(hb, dict) and hb.get("pid"):
        pid = int(hb["pid"])
        if _is_pid_alive(pid):
            return pid
    return None


def _read_live_mt5_snapshot(root: Path, nguong: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """Đọc snapshot chỉ-đọc từ Exness MT5 Demo thật (cache 2s, có khóa luồng an toàn)."""
    now = time.time()
    with _MT5_LOCK:
        if not force and _MT5_CACHE["data"] is not None and (now - _MT5_CACHE["ts"]) < 2.0:
            return _MT5_CACHE["data"]

        snap: dict[str, Any] = {
            "connected": False,
            "error": None,
            "account": None,
            "terminal": None,
            "symbols": {},
            "positions": [],
            "deals_7d": [],
            "all_deals": [],
        }
        try:
            import MetaTrader5 as mt5

            path = os.environ.get("TL_MT5_PATH", "").strip('"')
            ok = mt5.initialize(path) if path else mt5.initialize()
            if not ok:
                snap["error"] = f"MT5 chưa mở hoặc lỗi kết nối: {mt5.last_error()}"
            else:
                try:
                    acc = mt5.account_info()
                    term = mt5.terminal_info()
                    snap["connected"] = bool(term and term.connected)
                    if acc:
                        snap["account"] = {
                            "login": int(acc.login),
                            "server": str(acc.server),
                            "is_demo": bool(acc.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO),
                            "balance": round(float(acc.balance), 2),
                            "equity": round(float(acc.equity), 2),
                            "profit": round(float(acc.profit), 2),
                            "margin": round(float(acc.margin), 2),
                            "margin_free": round(float(acc.margin_free), 2),
                            "currency": str(acc.currency),
                            "leverage": int(acc.leverage),
                        }
                    if term:
                        snap["terminal"] = {
                            "path": str(term.path),
                            "connected": bool(term.connected),
                            "trade_allowed": bool(term.trade_allowed),
                            "tradeapi_disabled": bool(getattr(term, "tradeapi_disabled", False)),
                        }

                    broker_map: dict[str, str] = nguong.get("ten_ma_broker", {})
                    broker_to_can = {b: c for c, b in broker_map.items()}
                    for sym, b_sym in broker_map.items():
                        mt5.symbol_select(b_sym, True)
                        info = mt5.symbol_info(b_sym)
                        tick = mt5.symbol_info_tick(b_sym)
                        if info and tick:
                            spr = round(float(tick.ask) - float(tick.bid), int(info.digits))
                            snap["symbols"][sym] = {
                                "canonical": sym,
                                "broker": b_sym,
                                "bid": round(float(tick.bid), int(info.digits)),
                                "ask": round(float(tick.ask), int(info.digits)),
                                "spread": spr,
                                "max_spread": float(nguong.get("tran_spread_gia", {}).get(sym, 0.0)),
                                "digits": int(info.digits),
                                "contract_size": float(info.trade_contract_size),
                                "trade_mode": int(info.trade_mode),
                                "tick_time_utc": datetime.fromtimestamp(int(tick.time), tz=timezone.utc).isoformat(timespec="seconds"),
                            }

                    magic = int(nguong.get("magic", 0))
                    raw_pos = mt5.positions_get() or []
                    for p in raw_pos:
                        s_info = mt5.symbol_info(p.symbol)
                        cs = float(getattr(s_info, "trade_contract_size", 0.0) or 0.0) if s_info else 0.0
                        t_sz = float(getattr(s_info, "trade_tick_size", 0.0) or getattr(s_info, "point", 0.0) or 0.0) if s_info else 0.0
                        t_vl = float(getattr(s_info, "trade_tick_value_loss", 0.0) or 0.0) if s_info else 0.0
                        risk_usd = 0.0
                        if float(p.sl) > 0:
                            if t_sz > 0 and t_vl > 0:
                                risk_usd = (abs(float(p.price_open) - float(p.sl)) / t_sz) * t_vl * float(p.volume)
                            elif cs > 0:
                                risk_usd = abs(float(p.price_open) - float(p.sl)) * float(p.volume) * cs
                        snap["positions"].append({
                            "ticket": int(p.ticket),
                            "symbol": str(p.symbol),
                            "canonical": broker_to_can.get(str(p.symbol), str(p.symbol)),
                            "side": "MUA" if int(p.type) == 0 else "BAN",
                            "volume": float(p.volume),
                            "price_open": float(p.price_open),
                            "price_current": float(p.price_current),
                            "sl": float(p.sl),
                            "tp": float(p.tp),
                            "profit": round(float(p.profit), 2),
                            "swap": round(float(getattr(p, "swap", 0.0)), 2),
                            "risk_usd": round(risk_usd, 2),
                            "magic": int(p.magic),
                            "is_council": int(p.magic) == magic,
                            "comment": redact_secrets(str(p.comment)),
                            "time_vn": datetime.fromtimestamp(int(p.time), tz=timezone.utc).astimezone(ICT).strftime("%Y-%m-%d %H:%M"),
                        })

                    now_ts = int(time.time())
                    raw_all_deals = mt5.history_deals_get(0, now_ts + 86400) or []
                    sorted_all = sorted(raw_all_deals, key=lambda x: (int(x.time), int(x.ticket)))
                    for d in sorted_all:
                        d_type = int(getattr(d, "type", -1))
                        d_entry = int(getattr(d, "entry", -1))
                        snap["all_deals"].append({
                            "ticket": int(d.ticket),
                            "type": d_type,
                            "entry": d_entry,
                            "symbol": str(d.symbol),
                            "side": "MUA" if d_type == 0 else ("BAN" if d_type == 1 else ("NAP/RUT" if d_type == 2 else "KHAC")),
                            "volume": float(d.volume),
                            "price": float(d.price),
                            "profit": round(float(d.profit), 2),
                            "commission": round(float(getattr(d, "commission", 0.0)), 2),
                            "swap": round(float(getattr(d, "swap", 0.0)), 2),
                            "magic": int(d.magic),
                            "comment": redact_secrets(str(d.comment)),
                            "time": int(d.time),
                            "time_vn": datetime.fromtimestamp(int(d.time), tz=timezone.utc).astimezone(ICT).strftime("%Y-%m-%d %H:%M"),
                        })

                    raw_deals = [d for d in sorted_all if int(d.time) >= now_ts - 7 * 86400 and int(getattr(d, "type", -1)) in (0, 1)]
                    for d in reversed(raw_deals[-20:]):
                        snap["deals_7d"].append({
                            "ticket": int(d.ticket),
                            "symbol": str(d.symbol),
                            "side": "MUA" if int(d.type) == 0 else "BAN",
                            "volume": float(d.volume),
                            "price": float(d.price),
                            "profit": round(float(d.profit), 2),
                            "commission": round(float(getattr(d, "commission", 0.0)), 2),
                            "swap": round(float(getattr(d, "swap", 0.0)), 2),
                            "magic": int(d.magic),
                            "comment": redact_secrets(str(d.comment)),
                            "time_vn": datetime.fromtimestamp(int(d.time), tz=timezone.utc).astimezone(ICT).strftime("%Y-%m-%d %H:%M"),
                        })
                finally:
                    mt5.shutdown()
        except Exception as exc:
            snap["error"] = redact_secrets(f"{type(exc).__name__}: {exc}")

        _MT5_CACHE["ts"] = now
        _MT5_CACHE["data"] = snap
        return snap


def _compute_mql5_analytics(
    root: Path,
    acc: dict[str, Any],
    positions: list[dict[str, Any]],
    all_deals: list[dict[str, Any]],
    magic: int,
    dd_pct: float,
    port_heat_pct: float,
    r_journal_stats: dict[str, Any],
    now_utc: datetime,
) -> dict[str, Any]:
    """Tính toàn bộ số liệu & đường cong tài khoản chuẩn MQL5 Signals từ lịch sử MT5 thật."""
    balance_now = float(acc.get("balance", 0.0) or 0.0)
    equity_now = float(acc.get("equity", 0.0) or 0.0)
    margin_now = float(acc.get("margin", 0.0) or 0.0)
    floating_now = float(acc.get("profit", round(equity_now - balance_now, 2)) or 0.0)

    initial_deposit = 0.0
    deposits = 0.0
    withdrawals = 0.0
    closed_trades: list[dict[str, Any]] = []
    trade_deals_all: list[dict[str, Any]] = []

    running_bal = 0.0
    growth_factor = 1.0
    curve: list[dict[str, Any]] = []
    first_ts: int | None = None
    seen_initial = False

    for d in all_deals:
        d_type = int(d.get("type", -1))
        d_entry = int(d.get("entry", -1))
        ts = int(d.get("time", 0) or 0)
        if first_ts is None and ts > 0:
            first_ts = ts
        pnl_net = round(float(d.get("profit", 0.0)) + float(d.get("commission", 0.0)) + float(d.get("swap", 0.0)), 2)

        if d_type == 2:  # DEAL_TYPE_BALANCE (Nạp / Rút)
            if not seen_initial and float(d.get("profit", 0.0)) > 0:
                seen_initial = True
                initial_deposit = round(float(d["profit"]), 2)
                running_bal += initial_deposit
                curve.append({
                    "time": ts,
                    "time_vn": d.get("time_vn", ""),
                    "label": "Nạp đầu",
                    "growth_pct": 0.0,
                    "balance": round(running_bal, 2),
                    "equity": round(running_bal, 2),
                    "pnl_usd": 0.0,
                    "event": f"Initial Deposit +${initial_deposit:,.2f}",
                })
            else:
                amt = float(d.get("profit", 0.0))
                if amt >= 0:
                    deposits += amt
                    ev_txt = f"Nạp thêm +${amt:,.2f}"
                else:
                    withdrawals += abs(amt)
                    ev_txt = f"Rút tiền -${abs(amt):,.2f}"
                running_bal += amt
                curve.append({
                    "time": ts,
                    "time_vn": d.get("time_vn", ""),
                    "label": "Nạp/Rút",
                    "growth_pct": round((growth_factor - 1.0) * 100.0, 2),
                    "balance": round(running_bal, 2),
                    "equity": round(running_bal, 2),
                    "pnl_usd": 0.0,
                    "event": ev_txt,
                })
        elif d_type in (0, 1):
            is_council = int(d.get("magic", 0) or 0) == magic
            trade_row = {
                **d,
                "net_profit": pnl_net,
                "is_council": is_council,
            }
            trade_deals_all.append(trade_row)
            # Lệnh đóng hoặc đóng một phần (entry 1=OUT, 2=INOUT, 3=OUT_BY) hoặc có net pnl khác 0
            if d_entry in (1, 2, 3) or abs(pnl_net) > 1e-9:
                base_before = max(running_bal, 1.0)
                if running_bal > 0:
                    growth_factor *= max(0.01, 1.0 + pnl_net / base_before)
                running_bal += pnl_net
                closed_trades.append(trade_row)
                curve.append({
                    "time": ts,
                    "time_vn": d.get("time_vn", ""),
                    "label": str(d.get("symbol", "")),
                    "growth_pct": round((growth_factor - 1.0) * 100.0, 2),
                    "balance": round(running_bal, 2),
                    "equity": round(running_bal, 2),
                    "pnl_usd": pnl_net,
                    "event": f"{d.get('symbol')} {d.get('side')} ({pnl_net:+.2f}$)",
                })
        elif d_type in (3, 4, 5, 6) and abs(pnl_net) > 1e-9:
            base_before = max(running_bal, 1.0)
            if running_bal > 0:
                growth_factor *= max(0.01, 1.0 + pnl_net / base_before)
            running_bal += pnl_net

    # Fallback khi chưa kết nối MT5 (ví dụ chạy unit test)
    if initial_deposit <= 0 and balance_now > 0:
        initial_deposit = round(balance_now, 2)
        running_bal = balance_now

    # Ghi & đọc snapshot equity 15 phút/lần vào logs/equity_history.jsonl để vẽ đường cong mượt cả khi đang giữ lệnh mở
    hist_file = root / "logs" / "equity_history.jsonl"
    now_ts = int(now_utc.timestamp())
    snaps: list[dict[str, Any]] = []
    if hist_file.exists():
        for ln in hist_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not ln.strip():
                continue
            try:
                snaps.append(json.loads(ln))
            except Exception:
                continue

    net_deposit = initial_deposit + deposits - withdrawals
    total_profit = round(equity_now - net_deposit, 2) if net_deposit > 0 else round(floating_now, 2)
    closed_profit = round(sum(t["net_profit"] for t in closed_trades), 2)
    # Growth % chuẩn MQL5 (time-weighted trên số dư thực trước khi cộng thả nổi)
    base_eq_denom = max(balance_now, initial_deposit, 1.0)
    live_growth_factor = growth_factor * max(0.01, 1.0 + floating_now / base_eq_denom) if (equity_now > 0 and net_deposit > 0) else growth_factor
    growth_pct = round((live_growth_factor - 1.0) * 100.0, 2) if net_deposit > 0 else 0.0

    if equity_now > 0:
        last_snap_ts = int(snaps[-1].get("time", 0)) if snaps else 0
        if (now_ts - last_snap_ts) >= 900 or not snaps:
            new_snap = {
                "time": now_ts,
                "time_vn": now_utc.astimezone(ICT).strftime("%Y-%m-%d %H:%M"),
                "balance": round(balance_now, 2),
                "equity": round(equity_now, 2),
                "growth_pct": growth_pct,
                "margin_load_pct": round((margin_now / equity_now) * 100.0, 2) if equity_now > 0 else 0.0,
            }
            try:
                hist_file.parent.mkdir(parents=True, exist_ok=True)
                with hist_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(new_snap, ensure_ascii=False) + "\n")
                snaps.append(new_snap)
            except OSError:
                pass

    # Gộp các mốc equity snapshot vào đường cong nếu chưa có hoặc nằm sau deal cuối
    last_deal_t = curve[-1]["time"] if curve else 0
    for sn in snaps[-120:]:
        st = int(sn.get("time", 0) or 0)
        if st > last_deal_t:
            curve.append({
                "time": st,
                "time_vn": sn.get("time_vn", ""),
                "label": str(sn.get("time_vn", ""))[5:16],
                "growth_pct": float(sn.get("growth_pct", 0.0)),
                "balance": float(sn.get("balance", balance_now)),
                "equity": float(sn.get("equity", equity_now)),
                "pnl_usd": round(float(sn.get("equity", equity_now)) - float(sn.get("balance", balance_now)), 2),
                "event": "Snapshot định kỳ",
            })

    if equity_now > 0 and (not curve or abs(curve[-1]["equity"] - equity_now) > 0.01 or abs(now_ts - curve[-1]["time"]) > 60):
        curve.append({
            "time": now_ts,
            "time_vn": now_utc.astimezone(ICT).strftime("%Y-%m-%d %H:%M"),
            "label": "Hiện tại",
            "growth_pct": growth_pct,
            "balance": round(balance_now, 2),
            "equity": round(equity_now, 2),
            "pnl_usd": round(floating_now, 2),
            "event": f"Live Equity (${equity_now:,.2f})",
        })

    # Tính Max Drawdown & Max Deposit Load trên đường cong
    peak_eq = 0.0
    max_curve_dd = dd_pct
    for pt in curve:
        eq_p = float(pt.get("equity", 0.0) or 0.0)
        if eq_p > peak_eq:
            peak_eq = eq_p
        if peak_eq > 0 and eq_p > 0:
            max_curve_dd = max(max_curve_dd, ((peak_eq - eq_p) / peak_eq) * 100.0)
    curr_margin_load = round((margin_now / equity_now) * 100.0, 2) if equity_now > 0 else 0.0
    max_deposit_load = max([curr_margin_load] + [float(sn.get("margin_load_pct", 0.0) or 0.0) for sn in snaps])

    # Thống kê lệnh đóng + lệnh mở
    n_closed = len(closed_trades)
    wins = [t["net_profit"] for t in closed_trades if t["net_profit"] > 0]
    losses = [t["net_profit"] for t in closed_trades if t["net_profit"] < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_pct = round((len(wins) / n_closed) * 100.0, 1) if n_closed > 0 else (100.0 if floating_now > 0 and positions else 0.0)
    loss_pct = round((len(losses) / n_closed) * 100.0, 1) if n_closed > 0 else 0.0

    # Algo trading % tính trên cả lệnh đã thực hiện + vị thế mở
    algo_pool = closed_trades if closed_trades else (trade_deals_all or positions)
    algo_count = sum(1 for x in algo_pool if int(x.get("magic", 0) or 0) == magic or bool(x.get("is_council")))
    algo_pct = round((algo_count / len(algo_pool)) * 100.0, 1) if algo_pool else 100.0

    days_active = max(1.0, (now_ts - first_ts) / 86400.0) if first_ts and now_ts > first_ts else 1.0
    weeks_active = max(1, int(round(days_active / 7.0)))
    activity_pct = round(min(100.0, max(len(positions) * 8.0, (len(algo_pool) / days_active) * 25.0)), 1) if algo_pool else 0.0

    radar = [
        {"key": "algo", "label": f"Algo trading: {algo_pct:.1f}%", "value": min(100.0, algo_pct)},
        {"key": "profit_trades", "label": f"Profit Trades: {win_pct:.1f}%", "value": min(100.0, win_pct)},
        {"key": "loss_trades", "label": f"Loss Trades: {loss_pct:.1f}%", "value": min(100.0, loss_pct)},
        {"key": "activity", "label": f"Trading activity: {activity_pct:.1f}%", "value": min(100.0, activity_pct)},
        {"key": "deposit_load", "label": f"Max deposit load: {max_deposit_load:.1f}%", "value": min(100.0, max_deposit_load)},
        {"key": "drawdown", "label": f"Max drawdown: {max_curve_dd:.1f}%", "value": min(100.0, max_curve_dd)},
    ]

    return {
        "summary": {
            "initial_deposit": round(initial_deposit, 2),
            "deposits": round(deposits, 2),
            "withdrawals": round(withdrawals, 2),
            "net_deposit": round(net_deposit, 2),
            "balance": round(balance_now, 2),
            "equity": round(equity_now, 2),
            "closed_profit": round(closed_profit, 2),
            "floating_profit": round(floating_now, 2),
            "total_profit": round(total_profit, 2),
            "growth_pct": growth_pct,
            "algo_pct": algo_pct,
            "win_pct": win_pct,
            "loss_pct": loss_pct,
            "total_trades": n_closed,
            "open_trades": len(positions),
            "win_trades": len(wins),
            "loss_trades": len(losses),
            "profit_factor": profit_factor,
            "expected_payoff": round(closed_profit / n_closed, 2) if n_closed > 0 else round(floating_now, 2),
            "best_trade_usd": round(max(wins), 2) if wins else round(max([0.0] + [float(p.get("profit", 0.0)) for p in positions]), 2),
            "worst_trade_usd": round(min(losses), 2) if losses else round(min([0.0] + [float(p.get("profit", 0.0)) for p in positions]), 2),
            "avg_win_usd": round(sum(wins) / len(wins), 2) if wins else 0.0,
            "avg_loss_usd": round(sum(losses) / len(losses), 2) if losses else 0.0,
            "max_drawdown_pct": round(max_curve_dd, 2),
            "max_deposit_load_pct": round(max_deposit_load, 2),
            "curr_deposit_load_pct": curr_margin_load,
            "portfolio_heat_pct": round(port_heat_pct, 2),
            "activity_pct": activity_pct,
            "weeks_active": weeks_active,
            "days_active": round(days_active, 1),
            "first_trade_vn": datetime.fromtimestamp(first_ts, tz=timezone.utc).astimezone(ICT).strftime("%Y-%m-%d %H:%M") if first_ts else "",
            "r_count": r_journal_stats.get("count", 0),
            "r_total": r_journal_stats.get("total_r", 0.0),
        },
        "radar": radar,
        "curve": curve,
        "history": list(reversed(trade_deals_all)),
    }


def build_dashboard_state(root: Path, read_live_mt5: bool = True) -> dict[str, Any]:
    """Tổng hợp toàn bộ trạng thái 7 Agent, MT5 Demo, Rủi ro CRO và Log (chỉ-đọc, không lộ bí mật)."""
    load_dotenv(root / ".env")
    now_utc = datetime.now(timezone.utc)
    now_vn = now_utc.astimezone(ICT)

    nguong = _read_json_safe(root / "config" / "nguong.json", {}) or {}
    risk_policy = _read_json_safe(root / "config" / "risk_policy.json", {}) or {}
    strategy_matrix_raw = _read_json_safe(root / "config" / "strategy_matrix.json", {}) or {}
    approved_matrix: dict[str, list[dict[str, Any]]] = strategy_matrix_raw.get("approved_matrix", {})
    heartbeat = _read_json_safe(root / "state" / "daemon_heartbeat.json", {}) or {}
    council_status = _read_json_safe(root / "reports" / "council_status.json", {}) or {}
    market_brief = _read_json_safe(root / "state" / "market_brief.json", {}) or {}
    last_bars = _read_json_safe(root / "state" / "last_processed_bar.json", {}) or {}
    trade_meta = _read_json_safe(root / "state" / "trade_meta.json", {}) or {}
    pending_map = _read_json_safe(root / "state" / "pending_approvals.json", {}) or {}
    agent3_audit = _read_json_safe(root / "reports" / "agent3_startup_audit.json", {}) or {}
    hwm_data = _read_json_safe(root / "state" / "high_water_mark.json", {}) or {}
    day_eq_data = _read_json_safe(root / "logs" / "equity_dau_ngay.json", {}) or {}

    stop_file = root / "STOP"
    stop_active = stop_file.exists()
    stop_reasons = (
        [redact_secrets(line) for line in stop_file.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip()]
        if stop_active
        else []
    )

    daemon_pid = _read_daemon_pid(root)
    mt5_snap = _read_live_mt5_snapshot(root, nguong) if read_live_mt5 else {
        "connected": False, "error": "MT5 live polling disabled", "account": None, "terminal": None, "symbols": {}, "positions": [], "deals_7d": []
    }

    # Tính các chỉ số rủi ro CRO realtime (Daily PnL, Drawdown, Portfolio Heat, Cluster Heat)
    acc = mt5_snap.get("account") or council_status.get("account") or {}
    equity = float(acc.get("equity", 0.0) or 0.0)
    balance = float(acc.get("balance", 0.0) or 0.0)
    margin_free = float(acc.get("margin_free", 0.0) or 0.0)
    hwm = float(hwm_data.get("hwm", equity) or equity)
    day_start_eq = float(day_eq_data.get("equity", equity) or equity)

    risk_mode = str(nguong.get("risk_mode", "pct_equity")).lower()
    virtual_bankroll = float(nguong.get("virtual_bankroll_usd", 0.0) or 0.0)
    risk_per_trade_usd = float(nguong.get("risk_per_trade_usd", 20.0) or 20.0)
    risk_basis_usd = max(equity, virtual_bankroll) if (risk_mode == "fixed_usd" and virtual_bankroll > 0) else equity

    daily_pnl_usd = round(equity - day_start_eq, 2) if day_start_eq > 0 else 0.0
    daily_base_usd = max(day_start_eq, virtual_bankroll) if (risk_mode == "fixed_usd" and virtual_bankroll > 0) else day_start_eq
    daily_pnl_pct = round(((equity - day_start_eq) / daily_base_usd) * 100.0, 2) if daily_base_usd > 0 else 0.0
    dd_pct = round(max(0.0, (hwm - equity) / hwm) * 100.0, 2) if hwm > 0 else 0.0

    council_positions = [p for p in mt5_snap.get("positions", []) if p.get("is_council")]
    port_heat_usd = round(sum(float(p.get("risk_usd", 0.0)) for p in council_positions), 2)
    port_heat_pct = round((port_heat_usd / risk_basis_usd) * 100.0, 2) if risk_basis_usd > 0 else 0.0

    cluster_heats: dict[str, float] = {}
    for cname, members in risk_policy.get("factor_clusters", {}).items():
        c_usd = sum(float(p.get("risk_usd", 0.0)) for p in council_positions if p.get("canonical") in members)
        cluster_heats[cname] = round((c_usd / risk_basis_usd) * 100.0, 2) if risk_basis_usd > 0 else 0.0

    # Đọc 40 dòng log gần nhất từ logs/luong.jsonl
    flow_events: list[dict[str, Any]] = []
    flow_path = root / "logs" / "luong.jsonl"
    if flow_path.exists():
        lines = [ln for ln in flow_path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        for ln in reversed(lines[-40:]):
            try:
                rec = json.loads(ln)
                dt_vn = ""
                if rec.get("luc_utc"):
                    dt_vn = datetime.fromisoformat(str(rec["luc_utc"]).replace("Z", "+00:00")).astimezone(ICT).strftime("%m-%d %H:%M:%S")
                flow_events.append({
                    "time_vn": dt_vn,
                    "id": str(rec.get("id", "")),
                    "status": str(rec.get("trang_thai", "")),
                    "detail": redact_secrets(str(rec.get("chi_tiet", ""))),
                })
            except Exception:
                continue

    # Tổng hợp bảng đa thị trường (kết hợp live tick MT5 + Agent 1 brief + last closed bar + Kiểm toán 8 năm)
    watchlist: list[dict[str, Any]] = []
    nhom_map: dict[str, str] = nguong.get("nhom_ma", {})
    for sym, b_sym in nguong.get("ten_ma_broker", {}).items():
        live_s = mt5_snap.get("symbols", {}).get(sym, {})
        brief_s = market_brief.get("symbols", {}).get(sym, {})
        spr = live_s.get("spread")
        max_spr = float(nguong.get("tran_spread_gia", {}).get(sym, 0.0))
        app_list = approved_matrix.get(sym, []) if approved_matrix else []
        last_d1 = str(last_bars.get(sym, brief_s.get("last_bar_utc", "")))[:10]
        last_h4 = str(last_bars.get(f"{sym}:H4", ""))[:16].replace("T", " ")
        watchlist.append({
            "canonical": sym,
            "broker": b_sym,
            "category": nhom_map.get(sym, "Khác"),
            "bid": live_s.get("bid"),
            "ask": live_s.get("ask"),
            "spread": spr,
            "max_spread": max_spr,
            "spread_ok": (spr is not None and spr <= max_spr) if spr is not None else None,
            "contract_size": live_s.get("contract_size", nguong.get("contract_size_fallback", {}).get(sym)),
            "ewma_vol_pct": round(float(brief_s.get("ewma_vol_annual", 0.0)) * 100.0, 1) if brief_s.get("ewma_vol_annual") is not None else None,
            "data_safe": brief_s.get("safe"),
            "last_bar": last_h4 or last_d1,
            "stale_hours": brief_s.get("stale_hours"),
            "audit_approved": len(app_list) > 0 if approved_matrix else True,
            "audit_exit": app_list[0].get("exit_mode") if app_list else None,
            "audit_strategy": app_list[0].get("strategy") if app_list else None,
            "audit_timeframes": sorted({str(x.get("timeframe", "D1")) for x in app_list}),
            "audit_pf": app_list[0].get("pf") if app_list else None,
            "fits_20usd": any(bool(x.get("fits_20usd", True)) for x in app_list),
            "audit_count": len(app_list),
        })

    # Gắn thêm thông tin Position Manager (R hiện tại, chế độ BE-2R/Day-Trail) vào danh sách vị thế mở
    enriched_positions = []
    for p in mt5_snap.get("positions", []):
        m = trade_meta.get(str(p.get("ticket")), {})
        ep = dict(p)
        ep["r_current"] = m.get("r_current")
        ep["exit_mode"] = m.get("exit_mode", "be_2r")
        ep["be_done"] = bool(m.get("be_done", False))
        ep["trail_count"] = int(m.get("trail_count", 0))
        ep["strategy"] = m.get("strategy", "")
        enriched_positions.append(ep)

    pending_list = []
    for pid, item in (pending_map.items() if isinstance(pending_map, dict) else []):
        pr = item.get("proposal", {})
        pending_list.append({
            "id": pid,
            "symbol": pr.get("ma"),
            "side": pr.get("hanh_dong"),
            "entry": pr.get("entry"),
            "sl": pr.get("sl"),
            "tp": pr.get("tp"),
            "lot": item.get("lot_approved"),
            "risk_usd": item.get("risk_usd"),
            "exit_mode": item.get("exit_mode", "be_2r"),
            "expires_at_utc": item.get("expires_at_utc"),
        })

    r_journal_stats = {"count": 0, "total_r": 0.0}
    r_csv = root / "journal" / "r-lenh.csv"
    if r_csv.exists():
        import csv as _csv
        r_vals = []
        with r_csv.open("r", encoding="utf-8-sig") as f:
            for row in _csv.DictReader(f):
                try:
                    r_vals.append(float(row["r"]))
                except (KeyError, ValueError):
                    pass
        r_journal_stats = {"count": len(r_vals), "total_r": round(sum(r_vals), 2)}

    tok = os.environ.get("TL_BOT_TOKEN", "").strip()
    cid = os.environ.get("TL_CHAT_ID", "").strip()
    tg_configured = bool(tok and cid and "YOUR_" not in tok and "YOUR_" not in cid)

    brief_md_path = root / "reports" / "council_brief.md"
    brief_md = redact_secrets(brief_md_path.read_text(encoding="utf-8", errors="ignore")) if brief_md_path.exists() else ""

    mql5_analytics = _compute_mql5_analytics(
        root=root,
        acc=acc,
        positions=enriched_positions,
        all_deals=mt5_snap.get("all_deals", []),
        magic=int(nguong.get("magic", 0)),
        dd_pct=dd_pct,
        port_heat_pct=port_heat_pct,
        r_journal_stats=r_journal_stats,
        now_utc=now_utc,
    )

    return {
        "server_time_vn": now_vn.strftime("%Y-%m-%d %H:%M:%S +07:00"),
        "trad_market_open": is_traditional_market_open_utc(now_utc),
        "daemon": {
            "running": daemon_pid is not None,
            "pid": daemon_pid,
            "mode": heartbeat.get("mode", "UNKNOWN"),
            "cycle": heartbeat.get("cycle", 0),
            "last_cycle_vn": heartbeat.get("last_cycle_vn"),
            "interval_sec": heartbeat.get("interval_sec", 300),
            "last_error": redact_secrets(str(heartbeat.get("last_error"))) if heartbeat.get("last_error") else None,
        },
        "stop": {
            "active": stop_active,
            "reasons": stop_reasons[-10:],
        },
        "telegram": {
            "configured": tg_configured,
        },
        "account": {
            "connected": mt5_snap.get("connected", False),
            "error": mt5_snap.get("error"),
            "login": acc.get("login"),
            "server": acc.get("server"),
            "is_demo": acc.get("is_demo", acc.get("demo", False)),
            "balance": balance,
            "equity": equity,
            "margin": float(acc.get("margin", 0.0) or 0.0),
            "margin_free": margin_free,
            "floating_pnl": acc.get("profit", round(equity - balance, 2)),
            "currency": acc.get("currency", "USD"),
            "leverage": acc.get("leverage"),
            "hwm": round(hwm, 2),
            "day_start_equity": round(day_start_eq, 2),
            "day_start_date": day_eq_data.get("ngay"),
            "daily_pnl_usd": daily_pnl_usd,
            "daily_pnl_pct": daily_pnl_pct,
            "drawdown_pct": dd_pct,
            "terminal": mt5_snap.get("terminal"),
        },
        "risk": {
            "autonomy_level": int(nguong.get("muc", 1)),
            "risk_mode": risk_mode,
            "risk_per_trade_usd": risk_per_trade_usd,
            "risk_per_trade_usd_by_symbol": nguong.get("risk_per_trade_usd_by_symbol", {}),
            "virtual_bankroll_usd": virtual_bankroll,
            "risk_basis_usd": round(risk_basis_usd, 2),
            "max_collateral_risk_pct": float(nguong.get("max_collateral_risk_pct", 8.0)),
            "min_free_margin_multiplier": float(nguong.get("min_free_margin_multiplier", 2.0)),
            "timeframes": [str(x).upper() for x in nguong.get("timeframes", ["D1"])],
            "max_risk_per_trade_pct": float(nguong.get("rui_ro_toi_da_moi_lenh_phan_tram", 1.0)),
            "max_daily_loss_pct": float(nguong.get("tran_lo_ngay_phan_tram", 2.0)),
            "max_positions": int(nguong.get("so_vi_the_toi_da", 3)),
            "open_council_positions": len(council_positions),
            "max_orders_per_day": int(nguong.get("tran_lenh_moi_ngay", 3)),
            "approval_timeout_min": int(nguong.get("han_duyet_phut", 10)),
            "portfolio_heat_usd": port_heat_usd,
            "portfolio_heat_pct": port_heat_pct,
            "max_portfolio_heat_pct": round(float(risk_policy.get("portfolio_limits", {}).get("max_portfolio_heat_pct", 0.04)) * 100.0, 2),
            "max_cluster_heat_pct": round(float(risk_policy.get("portfolio_limits", {}).get("max_cluster_heat_pct", 0.02)) * 100.0, 2),
            "cluster_heats_pct": cluster_heats,
        },
        "agents": {
            "agent1_data_safe": market_brief.get("all_safe", council_status.get("agent1_data_safe")),
            "agent2_symbols_count": len(nguong.get("ten_ma_broker", {})),
            "agent3_verdict": agent3_audit.get("verdict", "N/A"),
            "agent3_data_source": agent3_audit.get("data_source", ""),
            "agent3_strategy": agent3_audit.get("strategy_name", ""),
            "agent3_gates": agent3_audit.get("gates", []),
            "agent4_reconcile_ok": council_status.get("agent4_reconcile_ok"),
            "agent6_drift_status": council_status.get("agent6_drift_status", "N/A"),
            "agent6_out_of_band": council_status.get("agent6_out_of_band", []),
            "agent6_secret_leaks": council_status.get("agent6_secret_leaks", 0),
        },
        "watchlist": watchlist,
        "positions": enriched_positions,
        "pending_approvals": pending_list,
        "r_journal": r_journal_stats,
        "deals_7d": mt5_snap.get("deals_7d", []),
        "flow_events": flow_events,
        "brief_md": brief_md,
        "mql5": mql5_analytics,
        "pytest": dict(_PYTEST_STATE),
    }


def start_daemon_process(root: Path, mode: str = "mt5-demo", interval: int = 300) -> dict[str, Any]:
    existing_pid = _read_daemon_pid(root)
    if existing_pid is not None:
        return {"ok": True, "message": f"Daemon đã đang chạy (PID {existing_pid})", "pid": existing_pid}

    py_exe = root / ".venv" / "Scripts" / "python.exe"
    if not py_exe.exists():
        py_exe = Path(sys.executable)

    log_out = root / "logs" / "daemon_console.log"
    log_out.parent.mkdir(parents=True, exist_ok=True)
    fh = log_out.open("a", encoding="utf-8")

    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS

    proc = subprocess.Popen(
        [str(py_exe), "-m", "council.run_daemon", "--mode", mode, "--interval", str(max(30, int(interval)))],
        cwd=str(root),
        stdout=fh,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
        close_fds=True,
    )
    time.sleep(0.6)
    return {"ok": True, "message": f"Đã khởi động Daemon ({mode}, chu kỳ {interval}s, PID {proc.pid})", "pid": proc.pid}


def stop_daemon_process(root: Path) -> dict[str, Any]:
    pid = _read_daemon_pid(root)
    if pid is None:
        return {"ok": True, "message": "Daemon hiện không chạy."}
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10)
        else:
            os.kill(pid, 15)
        time.sleep(0.5)
        return {"ok": True, "message": f"Đã dừng Daemon (PID {pid})."}
    except Exception as exc:
        return {"ok": False, "message": f"Lỗi khi dừng PID {pid}: {exc}"}


def update_autonomy_level(root: Path, new_level: int) -> dict[str, Any]:
    if new_level not in (1, 2, 3):
        return {"ok": False, "message": "Mức tự chủ chỉ hợp lệ trong {1, 2, 3}."}
    cfg_p = root / "config" / "nguong.json"
    cfg = strict_json_loads(cfg_p.read_text(encoding="utf-8-sig"))
    old_level = int(cfg.get("muc", 1))
    cfg["muc"] = int(new_level)
    atomic_write_text(cfg_p, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    return {
        "ok": True,
        "old_level": old_level,
        "new_level": int(new_level),
        "message": f"Đã đổi Mức tự chủ {old_level} → {new_level}. Hãy bấm 'Khởi động lại Daemon' để áp dụng ngay.",
    }


def update_safe_risk_params(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Cho phép con người điều chỉnh các tham số cơ bản trong trần cứng Hiến pháp (risk <= 1%, daily loss <= 2%)."""
    cfg_p = root / "config" / "nguong.json"
    cfg = strict_json_loads(cfg_p.read_text(encoding="utf-8-sig"))

    def _bound_float(key: str, lo: float, hi: float) -> float:
        val = float(payload[key])
        if not (lo <= val <= hi):
            raise ValueError(f"{key} phải nằm trong [{lo}, {hi}] (khóa cứng Hiến pháp Trade Lab)")
        return round(val, 3)

    def _bound_int(key: str, lo: int, hi: int) -> int:
        val = int(payload[key])
        if not (lo <= val <= hi):
            raise ValueError(f"{key} phải nằm trong [{lo}, {hi}]")
        return val

    try:
        if "risk_mode" in payload:
            rm = str(payload["risk_mode"]).strip().lower()
            if rm not in ("fixed_usd", "pct_equity"):
                raise ValueError("risk_mode chỉ hỗ trợ 'fixed_usd' hoặc 'pct_equity'")
            cfg["risk_mode"] = rm
        if "virtual_bankroll_usd" in payload:
            cfg["virtual_bankroll_usd"] = round(float(_bound_float("virtual_bankroll_usd", 250.0, 100000.0)), 2)
        if "risk_per_trade_usd" in payload:
            r_usd = round(float(_bound_float("risk_per_trade_usd", 5.0, 200.0)), 2)
            bankroll_chk = float(cfg.get("virtual_bankroll_usd", 2000.0))
            if r_usd > bankroll_chk * 0.02 + 1e-9:
                raise ValueError(f"Vi phạm Hiến pháp: risk_per_trade_usd (${r_usd:.2f}) > 2% Virtual Bankroll (${bankroll_chk:,.2f})")
            cfg["risk_per_trade_usd"] = r_usd
        for payload_key, sym_key, sym_label in (
            ("xau_risk_per_trade_usd", "XAUUSD", "Vàng XAUUSD"),
            ("btc_risk_per_trade_usd", "BTCUSD", "Bitcoin BTCUSD"),
            ("usoil_risk_per_trade_usd", "USOIL", "Dầu USOIL"),
        ):
            if payload_key in payload:
                s_usd = round(float(_bound_float(payload_key, 5.0, 200.0)), 2)
                bankroll_chk = float(cfg.get("virtual_bankroll_usd", 2000.0))
                if s_usd > bankroll_chk * 0.02 + 1e-9:
                    raise ValueError(f"Vi phạm Hiến pháp: SL {sym_label} (${s_usd:.2f}) > 2% Virtual Bankroll (${bankroll_chk:,.2f})")
                by_sym = dict(cfg.get("risk_per_trade_usd_by_symbol") or {})
                by_sym[sym_key] = s_usd
                cfg["risk_per_trade_usd_by_symbol"] = by_sym
        if "max_collateral_risk_pct" in payload:
            cfg["max_collateral_risk_pct"] = _bound_float("max_collateral_risk_pct", 1.0, 15.0)
        if "min_free_margin_multiplier" in payload:
            cfg["min_free_margin_multiplier"] = _bound_float("min_free_margin_multiplier", 1.2, 5.0)
        if "rui_ro_toi_da_moi_lenh_phan_tram" in payload:
            cfg["rui_ro_toi_da_moi_lenh_phan_tram"] = _bound_float("rui_ro_toi_da_moi_lenh_phan_tram", 0.1, 1.0)
        if "tran_lo_ngay_phan_tram" in payload:
            cfg["tran_lo_ngay_phan_tram"] = _bound_float("tran_lo_ngay_phan_tram", 0.5, 2.0)
        if "so_vi_the_toi_da" in payload:
            cfg["so_vi_the_toi_da"] = _bound_int("so_vi_the_toi_da", 1, 5)
        if "tran_lenh_moi_ngay" in payload:
            cfg["tran_lenh_moi_ngay"] = _bound_int("tran_lenh_moi_ngay", 1, 10)
        if "han_duyet_phut" in payload:
            cfg["han_duyet_phut"] = _bound_int("han_duyet_phut", 2, 60)
    except (ValueError, TypeError) as exc:
        return {"ok": False, "message": str(exc)}

    atomic_write_text(cfg_p, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    return {"ok": True, "message": "Đã lưu cấu hình an toàn vào config/nguong.json (khởi động lại Daemon để hiệu lực)."}


def sync_daily_equity_to_mt5(root: Path) -> dict[str, Any]:
    nguong = _read_json_safe(root / "config" / "nguong.json", {}) or {}
    snap = _read_live_mt5_snapshot(root, nguong, force=True)
    acc = snap.get("account")
    if not acc or float(acc.get("equity", 0.0)) <= 0:
        return {"ok": False, "message": "Không đọc được equity từ MT5 Demo để đồng bộ."}
    eq = round(float(acc["equity"]), 2)
    today = datetime.now(ICT).date().isoformat()
    atomic_write_text(root / "logs" / "equity_dau_ngay.json", json.dumps({"ngay": today, "equity": eq}))
    atomic_write_text(root / "state" / "high_water_mark.json", json.dumps({"hwm": eq}))
    return {"ok": True, "message": f"Đã đồng bộ Equity đầu ngày & HWM về ${eq:,.2f} ({today})."}


def trigger_pytest_async(root: Path) -> dict[str, Any]:
    with _PYTEST_LOCK:
        if _PYTEST_STATE["running"]:
            return {"ok": True, "message": "Bộ test kiểm định đang chạy..."}
        _PYTEST_STATE["running"] = True
        _PYTEST_STATE["summary"] = "Đang chạy pytest (Golden + Chaos Drills + Audit Regressions)..."

    def _worker() -> None:
        py_exe = root / ".venv" / "Scripts" / "python.exe"
        if not py_exe.exists():
            py_exe = Path(sys.executable)
        try:
            res = subprocess.run(
                [str(py_exe), "-m", "pytest", "-q"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=90,
            )
            out = redact_secrets((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
            last_line = out.splitlines()[-1] if out else f"exit={res.returncode}"
            with _PYTEST_LOCK:
                _PYTEST_STATE.update({
                    "running": False,
                    "last_run_vn": datetime.now(ICT).strftime("%H:%M:%S"),
                    "passed": res.returncode == 0,
                    "summary": last_line,
                    "output": out[-3000:],
                })
        except Exception as exc:
            with _PYTEST_LOCK:
                _PYTEST_STATE.update({
                    "running": False,
                    "last_run_vn": datetime.now(ICT).strftime("%H:%M:%S"),
                    "passed": False,
                    "summary": f"Lỗi chạy pytest: {type(exc).__name__}",
                    "output": redact_secrets(str(exc)),
                })

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "message": "Đã kích hoạt chạy bộ test kiểm định."}


def make_handler(root: Path, read_live_mt5: bool = True):
    html_path = Path(__file__).resolve().parent / "index.html"

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Giảm nhiễu console log cho các lần poll 5s
            return

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _is_local_origin_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0].lower()
            if host not in ("127.0.0.1", "localhost"):
                return False
            origin = self.headers.get("Origin")
            if origin:
                parsed = urlparse(origin)
                if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost"):
                    return False
            return True

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                body = html_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/status":
                self._send_json(build_dashboard_state(root, read_live_mt5=read_live_mt5))
                return

            self._send_json({"ok": False, "message": "Not Found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._is_local_origin_ok():
                self._send_json({"ok": False, "message": "CSRF/Origin rejected (localhost only)"}, status=HTTPStatus.FORBIDDEN)
                return

            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(min(length, 65536)) if length > 0 else b"{}"
            try:
                payload = strict_json_loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
                if not isinstance(payload, dict):
                    raise ValueError("Payload phải là JSON object")
            except ValueError as exc:
                self._send_json({"ok": False, "message": f"JSON không hợp lệ: {exc}"}, status=HTTPStatus.BAD_REQUEST)
                return

            path = urlparse(self.path).path
            if path == "/api/stop":
                action = str(payload.get("action", "")).lower()
                stop_file = root / "STOP"
                if action == "activate":
                    reason = redact_secrets(str(payload.get("reason", "Kích hoạt Kill Switch thủ công từ Dashboard")))[:200]
                    append_stop_reason(stop_file, f"[DASHBOARD] {reason}")
                    self._send_json({"ok": True, "stop_active": True, "message": "ĐÃ BẬT KILL SWITCH (STOP)! Mọi lệnh mới đã bị khóa."})
                elif action == "clear":
                    if stop_file.exists():
                        stop_file.unlink()
                    self._send_json({"ok": True, "stop_active": False, "message": "Đã gỡ file STOP. Hệ thống trở lại trạng thái sẵn sàng."})
                else:
                    self._send_json({"ok": False, "message": "action phải là 'activate' hoặc 'clear'"}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/autonomy":
                try:
                    lvl = int(payload.get("level", -1))
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "message": "level không hợp lệ"}, status=HTTPStatus.BAD_REQUEST)
                    return
                res = update_autonomy_level(root, lvl)
                self._send_json(res, status=HTTPStatus.OK if res["ok"] else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/config":
                res = update_safe_risk_params(root, payload)
                self._send_json(res, status=HTTPStatus.OK if res["ok"] else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/daemon":
                action = str(payload.get("action", "")).lower()
                mode = str(payload.get("mode", "mt5-demo"))
                if mode not in ("mt5-demo", "auto", "paper-live"):
                    mode = "mt5-demo"
                interval = int(payload.get("interval", 300) or 300)
                if action == "start":
                    res = start_daemon_process(root, mode=mode, interval=interval)
                elif action == "stop":
                    res = stop_daemon_process(root)
                elif action == "restart":
                    stop_daemon_process(root)
                    time.sleep(0.5)
                    res = start_daemon_process(root, mode=mode, interval=interval)
                else:
                    res = {"ok": False, "message": "action phải là start | stop | restart"}
                self._send_json(res, status=HTTPStatus.OK if res["ok"] else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/telegram/ping":
                load_dotenv(root / ".env")
                try:
                    gate = TelegramApprovalGate(stop_file=root / "STOP")
                    gate.send_message(f"[DEMO] Ping kiểm tra từ Local Dashboard lúc {datetime.now(ICT).strftime('%H:%M:%S %d/%m/%Y')} — kết nối thông suốt!")
                    self._send_json({"ok": True, "message": "Đã gửi tin nhắn test [DEMO] về Telegram thành công!"})
                except Exception as exc:
                    self._send_json({"ok": False, "message": redact_secrets(f"Gửi Telegram thất bại: {exc}")}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/equity/sync":
                res = sync_daily_equity_to_mt5(root)
                self._send_json(res, status=HTTPStatus.OK if res["ok"] else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/tests/run":
                res = trigger_pytest_async(root)
                self._send_json(res)
                return

            self._send_json({"ok": False, "message": "Endpoint không tồn tại"}, status=HTTPStatus.NOT_FOUND)

    return DashboardHandler


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="TCU Zero-Trust Council Local Dashboard")
    parser.add_argument("--host", default="127.0.0.1", help="Chỉ nên giữ mặc định 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="Tự mở trình duyệt sau khi khởi chạy")
    args = parser.parse_args()

    if args.host not in ("127.0.0.1", "localhost"):
        raise SystemExit("FAIL-CLOSED: Dashboard chỉ được phép chạy trên 127.0.0.1 / localhost!")

    load_dotenv(ROOT / ".env")
    server = ThreadingHTTPServer((args.host, args.port), make_handler(ROOT, read_live_mt5=True))
    url = f"http://{args.host}:{args.port}"
    print(f"[DASHBOARD] TCU Zero-Trust Council Control Panel đang chạy tại {url}", flush=True)
    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[DASHBOARD] Đã dừng server an toàn.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
