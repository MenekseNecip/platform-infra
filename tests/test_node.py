"""Node site türü (TYPE=node, PLAT-15) testleri.

Kapsam: tanım doğrulama, Nginx ters proxy ve systemd/polkit üretimi (gerçek ``nginx -t`` ve
``systemd-analyze verify`` ile), sürüm geçişi + yeniden başlatma + sağlık denetimi + otomatik geri
dönüş (sahte systemd ile gerçek süreç ve gerçek HTTP), GitHub Release'ten bileşenli çekme,
sunucu kurulumu planı ve CLI. Statik sitelerin üretilen dosyalarının değişmediği de denetlenir.

Root, systemd, Node, ağ ve sunucudaki Nginx gerekmez; hiçbir şey sunucuya kurulmaz.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import unittest
import urllib.request
from pathlib import Path

from helpers import CLI, REPO, SITE_FILES, TempCase, make_tar, write_platform, write_site
from node_helpers import app_entry, env_for_fakes, free_port, install_fakes, stop_all, write_node_site
from test_fetch import FakeGitHub
from test_provision import ETKING_API_CONF, FAKES
from test_render import ETKING_LIKE, NGINX, code, make_cert

from platform_infra import config, fetch, provision, release, render, service

SYSTEMD_ANALYZE = shutil.which("systemd-analyze")
GOLDEN_STATIC = REPO / "tests" / "data" / "booy-prod-etking.com.tr.render.txt"


def tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# ---------------------------------------------------------------- tanım doğrulama


class NodeConfigTests(TempCase):
    def site(self, **overrides):
        return config.load_site(write_node_site(self.base, **overrides))

    def test_valid_node_site_defaults(self):
        site = self.site()
        self.assertTrue(site.is_node)
        self.assertEqual(site.components, ("app",))
        n = site.node
        self.assertEqual((n.port, n.entry, n.proxy_paths, n.egress), (3000, "server/index.mjs", ("/",), "localhost"))
        self.assertEqual((n.memory_max_mb, n.heap_mb, n.cpu_quota_percent), (512, 384, 100))
        self.assertEqual(site.csp, "")  # Node sitesinde CSP yazılmadıysa Nginx eklemez

    def test_static_site_is_unchanged_and_rejects_node_keys(self):
        _, static = self.load()
        self.assertEqual(static.site_type, "static")
        self.assertEqual(static.components, ("",))
        self.assertEqual(static.csp, config.DEFAULT_CSP)
        with self.assertRaisesRegex(config.ConfigError, "yalnız TYPE=node"):
            config.load_site(write_site(self.base, APP_PORT="3000"))

    def test_required_and_invalid_values(self):
        cases = [
            ({"APP_PORT": None}, "APP_PORT ve APP_ENTRY zorunlu"),
            ({"TYPE": "php"}, "TYPE"),
            ({"APP_ENTRY": "server/index.ts"}, "derleme yapılmaz"),
            ({"APP_ENTRY": "../server.mjs"}, "APP_ENTRY"),
            ({"APP_ENTRY": "/srv/x.mjs"}, "APP_ENTRY"),
            ({"APP_PORT": "80"}, "APP_PORT"),
            ({"HEALTH_PATH": "healthz"}, "HEALTH_PATH"),
            ({"PROXY_PATHS": "/bff"}, "PROXY_PATHS"),
            ({"PROXY_PATHS": "/bff/"}, "STATIC=no iken"),
            ({"STATIC": "yes", "PROXY_PATHS": "/"}, "STATIC=yes iken"),
            ({"STATIC": "yes"}, "PROXY_PATHS boş"),
            ({"SPA_FALLBACK": "yes"}, "SPA_FALLBACK"),
            ({"ALLOW_CIDRS": "0.0.0.0/0"}, "çok geniş"),
            ({"ALLOW_CIDRS": "10.0.0.1/8"}, "geçersiz ağ"),
            ({"APP_EGRESS": "internet"}, "APP_EGRESS"),
            ({"APP_HOST_ENV": "host"}, "geçersiz ortam"),
            ({"APP_PORT_ENV": "HOST"}, "ortak ad"),
            ({"MEMORY_MAX_MB": "16"}, "MEMORY_MAX_MB"),
            ({"NODE_BIN": "node"}, "NODE_BIN"),
            ({"STATIC": "yes", "PROXY_PATHS": "/bff/", "GITHUB_STATIC_ASSET": "site.tar.gz"}, "aynı olamaz"),
        ]
        for overrides, message in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaisesRegex(config.ConfigError, message):
                    self.site(**overrides)

    def test_platform_limits(self):
        platform = config.load_platform(self.platform_file)
        site = self.site(APP_PORT="8443")
        with self.assertRaisesRegex(config.ConfigError, "kullanılamaz|NODE_PORT_RANGE"):
            config.check_site_against_platform(site, platform)
        site = self.site(APP_PORT="4500")
        with self.assertRaisesRegex(config.ConfigError, "NODE_PORT_RANGE"):
            config.check_site_against_platform(site, platform)
        site = self.site(MEMORY_MAX_MB="8192")
        with self.assertRaisesRegex(config.ConfigError, "NODE_MEMORY_BUDGET_MB"):
            config.check_site_against_platform(site, platform)
        with self.assertRaisesRegex(config.ConfigError, "Nginx portunu"):
            config.load_platform(write_platform(self.base, NODE_PORT_RANGE="18000-19000"))

    def test_inventory_checks_ports_users_and_budget(self):
        platform = config.load_platform(self.platform_file)
        web = self.site()
        admin = config.load_site(write_node_site(self.base, "admin.example.com.tr", SITE_USER="site-admin", APP_PORT="3001"))
        config.check_inventory([web, admin], platform)
        same_port = config.load_site(write_node_site(self.base, "b.example.com.tr", SITE_USER="site-b"))
        with self.assertRaisesRegex(config.ConfigError, "APP_PORT=3000 hem"):
            config.check_inventory([web, same_port], platform)
        same_user = config.load_site(write_node_site(self.base, "c.example.com.tr", APP_PORT="3002"))
        with self.assertRaisesRegex(config.ConfigError, "SITE_USER"):
            config.check_inventory([web, same_user], platform)
        big = [
            config.load_site(write_node_site(self.base, f"n{i}.example.com.tr", SITE_USER=f"site-n{i}",
                                             APP_PORT=str(3100 + i), MEMORY_MAX_MB="2048"))
            for i in range(3)
        ]
        with self.assertRaisesRegex(config.ConfigError, "bellek sınırları toplamı 6144 MB"):
            config.check_inventory(big, platform)
        cpu = [
            config.load_site(write_node_site(self.base, f"k{i}.example.com.tr", SITE_USER=f"site-k{i}",
                                             APP_PORT=str(3200 + i), CPU_QUOTA_PERCENT="150", MEMORY_MAX_MB="128"))
            for i in range(2)
        ]
        with self.assertRaisesRegex(config.ConfigError, "CPU sınırları toplamı"):
            config.check_inventory(cpu, platform)


# ---------------------------------------------------------------- üretilen dosyalar


ADMIN = {
    "SITE_USER": "site-admin",
    "APP_PORT": "3001",
    "APP_ENTRY": "server.mjs",
    "STATIC": "yes",
    "SPA_FALLBACK": "yes",
    "PROXY_PATHS": "/bff/",
    "APP_HOST_ENV": "ETKING_LISTEN_HOST",
    "ALLOW_CIDRS": "203.0.113.7/32 2001:db8::/48",
    "CSP": "default-src 'self'",
    "MEMORY_MAX_MB": "256",
    "CPU_QUOTA_PERCENT": "50",
}


class NodeRenderTests(TempCase):
    def render(self, domain="web.example.com.tr", **overrides):
        platform = config.load_platform(self.platform_file)
        site = config.load_site(write_node_site(self.base, domain, **overrides))
        return platform, site

    def test_web_proxies_everything_to_loopback(self):
        platform, site = self.render()
        text = code(render.render_nginx_site(site, platform).content)
        self.assertIn("upstream platform_web_example_com_tr_app {\n    server 127.0.0.1:3000;", text)
        self.assertIn("location / {\n        proxy_pass http://platform_web_example_com_tr_app;", text)
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", text)
        self.assertNotIn("$proxy_add_x_forwarded_for", text)
        self.assertNotIn("root ", text)
        self.assertNotIn("allow ", text)
        self.assertNotIn("Content-Security-Policy", text)
        self.assertIn('add_header Strict-Transport-Security "max-age=31536000" always;', text)
        self.assertIn("proxy_hide_header X-Frame-Options;", text)
        self.assertIn("client_max_body_size 1m;", text)
        self.assertIn("include", text)
        self.assertIn("platform-acme.conf", text)

    def test_admin_static_with_bff_and_ip_restriction(self):
        platform, site = self.render("admin.example.com.tr", **ADMIN)
        self.assertEqual(site.components, ("app", "static"))
        text = code(render.render_nginx_site(site, platform).content)
        root = platform.sites_root / "admin.example.com.tr"
        self.assertIn(f"root {root}/static/current;", text)
        self.assertIn("location ^~ /bff/ {", text)
        self.assertIn("try_files $uri $uri/ /index.html;", text)
        self.assertIn("Content-Security-Policy \"default-src 'self'\"", text)
        self.assertIn("proxy_hide_header Content-Security-Policy;", text)
        # IP kısıtı her uygulama/statik location'ında; ACME (HTTP) bloğu kısıtsız.
        https = text[text.index("ssl_certificate"):]
        self.assertEqual(https.count("allow 203.0.113.7/32;"), 3)
        self.assertEqual(https.count("allow 2001:db8::/48;"), 3)
        self.assertEqual(https.count("deny all;"), 3)
        http_block = text[: text.index("ssl_certificate")]
        self.assertNotIn("allow ", http_block)

    def test_tls_none_serves_proxy_over_http(self):
        platform, site = self.render(TLS="none")
        text = code(render.render_nginx_site(site, platform).content)
        self.assertNotIn("ssl", text)
        self.assertNotIn("add_header Strict-Transport-Security", text)
        self.assertIn("proxy_pass http://platform_web_example_com_tr_app;", text)

    def test_app_unit_forces_loopback_and_limits(self):
        platform, site = self.render(APP_HOST_ENV="HOST NITRO_HOST", APP_PORT_ENV="PORT NITRO_PORT",
                                     MEMORY_MAX_MB="768", CPU_QUOTA_PERCENT="150", TASKS_MAX="128")
        units = {u.path.name: u.content for u in render.render_units(site, platform)}
        app = units["platform-web-example-com-tr-app.service"]
        root = platform.sites_root / "web.example.com.tr"
        env = platform.config_dir / "env" / "web.example.com.tr.env"
        self.assertIn(f"EnvironmentFile={env}\n", app)
        self.assertIn(
            "ExecStart=/usr/bin/env NODE_ENV=production HOST=127.0.0.1 NITRO_HOST=127.0.0.1 PORT=3000 NITRO_PORT=3000 "
            f"/usr/bin/node --max-old-space-size=576 {root}/app/current/server/index.mjs\n", app)
        for line in ("User=site-web", f"WorkingDirectory={root}/app/current", f"ConditionPathExists={root}/app/current/server/index.mjs",
                     "MemoryMax=768M", "MemoryHigh=691M", "MemorySwapMax=0", "CPUQuota=150%", "TasksMax=128",
                     "SocketBindAllow=tcp:3000", "SocketBindDeny=any", "IPAddressAllow=localhost", "IPAddressDeny=any",
                     "NoNewPrivileges=yes", "ProtectSystem=strict", "CapabilityBoundingSet=", "RestartPreventExitStatus=78",
                     "SyslogIdentifier=platform-web-example-com-tr-app", "WantedBy=multi-user.target"):
            self.assertIn(line + "\n", app)
        self.assertNotIn("MemoryDenyWriteExecute", code(app))
        self.assertNotIn("ReadWritePaths", app)
        # Dış ağ gereken uygulama: IP süzgeci yok, port kısıtı sürer.
        _, any_site = self.render("any.example.com.tr", SITE_USER="site-any", APP_PORT="3005", APP_EGRESS="any")
        any_app = render.render_units(any_site, platform)[-1].content
        self.assertNotIn("IPAddressDeny", any_app)
        self.assertIn("SocketBindAllow=tcp:3005", any_app)

    def test_ingest_unit_allows_loopback_only_for_node(self):
        platform, site = self.render("admin.example.com.tr", **ADMIN)
        units = {u.path.name: u.content for u in render.render_units(site, platform)}
        ingest = units["platform-admin-example-com-tr-ingest.service"]
        self.assertNotIn("PrivateNetwork", ingest)
        self.assertIn("IPAddressAllow=localhost\nIPAddressDeny=any", ingest)
        path_unit = units["platform-admin-example-com-tr-ingest.path"]
        root = platform.sites_root / "admin.example.com.tr"
        self.assertIn(f"PathExistsGlob={root}/app/incoming/*.tar.gz.sha256\nPathExistsGlob={root}/static/incoming/*.tar.gz.sha256", path_unit)

    def test_polkit_rule_limits_site_user_to_its_unit(self):
        platform, site = self.render()
        rule = render.render_polkit(site, platform)
        self.assertEqual(rule.path, platform.polkit_rules_dir / "60-platform-web-example-com-tr.rules")
        self.assertTrue(rule.content.startswith(render.JS_MANAGED_MARKER))
        self.assertIn('subject.user == "site-web"', rule.content)
        self.assertIn('action.lookup("unit") == "platform-web-example-com-tr-app.service"', rule.content)
        self.assertIn('verb == "start" || verb == "stop" || verb == "restart"', rule.content)
        _, static = self.load()
        self.assertIsNone(render.render_polkit(static, platform))

    def test_static_site_output_is_byte_identical_to_before_plat15(self):
        inv = REPO / "inventory" / "booy-prod"
        platform = config.load_platform(inv / "platform.conf")
        site = config.load_site(inv / "sites" / "etking.com.tr.conf")
        files = [render.render_nginx_site(site, platform), *render.render_snippets(platform), *render.render_units(site, platform)]
        out = "".join(f"##### {f.path}\n{f.content}\n" for f in files)
        self.assertEqual(out, GOLDEN_STATIC.read_text())


@unittest.skipUnless(NGINX, "nginx yok")
class NodeNginxSyntaxTests(TempCase):
    """Statik + Node siteleri Etking düzeninin yanında gerçek nginx ayrıştırıcısından uyarısız geçer."""

    def test_static_web_and_admin_together(self):
        platform = config.load_platform(self.platform_file)
        static = config.load_site(write_site(self.base, CERT_NAME="example.com.tr"))
        sites = [static]
        for domain, overrides in (("web.example.com.tr", {}), ("admin.example.com.tr", ADMIN)):
            sites.append(config.load_site(write_node_site(self.base, domain, CERT_NAME="example.com.tr", **overrides)))
        tls_none = config.load_site(write_node_site(self.base, "lan.example.com.tr", SITE_USER="site-lan", APP_PORT="3009",
                                                    TLS="none", CPU_QUOTA_PERCENT="25"))
        sites.append(tls_none)
        config.check_inventory(sites, platform)
        make_cert(platform.cert_dir / "example.com.tr")
        make_cert(self.base / "etking-cert")
        files = render.render_snippets(platform) + [render.render_nginx_site(s, platform) for s in sites]
        for f in files:
            f.path.parent.mkdir(parents=True, exist_ok=True)
            f.path.write_text(f.content)
        platform.nginx_log_dir.mkdir(parents=True, exist_ok=True)
        includes = "\n".join(f"    include {f.path};" for f in files if f.path.parent == platform.nginx_available)
        main = self.base / "nginx.conf"
        main.write_text(
            f"pid {self.base}/nginx.pid;\nerror_log stderr;\nevents {{}}\nhttp {{\n"
            f"    include /etc/nginx/mime.types;\n    access_log {self.base}/access.log;\n"
            f"    client_body_temp_path {self.base}/tmp;\n    proxy_temp_path {self.base}/proxy;\n"
            + ETKING_LIKE.replace("CERT", str(self.base / "etking-cert")) + f"\n{includes}\n}}\n"
        )
        proc = subprocess.run([NGINX, "-t", "-p", str(self.base), "-c", str(main), "-e", "stderr"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("syntax is ok", proc.stderr)
        self.assertNotIn("[warn]", proc.stderr)


@unittest.skipUnless(SYSTEMD_ANALYZE, "systemd-analyze yok")
class NodeUnitVerifyTests(TempCase):
    """Üretilen birimler systemd'nin kendi denetiminden geçer (kurulmadan, yalnız dosya)."""

    def test_units_verify_clean(self):
        self.platform_file = write_platform(self.base, CLI_PATH="/usr/bin/true")
        platform = config.load_platform(self.platform_file)
        for domain, overrides in (("web.example.com.tr", {"NODE_BIN": "/usr/bin/true"}),
                                  ("admin.example.com.tr", {**ADMIN, "NODE_BIN": "/usr/bin/true"})):
            site = config.load_site(write_node_site(self.base, domain, **overrides))
            out = self.base / "units" / domain
            out.mkdir(parents=True)
            names = []
            for unit in render.render_units(site, platform):
                (out / unit.path.name).write_text(unit.content)
                names.append(str(out / unit.path.name))
            with self.subTest(domain=domain):
                proc = subprocess.run([SYSTEMD_ANALYZE, "verify", "--man=no", *names], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stderr.strip(), "")


