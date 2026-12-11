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
# '#' ile yorum yazılamayan dosyalar (polkit kuralları JavaScript'tir) için aynı işaret.
JS_MANAGED_MARKER = "// platform-infra: managed"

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


def env_file(site: Site, platform: Platform) -> Path:
    """Node uygulamasının gizli ortam dosyası (root, 0600; depoda değil)."""
    return platform.config_dir / "env" / f"{site.domain}.env"


def polkit_rule_path(site: Site, platform: Platform) -> Path:
    return platform.polkit_rules_dir / f"60-platform-{site.slug}.rules"


def app_unit_name(site: Site) -> str:
    return f"platform-{site.slug}-app.service"


def _ingest_globs(site: Site, site_root: Path) -> str:
    if site.node is None:
        return f"PathExistsGlob={site_root}/incoming/*.tar.gz.sha256"
    return "\n".join(f"PathExistsGlob={site_root}/{comp}/incoming/*.tar.gz.sha256" for comp in site.components)


def site_values(site: Site, platform: Platform) -> dict[str, object]:
    site_root = platform.sites_root / site.domain
    values = {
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
        "NODE": site.is_node,
        "INGEST_GLOBS": _ingest_globs(site, site_root),
    }
    if site.node is not None:
        values.update(node_values(site, platform, site_root))
    return values


def node_values(site: Site, platform: Platform, site_root: Path) -> dict[str, object]:
    node = site.node
    assert node is not None
    forced = ["NODE_ENV=production"]
    forced += [f"{name}=127.0.0.1" for name in node.host_env]
    forced += [f"{name}={node.port}" for name in node.port_env]
    acl = "".join(f"        allow {cidr};\n" for cidr in node.allow_cidrs)
    if acl:
        acl += "        deny all;\n"
    values: dict[str, object] = {
        "APP_PORT": node.port,
        "APP_ENTRY": node.entry,
        "APP_ROOT": site_root / "app",
        "APP_UNIT": app_unit_name(site),
        "STATIC_ROOT": site_root / "static" / "current",
        "STATIC": node.static,
        "NODE_BIN": node.node_bin,
        "HEAP_MB": node.heap_mb,
        "MEMORY_MAX_MB": node.memory_max_mb,
        "MEMORY_HIGH_MB": node.memory_high_mb,
        "CPU_QUOTA_PERCENT": node.cpu_quota_percent,
        "TASKS_MAX": node.tasks_max,
        "EGRESS_LOCALHOST": node.egress == "localhost",
        "FORCED_ENV": " ".join(forced),
        "ENV_FILE": env_file(site, platform),
        "UPSTREAM": "platform_" + site.slug.replace("-", "_") + "_app",
        "PROXY_PATHS": " ".join(node.proxy_paths),
        "CLIENT_MAX_BODY_MB": node.client_max_body_mb,
        "HAS_CSP": bool(site.csp),
        "ACL": acl,
        "TRY_FILES": "$uri $uri/ /index.html" if node.spa_fallback else "$uri $uri/ $uri.html =404",
        "JS_MARKER": JS_MANAGED_MARKER,
    }
    return values


def _node_body(values: dict[str, object]) -> str:
    """Node sitesinin sunucu bloğu gövdesi (HTTPS bloğunda; TLS=none ise HTTP bloğunda)."""
    site_paths = str(values["PROXY_PATHS"]).split()
    locations = []
    for prefix in site_paths:
        match = "/" if prefix == "/" else f"^~ {prefix}"
        locations.append(render_template("nginx/node-location.conf.tmpl", {**values, "MATCH": match}))
    body = render_template("nginx/node-body.conf.tmpl", {**values, "LOCATIONS": "".join(locations)})
    return body.rstrip("\n")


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
    values = site_values(site, platform)
    if site.is_node:
        values["BODY"] = _node_body(values)
        return RenderedFile(nginx_site_path(site, platform), render_template("nginx/site-node.conf.tmpl", values))
    return RenderedFile(nginx_site_path(site, platform), render_template("nginx/site-static.conf.tmpl", values))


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


NODE_UNIT_TEMPLATES = (("platform-app.service.tmpl", "platform-{slug}-app.service"),)


def unit_names(site: Site) -> dict[str, str]:
    templates = UNIT_TEMPLATES + (NODE_UNIT_TEMPLATES if site.is_node else ())
    return {tmpl: name.format(slug=site.slug) for tmpl, name in templates}


def render_polkit(site: Site, platform: Platform) -> RenderedFile | None:
    """Node sitesinde: site kullanıcısının yalnız kendi uygulama birimini yönetmesine izin veren kural."""
    if not site.is_node:
        return None
    return RenderedFile(polkit_rule_path(site, platform), render_template("polkit/platform-app.rules.tmpl", site_values(site, platform)))


def render_units(site: Site, platform: Platform) -> list[RenderedFile]:
    values = site_values(site, platform)
    return [
        RenderedFile(platform.unit_dir / name, render_template(f"systemd/{tmpl}", values))
        for tmpl, name in unit_names(site).items()
    ]
