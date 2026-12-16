import socket
import subprocess
import sys
import time

import httpx
import yaml


def test_startup(tmp_path):
    with open("config.example.yaml", encoding="utf8") as stream:
        cfg = yaml.safe_load(stream)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg["server"]["proxy_port"] = port
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        cfg["server"]["admin_port"] = sock.getsockname()[1]
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "zmusic", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False
        ) as client:
            for _ in range(40):
                try:
                    response = client.get("/healthz")
                    break
                except httpx.ConnectError:
                    assert proc.poll() is None
                    time.sleep(0.1)
            else:
                raise AssertionError("startup timeout")
            assert response.json() == {"status": "alive", "cdn_configured": False}
            assert client.get("/rest/stream?t=secret").status_code == 400
    finally:
        proc.terminate()
        log = proc.communicate(timeout=10)[0]
    assert b"secret" not in log and b"missing_id" in log
