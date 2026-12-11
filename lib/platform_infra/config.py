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

SITE_TYPES = ("static", "node")
SOURCES = ("manual", "github-release")
TLS_MODES = ("letsencrypt", "none")
AUTO_MODES = ("off", "pull", "incoming")
EGRESS_MODES = ("localhost", "any")
# Node sitesinin bileşenleri: "app" (Node süreci) ve isteğe bağlı "static" (Nginx'in sunduğu dosyalar).
COMPONENTS = ("app", "static")
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
_PREFIX_RE = re.compile(r"^/(?:[A-Za-z0-9._~-]+/)*$")
_ENTRY_RE = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9._-]*/){0,8}[A-Za-z0-9_][A-Za-z0-9._-]*\.(?:mjs|cjs|js)$")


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
    # Node siteleri (TYPE=node). Varsayılanlar statik siteleri etkilemez.
    polkit_rules_dir: Path = Path("/etc/polkit-1/rules.d")
    systemctl: Path = Path("/usr/bin/systemctl")
    node_port_range: tuple[int, int] = (3000, 3999)
    # Bütün Node sitelerinin toplam sınırı (MEMORY_MAX_MB ve CPU_QUOTA_PERCENT toplamları bunu aşamaz).
    node_memory_budget_mb: int = 4096
    node_cpu_budget_percent: int = 200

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
        "MANAGE_DEFAULT_SERVER", "NGINX_HTTP2", "CLI_PATH", "POLKIT_RULES_DIR", "SYSTEMCTL",
        "NODE_PORT_RANGE", "NODE_MEMORY_BUDGET_MB", "NODE_CPU_BUDGET_PERCENT",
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

    port_range = v.get("NODE_PORT_RANGE", "3000-3999")
    lo_hi = port_range.split("-")
    if len(lo_hi) != 2:
        raise ConfigError("NODE_PORT_RANGE 'alt-üst' biçiminde olmalı (ör. 3000-3999)")
    lo, hi = (_int(x, "NODE_PORT_RANGE", 1024, 65535) for x in lo_hi)
    if lo > hi:
        raise ConfigError("NODE_PORT_RANGE: alt sınır üst sınırdan büyük")
    for port in (http_port, https_port):
        if lo <= port <= hi:
            raise ConfigError(f"NODE_PORT_RANGE, Nginx portunu ({port}) içeremez")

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
        polkit_rules_dir=_abs_path(v.get("POLKIT_RULES_DIR", "/etc/polkit-1/rules.d"), "POLKIT_RULES_DIR"),
        systemctl=_abs_path(v.get("SYSTEMCTL", "/usr/bin/systemctl"), "SYSTEMCTL"),
        node_port_range=(lo, hi),
        node_memory_budget_mb=_int(v.get("NODE_MEMORY_BUDGET_MB", "4096"), "NODE_MEMORY_BUDGET_MB", 64, 1048576),
        node_cpu_budget_percent=_int(v.get("NODE_CPU_BUDGET_PERCENT", "200"), "NODE_CPU_BUDGET_PERCENT", 10, 25600),
    )


DEFAULT_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'self'; form-action 'self'"
)


