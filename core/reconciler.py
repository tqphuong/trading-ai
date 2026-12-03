"""Agent 4 (Signal & Execution Reconciler): Đối chiếu tín hiệu 3 tầng (Khớp/Thiếu/Thừa), Đối soát 3 nguồn sau lệnh & Đo Implementation Shortfall."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .pre_trade_gates import append_stop_reason


@dataclass
class ParityReport:
    matched: int
    missing_from_agent: int
    extra_from_agent: int
    passed: bool
    discrepancies: list[dict[str, Any]] = field(default_factory=list)


def _signal_bar_key(sig: dict[str, Any]) -> tuple[str, str]:
    ev = sig.get("bang_chung_so")
    bar = ev.get("last_closed_bar") if isinstance(ev, dict) and ev.get("last_closed_bar") else sig.get("thoi_diem_utc")
    return (str(sig.get("ma")), str(bar))


def reconcile_signal_parity(
    agent_signals: list[dict[str, Any]],
    code_signals: list[dict[str, Any]],
    max_missing_allowed: int = 0,
    max_extra_allowed: int = 0,
) -> ParityReport:
    """Đối chiếu 3 tầng (Khớp / Thiếu / Thừa) giữa Agent và Code quy tắc gốc trên cùng khóa (ma, bar_utc)."""
    code_map = {
        _signal_bar_key(s): s["hanh_dong"]
        for s in code_signals
        if s.get("hanh_dong") in ("MUA", "BAN")
    }
    agent_map = {
        _signal_bar_key(s): s["hanh_dong"]
        for s in agent_signals
        if s.get("hanh_dong") in ("MUA", "BAN")
    }

    matched = 0
    missing = 0
    extra = 0
    discrepancies: list[dict[str, Any]] = []

    for key, code_side in code_map.items():
        ag_side = agent_map.get(key)
        if ag_side == code_side:
            matched += 1
        elif ag_side is None:
            missing += 1
            discrepancies.append({"type": "THIEU", "key": key, "code": code_side, "agent": None})
        else:
            extra += 1
            missing += 1
            discrepancies.append({"type": "NGUOC_CHIEU", "key": key, "code": code_side, "agent": ag_side})

    for key, ag_side in agent_map.items():
        if key not in code_map:
            extra += 1
            discrepancies.append({"type": "THUA", "key": key, "code": None, "agent": ag_side})

    passed = (missing <= max_missing_allowed) and (extra <= max_extra_allowed)
    return ParityReport(
        matched=matched,
        missing_from_agent=missing,
        extra_from_agent=extra,
        passed=passed,
        discrepancies=discrepancies,
    )


@dataclass
class PostTradeReconcileReport:
    ok: bool
    matched_ids: list[str] = field(default_factory=list)
    unknown_state_ids: list[str] = field(default_factory=list)
    rogue_mt5_ids: list[str] = field(default_factory=list)
    missing_mt5_ids: list[str] = field(default_factory=list)
    stop_triggered: bool = False


def reconcile_post_trade_three_way(
    log_path: Path,
    mt5_adapter: Any,
    magic: int,
    stop_file: Path = Path("STOP"),
    lookback_days: int = 3,
) -> PostTradeReconcileReport:
    """Đối soát 3 nguồn độc lập (logs/luong.jsonl <-> MT5 history_deals_get theo magic & comment ai-<id>).
    Khắc phục triệt để 3 lỗi kinh điển:
    1. KHÔNG cho `TRUNG` ghi đè `KHONG_RO` (chỉ trạng thái xác nhận tay `DA_DOI_SOAT_OK` mới đóng `KHONG_RO`).
    2. Bắt MỌI deal trên MT5 mang `magic` của hệ thống mà log không phải `DA_KHOP`/`KHONG_RO`/`DA_DOI_SOAT_OK` là `rogue_mt5_ids`!
    3. Khớp cửa sổ `lookback_days` khi kiểm `missing_mt5_ids` để lệnh cũ >3 ngày không gây báo động giả vĩnh viễn.
    """
    now = int(time.time())
    window_start = now - lookback_days * 86400
    deals = mt5_adapter.history_deals_get(window_start, now + 86400)
    positions = mt5_adapter.positions_get()
    if deals is None or positions is None:
        append_stop_reason(stop_file, "FAIL-CLOSED: Agent 4 không đọc được deals/positions từ MT5")
        return PostTradeReconcileReport(ok=False, stop_triggered=True)

    mt5_by_id: dict[str, list[Any]] = {}
    known_pos_ids: set[int] = set()
    for d in deals:
        if getattr(d, "magic", None) == magic:
            cmt = str(getattr(d, "comment", ""))
            if cmt.startswith("ai-") and not cmt.startswith("ai-cls-"):
                base_id = cmt[3:].split("-")[0]
                mt5_by_id.setdefault(base_id, []).append(d)
                pos_id = int(getattr(d, "position_id", 0) or 0)
                if pos_id > 0:
                    known_pos_ids.add(pos_id)

    for d in deals:
        if getattr(d, "magic", None) != magic:
            continue
        cmt = str(getattr(d, "comment", ""))
        if cmt.startswith("ai-") and not cmt.startswith("ai-cls-"):
            continue
        entry_type = int(getattr(d, "entry", 0) or 0)
        pos_id = int(getattr(d, "position_id", 0) or 0)
        # Deal đóng lệnh (DEAL_ENTRY_OUT=1 / INOUT=2) do TP/SL server hoặc Partial/Time-Stop của Position Manager là hợp lệ
        if entry_type in (1, 2) and (
            cmt.startswith("ai-cls-")
            or cmt.startswith("[tp")
            or cmt.startswith("[sl")
            or (pos_id > 0 and pos_id in known_pos_ids)
        ):
            continue
        mt5_by_id.setdefault(f"NO_TAG_{getattr(d, 'ticket', 0)}", []).append(d)

    log_final_state: dict[str, str] = {}
    log_last_ts: dict[str, int] = {}
    if log_path.exists():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                pid = rec.get("id")
                st = rec.get("trang_thai")
                if not pid or not st:
                    continue
                # Không bao giờ để bản ghi trùng lặp (`TRUNG`) hoặc trạng thái quản lý sau khớp (`DONG_LENH`, `BE_2R_OK`...)
                # ghi đè trạng thái khớp gốc `DA_KHOP` hoặc `KHONG_RO`!
                if st == "TRUNG":
                    continue
                if st in ("DONG_LENH", "BE_2R_OK", "TRAIL_OK", "PARTIAL_TP_1R", "EARLY_BE_12R", "MEAN_REVERT_EXIT", "TIME_STOP") and log_final_state.get(pid) == "DA_KHOP":
                    continue
                if log_final_state.get(pid) == "KHONG_RO" and st != "DA_DOI_SOAT_OK":
                    continue
                log_final_state[pid] = st
                if rec.get("luc_utc"):
                    try:
                        ts = int(datetime.fromisoformat(str(rec["luc_utc"]).replace("Z", "+00:00")).timestamp())
                        log_last_ts[pid] = ts
                    except ValueError:
                        pass
            except ValueError:
                continue

    matched, unknown_ids, rogue_ids, missing_ids = [], [], [], []
    all_ids = sorted(set(log_final_state.keys()) | set(mt5_by_id.keys()))
    for pid in all_ids:
        st = log_final_state.get(pid)
        has_deal = pid in mt5_by_id
        in_window = log_last_ts.get(pid, now) >= window_start

        if st == "KHONG_RO":
            unknown_ids.append(pid)
        elif has_deal and st not in ("DA_KHOP", "KHONG_RO", "DA_DOI_SOAT_OK"):
            # Bắt cả deal lậu không có trong log LẪN deal khớp dù đề xuất đã bị CHAN/HUY/TU_CHOI/STOP/SHADOW_OK!
            rogue_ids.append(pid)
        elif st == "DA_KHOP" and has_deal:
            matched.append(pid)
        elif st == "DA_KHOP" and not has_deal and in_window:
            missing_ids.append(pid)

    need_stop = bool(unknown_ids or rogue_ids)
    if need_stop:
        append_stop_reason(
            stop_file,
            f"Agent 4 Reconciler kích hoạt STOP: KHONG_RO={unknown_ids}, ROGUE_MT5={rogue_ids}",
        )

    return PostTradeReconcileReport(
        ok=(not need_stop and not missing_ids),
        matched_ids=matched,
        unknown_state_ids=unknown_ids,
        rogue_mt5_ids=rogue_ids,
        missing_mt5_ids=missing_ids,
        stop_triggered=need_stop,
    )


def measure_slippage_and_shortfall(fills_df: pd.DataFrame) -> pd.DataFrame:
    """Đo trượt giá thực tế (bps) so với giá mid lúc phát tín hiệu: tính trung bình và phân vị p90 từng mã."""
    if fills_df.empty:
        return pd.DataFrame(columns=["so_lenh", "tb_bps", "p90_bps"])
    df = fills_df.copy()
    sign = np.where(df["side"].str.upper().isin(["BUY", "MUA"]), 1.0, -1.0)
    df["slippage_bps"] = sign * (df["fill_price"] - df["mid_price"]) / df["mid_price"] * 10_000.0
    summary = df.groupby("symbol")["slippage_bps"].agg(
        so_lenh="count",
        tb_bps="mean",
        p90_bps=lambda s: float(np.percentile(s, 90)),
    )
    return summary.round(2)
