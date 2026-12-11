"""Testlerin ortak yardımcıları. Testler root gerektirmez; her şey geçici dizinde olur,
sunucudaki Nginx'e, systemd'ye, /etc'e veya ağa (127.0.0.1 dışı) dokunulmaz."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "lib"))

from platform_infra import config  # noqa: E402

CLI = REPO / "bin" / "platform-site"


def write_platform(base: Path, **overrides: str) -> Path:
    values = {
        "NAME": "test",
        "LISTEN_ADDR": "127.0.0.1",
        "HTTP_PORT": "18080",
        "HTTPS_PORT": "18443",
        "SITES_ROOT": str(base / "srv" / "sites"),
        "ACME_ROOT": str(base / "acme"),
        "CERT_DIR": str(base / "certs"),
        "NGINX_SITES_AVAILABLE": str(base / "nginx" / "sites-available"),
        "NGINX_SITES_ENABLED": str(base / "nginx" / "sites-enabled"),
        "NGINX_SNIPPETS": str(base / "nginx" / "snippets"),
        "NGINX_LOG_DIR": str(base / "log"),
        "SYSTEMD_UNIT_DIR": str(base / "systemd"),
        "CONFIG_DIR": str(base / "etc-platform"),
        "WEB_GROUP": "www-data",
        "PROTECTED_HOSTS": "api.booy.com.tr api-dev.booy.com.tr",
        "FORBIDDEN_PORTS": "8443",
        "MANAGE_DEFAULT_SERVER": "no",
        "NGINX_HTTP2": "socket",
    }
    values.update(overrides)
    path = base / "inventory" / "platform.conf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items() if v is not None))
    return path


def write_site(base: Path, domain: str = "example.com.tr", **overrides: str) -> Path:
    values = {
        "DOMAIN": domain,
        "ALIASES": f"www.{domain}",
        "SITE_USER": "site-example",
        "TLS": "letsencrypt",
        "KEEP_RELEASES": "3",
        "SOURCE": "manual",
        "AUTO": "off",
    }
    values.update(overrides)
    path = base / "inventory" / "sites" / f"{domain}.conf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items() if v is not None))
    return path


def make_tar(path: Path, files: dict[str, bytes], *, extra=None) -> str:
    """``files``: arşiv içi yol -> içerik. ``extra(tar)`` özel üyeler eklemek için."""
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
        if extra:
            extra(tar)
    return hashlib.sha256(path.read_bytes()).hexdigest()


SITE_FILES = {
    "index.html": b"<!doctype html><title>v</title>",
    "assets/app.3f9c2a1b.js": b"console.log(1)",
    "404.html": b"yok",
}


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="platform-test-")
        self.base = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.platform_file = write_platform(self.base)

    def load(self, site_file: Path | None = None, **site_overrides: str):
        site_file = site_file or write_site(self.base, **site_overrides)
        return config.load_platform(self.platform_file), config.load_site(site_file)

    def make_site_root(self, platform, site) -> Path:
        root = platform.sites_root / site.domain
        root.mkdir(parents=True)
        os.chmod(root, 0o2750)
        return root
