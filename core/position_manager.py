"""Zero-Trust Position Manager (`be_2r` + `day_trail` Ratchet 1 chiều) & Auto-Journal (`journal/r-lenh.csv`).

Quy tắc bất biến:
- Lưu `R` gốc bất biến (`state/trade_meta.json`) ngay khi lệnh mở để không mất chuẩn 1R sau khi dời hòa vốn.
- CHỈ dời SL theo chiều giảm rủi ro / khóa lợi nhuận (khóa cứng tại `execution_mt5.send_demo_sltp_modify`).
- Khi vị thế của Hội đồng đóng trên MT5 -> tự tính R thực tế (gồm cả swap + commission) và ghi vào `journal/r-lenh.csv`
  để Agent 6 Drift Watchdog tự động theo dõi Rolling Sharpe 20 lệnh thật!
"""
from __future__ import annotations

import csv
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from . import execution_mt5
from .pre_trade_gates import atomic_write_text, strict_json_loads
from .telegram_gate import redact_secrets


def _load_meta(meta_path: Path) -> dict[str, dict[str, Any]]:
    if not meta_path.exists():
        return {}
    try:
        d = strict_json_loads(meta_path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_meta(meta_path: Path, data: dict[str, dict[str, Any]]) -> None:
    atomic_write_text(meta_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _calc_risk_usd(mt5_adapter: Any, symbol: str, entry: float, sl: float, volume: float) -> float:
    info = mt5_adapter.symbol_info(symbol)
    if info is None or sl <= 0 or volume <= 0:
        return 0.0
    dist = abs(entry - sl)
    t_sz = float(getattr(info, "trade_tick_size", 0.0) or getattr(info, "point", 0.0) or 0.0)
    t_vl = float(getattr(info, "trade_tick_value_loss", 0.0) or 0.0)
    if t_sz > 0 and t_vl > 0:
        return round((dist / t_sz) * t_vl * volume, 2)
    cs = float(getattr(info, "trade_contract_size", 0.0) or 0.0)
    return round(dist * volume * cs, 2) if cs > 0 else 0.0


def register_opened_trade(
    meta_path: Path,
    ticket: int,
    proposal_id: str,
    broker_symbol: str,
    canonical: str,
    side: str,
    volume: float,
    entry: float,
    sl_initial: float,
    tp_initial: float,
    risk_usd_initial: float,
    strategy: str,
    exit_mode: str = "be_2r",
) -> None:
    meta = _load_meta(meta_path)
    r_dist = abs(float(entry) - float(sl_initial))
    meta[str(ticket)] = {
        "ticket": int(ticket),
        "proposal_id": str(proposal_id),
        "symbol": str(broker_symbol),
        "canonical": str(canonical),
        "side": str(side),
        "volume": float(volume),
        "entry": float(entry),
        "sl_initial": float(sl_initial),
        "tp_initial": float(tp_initial),
        "risk_dist_1r": round(r_dist, 6),
        "risk_usd_initial": round(max(float(risk_usd_initial), 0.01), 2),
        "strategy": str(strategy),
        "exit_mode": str(exit_mode),
        "be_done": False,
        "trail_count": 0,
        "last_trail_bar": None,
        "r_current": 0.0,
        "opened_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "closed": False,
    }
    _save_meta(meta_path, meta)


def _append_r_journal(journal_csv: Path, row: dict[str, Any]) -> None:
    journal_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "closed_utc", "ticket", "proposal_id", "symbol", "side",
        "strategy", "exit_mode", "entry", "sl_initial", "risk_usd", "net_pnl_usd", "r",
    ]
    write_header = not journal_csv.exists() or journal_csv.stat().st_size == 0
    with journal_csv.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in fieldnames})


