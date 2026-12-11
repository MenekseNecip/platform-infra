"""Şablonlardan Nginx ve systemd dosyalarının üretilmesi.

Şablon sözdizimi bilerek küçük tutuldu (Nginx'in kendi ``$değişken`` sözdizimiyle çakışmaz):

* ``{{AD}}``: değerle değiştirilir; tanımsız ad hata verir.
* ``{{#if AD}} ... {{/if AD}}``: AD doğruysa içerik kalır, değilse atılır.
* ``{{#unless AD}} ... {{/unless AD}}``: tersi.

Üretilen her Nginx dosyasının ilk satırı ``MANAGED_MARKER`` ile başlar; ``site`` komutları
yalnızca bu işareti taşıyan dosyaların üzerine yazar veya onları kaldırır.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .config import Platform, Site

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
MANAGED_MARKER = "# platform-infra: managed"

_BLOCK_RE = re.compile(r"\{\{#(if|unless) ([A-Z0-9_]+)\}\}\n?(.*?)\{\{/\1 \2\}\}\n?", re.S)
_VAR_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")


class RenderError(Exception):
    pass


def render_text(template: str, values: dict[str, object]) -> str:
    def block(match: re.Match[str]) -> str:
        kind, name, body = match.groups()
        if name not in values:
            raise RenderError(f"şablonda tanımsız koşul: {name}")
        keep = bool(values[name]) if kind == "if" else not values[name]
        return body if keep else ""

    previous = None
    text = template
    while previous != text:  # iç içe farklı adlı bloklar
        previous = text
        text = _BLOCK_RE.sub(block, text)

    def var(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise RenderError(f"şablonda tanımsız değişken: {name}")
        return str(values[name])

    text = _VAR_RE.sub(var, text)
    if "{{" in text:
        raise RenderError("şablonda işlenmemiş '{{' kaldı")
    return text


def render_template(name: str, values: dict[str, object]) -> str:
    return render_text((TEMPLATES / name).read_text(encoding="utf-8"), values)


def site_values(site: Site, platform: Platform) -> dict[str, object]:
    site_root = platform.sites_root / site.domain
    return {
        "MARKER": MANAGED_MARKER,
        "DOMAIN": site.domain,
        "SLUG": site.slug,
        "ALL_HOSTS": " ".join(site.all_hosts),
        "CANONICAL_HOST": site.canonical_host,
        "REDIRECT_HOSTS": " ".join(site.redirect_hosts),
        "HAS_REDIRECT_HOSTS": bool(site.redirect_hosts),
        "TLS": site.tls == "letsencrypt",
        "HTTP_LISTEN": platform.listen(platform.http_port),
        "HTTPS_LISTEN": platform.listen(platform.https_port) + " ssl",
        "HTTP2_DIRECTIVE": platform.http2_mode == "directive",
        "HTTPS_PORT_SUFFIX": "" if platform.https_port == 443 else f":{platform.https_port}",
        "CERT_FULLCHAIN": platform.cert_dir / site.cert_name / "fullchain.pem",
        "CERT_KEY": platform.cert_dir / site.cert_name / "privkey.pem",
        "SNIPPETS": platform.nginx_snippets,
        "SITE_ROOT": site_root,
        "DOC_ROOT": site_root / "current",
        "LOG_DIR": platform.nginx_log_dir,
        "CSP": site.csp,
        "HSTS": site.hsts,
        "SITE_USER": site.site_user,
        "WEB_GROUP": platform.web_group,
        "CLI_PATH": platform.cli_path,
        "CONFIG_DIR": platform.config_dir,
    }


@dataclass(frozen=True)
class RenderedFile:
    path: Path
    content: str
    mode: int = 0o644


def nginx_site_path(site: Site, platform: Platform) -> Path:
    return platform.nginx_available / f"platform-{site.domain}.conf"


def nginx_enabled_link(site: Site, platform: Platform) -> Path:
    return platform.nginx_enabled / f"platform-{site.domain}.conf"


def render_nginx_site(site: Site, platform: Platform) -> RenderedFile:
    return RenderedFile(nginx_site_path(site, platform), render_template("nginx/site-static.conf.tmpl", site_values(site, platform)))


def platform_values(platform: Platform) -> dict[str, object]:
    return {
        "MARKER": MANAGED_MARKER,
        "ACME_ROOT": platform.acme_root,
        "SNIPPETS": platform.nginx_snippets,
        "HTTP_LISTEN": platform.listen(platform.http_port),
        "HTTPS_LISTEN": platform.listen(platform.https_port),
        "HTTP2_SOCKET": platform.http2_mode == "socket",
        "HTTP2_DIRECTIVE": platform.http2_mode == "directive",
    }


def render_snippets(platform: Platform) -> list[RenderedFile]:
    values = platform_values(platform)
    out = [
        RenderedFile(platform.nginx_snippets / name, render_template(f"nginx/snippets/{name}.tmpl", values))
        for name in ("platform-acme.conf", "platform-tls.conf", "platform-static.conf")
    ]
    if platform.manage_default_server:
        out.append(
            RenderedFile(
                platform.nginx_available / "platform-default.conf",
                render_template("nginx/platform-default.conf.tmpl", values),
            )
        )
    return out


UNIT_TEMPLATES = (
    ("platform-pull.service.tmpl", "platform-{slug}-pull.service"),
    ("platform-pull.timer.tmpl", "platform-{slug}-pull.timer"),
    ("platform-ingest.service.tmpl", "platform-{slug}-ingest.service"),
    ("platform-ingest.path.tmpl", "platform-{slug}-ingest.path"),
)


def unit_names(site: Site) -> dict[str, str]:
    return {tmpl: name.format(slug=site.slug) for tmpl, name in UNIT_TEMPLATES}


def render_units(site: Site, platform: Platform) -> list[RenderedFile]:
    values = site_values(site, platform)
    return [
        RenderedFile(platform.unit_dir / name, render_template(f"systemd/{tmpl}", values))
        for tmpl, name in unit_names(site).items()
    ]
