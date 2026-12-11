"""Node sitelerinin uygulama servisi: yeniden başlatma, durum ve sağlık denetimi.

Yayın komutları site kullanıcısıyla çalışır (root değil). Site kullanıcısı yalnız kendi
``platform-<alan>-app.service`` birimini başlatıp durdurabilir ve yeniden başlatabilir;
bu izin ``platform-site add`` ile kurulan polkit kuralından gelir. Sağlık denetimi doğrudan
``127.0.0.1:<APP_PORT>`` üzerinden yapılır; Nginx'ten ve dış ağdan geçmez.
"""

from __future__ import annotations

import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .config import Platform, Site


class ServiceError(Exception):
    pass


def app_unit(site: Site) -> str:
    return f"platform-{site.slug}-app.service"


@dataclass(frozen=True)
class Health:
    ok: bool
    detail: str


def _systemctl(platform: Platform, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [str(platform.systemctl), *args], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ServiceError(f"systemctl çalıştırılamadı: {exc}") from None


def restart(site: Site, platform: Platform) -> None:
    proc = _systemctl(platform, "restart", app_unit(site))
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
        raise ServiceError(f"{app_unit(site)} yeniden başlatılamadı: " + " | ".join(detail))


def stop(site: Site, platform: Platform) -> None:
    _systemctl(platform, "stop", app_unit(site))


def state(site: Site, platform: Platform) -> str:
    """``systemctl is-active`` çıktısı: active, inactive, failed, activating …"""
    proc = _systemctl(platform, "is-active", app_unit(site), timeout=30)
    return (proc.stdout.strip() or "unknown").splitlines()[0]


def probe(site: Site, timeout: float = 2.0) -> Health:
    """Tek bir sağlık isteği: 2xx yanıt sağlıklıdır. Yönlendirme izlenmez, vekil kullanılmaz."""
    assert site.node is not None
    url = f"http://127.0.0.1:{site.node.port}{site.node.health_path}"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # noqa: D401
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": "platform-infra-health"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = resp.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return Health(False, f"bağlanılamadı ({reason})")
    if 200 <= code < 300:
        return Health(True, f"HTTP {code}")
    return Health(False, f"HTTP {code}")


# İlk başarılı yanıttan sonra ikinci denetime kadar beklenen süre (testler kısaltır).
STABLE_SECONDS = 2.0
POLL_INTERVAL = 0.5


def wait_healthy(site: Site, platform: Platform) -> Health:
    """Servis etkin ve sağlık ucu 2xx olana kadar bekler (en çok HEALTH_TIMEOUT saniye).

    İlk başarılı yanıttan sonra ``STABLE_SECONDS`` bekleyip bir kez daha denetler: hemen
    çöken ya da yeniden başlama döngüsüne giren bir sürüm böylece sağlıklı sayılmaz.
    """
    assert site.node is not None
    deadline = time.monotonic() + site.node.health_timeout
    last = Health(False, "denetlenmedi")
    while time.monotonic() < deadline:
        current = state(site, platform)
        if current == "failed":
            return Health(False, f"servis durumu: {current}")
        if current == "active":
            last = probe(site)
            if last.ok:
                time.sleep(STABLE_SECONDS)
                again = probe(site)
                current = state(site, platform)
                if again.ok and current == "active":
                    return Health(True, again.detail)
                last = Health(False, f"ilk yanıttan sonra bozuldu ({again.detail}, servis: {current})")
        else:
            last = Health(False, f"servis durumu: {current}")
        time.sleep(POLL_INTERVAL)
    return Health(False, f"{site.node.health_timeout} sn içinde sağlıklı olmadı: {last.detail}")