# ---------------------------------------------------------------- sürüm, sağlık, geri dönüş


class NodeReleaseBase(TempCase):
    """Gerçek süreç + gerçek HTTP sağlık denetimi; systemd yerine üretilen birimi çalıştıran taklit."""

    DOMAIN = "web.example.com.tr"
    OVERRIDES: dict[str, str] = {}

    def setUp(self):
        super().setUp()
        self.systemctl, self.node, self.state = install_fakes(self.base)
        self.platform_file = write_platform(self.base, SYSTEMCTL=str(self.systemctl), NODE_PORT_RANGE="20000-65000")
        self.port = free_port()
        self._archives = {}
        self.env_backup = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.env_backup)))
        old = service.STABLE_SECONDS, service.POLL_INTERVAL
        service.STABLE_SECONDS, service.POLL_INTERVAL = 0.3, 0.1
        self.addCleanup(lambda: (setattr(service, "STABLE_SECONDS", old[0]), setattr(service, "POLL_INTERVAL", old[1])))
        self.setup_site(self.DOMAIN, **self.OVERRIDES)

    def setup_site(self, domain="web.example.com.tr", **overrides):
        values = {"APP_PORT": str(self.port), "NODE_BIN": str(self.node), "HEALTH_TIMEOUT": "3"}
        values.update(overrides)
        self.site_file = write_node_site(self.base, domain, **values)
        self.platform, self.site = self.load(self.site_file)
        self.root = self.platform.sites_root / self.site.domain
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o2750)
        for comp in self.site.components:
            (self.root / comp).mkdir(exist_ok=True)
        for unit in render.render_units(self.site, self.platform):
            unit.path.parent.mkdir(parents=True, exist_ok=True)
            unit.path.write_text(unit.content)
        envf = render.env_file(self.site, self.platform)
        envf.parent.mkdir(parents=True, exist_ok=True)
        # Ortam dosyası dinleme adresini ve portu ezmeye çalışsa da geçmez.
        envf.write_text("APP_SECRET=not-a-real-secret\nHOST=0.0.0.0\nETKING_LISTEN_HOST=0.0.0.0\nPORT=1\nNODE_ENV=development\n")
        os.environ.update(env_for_fakes(self.platform.unit_dir, self.state))
        self.addCleanup(stop_all, self.state, self.systemctl)
        self.app = release.site_paths(self.site, self.platform, "app")

    def app_files(self, version, mode):
        return {self.site.node.entry: app_entry(version, mode), "server/chunks/a.mjs": b"export const a = 1\n"}

    def install(self, version, mode="ok", component="app", files=None):
        # Aynı sürüm aynı arşivdir (gzip zaman damgası sha256'yı değiştirmesin diye önbellekte).
        key = (component, version, mode, repr(files))
        if key not in self._archives:
            if files is None:
                files = self.app_files(version, mode)
            path = self.base / f"{component}-{version}-{len(self._archives)}.tar.gz"
            self._archives[key] = (path, make_tar(path, files))
        path, sha = self._archives[key]
        return release.install_archive(self.site, self.platform, path, sha, label=version, component=component)

    def served(self, path="/"):
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{self.port}{path}", timeout=3) as r:
            return json.loads(r.read())

    def calls(self):
        log = self.state / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def history(self, paths=None):
        return [json.loads(x) for x in (paths or self.app).history.read_text().splitlines()]


