import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def render(out, gateway="172.20.0.1"):
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "deploy/seoul/render.py"),
            "--shanghai-ip",
            "192.0.2.10",
            "--seoul-ip",
            "192.0.2.20",
            "--bridge",
            "172.20.0.0/16",
            "--bridge-gateway",
            gateway,
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
    )


def test_suite_routes_and_console_stay_separate(tmp_path):
    out = tmp_path / "hosts"
    result = render(out)
    assert result.returncode == 0, result.stderr
    shanghai = (out / "shanghai-nginx.conf").read_text()
    assert "server_name 192.0.2.10;" in shanghai
    assert "172.20.0.0/16 1;" in shanghai and "172.20.0.1 0;" in shanghai
    assert "default http://gateway:4000;" in shanghai
    assert "1 https://192.0.2.20;" in shanghai
    assert "proxy_ssl_verify on;" in shanghai
    assert "proxy_next_upstream off;" in shanghai
    assert "proxy_pass $pp_backend;" in shanghai.split("location /api/ {")[1].split("}")[0]
    suite = (out / "pp-router-suite.conf").read_text()
    assert "if ($remote_addr != 192.0.2.10) { return 403; }" in suite
    assert "pp-router-seoul.internal" in suite
    assert "chat/completions" in suite and "internal/v1/suite/companies/" in suite
    assert "admin" not in suite.split("server {")[1]
    assert "location / { return 404; }" in suite
    assert "location = / { return 404; }" in (out / "pp-router-http.conf").read_text()
    assert "server_name 192.0.2.20;" in (out / "pp-router-ip.conf").read_text()
    assert "--cert-name 192.0.2.20" in (out / "renew").read_text()


def test_gateway_must_belong_to_the_bridge(tmp_path):
    out = tmp_path / "hosts"
    assert render(out, "172.21.0.1").returncode != 0
    assert not out.exists()
