"""Platform ve site tanımlarının okunması ve doğrulanması.

Biçim: satır başına ``ANAHTAR=değer``; ``#`` ile başlayan satırlar yorumdur.
Dosyalar kabuk tarafından **source edilmez**; yalnızca bu modül okur, böylece
tanım dosyasına komut gizlenemez. Değerler isteğe bağlı olarak tek veya çift
tırnak içinde yazılabilir (tırnaklar atılır, kaçış işlenmez).
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    """Tanım dosyası okunamadı veya geçersiz."""


_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
# RFC 1123 etiketleri; en az iki etiket; küçük harf; IDN yalnız punycode (xn--) olarak.
_LABEL_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_ASSET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.tar\.gz$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
# Nginx'te çift tırnak içine yazılan serbest metinler (CSP, HSTS): tırnak ve ters bölü
# dizgeden kaçışa, '$' değişken açılımına, satır sonu yapılandırma bozulmasına yol açar.
_UNSAFE_NGINX_VALUE = re.compile(r"[\"\\\n\r$\x00-\x1f]")

SOURCES = ("manual", "github-release")
TLS_MODES = ("letsencrypt", "none")
AUTO_MODES = ("off", "pull", "incoming")


def parse_kv_file(path: Path) -> dict[str, str]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"{path}: okunamadı ({exc.strerror})") from None
    values: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"{path}:{lineno}: 'ANAHTAR=değer' bekleniyordu")
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not _KEY_RE.match(key):
            raise ConfigError(f"{path}:{lineno}: geçersiz anahtar '{key}'")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key in values:
            raise ConfigError(f"{path}:{lineno}: '{key}' iki kez tanımlı")
        values[key] = value
    return values


def validate_hostname(name: str) -> str:
    host = name.strip()
    if host != host.lower():
        raise ConfigError(f"alan adı küçük harf olmalı: '{name}'")
    if len(host) > 253 or host.endswith("."):
        raise ConfigError(f"geçersiz alan adı: '{name}'")
    labels = host.split(".")
    if len(labels) < 2 or not all(_LABEL_RE.match(label) for label in labels):
        raise ConfigError(f"geçersiz alan adı: '{name}'")
    if labels[-1].isdigit():
        raise ConfigError(f"alan adı yerine IP verilmiş: '{name}'")
    return host


def slug_for(domain: str) -> str:
    """Birim ve dosya adlarında kullanılan kısa ad: etking.com.tr -> etking-com-tr."""
    return domain.replace(".", "-")


def _bool(value: str, key: str) -> bool:
    low = value.lower()
    if low in ("yes", "true", "1", "evet"):
        return True
    if low in ("no", "false", "0", "hayir", "hayır"):
        return False
    raise ConfigError(f"{key}: yes/no bekleniyordu, '{value}' verildi")


def _int(value: str, key: str, lo: int, hi: int) -> int:
    try:
        num = int(value)
    except ValueError:
        raise ConfigError(f"{key}: tam sayı bekleniyordu, '{value}' verildi") from None
    if not lo <= num <= hi:
        raise ConfigError(f"{key}: {lo}..{hi} aralığında olmalı, {num} verildi")
    return num


def _abs_path(value: str, key: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ConfigError(f"{key}: mutlak ve '..' içermeyen bir yol olmalı: '{value}'")
    return path


def _nginx_safe(value: str, key: str) -> str:
    if _UNSAFE_NGINX_VALUE.search(value):
        raise ConfigError(f"{key}: çift tırnak, ters bölü, '$' veya denetim karakteri içeremez")
    return value


@dataclass(frozen=True)
class Platform:
    """Bir sunucunun (envanter) platform ayarları: inventory/<sunucu>/platform.conf."""

    name: str
    listen_addr: str  # IP adresi ya da "*" (tüm arayüzler)
    http_port: int
    https_port: int
    sites_root: Path
    acme_root: Path
    cert_dir: Path
    nginx_available: Path
    nginx_enabled: Path
    nginx_snippets: Path
    nginx_log_dir: Path
    unit_dir: Path
    config_dir: Path  # sunucudaki /etc/platform
    web_group: str
    protected_hosts: frozenset[str]
    forbidden_ports: frozenset[int]
    manage_default_server: bool
    # HTTP/2 nasıl açılır:
    #   socket    nginx < 1.25.1. "http2" yuva (adres:port) başına YALNIZ BİR KEZ, "listen" satırında
    #             bildirilir; ikinci bildirim "protocol options redefined" uyarısı verir. Platform
    #             siteleri bu yüzden yalnız "listen ... ssl;" yazar. Bildirim, yuvanın sahibindedir:
    #             booy-prod'da Etking'in booy-api dosyası; boş VPS'te platform-default.conf.
    #   directive nginx >= 1.25.1: her sunucu bloğunda "http2 on;".
    http2_mode: str
    cli_path: Path  # sunucudaki platform-site komutu

    def listen(self, port: int) -> str:
        if self.listen_addr == "*":
            return str(port)
        if ":" in self.listen_addr:
            return f"[{self.listen_addr}]:{port}"
        return f"{self.listen_addr}:{port}"


def load_platform(path: Path) -> Platform:
    v = parse_kv_file(path)
    known = {
        "NAME", "LISTEN_ADDR", "HTTP_PORT", "HTTPS_PORT", "SITES_ROOT", "ACME_ROOT", "CERT_DIR",
        "NGINX_SITES_AVAILABLE", "NGINX_SITES_ENABLED", "NGINX_SNIPPETS", "NGINX_LOG_DIR",
        "SYSTEMD_UNIT_DIR", "CONFIG_DIR", "WEB_GROUP", "PROTECTED_HOSTS", "FORBIDDEN_PORTS",
        "MANAGE_DEFAULT_SERVER", "NGINX_HTTP2", "CLI_PATH",
    }
    unknown = sorted(set(v) - known)
    if unknown:
        raise ConfigError(f"{path}: bilinmeyen anahtar(lar): {', '.join(unknown)}")

    # Dinleme adresi her sunucunun envanterinde AÇIKÇA yazılır; varsayılan yoktur. booy-prod'da
    # yanlışlıkla tüm arayüzlerde dinlemek mevcut Nginx yuvalarıyla çakışırdı.
    if "LISTEN_ADDR" not in v:
        raise ConfigError(f"{path}: LISTEN_ADDR zorunlu (IP adresi ya da tüm arayüzler için '*')")
    listen_addr = v["LISTEN_ADDR"]
    if listen_addr != "*":
        try:
            ipaddress.ip_address(listen_addr)
        except ValueError:
            raise ConfigError(f"LISTEN_ADDR: IP adresi ya da '*' olmalı: '{listen_addr}'") from None

    forbidden = frozenset(
        _int(p, "FORBIDDEN_PORTS", 1, 65535) for p in v.get("FORBIDDEN_PORTS", "").split()
    )
    http_port = _int(v.get("HTTP_PORT", "80"), "HTTP_PORT", 1, 65535)
    https_port = _int(v.get("HTTPS_PORT", "443"), "HTTPS_PORT", 1, 65535)
    for key, port in (("HTTP_PORT", http_port), ("HTTPS_PORT", https_port)):
        if port in forbidden:
            raise ConfigError(f"{key}={port} FORBIDDEN_PORTS içinde; bu port platforma ait değil")

    protected = frozenset(validate_hostname(h) for h in v.get("PROTECTED_HOSTS", "").split())
    http2_mode = v.get("NGINX_HTTP2", "socket")
    if http2_mode not in ("socket", "directive"):
        raise ConfigError("NGINX_HTTP2: socket ya da directive olmalı")
    web_group = v.get("WEB_GROUP", "www-data")
    if not _USER_RE.match(web_group):
        raise ConfigError(f"WEB_GROUP geçersiz: '{web_group}'")

    return Platform(
        name=v.get("NAME", Path(path).parent.name),
        listen_addr=listen_addr,
        http_port=http_port,
        https_port=https_port,
        sites_root=_abs_path(v.get("SITES_ROOT", "/srv/sites"), "SITES_ROOT"),
        acme_root=_abs_path(v.get("ACME_ROOT", "/var/www/acme"), "ACME_ROOT"),
        cert_dir=_abs_path(v.get("CERT_DIR", "/etc/letsencrypt/live"), "CERT_DIR"),
        nginx_available=_abs_path(v.get("NGINX_SITES_AVAILABLE", "/etc/nginx/sites-available"), "NGINX_SITES_AVAILABLE"),
        nginx_enabled=_abs_path(v.get("NGINX_SITES_ENABLED", "/etc/nginx/sites-enabled"), "NGINX_SITES_ENABLED"),
        nginx_snippets=_abs_path(v.get("NGINX_SNIPPETS", "/etc/nginx/snippets"), "NGINX_SNIPPETS"),
        nginx_log_dir=_abs_path(v.get("NGINX_LOG_DIR", "/var/log/nginx"), "NGINX_LOG_DIR"),
        unit_dir=_abs_path(v.get("SYSTEMD_UNIT_DIR", "/etc/systemd/system"), "SYSTEMD_UNIT_DIR"),
        config_dir=_abs_path(v.get("CONFIG_DIR", "/etc/platform"), "CONFIG_DIR"),
        web_group=web_group,
        protected_hosts=protected,
        forbidden_ports=forbidden,
        manage_default_server=_bool(v.get("MANAGE_DEFAULT_SERVER", "no"), "MANAGE_DEFAULT_SERVER"),
        http2_mode=http2_mode,
        cli_path=_abs_path(v.get("CLI_PATH", "/usr/local/sbin/platform-site"), "CLI_PATH"),
    )


DEFAULT_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'self'; form-action 'self'"
)


@dataclass(frozen=True)
class Site:
    """Bir sitenin tanımı: inventory/<sunucu>/sites/<alan>.conf."""

    domain: str
    aliases: tuple[str, ...]
    canonical_host: str
    site_user: str
    tls: str
    cert_name: str
    keep_releases: int
    required_file: str
    max_archive_mb: int
    max_files: int
    csp: str
    hsts: str
    source: str
    auto: str
    github_repo: str | None
    github_asset: str
    github_token_file: Path | None

    @property
    def slug(self) -> str:
        return slug_for(self.domain)

    @property
    def all_hosts(self) -> tuple[str, ...]:
        return (self.domain, *self.aliases)

    @property
    def redirect_hosts(self) -> tuple[str, ...]:
        return tuple(h for h in self.all_hosts if h != self.canonical_host)


def load_site(path: Path) -> Site:
    v = parse_kv_file(path)
    known = {
        "DOMAIN", "ALIASES", "CANONICAL_HOST", "SITE_USER", "TLS", "CERT_NAME", "KEEP_RELEASES",
        "REQUIRED_FILE", "MAX_ARCHIVE_MB", "MAX_FILES", "CSP", "HSTS", "SOURCE", "AUTO",
        "GITHUB_REPO", "GITHUB_ASSET", "GITHUB_TOKEN_FILE",
    }
    unknown = sorted(set(v) - known)
    if unknown:
        raise ConfigError(f"{path}: bilinmeyen anahtar(lar): {', '.join(unknown)}")
    if "DOMAIN" not in v:
        raise ConfigError(f"{path}: DOMAIN zorunlu")

    domain = validate_hostname(v["DOMAIN"])
    if Path(path).name != f"{domain}.conf":
        raise ConfigError(f"{path}: dosya adı '{domain}.conf' olmalı")
    aliases = tuple(validate_hostname(a) for a in v.get("ALIASES", "").split())
    if len(set((domain, *aliases))) != 1 + len(aliases):
        raise ConfigError("ALIASES tekrar eden veya DOMAIN ile aynı ad içeriyor")
    canonical = validate_hostname(v.get("CANONICAL_HOST", domain))
    if canonical not in (domain, *aliases):
        raise ConfigError("CANONICAL_HOST, DOMAIN ya da ALIASES içinden biri olmalı")

    site_user = v.get("SITE_USER", ("site-" + slug_for(domain))[:32])
    if not _USER_RE.match(site_user) or site_user in ("root", "www-data", "nobody"):
        raise ConfigError(f"SITE_USER geçersiz: '{site_user}'")

    tls = v.get("TLS", "letsencrypt")
    if tls not in TLS_MODES:
        raise ConfigError(f"TLS: {'/'.join(TLS_MODES)} olmalı")
    cert_name = validate_hostname(v.get("CERT_NAME", domain))

    required_file = v.get("REQUIRED_FILE", "index.html")
    if "/" in required_file or required_file in ("", ".", "..") or required_file.startswith("."):
        raise ConfigError("REQUIRED_FILE arşiv kökünde bir dosya adı olmalı")

    source = v.get("SOURCE", "manual")
    if source not in SOURCES:
        raise ConfigError(f"SOURCE: {'/'.join(SOURCES)} olmalı")
    auto = v.get("AUTO", "off")
    if auto not in AUTO_MODES:
        raise ConfigError(f"AUTO: {'/'.join(AUTO_MODES)} olmalı")
    if auto == "pull" and source != "github-release":
        raise ConfigError("AUTO=pull yalnız SOURCE=github-release ile kullanılabilir")

    repo = v.get("GITHUB_REPO") or None
    if repo is not None and not _REPO_RE.match(repo):
        raise ConfigError("GITHUB_REPO 'sahip/depo' biçiminde olmalı")
    if source == "github-release" and repo is None:
        raise ConfigError("SOURCE=github-release için GITHUB_REPO zorunlu")
    asset = v.get("GITHUB_ASSET", "site.tar.gz")
    if not _ASSET_RE.match(asset):
        raise ConfigError("GITHUB_ASSET '<ad>.tar.gz' biçiminde olmalı")
    token_file = v.get("GITHUB_TOKEN_FILE")

    return Site(
        domain=domain,
        aliases=aliases,
        canonical_host=canonical,
        site_user=site_user,
        tls=tls,
        cert_name=cert_name,
        keep_releases=_int(v.get("KEEP_RELEASES", "5"), "KEEP_RELEASES", 2, 50),
        required_file=required_file,
        max_archive_mb=_int(v.get("MAX_ARCHIVE_MB", "100"), "MAX_ARCHIVE_MB", 1, 2048),
        max_files=_int(v.get("MAX_FILES", "20000"), "MAX_FILES", 1, 500000),
        csp=_nginx_safe(v.get("CSP", DEFAULT_CSP), "CSP"),
        hsts=_nginx_safe(v.get("HSTS", "max-age=31536000"), "HSTS"),
        source=source,
        auto=auto,
        github_repo=repo,
        github_asset=asset,
        github_token_file=_abs_path(token_file, "GITHUB_TOKEN_FILE") if token_file else None,
    )


def check_site_against_platform(site: Site, platform: Platform) -> None:
    clash = sorted(set(site.all_hosts) & platform.protected_hosts)
    if clash:
        raise ConfigError(
            f"{site.domain}: korunan ad(lar) kullanılamaz: {', '.join(clash)} (PROTECTED_HOSTS)"
        )