class NodeReleaseTests(NodeReleaseBase):

    def test_first_install_starts_service_with_forced_loopback_env(self):
        result = self.install("v1")
        self.assertEqual(result["status"], "activated")
        self.assertEqual(result["health"], "HTTP 200")
        self.assertIn("restart platform-web-example-com-tr-app.service", self.calls())
        info = self.served()
        self.assertEqual(info["version"], "v1")
        self.assertEqual(info["host"], "127.0.0.1")  # ortam dosyasındaki 0.0.0.0 geçmedi
        self.assertEqual(info["node_env"], "production")
        self.assertTrue(info["has_secret"])
        self.assertEqual(Path(info["cwd"]), (self.app.releases / result["id"]).resolve())
        self.assertEqual(info["argv"], ["--max-old-space-size=384"])
        self.assertEqual(service.state(self.site, self.platform), "active")
        # Uygulama kodu: dizinler 2750, dosyalar 0640 (grup site kullanıcısının; Nginx'e kapalı).
        rel = self.app.releases / result["id"]
        self.assertEqual(stat.S_IMODE(os.stat(rel / "server").st_mode), 0o2750)
        self.assertEqual(stat.S_IMODE(os.stat(rel / "server" / "index.mjs").st_mode), 0o640)

    def test_upgrade_switches_running_version(self):
        first = self.install("v1")
        second = self.install("v2")
        self.assertEqual(second["previous"], first["id"])
        self.assertEqual(self.served()["version"], "v2")
        self.assertEqual(self.install("v2")["status"], "unchanged")
        # Tutulan eski sürüme dönüş (aynı içerik): yeniden açılmaz, yeniden başlatılır ve denetlenir.
        again = self.install("v1")
        self.assertEqual((again["id"], again.get("reused"), again["health"]), (first["id"], True, "HTTP 200"))
        self.assertEqual(self.served()["version"], "v1")

    def test_crashing_release_rolls_back_automatically(self):
        good = self.install("v1")
        with self.assertRaisesRegex(release.ReleaseError, r"sağlıklı açılmadı .*önceki sürüme .* geri dönüldü, servis sağlıklı"):
            self.install("v2", mode="crash")
        self.assertEqual(release.current_release(self.app), good["id"])
        self.assertEqual(self.served()["version"], "v1")
        failed = [m for m in release.list_releases(self.app) if m.get("failed")]
        self.assertEqual(len(failed), 1)
        self.assertIn("failed", failed[0]["failure"])
        last = self.history()[-1]
        self.assertEqual((last["event"], last["id"], last["previous_healthy"]), ("auto_rollback", good["id"], True))

    def test_unhealthy_and_config_error_releases_roll_back(self):
        good = self.install("v1")
        for mode in ("unhealthy", "config_error", "crash_after"):
            with self.subTest(mode=mode):
                with self.assertRaises(release.ReleaseError):
                    self.install(f"v-{mode}", mode=mode)
                self.assertEqual(release.current_release(self.app), good["id"])
                self.assertEqual(self.served()["version"], "v1")

    def test_failed_first_release_leaves_nothing_live(self):
        with self.assertRaisesRegex(release.ReleaseError, "ilk sürüm .* yayında sürüm yok, servis durduruldu"):
            self.install("v1", mode="crash")
        self.assertIsNone(release.current_release(self.app))
        self.assertNotEqual(service.state(self.site, self.platform), "active")
        # Aynı içerik düzeltilmeden yeniden denenebilir; düzgün sürüm sonra açılır.
        self.assertEqual(self.install("v2")["status"], "activated")
        self.assertEqual(self.served()["version"], "v2")

    def test_retrying_same_failed_content_reuses_directory(self):
        self.install("v1")
        for _ in range(2):
            with self.assertRaises(release.ReleaseError):
                self.install("v2", mode="crash")
        self.assertEqual(len(release.list_releases(self.app)), 2)

    def test_restart_denied_reverts_symlink(self):
        good = self.install("v1")
        os.environ["FAKE_SYSTEMCTL_DENY"] = "1"
        with self.assertRaisesRegex(release.ReleaseError, "Access denied"):
            self.install("v2")
        del os.environ["FAKE_SYSTEMCTL_DENY"]
        self.assertEqual(release.current_release(self.app), good["id"])

    def test_missing_entry_is_rejected_before_any_switch(self):
        good = self.install("v1")
        before = len(self.calls())
        with self.assertRaisesRegex(release.ReleaseError, "server/index.mjs yok"):
            self.install("v2", files={"index.html": b"x"})
        self.assertEqual(len(self.calls()), before)  # servise dokunulmadı
        self.assertEqual(release.current_release(self.app), good["id"])

    def test_rollback_checks_health_and_skips_failed(self):
        v1 = self.install("v1")
        v2 = self.install("v2")
        with self.assertRaises(release.ReleaseError):
            self.install("v3", mode="crash")
        result = release.rollback(self.site, self.platform, component="app")
        self.assertEqual((result["status"], result["id"], result["health"]), ("rolled_back", v1["id"], "HTTP 200"))
        self.assertEqual(self.served()["version"], "v1")
        # Bir sonraki "önceki" yine başarısız sürümü atlar: v1'den eski yok.
        with self.assertRaisesRegex(release.ReleaseError, "daha eski"):
            release.rollback(self.site, self.platform, component="app")
        back = release.rollback(self.site, self.platform, to=v2["id"], component="app")
        self.assertEqual(back["id"], v2["id"])
        self.assertEqual(self.served()["version"], "v2")

    def test_component_is_required_and_validated(self):
        with self.assertRaisesRegex(release.ReleaseError, "bileşen gerekli"):
            release.site_paths(self.site, self.platform)
        with self.assertRaisesRegex(release.ReleaseError, "bilinmeyen bileşen 'static'"):
            release.site_paths(self.site, self.platform, "static")
        _, static = self.load(write_site(self.base))
        with self.assertRaisesRegex(release.ReleaseError, "statik bir site"):
            release.site_paths(static, self.platform, "app")

    def test_cli_status_reports_health_and_env_key_names_only(self):
        self.setup_site(ENV_REQUIRED="APP_SECRET MISSING_KEY")
        env = {**os.environ}
        args = ["--platform", str(self.platform_file), "--site", str(self.site_file)]
        proc = subprocess.run([str(CLI), *args, "status", self.site.domain], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)  # yayında sürüm yok
        self.assertIn("yayında=YOK", proc.stdout)
        self.install("v1")
        proc = subprocess.run([str(CLI), *args, "status", self.site.domain], capture_output=True, text=True, env=env)
        self.assertIn("= active", proc.stdout)
        self.assertIn("-> OK (HTTP 200)", proc.stdout)
        self.assertIn("eksik zorunlu: MISSING_KEY", proc.stdout)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("not-a-real-secret", proc.stdout + proc.stderr)
        envf = render.env_file(self.site, self.platform)
        envf.write_text(envf.read_text() + "MISSING_KEY=x\n")
        proc = subprocess.run([str(CLI), *args, "status", self.site.domain], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        proc = subprocess.run([str(CLI), *args, "release", "list", self.site.domain], capture_output=True, text=True, env=env)
        self.assertIn("[app]", proc.stdout)
        self.assertRegex(proc.stdout, r"\* \S+v1")


class NodeStaticComponentTests(NodeReleaseTests):
    """Panel düzeni: statik bileşen (Nginx) + yalnız /bff/ için Node uygulaması.

    Üst sınıftaki bütün uygulama senaryoları (geri dönüş vb.) bu düzende de çalışır."""

    DOMAIN = "admin.example.com.tr"
    OVERRIDES = {k: v for k, v in ADMIN.items() if k not in ("APP_PORT", "ALLOW_CIDRS")}

    def setUp(self):
        super().setUp()
        self.static = release.site_paths(self.site, self.platform, "static")

    def app_files(self, version, mode):
        return {"server.mjs": app_entry(version, mode, host_env="ETKING_LISTEN_HOST")}

    # Panelde başlangıç dosyası server.mjs: üst sınıftaki iki test bu düzene uyarlanır.
    def test_missing_entry_is_rejected_before_any_switch(self):
        self.install("v1")
        with self.assertRaisesRegex(release.ReleaseError, "server.mjs yok"):
            self.install("v2", files={"index.html": b"x"})

    def test_first_install_starts_service_with_forced_loopback_env(self):
        self.install("v1")
        self.assertEqual(self.served()["host"], "127.0.0.1")  # ETKING_LISTEN_HOST zorla

    def test_component_is_required_and_validated(self):
        with self.assertRaisesRegex(release.ReleaseError, "bileşen gerekli: app, static"):
            release.site_paths(self.site, self.platform)

    def test_static_component_does_not_touch_service(self):
        self.install("v1")
        before = len(self.calls())
        result = self.install("s1", component="static", files=SITE_FILES)
        self.assertNotIn("health", result)
        self.assertEqual(len(self.calls()), before)
        live = self.static.current / "index.html"
        self.assertEqual(live.read_bytes(), SITE_FILES["index.html"])
        # Statik dosyalar Nginx grubuyla okunur (dizin 2750, dosya 0640).
        self.assertEqual(stat.S_IMODE(os.stat(self.static.releases / result["id"]).st_mode), 0o2750)
        rolled = self.install("s2", component="static", files={**SITE_FILES, "index.html": b"s2"})
        back = release.rollback(self.site, self.platform, component="static")
        self.assertEqual(back["id"], result["id"])
        self.assertNotEqual(rolled["id"], back["id"])

    def test_ingest_processes_app_first_and_stops_on_failure(self):
        self.install("v1")
        self.install("s1", component="static", files=SITE_FILES)
        for comp, files in (("app", {"server.mjs": app_entry("v2", "crash")}), ("static", {**SITE_FILES, "index.html": b"s2"})):
            paths = release.site_paths(self.site, self.platform, comp)
            sha = make_tar(paths.incoming / "x.tar.gz", files)
            (paths.incoming / "x.tar.gz.sha256").write_text(f"{sha}  x.tar.gz\n")
        args = ["--platform", str(self.platform_file), "--site", str(self.site_file)]
        proc = subprocess.run([str(CLI), *args, "release", "ingest", self.site.domain], capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("geri dönüldü", proc.stderr)
        self.assertEqual(self.served()["version"], "v1")
        self.assertEqual((self.static.current / "index.html").read_bytes(), SITE_FILES["index.html"])  # dokunulmadı
        self.assertTrue((self.static.incoming / "x.tar.gz.sha256").exists())
        # Düzgün uygulama gelince ikisi de yayınlanır.
        sha = make_tar(self.app.incoming / "y.tar.gz", {"server.mjs": app_entry("v3", host_env="ETKING_LISTEN_HOST")})
        (self.app.incoming / "y.tar.gz.sha256").write_text(f"{sha}  y.tar.gz\n")
        proc = subprocess.run([str(CLI), *args, "release", "ingest", self.site.domain], capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual((out["app"]["status"], out["static"]["status"]), ("activated", "activated"))
        self.assertEqual(self.served()["version"], "v3")
        self.assertEqual((self.static.current / "index.html").read_bytes(), b"s2")

    def test_fetch_github_release_with_both_components(self):
        gh = FakeGitHub()
        self.addCleanup(gh.close)
        self.setup_site("admin.example.com.tr", **{k: v for k, v in ADMIN.items() if k not in ("APP_PORT", "ALLOW_CIDRS")},
                        SOURCE="github-release", GITHUB_REPO="o/r", GITHUB_ASSET="etking-admin-bff.tar.gz",
                        GITHUB_STATIC_ASSET="etking-admin.tar.gz")

        def publish(tag, app_mode="ok", drop=None):
            app = tar_bytes({"server.mjs": app_entry(tag, app_mode, host_env="ETKING_LISTEN_HOST")})
            static = tar_bytes({**SITE_FILES, "index.html": tag.encode()})
            assets = {}
            for name, data in (("etking-admin-bff.tar.gz", app), ("etking-admin.tar.gz", static)):
                assets[name] = data
                assets[name + ".sha256"] = f"{__import__('hashlib').sha256(data).hexdigest()}  {name}\n".encode()
            if drop:
                assets.pop(drop)
            gh.releases[tag] = {"prerelease": False, "draft": False, "assets": assets}
            gh.latest = tag

        publish("v1.0.0")
        result = fetch.fetch_release(self.site, self.platform, api_base=gh.api_url)
        self.assertEqual(result["status"], "activated")
        self.assertEqual(set(result["components"]), {"app", "static"})
        self.assertEqual(self.served()["version"], "v1.0.0")
        self.assertEqual((self.static.current / "index.html").read_bytes(), b"v1.0.0")
        self.assertEqual(fetch.fetch_release(self.site, self.platform, api_base=gh.api_url)["status"], "unchanged")
        # Eksik dosyalı Release: hiçbir bileşen değişmez.
        publish("v1.1.0", drop="etking-admin.tar.gz")
        with self.assertRaisesRegex(fetch.FetchError, "etking-admin.tar.gz"):
            fetch.fetch_release(self.site, self.platform, api_base=gh.api_url)
        self.assertEqual(self.served()["version"], "v1.0.0")
        # Uygulaması bozuk Release: uygulama geri döner, statik bileşene dokunulmaz.
        publish("v1.2.0", app_mode="crash")
        with self.assertRaisesRegex(release.ReleaseError, "geri dönüldü"):
            fetch.fetch_release(self.site, self.platform, api_base=gh.api_url)
        self.assertEqual(self.served()["version"], "v1.0.0")
        self.assertEqual((self.static.current / "index.html").read_bytes(), b"v1.0.0")
        # Tek bileşen çekme.
        publish("v1.3.0")
        only = fetch.fetch_release(self.site, self.platform, api_base=gh.api_url, component="static")
        self.assertEqual(list(only["components"]), ["static"])
        self.assertEqual(self.served()["version"], "v1.0.0")
        self.assertEqual((self.static.current / "index.html").read_bytes(), b"v1.3.0")

    def test_cli_status_reports_health_and_env_key_names_only(self):
        self.install("v1")
        args = ["--platform", str(self.platform_file), "--site", str(self.site_file)]
        proc = subprocess.run([str(CLI), *args, "status", self.site.domain], capture_output=True, text=True, env=dict(os.environ))
        self.assertIn("static: yayında=YOK", proc.stdout)
        self.assertEqual(proc.returncode, 2)
        self.install("s1", component="static", files=SITE_FILES)
        proc = subprocess.run([str(CLI), *args, "status", self.site.domain], capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn("not-a-real-secret", proc.stdout)


class StaticAndNodeIsolationTests(NodeReleaseBase):
    """Statik ve Node siteleri aynı sunucuda birbirini etkilemeden yayınlanır."""

    def test_static_release_next_to_node_site(self):
        self.install("v1")
        static_file = write_site(self.base, "static.example.com.tr", SITE_USER="site-static", ALIASES=None)
        _, static = self.load(static_file)
        sroot = self.platform.sites_root / static.domain
        sroot.mkdir()
        before = len(self.calls())
        path = self.base / "static.tar.gz"
        sha = make_tar(path, SITE_FILES)
        result = release.install_archive(static, self.platform, path, sha)
        self.assertEqual(result["status"], "activated")
        self.assertNotIn("health", result)
        self.assertEqual(len(self.calls()), before)  # Node servisine dokunulmadı
        self.assertEqual(self.served()["version"], "v1")
        # Node sürümü değişince statik site aynı kalır.
        self.install("v2")
        self.assertEqual(release.current_release(release.site_paths(static, self.platform)), result["id"])


# ---------------------------------------------------------------- sunucu kurulumu (plan / sahte komutlar)


class NodeProvisionTests(TempCase):
    def setUp(self):
        super().setUp()
        bindir = self.base / "fakebin"
        bindir.mkdir()
        fakes = {**FAKES, "systemctl": 'echo "systemctl $*" >> "$FAKE_LOG"\n[ "$1" = is-active ] && exit 3\nexit 0\n'}
        for name, body in fakes.items():
            path = bindir / name
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o755)
        self.log = self.base / "calls.log"
        self.log.touch()
        self.env_backup = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.env_backup)))
        os.environ.update({"PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": str(self.log),
                           "PLATFORM_TEST_ALLOW_NONROOT": "1"})
        os.environ.pop("FAKE_NGINX_FAIL", None)
        self.platform_file = write_platform(self.base, POLKIT_RULES_DIR=str(self.base / "polkit"), NODE_PORT_RANGE="20000-65000")
        self.port = free_port()
        self.site_file = write_node_site(self.base, "admin.example.com.tr", NODE_BIN="/usr/bin/env", APP_PORT=str(self.port),
                                         **{k: v for k, v in ADMIN.items() if k != "APP_PORT"})
        self.platform, self.site = self.load(self.site_file)
        cert = self.platform.cert_dir / self.site.cert_name
        cert.mkdir(parents=True)
        (cert / "fullchain.pem").write_text("x")
        self.platform.nginx_available.mkdir(parents=True)
        self.platform.nginx_enabled.mkdir(parents=True)
        etking = self.platform.nginx_available / "booy-api"
        etking.write_text(ETKING_API_CONF)
        (self.platform.nginx_enabled / "booy-api").symlink_to(etking)

    def add(self, apply=True):
        return provision.add_site(self.site, self.platform, self.site_file, self.platform_file, apply=apply)

    def calls(self):
        return self.log.read_text().splitlines()

    def test_plan_changes_nothing(self):
        plan = self.add(apply=False)
        self.assertEqual(self.calls(), [])
        text = "\n".join(plan.steps)
        root = self.platform.sites_root / "admin.example.com.tr"
        self.assertIn(f"install -d -m 2750 -o site-admin -g site-admin {root}/app", text)
        self.assertIn(f"install -d -m 2750 -o site-admin -g www-data {root}/static", text)
        self.assertIn(f"install -d -m 0700 -o site-admin -g site-admin {root}/app/incoming", text)
        self.assertIn("systemctl enable platform-admin-example-com-tr-app.service", text)
        self.assertIn("60-platform-admin-example-com-tr.rules", text)
        self.assertFalse(render.env_file(self.site, self.platform).exists())

    def test_apply_writes_units_rule_and_private_env_file(self):
        self.add()
        envf = render.env_file(self.site, self.platform)
        self.assertEqual(stat.S_IMODE(envf.stat().st_mode), 0o600)
        self.assertNotIn("=", "".join(ln for ln in envf.read_text().splitlines() if not ln.startswith("#")))
        rule = self.platform.polkit_rules_dir / "60-platform-admin-example-com-tr.rules"
        self.assertTrue(rule.read_text().startswith(render.JS_MANAGED_MARKER))
        self.assertTrue((self.platform.unit_dir / "platform-admin-example-com-tr-app.service").exists())
        calls = self.calls()
        self.assertIn("systemctl enable platform-admin-example-com-tr-app.service", calls)
        self.assertNotIn("systemctl start platform-admin-example-com-tr-app.service", calls)
        self.assertLess(calls.index("systemctl daemon-reload"), calls.index("nginx -t"))
        # Gizli değerler yazıldıktan sonra yeniden "add": dosyaya dokunulmaz, içeriği plana girmez.
        envf.write_text("ETKING_SESSION_SECRET=do-not-print-0123456789\n")
        plan = self.add()
        self.assertEqual(envf.read_text(), "ETKING_SESSION_SECRET=do-not-print-0123456789\n")
        self.assertNotIn("do-not-print", "\n".join(plan.steps))
        self.assertEqual(provision.env_keys(self.site, self.platform), ["ETKING_SESSION_SECRET"])
        # Polkit kuralı da "yönetilen dosya": ikinci çalıştırmada değişmedi.
        self.assertIn(f"= {rule} (değişmedi)", plan.steps)

    def test_refuses_foreign_polkit_rule(self):
        rule = self.platform.polkit_rules_dir / "60-platform-admin-example-com-tr.rules"
        rule.parent.mkdir(parents=True)
        rule.write_text("polkit.addRule(function () {});\n")
        with self.assertRaisesRegex(provision.ProvisionError, "platform-infra'ya ait değil"):
            self.add()

    def test_failed_nginx_test_restores_rule_and_units(self):
        os.environ["FAKE_NGINX_FAIL"] = "1"
        with self.assertRaisesRegex(provision.ProvisionError, "nginx -t başarısız"):
            self.add()
        self.assertFalse((self.platform.polkit_rules_dir / "60-platform-admin-example-com-tr.rules").exists())
        self.assertFalse((self.platform.unit_dir / "platform-admin-example-com-tr-app.service").exists())

    def test_missing_node_binary(self):
        self.site_file = write_node_site(self.base, "admin.example.com.tr", NODE_BIN="/nonexistent/node",
                                         APP_PORT=str(self.port), **{k: v for k, v in ADMIN.items() if k != "APP_PORT"})
        self.platform, self.site = self.load(self.site_file)
        with self.assertRaisesRegex(provision.ProvisionError, "Node bulunamadı"):
            self.add()

    def test_port_in_use_by_someone_else(self):
        import socket
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", self.port))
            busy.listen()
            with self.assertRaisesRegex(provision.ProvisionError, "başka bir süreç"):
                self.add()

    def test_remove_closes_nginx_before_stopping_app(self):
        self.add()
        self.log.write_text("")
        provision.remove_site(self.site, self.platform, apply=True)
        calls = self.calls()
        self.assertLess(calls.index("systemctl reload nginx"), calls.index("systemctl disable --now platform-admin-example-com-tr-app.service"))
        self.assertTrue(render.env_file(self.site, self.platform).exists())


class InventoryCliTests(TempCase):
    def test_booy_prod_inventory_with_node_draft(self):
        proc = subprocess.run([str(CLI), "check", str(REPO / "inventory" / "booy-prod")], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("admin.etking.com.tr", proc.stdout)
        self.assertIn("TYPE=node, 127.0.0.1:3001", proc.stdout)
        self.assertIn("Node: 256/2048 MB", proc.stdout)
        inv = REPO / "inventory" / "booy-prod"
        platform = config.load_platform(inv / "platform.conf")
        admin = config.load_site(inv / "sites" / "admin.etking.com.tr.conf")
        text = code(render.render_nginx_site(admin, platform).content)
        self.assertIn("listen 192.168.100.2:443 ssl;", text)
        self.assertNotIn("http2", text)
        self.assertNotIn("8443", text)
        self.assertIn("location ^~ /bff/ {", text)
        unit = render.render_units(admin, platform)[-1].content
        self.assertIn("ETKING_LISTEN_HOST=127.0.0.1 PORT=3001 /opt/node-26/bin/node", unit)


if __name__ == "__main__":
    unittest.main()