@dataclass(frozen=True)
class NodeApp:
    """TYPE=node sitesinin uygulama ayarları (site tanımından)."""

    port: int
    entry: str  # sürüm kökünde başlangıç dosyası (ör. server/index.mjs)
    node_bin: Path
    memory_max_mb: int
    cpu_quota_percent: int
    tasks_max: int
    health_path: str
    health_timeout: int
    proxy_paths: tuple[str, ...]  # Nginx'in Node'a ilettiği yol önekleri ("/" = her şey)
    static: bool  # yanında Nginx'in sunduğu statik bileşen var mı
    spa_fallback: bool
    allow_cidrs: tuple[str, ...]
    client_max_body_mb: int
    egress: str  # localhost | any
    host_env: tuple[str, ...]  # 127.0.0.1 değeri zorla verilen ortam değişkenleri
    port_env: tuple[str, ...]  # port değeri zorla verilen ortam değişkenleri
    env_required: tuple[str, ...]  # ortam dosyasında bulunması gereken anahtarlar (yalnız adlar)
    github_static_asset: str

    @property
    def heap_mb(self) -> int:
        """V8 yığın sınırı: bellek sınırının %75'i (cgroup OOM'dan önce Node kendi hatasını versin)."""
        return max(32, self.memory_max_mb * 3 // 4)

    @property
    def memory_high_mb(self) -> int:
        return max(32, self.memory_max_mb * 9 // 10)


_NODE_KEYS = {
    "APP_PORT", "APP_ENTRY", "NODE_BIN", "MEMORY_MAX_MB", "CPU_QUOTA_PERCENT", "TASKS_MAX",
    "HEALTH_PATH", "HEALTH_TIMEOUT", "PROXY_PATHS", "STATIC", "SPA_FALLBACK", "ALLOW_CIDRS",
    "CLIENT_MAX_BODY_MB", "APP_EGRESS", "APP_HOST_ENV", "APP_PORT_ENV", "ENV_REQUIRED",
    "GITHUB_STATIC_ASSET",
}


def _env_names(value: str, key: str) -> tuple[str, ...]:
    names = tuple(value.split())
    for name in names:
        if not _ENV_NAME_RE.match(name):
            raise ConfigError(f"{key}: geçersiz ortam değişkeni adı '{name}'")
    if len(set(names)) != len(names):
        raise ConfigError(f"{key}: tekrar eden ad var")
    return names


def _cidrs(value: str, key: str) -> tuple[str, ...]:
    out = []
    for item in value.split():
        try:
            net = ipaddress.ip_network(item, strict=True)
        except ValueError:
            raise ConfigError(f"{key}: geçersiz ağ '{item}' (ör. 203.0.113.7/32)") from None
        # Herkese açık bir blok IP kısıtını anlamsız kılar.
        if net.prefixlen < (8 if net.version == 4 else 32):
            raise ConfigError(f"{key}: '{item}' çok geniş (IPv4 /8, IPv6 /32 sınırı)")
        out.append(str(net))
    return tuple(out)


def _load_node(v: dict[str, str]) -> NodeApp:
    if "APP_PORT" not in v or "APP_ENTRY" not in v:
        raise ConfigError("TYPE=node için APP_PORT ve APP_ENTRY zorunlu")
    entry = v["APP_ENTRY"]
    if not _ENTRY_RE.match(entry) or ".." in entry.split("/"):
        raise ConfigError(
            f"APP_ENTRY sürüm kökünde göreli bir .mjs/.cjs/.js dosyası olmalı: '{entry}' "
            "(sunucuda derleme yapılmaz; TypeScript ya da paket kurulumu yok)"
        )
    health = v.get("HEALTH_PATH", "/healthz")
    if not re.match(r"^/[A-Za-z0-9._~/-]*$", health):
        raise ConfigError(f"HEALTH_PATH '/' ile başlayan basit bir yol olmalı: '{health}'")
    static = _bool(v.get("STATIC", "no"), "STATIC")
    default_paths = "" if static else "/"
    proxy_paths = tuple(v.get("PROXY_PATHS", default_paths).split())
    for prefix in proxy_paths:
        if not _PREFIX_RE.match(prefix):
            raise ConfigError(f"PROXY_PATHS: '/' ile başlayıp '/' ile biten önek olmalı: '{prefix}'")
    if len(set(proxy_paths)) != len(proxy_paths):
        raise ConfigError("PROXY_PATHS tekrar eden önek içeriyor")
    if not proxy_paths:
        raise ConfigError("PROXY_PATHS boş: Node uygulamasına en az bir yol iletilmeli")
    if static and "/" in proxy_paths:
        raise ConfigError("STATIC=yes iken PROXY_PATHS '/' içeremez (kök statik bileşenindir)")
    if not static and proxy_paths != ("/",):
        raise ConfigError("STATIC=no iken PROXY_PATHS yalnız '/' olabilir (her şey Node'a gider)")
    spa = _bool(v.get("SPA_FALLBACK", "no"), "SPA_FALLBACK")
    if spa and not static:
        raise ConfigError("SPA_FALLBACK yalnız STATIC=yes ile kullanılabilir")
    egress = v.get("APP_EGRESS", "localhost")
    if egress not in EGRESS_MODES:
        raise ConfigError(f"APP_EGRESS: {'/'.join(EGRESS_MODES)} olmalı")
    host_env = _env_names(v.get("APP_HOST_ENV", "HOST"), "APP_HOST_ENV")
    port_env = _env_names(v.get("APP_PORT_ENV", "PORT"), "APP_PORT_ENV")
    if set(host_env) & set(port_env) or "NODE_ENV" in (*host_env, *port_env):
        raise ConfigError("APP_HOST_ENV ve APP_PORT_ENV ortak ad ya da NODE_ENV içeremez")
    static_asset = v.get("GITHUB_STATIC_ASSET", "static.tar.gz")
    if not _ASSET_RE.match(static_asset):
        raise ConfigError("GITHUB_STATIC_ASSET '<ad>.tar.gz' biçiminde olmalı")
    return NodeApp(
        port=_int(v["APP_PORT"], "APP_PORT", 1024, 65535),
        entry=entry,
        node_bin=_abs_path(v.get("NODE_BIN", "/usr/bin/node"), "NODE_BIN"),
        memory_max_mb=_int(v.get("MEMORY_MAX_MB", "512"), "MEMORY_MAX_MB", 64, 65536),
        cpu_quota_percent=_int(v.get("CPU_QUOTA_PERCENT", "100"), "CPU_QUOTA_PERCENT", 5, 6400),
        tasks_max=_int(v.get("TASKS_MAX", "256"), "TASKS_MAX", 16, 16384),
        health_path=health,
        health_timeout=_int(v.get("HEALTH_TIMEOUT", "30"), "HEALTH_TIMEOUT", 3, 300),
        proxy_paths=proxy_paths,
        static=static,
        spa_fallback=spa,
        allow_cidrs=_cidrs(v.get("ALLOW_CIDRS", ""), "ALLOW_CIDRS"),
        client_max_body_mb=_int(v.get("CLIENT_MAX_BODY_MB", "1"), "CLIENT_MAX_BODY_MB", 1, 1024),
        egress=egress,
        host_env=host_env,
        port_env=port_env,
        env_required=_env_names(v.get("ENV_REQUIRED", ""), "ENV_REQUIRED"),
        github_static_asset=static_asset,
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
    site_type: str = "static"
    node: NodeApp | None = None

    @property
    def is_node(self) -> bool:
        return self.site_type == "node"

    @property
    def components(self) -> tuple[str, ...]:
        """Yayın bileşenleri: statik sitede ``("",)`` (tek kök), Node sitesinde ``app`` [+ ``static``]."""
        if self.node is None:
            return ("",)
        return ("app", "static") if self.node.static else ("app",)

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
        "GITHUB_REPO", "GITHUB_ASSET", "GITHUB_TOKEN_FILE", "TYPE", *_NODE_KEYS,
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

    site_type = v.get("TYPE", "static")
    if site_type not in SITE_TYPES:
        raise ConfigError(f"TYPE: {'/'.join(SITE_TYPES)} olmalı")
    node = None
    if site_type == "node":
        node = _load_node(v)
        if node.static and node.github_static_asset == asset:
            raise ConfigError("GITHUB_ASSET ile GITHUB_STATIC_ASSET aynı olamaz")
    else:
        stray = sorted(set(v) & _NODE_KEYS)
        if stray:
            raise ConfigError(f"{path}: bu anahtarlar yalnız TYPE=node ile kullanılır: {', '.join(stray)}")
    # Node sitesinde güvenlik başlıklarını uygulama da verebilir; CSP yazılmadıysa Nginx eklemez.
    csp_default = "" if site_type == "node" else DEFAULT_CSP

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
        csp=_nginx_safe(v.get("CSP", csp_default), "CSP"),
        hsts=_nginx_safe(v.get("HSTS", "max-age=31536000"), "HSTS"),
        source=source,
        auto=auto,
        github_repo=repo,
        github_asset=asset,
        github_token_file=_abs_path(token_file, "GITHUB_TOKEN_FILE") if token_file else None,
        site_type=site_type,
        node=node,
    )


def check_site_against_platform(site: Site, platform: Platform) -> None:
    clash = sorted(set(site.all_hosts) & platform.protected_hosts)
    if clash:
        raise ConfigError(
            f"{site.domain}: korunan ad(lar) kullanılamaz: {', '.join(clash)} (PROTECTED_HOSTS)"
        )
    if site.node is not None:
        port = site.node.port
        lo, hi = platform.node_port_range
        if not lo <= port <= hi:
            raise ConfigError(f"{site.domain}: APP_PORT={port} NODE_PORT_RANGE ({lo}-{hi}) dışında")
        if port in platform.forbidden_ports or port in (platform.http_port, platform.https_port):
            raise ConfigError(f"{site.domain}: APP_PORT={port} kullanılamaz (FORBIDDEN_PORTS / Nginx portu)")
        if site.node.memory_max_mb > platform.node_memory_budget_mb:
            raise ConfigError(f"{site.domain}: MEMORY_MAX_MB, NODE_MEMORY_BUDGET_MB'yi aşıyor")
        if site.node.cpu_quota_percent > platform.node_cpu_budget_percent:
            raise ConfigError(f"{site.domain}: CPU_QUOTA_PERCENT, NODE_CPU_BUDGET_PERCENT'i aşıyor")


def check_inventory(sites: list[Site], platform: Platform) -> None:
    """Sitelerin birbirine göre denetimi: aynı ad, aynı port, kullanıcı ve toplam Node bütçesi."""
    hosts: dict[str, str] = {}
    ports: dict[int, str] = {}
    users: dict[str, str] = {}
    memory = cpu = 0
    for site in sites:
        check_site_against_platform(site, platform)
        for h in site.all_hosts:
            if h in hosts:
                raise ConfigError(f"{h} hem {hosts[h]} hem {site.domain} sitesinde")
            hosts[h] = site.domain
        if site.site_user in users:
            raise ConfigError(f"SITE_USER '{site.site_user}' hem {users[site.site_user]} hem {site.domain} sitesinde")
        users[site.site_user] = site.domain
        if site.node is not None:
            if site.node.port in ports:
                raise ConfigError(f"APP_PORT={site.node.port} hem {ports[site.node.port]} hem {site.domain} sitesinde")
            ports[site.node.port] = site.domain
            memory += site.node.memory_max_mb
            cpu += site.node.cpu_quota_percent
    if memory > platform.node_memory_budget_mb:
        raise ConfigError(
            f"Node sitelerinin bellek sınırları toplamı {memory} MB, NODE_MEMORY_BUDGET_MB={platform.node_memory_budget_mb} aşılıyor"
        )
    if cpu > platform.node_cpu_budget_percent:
        raise ConfigError(
            f"Node sitelerinin CPU sınırları toplamı %{cpu}, NODE_CPU_BUDGET_PERCENT={platform.node_cpu_budget_percent} aşılıyor"
        )
