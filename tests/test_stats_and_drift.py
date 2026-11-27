"""Test vàng cho Thống kê NIST/Trade Lab (ddof=1, gỡ lỗ, Monte Carlo, Multiple Testing) & Agent 6 Drift/Secret Watchdog."""
from __future__ import annotations

import json
import math
from pathlib import Path

from core import drift_monitor, stats_lab

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_golden_nist_stats_and_multiple_testing():
    # Dãy chuẩn Bài 25 Trade Lab: [2,4,4,4,5,5,7,9] -> pop std = 2.0, sample std (ddof=1) = sqrt(32/7)
    ci = stats_lab.confidence_interval_95([2, 4, 4, 4, 5, 5, 7, 9])
    assert math.isclose(ci["mean"], 5.0, rel_tol=1e-9)
    assert math.isclose(ci["sd"], math.sqrt(32.0 / 7.0), rel_tol=1e-9)

    # Toán gỡ lỗ x / (1 - x)
    assert math.isclose(stats_lab.recovery_gain(0.20), 0.25, rel_tol=1e-9)
    assert math.isclose(stats_lab.recovery_gain(0.50), 1.00, rel_tol=1e-9)

    # Xác suất dương giả khi thử 20 biến thể độc lập ở alpha = 0.05 (~64.15%)
    assert math.isclose(stats_lab.multiple_testing_fp(20, 0.05), 1.0 - 0.95**20, rel_tol=1e-9)
    assert math.isclose(stats_lab.bonferroni_alpha(20, 0.05), 0.0025, rel_tol=1e-9)

    # Monte Carlo cùng seed phải cho kết quả giống hệt nhau
    mc1 = stats_lab.monte_carlo_drawdown(1 / 3, 2.0, 0.1, [0.01], n_paths=100, n_trades=100, seed=20261123)
    mc2 = stats_lab.monte_carlo_drawdown(1 / 3, 2.0, 0.1, [0.01], n_paths=100, n_trades=100, seed=20261123)
    assert mc1 == mc2


def test_agent6_secret_scanner_and_drift_auto_downgrade(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    # 1. Phát hiện rò rỉ token Telegram URL & env secret
    (logs / "test.log").write_text("error calling https://api.telegram.org/bot123456:FAKE/sendMessage\n", encoding="utf-8")
    leaks = drift_monitor.scan_secrets_in_directory(logs, extra_env_vars={"TL_BOT_TOKEN": "123456:FAKE"})
    assert len(leaks) >= 1
    assert all("123456:FAKE" not in str(item) for item in leaks)  # Không bao giờ in giá trị bí mật!

    # 2. Drift hành vi (ti_le_bi_chan = 3/6 = 0.50 > trần 0.25 với đủ mẫu >= 5) -> tự hạ cấp VE_SHADOW & dựng STOP!
    logs_clean = tmp_path / "logs_clean"
    logs_clean.mkdir()
    records = [
        {
            "t_utc": f"2026-11-26T0{i}:00:00Z", "mo_hinh": "deterministic-council-v1", "prompt": "council-spec-v1#initial",
            "dau_ra": {"hanh_dong": "MUA", "ly_do_ngan": "X" * 60}, "kiem": "chan_10gates" if i < 3 else "dat",
            "tre_giay": {"mo_hinh": 0.2}, "chi_phi_usd": 0.01
        }
        for i in range(6)
    ]
    (logs_clean / "quyet-dinh-2026-11.jsonl").write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    stop_file = tmp_path / "STOP"
    rep = drift_monitor.evaluate_weekly_drift(
        logs_dir=logs_clean,
        band_config_path=REPO_ROOT / "config" / "dai-binh-thuong.json",
        stop_file=stop_file,
        auto_stop_on_breach=True,
    )
    assert rep.status == "VE_SHADOW"
    assert any("ti_le_bi_chan" in x for x in rep.out_of_band)
    assert rep.stop_triggered and stop_file.exists()
