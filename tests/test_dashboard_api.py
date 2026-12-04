"""Kiểm thử API, bảo mật CSRF/Origin, khóa trần Hiến pháp & không rò rỉ bí mật cho Local Dashboard."""
from __future__ import annotations

import json
import shutil
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from dashboard import server as dash

REPO_ROOT = Path(__file__).resolve().parents[1]


def _start_test_server(tmp_path: Path):
    shutil.copytree(REPO_ROOT / "config", tmp_path / "config")
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "reports").mkdir(exist_ok=True)
    (tmp_path / ".env").write_text("TL_BOT_TOKEN=999999999:AAFakeSecretDashboardTestToken12345678\nTL_CHAT_ID=12345\n", encoding="utf-8")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(tmp_path, read_live_mt5=False))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


def _post(url: str, body: dict, headers: dict | None = None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_dashboard_status_redacts_secrets_and_serves_html(tmp_path):
    srv, base = _start_test_server(tmp_path)
    try:
        # 1. Trang HTML trả về 200
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "TCU Zero-Trust Council" in html

        # 2. API /api/status không bao giờ lộ TL_BOT_TOKEN
        with urllib.request.urlopen(base + "/api/status", timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            assert "AAFakeSecretDashboardTestToken" not in raw
            data = json.loads(raw)
            assert data["telegram"]["configured"] is True
            assert len(data["watchlist"]) == 17
            assert data["risk"]["risk_mode"] == "fixed_usd"
            assert data["risk"]["risk_per_trade_usd"] == 20.0
            assert data["risk"]["virtual_bankroll_usd"] == 2000.0
            assert "mql5" in data
            assert len(data["mql5"]["radar"]) == 6
            assert "growth_pct" in data["mql5"]["summary"]

        # 3. Kiểm định công thức Growth % MQL5 tách tiền nạp bổ sung khỏi lãi trade thật
        mql_res = dash._compute_mql5_analytics(
            root=tmp_path,
            acc={"balance": 5100.0, "equity": 5150.0, "margin": 100.0, "profit": 50.0},
            positions=[{"ticket": 1, "profit": 50.0, "is_council": True, "magic": 26112701}],
            all_deals=[
                {"ticket": 1, "type": 2, "entry": 0, "profit": 1000.0, "commission": 0.0, "swap": 0.0, "time": 1000, "time_vn": "2026-11-27 10:00"},
                {"ticket": 2, "type": 2, "entry": 0, "profit": 4000.0, "commission": 0.0, "swap": 0.0, "time": 2000, "time_vn": "2026-11-27 11:00"},
                {"ticket": 3, "type": 0, "entry": 1, "symbol": "EURUSDm", "side": "MUA", "profit": 100.0, "commission": 0.0, "swap": 0.0, "magic": 26112701, "time": 3000, "time_vn": "2026-11-28 10:00"},
            ],
            magic=26112701,
            dd_pct=0.0,
            port_heat_pct=1.0,
            r_journal_stats={"count": 1, "total_r": 2.0},
            now_utc=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        )
        assert mql_res["summary"]["initial_deposit"] == 1000.0
        assert mql_res["summary"]["deposits"] == 4000.0
        assert mql_res["summary"]["total_profit"] == 150.0
        # 100/5000 = +2.0%, cộng 50/5100 thả nổi = ~+3.0% (tuyệt đối KHÔNG bị nhầm +4000 nạp thêm thành +415%!)
        assert 2.5 < mql_res["summary"]["growth_pct"] < 3.5
    finally:
        srv.shutdown()
        srv.server_close()


def test_dashboard_stop_autonomy_hard_caps_and_csrf_guard(tmp_path):
    srv, base = _start_test_server(tmp_path)
    try:
        # 1. CSRF / Foreign Origin phải bị chặn 403!
        code_csrf, _ = _post(base + "/api/stop", {"action": "activate"}, headers={"Origin": "https://evil.example.com"})
        assert code_csrf == 403
        assert not (tmp_path / "STOP").exists()

        # 2. Bật STOP & Gỡ STOP hợp lệ từ localhost
        code1, d1 = _post(base + "/api/stop", {"action": "activate", "reason": "Test kill switch"})
        assert code1 == 200 and d1["stop_active"] is True
        assert (tmp_path / "STOP").exists()

        code2, d2 = _post(base + "/api/stop", {"action": "clear"})
        assert code2 == 200 and d2["stop_active"] is False
        assert not (tmp_path / "STOP").exists()

        # 3. Đổi mức tự chủ hợp lệ (1..3) và chặn mức lậu (99)
        code3, d3 = _post(base + "/api/autonomy", {"level": 1})
        assert code3 == 200 and d3["new_level"] == 1
        code_bad, _ = _post(base + "/api/autonomy", {"level": 99})
        assert code_bad == 400

        # 4. Khóa cứng trần Hiến pháp Trade Lab: risk > 1.0% hoặc daily loss > 2.0% PHẢI bị từ chối!
        c_hi_risk, r_hi = _post(base + "/api/config", {"rui_ro_toi_da_moi_lenh_phan_tram": 2.5})
        assert c_hi_risk == 400 and not r_hi["ok"]

        c_hi_dd, r_dd = _post(base + "/api/config", {"tran_lo_ngay_phan_tram": 5.0})
        assert c_hi_dd == 400 and not r_dd["ok"]

        # Khóa Hiến pháp Capped Collateral: SL cố định > 2% Virtual Bankroll PHẢI bị từ chối!
        c_hi_usd, r_usd = _post(base + "/api/config", {"virtual_bankroll_usd": 1000.0, "risk_per_trade_usd": 30.0})
        assert c_hi_usd == 400 and not r_usd["ok"]
        c_hi_xau, r_xau = _post(base + "/api/config", {"virtual_bankroll_usd": 2000.0, "xau_risk_per_trade_usd": 45.0})
        assert c_hi_xau == 400 and not r_xau["ok"]
        c_hi_btc, r_btc = _post(base + "/api/config", {"virtual_bankroll_usd": 2000.0, "btc_risk_per_trade_usd": 45.0})
        assert c_hi_btc == 400 and not r_btc["ok"]
        c_hi_oil, r_oil = _post(base + "/api/config", {"virtual_bankroll_usd": 2000.0, "usoil_risk_per_trade_usd": 45.0})
        assert c_hi_oil == 400 and not r_oil["ok"]

        # Giá trị hợp lệ trong trần cứng -> lưu thành công
        c_ok, r_ok = _post(base + "/api/config", {
            "risk_mode": "fixed_usd",
            "virtual_bankroll_usd": 2000.0,
            "risk_per_trade_usd": 20.0,
            "xau_risk_per_trade_usd": 40.0,
            "btc_risk_per_trade_usd": 40.0,
            "usoil_risk_per_trade_usd": 30.0,
            "rui_ro_toi_da_moi_lenh_phan_tram": 0.8,
            "so_vi_the_toi_da": 2,
        })
        assert c_ok == 200 and r_ok["ok"]
        saved = json.loads((tmp_path / "config" / "nguong.json").read_text(encoding="utf-8"))
        assert saved["risk_per_trade_usd"] == 20.0
        assert saved["risk_per_trade_usd_by_symbol"] == {"XAUUSD": 40.0, "BTCUSD": 40.0, "USOIL": 30.0}
        assert saved["rui_ro_toi_da_moi_lenh_phan_tram"] == 0.8
        assert saved["so_vi_the_toi_da"] == 2
    finally:
        srv.shutdown()
        srv.server_close()
