"""Agent 6 (Drift, Security & Behavioral Watchdog): Giám sát 4 chiều Drift, Quét bí mật (logs/reports/state + regex) & Hạ cấp tự động về Shadow Mode."""
from __future__ import annotations

import csv
import json
import os
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import stats_lab
from .pre_trade_gates import append_stop_reason

SECRET_ENV_NAMES = [
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TL_BOT_TOKEN",
    "FRED_API_KEY",
    "TL_FRED_API_KEY",
]

SECRET_REGEXES = [
    ("TELEGRAM_BOT_URL_WITH_TOKEN", re.compile(r"api\.telegram\.org/bot(?!<REDACTED>)[A-Za-z0-9:_-]+", re.I)),
    ("TELEGRAM_BOT_TOKEN_PATTERN", re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b")),
    ("API_KEY_PREFIX_SK", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b")),
]


def scan_secrets_in_directory(root_dir: Path, extra_env_vars: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Quét bí mật rò rỉ bằng CẢ biến môi trường lẫn regex độc lập. CHỈ trả tên file, loại và số dòng — KHÔNG in giá trị khóa!"""
    env_src = dict(os.environ)
    if extra_env_vars:
        env_src.update(extra_env_vars)

    literal_patterns: list[tuple[str, str]] = [
        (name, env_src[name])
        for name in SECRET_ENV_NAMES
        if len(env_src.get(name, "")) >= 8 and "YOUR_" not in env_src.get(name, "")
    ]

    findings: list[dict[str, Any]] = []
    if not root_dir.exists():
        return findings

    for p in sorted(root_dir.rglob("*")):
        if not p.is_file():
            continue
        try:
            with p.open("r", encoding="utf-8", errors="ignore") as f:
                for line_no, line in enumerate(f, 1):
                    matched_types: set[str] = set()
                    for name, token in literal_patterns:
                        if token in line:
                            matched_types.add(name)
                    for name, rgx in SECRET_REGEXES:
                        if rgx.search(line):
                            matched_types.add(name)
                    for name in sorted(matched_types):
                        findings.append({"secret_type": name, "file": str(p), "line": line_no})
        except OSError:
            continue
    return findings


def compute_atr_ratio_d1(csv_path: Path, atr_period: int = 14, median_window: int = 60) -> tuple[float | None, float | None]:
    """Tính ATR14 kiểu Wilder của nến D1 gần nhất và tỉ số so với trung vị 60 ngày (phát hiện Market Drift)."""
    if not csv_path.exists():
        return None, None
    bars: list[tuple[float, float, float]] = []
    with csv_path.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                bars.append((float(row["high"]), float(row["low"]), float(row["close"])))
            except (KeyError, ValueError):
                continue
    if len(bars) < atr_period + median_window:
        return None, None
    tr = [bars[0][0] - bars[0][1]]
    for i in range(1, len(bars)):
        hi, lo, prev_c = bars[i][0], bars[i][1], bars[i - 1][2]
        tr.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
    atr = [sum(tr[:atr_period]) / atr_period]
    for x in tr[atr_period:]:
        atr.append((atr[-1] * (atr_period - 1) + x) / atr_period)
    med = statistics.median(atr[-median_window:])
    if med <= 0:
        return round(atr[-1], 4), None
    return round(atr[-1], 4), round(atr[-1] / med, 3)


@dataclass
class DriftReport:
    week: str
    status: str  # GIU_MUC_HIEN_TAI | VE_SHADOW
    out_of_band: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    secret_leaks: list[dict[str, Any]] = field(default_factory=list)
    stop_triggered: bool = False


def _is_benign_protective_block(rec: dict[str, Any]) -> bool:
    """Phân biệt chặn bảo vệ thị trường bình thường (giá chạy xa, min-lot tài khoản nhỏ, tin đỏ, đủ trần vị thế)
    với lỗi hệ thống thật (vi phạm schema, mất kết nối MT5, lỗi CRO/parity, lỗ ngày) để tránh dựng STOP lặp vô tận."""
    if rec.get("kiem") != "chan_10gates":
        return False
    err = str(rec.get("loi") or "").strip()
    if not err:
        return False
    parts = [p.strip() for p in err.split(";") if p.strip()]
    if not parts:
        return False
    for p in parts:
        is_ok_guard = (
            ("[Cổng 5]" in p)
            or ("[Cổng 6]" in p and "đã chạy xa entry" in p)
            or ("[Cổng 7]" in p and "vị thế mở" in p)
            or ("[Cổng 9]" in p)
            or ("[Cổng 10]" in p and ("dưới mức tối thiểu" in p or "đã đủ trần" in p or "Free Margin" in p))
        )
        if not is_ok_guard:
            return False
    return True


def evaluate_weekly_drift(
    logs_dir: Path,
    band_config_path: Path,
    r_journal_csv: Path | None = None,
    xau_d1_csv: Path | None = None,
    stop_file: Path = Path("STOP"),
    auto_stop_on_breach: bool = True,
    extra_secret_scan_dirs: list[Path] | None = None,
) -> DriftReport:
    """Agent 6 — So sánh tuần gần nhất trong logs/quyet-dinh-*.jsonl với dải chuẩn config/dai-binh-thuong.json.
    Quét bí mật trên cả logs/, reports/ và state/. Nếu có chỉ số lõi NGOÀI DẢI hoặc lộ secret -> nối lý do vào STOP!
    """
    cfg = json.loads(band_config_path.read_text(encoding="utf-8-sig"))
    bands: dict[str, list[float]] = cfg.get("dai", {})

    weeks: dict[str, list[dict[str, Any]]] = {}
    corrupt_lines: dict[str, int] = {}
    last_week = datetime.now(timezone.utc).strftime("%G-W%V")

    for log_file in sorted(logs_dir.glob("quyet-dinh-*.jsonl")):
        for line in log_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                dt_obj = datetime.fromisoformat(str(rec["t_utc"]).replace("Z", "+00:00"))
                yr, wk, _ = dt_obj.isocalendar()
                wkey = f"{yr}-W{wk:02d}"
            except (ValueError, KeyError, TypeError):
                corrupt_lines[last_week] = corrupt_lines.get(last_week, 0) + 1
                continue
            last_week = wkey
            if "dinh_chinh" not in rec:
                weeks.setdefault(wkey, []).append(rec)

    secret_leaks = scan_secrets_in_directory(logs_dir)
    for extra_d in extra_secret_scan_dirs or []:
        secret_leaks.extend(scan_secrets_in_directory(extra_d))

    if not weeks:
        status = "VE_SHADOW" if secret_leaks else "GIU_MUC_HIEN_TAI"
        out = [f"PHÁT HIỆN RÒ RỈ BÍ MẬT ({len(secret_leaks)} vị trí)"] if secret_leaks else []
        if secret_leaks and auto_stop_on_breach:
            append_stop_reason(stop_file, "Agent 6 Watchdog: phát hiện rò rỉ bí mật trong logs/reports/state")
        return DriftReport(
            week=last_week,
            status=status,
            out_of_band=out,
            metrics={"so_quyet_dinh": 0},
            secret_leaks=secret_leaks,
            stop_triggered=bool(secret_leaks and auto_stop_on_breach),
        )

    wkey = sorted(weeks.keys())[-1]
    recs = weeks[wkey]
    outputs = [r["dau_ra"] for r in recs if isinstance(r.get("dau_ra"), dict)]
    n_proposals = sum(1 for o in outputs if o.get("hanh_dong") in ("MUA", "BAN"))
    n_benign_blocked = sum(1 for r in recs if _is_benign_protective_block(r))
    n_blocked = sum(
        1 for r in recs
        if str(r.get("kiem", "")).startswith("chan") and not _is_benign_protective_block(r)
    )
    latencies = [
        float(r["tre_giay"]["mo_hinh"])
        for r in recs
        if isinstance(r.get("tre_giay"), dict) and r["tre_giay"].get("mo_hinh") is not None
    ]
    reason_lens = [len(str(o.get("ly_do_ngan") or "")) for o in outputs]

    atr_val, atr_ratio = compute_atr_ratio_d1(xau_d1_csv) if xau_d1_csv else (None, None)

    r_vals: list[float] = []
    if r_journal_csv and r_journal_csv.exists():
        with r_journal_csv.open("r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                try:
                    r_vals.append(float(str(row["r"]).strip().replace("−", "-")))
                except (KeyError, ValueError):
                    continue
    roll_sr = stats_lab.rolling_trade_sharpe(r_vals, window=20)
    last_sr = roll_sr[-1] if roll_sr else None

    models_seen = "|".join(sorted({str(r.get("mo_hinh", "?")) for r in recs}))
    prompts_seen = "|".join(sorted({str(r.get("prompt", "?")) for r in recs}))

    min_block_samples = int(cfg.get("min_de_xuat_kiem_ti_le_chan", 5))
    metrics = {
        "so_quyet_dinh": len(recs),
        "khong_quyet_dinh": sum(1 for r in recs if r.get("kiem") == "khong_quyet_dinh"),
        "vi_pham_schema": sum(1 for r in recs if r.get("kiem") == "vi_pham_schema"),
        "de_xuat_bi_chan": n_blocked,
        "chan_bao_ve": n_benign_blocked,
        "ti_le_bi_chan": round(n_blocked / n_proposals, 3) if n_proposals >= min_block_samples else None,
        "do_dai_ly_do_tb": round(statistics.mean(reason_lens), 1) if reason_lens else 0.0,
        "tre_mo_hinh_p50_giay": round(statistics.median(latencies), 3) if latencies else 0.0,
        "chi_phi_usd": round(sum(float(r.get("chi_phi_usd") or 0.0) for r in recs), 4),
        "atr14_d1_xauusd": atr_val,
        "atr_so_trung_vi": atr_ratio,
        "dong_loi": corrupt_lines.get(wkey, 0),
        "so_lenh_r": len(r_vals),
        "sharpe_20_lenh": round(last_sr[1], 3) if last_sr else None,
        "t_20_lenh": round(last_sr[2], 3) if last_sr else None,
        "phien_ban_mo_hinh": models_seen,
        "phien_ban_prompt": prompts_seen,
    }

    out_of_band: list[str] = []
    for key, (lo, hi) in bands.items():
        val = metrics.get(key)
        if val is not None and not (lo <= float(val) <= hi):
            out_of_band.append(f"{key}={val} ngoài dải [{lo}, {hi}]")

    if cfg.get("mo_hinh") and models_seen != cfg["mo_hinh"]:
        out_of_band.append(f"Drift mô hình: {models_seen} != {cfg['mo_hinh']}")
    if cfg.get("prompt") and prompts_seen != cfg["prompt"]:
        out_of_band.append(f"Drift prompt: {prompts_seen} != {cfg['prompt']}")
    if secret_leaks:
        out_of_band.append(f"Rò rỉ bí mật tại {len(secret_leaks)} vị trí")

    breach = len(out_of_band) > 0
    stop_triggered = False
    if breach and auto_stop_on_breach:
        append_stop_reason(stop_file, "Agent 6 Drift Watchdog -> VỀ SHADOW: " + "; ".join(out_of_band))
        stop_triggered = True

    return DriftReport(
        week=wkey,
        status="VE_SHADOW" if breach else "GIU_MUC_HIEN_TAI",
        out_of_band=out_of_band,
        metrics=metrics,
        secret_leaks=secret_leaks,
        stop_triggered=stop_triggered,
    )
