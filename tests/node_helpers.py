"""Node sitesi testlerinin yardımcıları: sahte ``systemctl`` ve sahte ``node``.

* Sahte ``systemctl`` küçük bir systemd taklididir: geçici dizindeki **gerçekten üretilmiş**
  ``platform-<alan>-app.service`` dosyasını okur; ``ConditionPathExists``, ``EnvironmentFile``,
  ``WorkingDirectory`` ve ``ExecStart`` satırlarını uygular (ExecStart'taki ``/usr/bin/env``
  ile zorla verilen değişkenler dahil). ``restart/start/stop/is-active`` desteklenir.
* Sahte ``node`` 127.0.0.1'de gerçek bir HTTP sunucusu açar; davranışını başlangıç dosyasının
  içeriği belirler (ör. ``{"mode": "ok", "version": "v1"}``).

Root, systemd, Node veya ağ (127.0.0.1 dışı) gerekmez; her şey geçici dizindedir.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from pathlib import Path

from helpers import write_site

FAKE_SYSTEMCTL = r'''#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
from pathlib import Path

unit_dir = Path(os.environ["FAKE_UNIT_DIR"])
state = Path(os.environ["FAKE_STATE_DIR"])
state.mkdir(parents=True, exist_ok=True)
with open(state / "calls.log", "a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\n")
args = [a for a in sys.argv[1:] if not a.startswith("-")]
verb, unit = args[0], args[1]
pidf, exitf = state / (unit + ".pid"), state / (unit + ".exit")

def alive():
    try:
        pid = int(pidf.read_text())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().split()
        return stat[2] != "Z"
    except OSError:
        return False

def stop():
    try:
        pid = int(pidf.read_text())
        os.killpg(pid, signal.SIGTERM)
        for _ in range(100):
            if not alive():
                break
            time.sleep(0.05)
        else:
            os.killpg(pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass
    pidf.unlink(missing_ok=True)

def parse(path):
    keys = {}
    for line in Path(path).read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            keys.setdefault(k.strip(), v.strip())
    return keys

def start():
    keys = parse(unit_dir / unit)
    cond = keys.get("ConditionPathExists")
    if cond and not Path(cond).exists():
        return 0  # systemd: koşul tutmazsa birim atlanır (hata değil)
    env = {"PATH": "/usr/bin:/bin"}
    for line in Path(keys["EnvironmentFile"]).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    exitf.unlink(missing_ok=True)
    cmd = keys["ExecStart"]
    shell = f'{cmd}; echo $? > "{exitf}"'
    proc = subprocess.Popen(["/bin/sh", "-c", shell], cwd=keys["WorkingDirectory"], env=env,
                            start_new_session=True, stdout=open(state / (unit + ".out"), "a"),
                            stderr=subprocess.STDOUT)
    pidf.write_text(str(proc.pid))
    return 0

if os.environ.get("FAKE_SYSTEMCTL_DENY") and verb in ("restart", "start", "stop"):
    print("Failed to restart " + unit + ": Access denied", file=sys.stderr)
    sys.exit(1)
if verb in ("restart", "start"):
    if verb == "restart":
        stop()
    elif alive():
        sys.exit(0)
    sys.exit(start())
if verb == "stop":
    stop()
    sys.exit(0)
if verb == "is-active":
    if alive():
        print("active"); sys.exit(0)
    code = exitf.read_text().strip() if exitf.exists() else ""
    if code and code != "0" and code != "143":
        print("failed"); sys.exit(3)
    print("inactive"); sys.exit(3)
sys.exit(0)
'''

FAKE_NODE = r'''#!/usr/bin/env python3
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer

entry = sys.argv[-1]
spec = json.loads(open(entry).read().split("\n", 1)[0].lstrip("/ "))
mode = spec.get("mode", "ok")
if mode == "crash":
    sys.exit(1)
if mode == "config_error":
    sys.exit(78)
host = os.environ.get(spec.get("host_env", "HOST"), "")
port = int(os.environ.get(spec.get("port_env", "PORT"), "0"))
health_calls = {"n": 0}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        if self.path == spec.get("health", "/healthz"):
            health_calls["n"] += 1
            code = 500 if mode == "unhealthy" else 200
            if mode == "crash_after" and health_calls["n"] >= 1:
                threading.Timer(0.1, lambda: os._exit(1)).start()
            body = b"ok"
        else:
            code = 200
            body = json.dumps({
                "version": spec.get("version"),
                "host": host,
                "node_env": os.environ.get("NODE_ENV"),
                "has_secret": bool(os.environ.get("APP_SECRET")),
                "cwd": os.getcwd(),
                "argv": sys.argv[1:-1],
                "xff": self.headers.get("X-Forwarded-For"),
            }).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

HTTPServer((host, port), H).serve_forever()
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def app_entry(version: str, mode: str = "ok", **extra) -> bytes:
    spec = {"version": version, "mode": mode, **extra}
    return ("// " + json.dumps(spec) + "\nexport {}\n").encode()


def install_fakes(base: Path) -> tuple[Path, Path, Path]:
    """Sahte systemctl ve node'u yazar; (systemctl, node, durum dizini) döndürür."""
    bindir = base / "fakebin"
    bindir.mkdir(exist_ok=True)
    systemctl = bindir / "systemctl"
    systemctl.write_text(FAKE_SYSTEMCTL)
    systemctl.chmod(0o755)
    node = bindir / "node"
    node.write_text(FAKE_NODE)
    node.chmod(0o755)
    return systemctl, node, base / "fake-systemd"


def write_node_site(base: Path, domain: str = "web.example.com.tr", **overrides: str) -> Path:
    values = {
        "SITE_USER": "site-web",
        "ALIASES": None,
        "TYPE": "node",
        "APP_PORT": "3000",
        "APP_ENTRY": "server/index.mjs",
        "NODE_BIN": "/usr/bin/node",
        "HEALTH_TIMEOUT": "5",
    }
    values.update(overrides)
    return write_site(base, domain=domain, **values)


def stop_all(state: Path, systemctl: Path) -> None:
    """Testin sonunda çalışan sahte servisleri durdurur."""
    for pidf in state.glob("*.pid"):
        subprocess.run([str(systemctl), "stop", pidf.name[: -len(".pid")]], capture_output=True)


def wait_port_closed(port: int, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return
        time.sleep(0.05)


def env_for_fakes(unit_dir: Path, state: Path) -> dict[str, str]:
    return {"FAKE_UNIT_DIR": str(unit_dir), "FAKE_STATE_DIR": str(state)}


__all__ = [
    "app_entry", "env_for_fakes", "free_port", "install_fakes", "stop_all", "wait_port_closed",
    "write_node_site", "os",
]
