"""Sunucuda site açma/kapama ve otomatik yayın modunu ayarlama (root gerekir).

Varsayılan **yalnız plan**dır: yapılacak her adım yazdırılır, hiçbir şey değişmez.
``apply=True`` ile uygulanır. Kurallar:

* Yalnız ``MANAGED_MARKER`` taşıyan dosyalara yazılır; başka bir dosya aynı yoldaysa durulur.
* Sunucudaki etkin Nginx dosyalarında (platform dışı) aynı ``server_name`` varsa durulur;
  ``PROTECTED_HOSTS`` (ör. api.booy.com.tr) hiçbir zaman kullanılmaz.
* Nginx değişikliği ``nginx -t`` geçmezse yazılan dosyalar eski hâline döndürülür, reload yapılmaz.
* Site verisi (``releases/``) ``remove`` ile silinmez.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .config import ConfigError, Platform, Site, check_site_against_platform
from .release import site_paths
from .render import (
    MANAGED_MARKER,
    RenderedFile,
    nginx_enabled_link,
    nginx_site_path,
    render_nginx_site,
    render_snippets,
    render_units,
    unit_names,
)

_SERVER_NAME_RE = re.compile(r"^\s*server_name\s+([^;]+);", re.M)


class ProvisionError(Exception):
    pass


@dataclass
class Plan:
    apply: bool
    steps: list[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        self.steps.append(text)


def _run(plan: Plan, argv: list[str], *, check: bool = True) -> subprocess.CompletedProcess | None:
    plan.note("$ " + " ".join(argv))
    if not plan.apply:
        return None
    proc = subprocess.run(argv, capture_output=True, text=True)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise ProvisionError(f"komut başarısız ({proc.returncode}): {' '.join(argv)}\n" + "\n".join(detail))
    return proc


def _is_managed(path: Path) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readline().startswith(MANAGED_MARKER)
    except OSError:
        return False


def enabled_server_names(platform: Platform) -> dict[str, list[Path]]:
    """Platform dışındaki etkin Nginx dosyalarında geçen server_name'ler."""
    names: dict[str, list[Path]] = {}
    if not platform.nginx_enabled.is_dir():
        return names
    for entry in sorted(platform.nginx_enabled.iterdir()):
        real = entry.resolve()
        if not real.is_file() or _is_managed(real):
            continue
        try:
            text = real.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _SERVER_NAME_RE.finditer(text):
            for name in match.group(1).split():
                names.setdefault(name.lower(), []).append(entry)
    return names


def check_conflicts(site: Site, platform: Platform) -> None:
    try:
        check_site_against_platform(site, platform)
    except ConfigError as exc:
        raise ProvisionError(str(exc)) from None
    taken = enabled_server_names(platform)
    clash = {h: taken[h] for h in site.all_hosts if h in taken}
    if clash:
        where = "; ".join(f"{h}: {', '.join(str(p) for p in ps)}" for h, ps in clash.items())
        raise ProvisionError(f"{site.domain}: bu ad(lar) platform dışı bir Nginx dosyasında zaten var: {where}")


def _write_managed(plan: Plan, files: list[RenderedFile], backups: dict[Path, bytes | None]) -> list[Path]:
    """Değişen dosyaları yazar; değişmeyenleri atlar. Yazılanların eski içeriği ``backups``'a."""
    written = []
    for f in files:
        old = f.path.read_bytes() if f.path.exists() else None
        if old is not None and not _is_managed(f.path):
            raise ProvisionError(f"{f.path} platform-infra'ya ait değil (işaret satırı yok); üzerine yazılmaz")
        if old == f.content.encode("utf-8"):
            plan.note(f"= {f.path} (değişmedi)")
            continue
        plan.note(("~ " if old is not None else "+ ") + str(f.path))
        if plan.apply:
            backups[f.path] = old
            f.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.path.with_name(f".{f.path.name}.platform-tmp")
            tmp.write_text(f.content, encoding="utf-8")
            os.chmod(tmp, f.mode)
            os.replace(tmp, f.path)
        written.append(f.path)
    return written


def _restore(backups: dict[Path, bytes | None]) -> None:
    for path, old in backups.items():
        if old is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(old)


def _nginx_test_and_reload(plan: Plan, backups: dict[Path, bytes | None], created_links: list[Path]) -> None:
    proc = _run(plan, ["nginx", "-t"], check=False)
    if proc is not None and proc.returncode != 0:
        for link in created_links:
            link.unlink(missing_ok=True)
        _restore(backups)
        detail = "\n".join((proc.stderr or "").strip().splitlines()[-5:])
        raise ProvisionError("nginx -t başarısız; değişiklikler geri alındı, reload yapılmadı\n" + detail)
    _run(plan, ["systemctl", "reload", "nginx"])


def _require_root(plan: Plan) -> None:
    if plan.apply and os.geteuid() != 0 and not os.environ.get("PLATFORM_TEST_ALLOW_NONROOT"):
        raise ProvisionError("--apply root gerektirir (sudo)")