def _atr14_last(ohlc: pd.DataFrame) -> float | None:
    if ohlc is None or len(ohlc) < 20:
        return None
    prev_c = ohlc["close"].shift(1)
    tr = pd.concat(
        [ohlc["high"] - ohlc["low"], (ohlc["high"] - prev_c).abs(), (ohlc["low"] - prev_c).abs()],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    val = float(atr.iloc[-1])
    return val if val > 0 else None


def sync_and_manage_positions(
    mt5_adapter: Any,
    ohlc_map: dict[str, pd.DataFrame],
    nguong: dict[str, Any],
    state_dir: Path,
    journal_dir: Path,
    strategy_matrix: dict[str, list[dict[str, Any]]] | None = None,
    log_flow_fn: Callable[[str, str, str], None] | None = None,
    notify_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Quản lý toàn bộ vị thế đang mở của Hội đồng (be_2r / day_trail) & tự ghi sổ R khi vị thế đóng."""
    meta_path = state_dir / "trade_meta.json"
    journal_csv = journal_dir / "r-lenh.csv"
    magic = int(nguong.get("magic", 0))
    broker_to_can = {str(b): str(c) for c, b in nguong.get("ten_ma_broker", {}).items()}

    positions = mt5_adapter.positions_get()
    if positions is None:
        return {"ok": False, "managed": 0, "actions": [], "journaled": 0}

    meta = _load_meta(meta_path)
    open_by_ticket: dict[str, Any] = {}
    actions: list[dict[str, Any]] = []
    changed = False

    # 1. Auto-bootstrap các vị thế mở mang `magic` của Hội đồng (vd lệnh đã khớp trước khi nâng cấp)
    for p in positions:
        if int(getattr(p, "magic", -1)) != magic:
            continue
        tk = str(p.ticket)
        open_by_ticket[tk] = p
        if tk not in meta:
            can = broker_to_can.get(str(p.symbol), str(p.symbol))
            cmt = str(getattr(p, "comment", ""))
            pid = cmt[3:].split("-")[0] if cmt.startswith("ai-") else f"tk{tk}"
            side = "MUA" if int(getattr(p, "type", 0)) == getattr(mt5_adapter, "ORDER_TYPE_BUY", 0) else "BAN"
            risk_usd = _calc_risk_usd(mt5_adapter, str(p.symbol), float(p.price_open), float(p.sl), float(p.volume))
            # Chọn exit_mode tối ưu nhất cho mã từ strategy_matrix (mặc định be_2r chuẩn Trade Lab)
            default_exit = "be_2r"
            default_strat = "pa_d1_ema_pullback"
            if strategy_matrix and strategy_matrix.get(can):
                default_exit = str(strategy_matrix[can][0].get("exit_mode", "be_2r"))
                default_strat = str(strategy_matrix[can][0].get("strategy", default_strat))
            r_dist = abs(float(p.price_open) - float(p.sl)) if float(p.sl) > 0 else 0.0
            meta[tk] = {
                "ticket": int(p.ticket),
                "proposal_id": pid,
                "symbol": str(p.symbol),
                "canonical": can,
                "side": side,
                "volume": float(p.volume),
                "entry": float(p.price_open),
                "sl_initial": float(p.sl),
                "tp_initial": float(p.tp),
                "risk_dist_1r": round(r_dist, 6),
                "risk_usd_initial": round(max(risk_usd, 0.01), 2),
                "strategy": default_strat,
                "exit_mode": default_exit,
                "be_done": False,
                "trail_count": 0,
                "last_trail_bar": None,
                "r_current": 0.0,
                "opened_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "closed": False,
            }
            changed = True

    # 2. Chạy quy tắc `be_2r` và `day_trail` cho từng vị thế mở
    for tk, p in open_by_ticket.items():
        m = meta.get(tk)
        if not m or m.get("closed"):
            continue
        r_dist = float(m.get("risk_dist_1r", 0.0) or 0.0)
        if r_dist <= 0:
            continue

        tick = mt5_adapter.symbol_info_tick(str(p.symbol))
        if tick is None:
            continue

        entry = float(m["entry"])
        is_buy = m["side"] == "MUA"
        live_px = float(tick.bid if is_buy else tick.ask)
        r_now = (live_px - entry) / r_dist if is_buy else (entry - live_px) / r_dist
        if round(r_now, 2) != m.get("r_current"):
            m["r_current"] = round(r_now, 2)
            changed = True

        emode = str(m.get("exit_mode", "be_2r"))
        pid = str(m.get("proposal_id", tk))

        # Luật 1: be_2r — khi lãi live >= +2.0R -> dời SL lên entry + 0.05R (hòa vốn dương nhẹ bù spread/swap)
        if emode in ("be_2r", "day_trail") and not m.get("be_done") and r_now >= 2.0:
            target_sl = (entry + 0.05 * r_dist) if is_buy else (entry - 0.05 * r_dist)
            ok, detail = execution_mt5.send_demo_sltp_modify(mt5_adapter, p, new_sl=target_sl)
            if ok:
                m["be_done"] = True
                changed = True
                actions.append({"ticket": int(tk), "action": "BE_2R", "detail": detail})
                if log_flow_fn:
                    log_flow_fn(pid, "BE_2R_OK", detail)
                if notify_fn:
                    notify_fn(f"Quản lý lệnh BE-2R (+{r_now:.2f}R): {detail}")

        # Luật 2: day_trail — chạy 1 lần/ngày sau mỗi nến D1 đóng khi đang lãi >= +1.5R
        if emode == "day_trail" and r_now >= 1.5:
            can = str(m.get("canonical", p.symbol))
            df = ohlc_map.get(can)
            if df is not None and len(df) >= 20:
                bar_id = str(df.index[-1])
                if bar_id != m.get("last_trail_bar"):
                    atr = _atr14_last(df)
                    if atr:
                        last_low = float(df["low"].iloc[-1])
                        last_high = float(df["high"].iloc[-1])
                        if is_buy:
                            cand_sl = max(entry + 0.05 * r_dist, last_low - 0.10 * atr)
                        else:
                            cand_sl = min(entry - 0.05 * r_dist, last_high + 0.10 * atr)
                        ok, detail = execution_mt5.send_demo_sltp_modify(mt5_adapter, p, new_sl=cand_sl)
                        m["last_trail_bar"] = bar_id
                        changed = True
                        if ok:
                            m["be_done"] = True
                            m["trail_count"] = int(m.get("trail_count", 0)) + 1
                            actions.append({"ticket": int(tk), "action": "DAY_TRAIL", "detail": detail})
                            if log_flow_fn:
                                log_flow_fn(pid, "TRAIL_OK", detail)
                            if notify_fn:
                                notify_fn(f"Quản lý lệnh DAY-TRAIL (+{r_now:.2f}R): {detail}")

    # 3. Auto-Journal: phát hiện vị thế trong trade_meta vừa đóng -> ghi R thực tế vào journal/r-lenh.csv!
    journaled = 0
    closed_candidates = [tk for tk, m in meta.items() if not m.get("closed") and tk not in open_by_ticket]
    if closed_candidates:
        now_ts = int(time.time())
        deals = mt5_adapter.history_deals_get(now_ts - 14 * 86400, now_ts + 86400) or []
        for tk in closed_candidates:
            m = meta[tk]
            tk_int = int(tk)
            pid = str(m.get("proposal_id", ""))
            # Tìm deal đóng tương ứng (qua position_id của MT5 hoặc comment close của PaperMT5Adapter)
            matching_deals = [
                d for d in deals
                if (
                    getattr(d, "position_id", None) == tk_int
                    and getattr(d, "entry", 1) in (1, 2)  # DEAL_ENTRY_OUT / INOUT
                )
                or (
                    str(getattr(d, "comment", "")).startswith(f"ai-{pid}-close")
                )
                or (
                    getattr(d, "magic", None) == magic
                    and str(getattr(d, "symbol", "")) == m["symbol"]
                    and abs(float(getattr(d, "profit", 0.0))) > 0
                    and int(getattr(d, "ticket", 0)) != tk_int + 500000
                )
            ]
            net_pnl = sum(
                float(getattr(d, "profit", 0.0))
                + float(getattr(d, "swap", 0.0))
                + float(getattr(d, "commission", 0.0))
                for d in matching_deals
            )
            risk_usd = max(float(m.get("risk_usd_initial", 1.0)), 0.01)
            r_val = round(net_pnl / risk_usd, 3)
            m["closed"] = True
            m["closed_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            m["net_pnl_usd"] = round(net_pnl, 2)
            m["r_realized"] = r_val
            changed = True
            _append_r_journal(
                journal_csv,
                {
                    "closed_utc": m["closed_utc"],
                    "ticket": tk_int,
                    "proposal_id": pid,
                    "symbol": m["canonical"],
                    "side": m["side"],
                    "strategy": m.get("strategy", ""),
                    "exit_mode": m.get("exit_mode", ""),
                    "entry": m["entry"],
                    "sl_initial": m["sl_initial"],
                    "risk_usd": risk_usd,
                    "net_pnl_usd": round(net_pnl, 2),
                    "r": r_val,
                },
            )
            journaled += 1
            if log_flow_fn:
                log_flow_fn(pid, "DONG_LENH", f"ticket={tk_int} {m['symbol']} net=${net_pnl:+.2f} ({r_val:+.2f}R)")
            if notify_fn:
                notify_fn(f"Đã đóng lệnh {m['symbol']} ({pid}): Net ${net_pnl:+.2f} ({r_val:+.2f}R) -> đã ghi journal/r-lenh.csv")

    if changed:
        _save_meta(meta_path, meta)

    return {"ok": True, "managed": len(open_by_ticket), "actions": actions, "journaled": journaled}