def add_site(
    site: Site,
    platform: Platform,
    site_conf_source: Path,
    platform_conf_source: Path,
    *,
    apply: bool = False,
) -> Plan:
    plan = Plan(apply)
    _require_root(plan)
    check_conflicts(site, platform)
    if site.tls == "letsencrypt":
        cert = platform.cert_dir / site.cert_name / "fullchain.pem"
        if not cert.exists():
            raise ProvisionError(
                f"sertifika yok: {cert}. Önce sertifikayı alın ya da sitede geçici olarak TLS=none kullanın"
            )

    # 1) Site kullanıcısı: giriş kabuğu yok, ev dizini site kökü.
    paths = site_paths(site, platform)
    exists = _run(plan, ["getent", "passwd", site.site_user], check=False)
    if exists is None or exists.returncode != 0:
        _run(plan, ["useradd", "--system", "--user-group", "--no-create-home",
                    "--home-dir", str(paths.root), "--shell", "/usr/sbin/nologin", site.site_user])

    # 2) Dizinler. Site kökü ve releases: sahibi site kullanıcısı, grubu WEB_GROUP, setgid (Nginx
    #    yalnız okur; başka site kullanıcıları göremez). incoming/state yalnız site kullanıcısının.
    owner = f"{site.site_user}:{platform.web_group}"
    for directory, mode, own in (
        (platform.sites_root, "0755", "root:root"),
        (platform.acme_root, "0755", "root:root"),
        (paths.root, "2750", owner),
        (paths.releases, "2750", owner),
        (paths.incoming, "0700", f"{site.site_user}:{site.site_user}"),
        (paths.state, "0700", f"{site.site_user}:{site.site_user}"),
    ):
        _run(plan, ["install", "-d", "-m", mode, "-o", own.split(":")[0], "-g", own.split(":")[1], str(directory)])

    # 3) Platform ve site tanımı sunucuya (/etc/platform/); CLI ve birimler bunları okur.
    backups: dict[Path, bytes | None] = {}
    conf_files = [
        RenderedFile(
            platform.config_dir / "platform.conf",
            f"{MANAGED_MARKER} platform-config\n" + Path(platform_conf_source).read_text(encoding="utf-8"),
        ),
        RenderedFile(
            platform.config_dir / "sites" / f"{site.domain}.conf",
            f"{MANAGED_MARKER} site-config {site.domain}\n" + Path(site_conf_source).read_text(encoding="utf-8"),
        ),
    ]
    _write_managed(plan, conf_files, backups)

    # 4) systemd birimleri (yazılır ama ETKİNLEŞTİRİLMEZ; bkz. set_auto).
    if _write_managed(plan, render_units(site, platform), backups):
        _run(plan, ["systemctl", "daemon-reload"])

    # 5) Nginx: ortak parçalar + site dosyası + sites-enabled bağlantısı; nginx -t; reload.
    nginx_files = render_snippets(platform) + [render_nginx_site(site, platform)]
    changed = _write_managed(plan, nginx_files, backups)
    links = [(nginx_enabled_link(site, platform), nginx_site_path(site, platform))]
    if platform.manage_default_server:
        links.append((platform.nginx_enabled / "platform-default.conf", platform.nginx_available / "platform-default.conf"))
    created_links = []
    for link, target in links:
        if link.is_symlink() and Path(os.readlink(link)) == target:
            continue
        if link.exists() or link.is_symlink():
            raise ProvisionError(f"{link} başka bir yeri gösteriyor; elle inceleyin")
        plan.note(f"+ {link} -> {target}")
        if plan.apply:
            link.symlink_to(target)
        created_links.append(link)
    if changed or created_links:
        _nginx_test_and_reload(plan, backups, created_links)
    else:
        plan.note("= Nginx değişmedi; reload gerekmiyor")
    return plan


def remove_site(site: Site, platform: Platform, *, apply: bool = False) -> Plan:
    """Siteyi yayından kaldırır: otomatik yayını kapatır, sites-enabled bağlantısını siler,
    nginx -t + reload. Site dosyaları, sürümler ve kullanıcı yerinde kalır (geri açmak: ``add``)."""
    plan = Plan(apply)
    _require_root(plan)
    set_auto(site, platform, "off", apply=apply, plan=plan)
    link = nginx_enabled_link(site, platform)
    if link.is_symlink():
        if not _is_managed(link.resolve()):
            raise ProvisionError(f"{link} platform-infra'ya ait değil; dokunulmaz")
        plan.note(f"- {link}")
        if apply:
            link.unlink()
        _nginx_test_and_reload(plan, {}, [])
    else:
        plan.note(f"= {link} zaten yok")
    plan.note(f"Veri korunur: {site_paths(site, platform).root}")
    return plan


def set_auto(site: Site, platform: Platform, mode: str, *, apply: bool = False, plan: Plan | None = None) -> Plan:
    """Otomatik yayın modu: ``off`` | ``pull`` (timer -> GitHub Release) | ``incoming`` (path -> gelen kutusu)."""
    plan = plan or Plan(apply)
    _require_root(plan)
    names = unit_names(site)
    pull_timer = names["platform-pull.timer.tmpl"]
    ingest_path = names["platform-ingest.path.tmpl"]
    if mode == "pull" and site.source != "github-release":
        raise ProvisionError("pull modu SOURCE=github-release gerektirir")
    wanted = {"off": set(), "pull": {pull_timer}, "incoming": {ingest_path}}.get(mode)
    if wanted is None:
        raise ProvisionError("mod off, pull ya da incoming olmalı")
    for unit in (pull_timer, ingest_path):
        if unit in wanted:
            if not (platform.unit_dir / unit).exists() and apply:
                raise ProvisionError(f"{unit} yok; önce 'platform-site add'")
            _run(plan, ["systemctl", "enable", "--now", unit])
        else:
            _run(plan, ["systemctl", "disable", "--now", unit], check=False)
    plan.note(f"Not: kalıcı olması için site tanımında AUTO={mode} yazın (şu an: AUTO={site.auto}).")
    return plan
