"""Üretilen Nginx ve systemd dosyalarının denetimi.

``nginx -t`` testleri sunucudaki Nginx'e dokunmaz: geçici bir önek (-p), geçici ana yapılandırma
(-c) ve stderr günlüğü (-e) kullanılır; port açılmaz. Ayrıca Etking'in (booy-api) dinleme düzeni
aynı ana yapılandırmada taklit edilir: varsayılan blok + api adı + 8443. Platform sitesi bununla
yan yana sorunsuz derlenmelidir.
"""

import shutil
import subprocess
import unittest
from pathlib import Path

from helpers import REPO, TempCase, write_platform, write_site

from platform_infra import config, render

NGINX = shutil.which("nginx") or ("/usr/sbin/nginx" if Path("/usr/sbin/nginx").exists() else None)

# booy-api.conf'un dinleme düzeninin sadeleştirilmiş taklidi (adresler test platformuna uyarlandı).
ETKING_LIKE = """
server {
    listen 127.0.0.1:18443 ssl default_server;
    listen 127.0.0.1:18444 ssl default_server;
    ssl_reject_handshake on;
}
server {
    listen 127.0.0.1:18443 ssl http2;
    listen 127.0.0.1:18444 ssl http2;
    server_name api.booy.com.tr;
    ssl_certificate CERT/fullchain.pem;
    ssl_certificate_key CERT/privkey.pem;
    location / { return 200; }
}
server {
    listen 127.0.0.1:18080 default_server;
    return 444;
}
server {
    listen 127.0.0.1:18080;
    server_name api.booy.com.tr;
    return 301 https://api.booy.com.tr$request_uri;
}
"""


def code(text: str) -> str:
    """Yorum satırları atılmış yapılandırma."""
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def make_cert(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test",
         "-keyout", str(directory / "privkey.pem"), "-out", str(directory / "fullchain.pem")],
        check=True, capture_output=True,
    )


class RenderTests(TempCase):
    def render_site(self, **site_overrides):
        platform, site = self.load(**site_overrides)
        return platform, site, render.render_nginx_site(site, platform).content

    def test_letsencrypt_site(self):
        platform, site, full = self.render_site()
        self.assertTrue(full.startswith(render.MANAGED_MARKER))
        text = code(full)
        self.assertNotIn("default_server", text)
        self.assertNotRegex(text, r"(?<!\d)8443(?!\d)")
        self.assertNotIn("{{", text)
        self.assertIn("listen 127.0.0.1:18080;", text)
        self.assertIn("listen 127.0.0.1:18443 ssl;", text)
        self.assertNotIn("http2", text)
        self.assertIn("server_name example.com.tr www.example.com.tr;", text)
        self.assertIn("server_name www.example.com.tr;", text)  # yönlendirme bloğu
        self.assertIn("return 301 https://example.com.tr:18443$request_uri;", text)
        self.assertIn(f"root {platform.sites_root}/example.com.tr/current;", text)
        self.assertIn('Strict-Transport-Security "max-age=31536000"', text)
        self.assertNotIn("includeSubDomains", text)
        self.assertIn("Content-Security-Policy", text)

    def test_listen_address_follows_inventory(self):
        for addr, expected in (("10.9.8.7", "10.9.8.7:"), ("*", ""), ("::1", "[::1]:")):
            with self.subTest(addr=addr):
                self.platform_file = write_platform(self.base, LISTEN_ADDR=addr)
                _, _, text = self.render_site()
                self.assertIn(f"listen {expected}18080;", text)
                self.assertIn(f"listen {expected}18443 ssl;", text)
                self.assertNotIn("192.168.100.2", text)
                self.assertNotIn("127.0.0.1", code(text))

    def test_standard_port_has_no_suffix(self):
        self.platform_file = write_platform(self.base, HTTPS_PORT="443", HTTP_PORT="80")
        _, _, text = self.render_site()
        self.assertIn("return 301 https://example.com.tr$request_uri;", text)

    def test_without_aliases_there_is_no_redirect_block(self):
        _, _, text = self.render_site(ALIASES=None)
        self.assertEqual(text.count("server {"), 2)
        self.assertNotIn("www.", text)

    def test_tls_none_serves_http_only(self):
        _, _, text = self.render_site(TLS="none")
        self.assertNotIn("ssl", text)
        self.assertEqual(text.count("server {"), 1)
        self.assertIn("root ", text)
        self.assertIn("platform-acme.conf", text)

    def test_http2_directive_for_newer_nginx(self):
        self.platform_file = write_platform(self.base, NGINX_HTTP2="directive")
        _, _, text = self.render_site()
        self.assertIn("listen 127.0.0.1:18443 ssl;", text)
        self.assertEqual(text.count("http2 on;"), 2)

    def test_canonical_www(self):
        _, _, text = self.render_site(CANONICAL_HOST="www.example.com.tr")
        self.assertIn("server_name example.com.tr;", text)
        self.assertIn("return 301 https://www.example.com.tr:18443$request_uri;", text)

    def test_snippets_and_default_server(self):
        platform, _ = self.load()
        names = [f.path.name for f in render.render_snippets(platform)]
        self.assertEqual(names, ["platform-acme.conf", "platform-tls.conf", "platform-static.conf"])
        self.platform_file = write_platform(self.base, MANAGE_DEFAULT_SERVER="yes")
        platform, _ = self.load()
        default = render.render_snippets(platform)[-1]
        self.assertEqual(default.path.name, "platform-default.conf")
        self.assertIn("default_server", default.content)
        static = render.render_snippets(platform)[2].content
        self.assertNotIn("add_header", static.split("\n", 3)[3].replace("add_header YOK", ""))

    def test_units(self):
        platform, site = self.load(SOURCE="github-release", GITHUB_REPO="o/r")
        units = {f.path.name: f.content for f in render.render_units(site, platform)}
        self.assertEqual(
            sorted(units),
            ["platform-example-com-tr-ingest.path", "platform-example-com-tr-ingest.service",
             "platform-example-com-tr-pull.service", "platform-example-com-tr-pull.timer"],
        )
        pull = units["platform-example-com-tr-pull.service"]
        self.assertIn("User=site-example", pull)
        self.assertIn("fetch example.com.tr", pull)
        self.assertIn(f"ReadWritePaths={platform.sites_root}/example.com.tr", pull)
        self.assertIn("ProtectSystem=strict", pull)
        self.assertIn("NoNewPrivileges=yes", pull)
        ingest = units["platform-example-com-tr-ingest.service"]
        self.assertIn("PrivateNetwork=yes", ingest)
        self.assertIn("release ingest example.com.tr", ingest)
        self.assertIn("incoming/*.tar.gz.sha256", units["platform-example-com-tr-ingest.path"])
        for text in units.values():
            self.assertNotIn("{{", text)

    def test_template_engine(self):
        self.assertEqual(render.render_text("{{#if A}}x{{/if A}}{{#unless A}}y{{/unless A}}{{B}}", {"A": False, "B": 1}), "y1")
        with self.assertRaises(render.RenderError):
            render.render_text("{{C}}", {})
        with self.assertRaises(render.RenderError):
            render.render_text("{{#if C}}x{{/if C}}", {})


@unittest.skipUnless(NGINX, "nginx yok")
class NginxSyntaxTests(TempCase):
    """Üretilen dosyalar gerçek nginx ayrıştırıcısından geçer (yalıtılmış, port açmadan)."""

    def nginx_t(self, platform, sites, *, etking=True, etking_first=True):
        make_cert(platform.cert_dir / "example.com.tr")
        make_cert(self.base / "etking-cert")
        files = render.render_snippets(platform)
        for site in sites:
            files.append(render.render_nginx_site(site, platform))
        for f in files:
            f.path.parent.mkdir(parents=True, exist_ok=True)
            f.path.write_text(f.content)
        platform.nginx_log_dir.mkdir(parents=True, exist_ok=True)
        body = ETKING_LIKE.replace("CERT", str(self.base / "etking-cert")) if etking else ""
        includes = "\n".join(f"    include {f.path};" for f in files if f.path.parent == platform.nginx_available)
        main = self.base / "nginx.conf"
        main.write_text(
            f"pid {self.base}/nginx.pid;\nerror_log stderr;\nevents {{}}\nhttp {{\n"
            f"    include /etc/nginx/mime.types;\n    access_log {self.base}/access.log;\n"
            f"    client_body_temp_path {self.base}/tmp;\n"
            + (f"{body}\n{includes}\n" if etking_first else f"{includes}\n{body}\n")
            + "}\n"
        )
        return subprocess.run([NGINX, "-t", "-p", str(self.base), "-c", str(main), "-e", "stderr"],
                              capture_output=True, text=True)

    def assertNginxOk(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("syntax is ok", proc.stderr)
        self.assertNotIn("[warn]", proc.stderr)

    def test_site_next_to_etking_layout(self):
        # sites-enabled alfabetik yüklenir: booy-api < platform-*; ters sıra da uyarısız olmalı.
        for first in (True, False):
            with self.subTest(etking_first=first):
                platform, site = self.load()
                self.assertNginxOk(self.nginx_t(platform, [site], etking_first=first))

    def test_directive_mode_on_newer_nginx_is_rejected_by_1_24(self):
        # Belge niteliğinde: 1.24'te "http2 on;" yoktur; booy-prod socket kipinde kalmalı.
        self.platform_file = write_platform(self.base, NGINX_HTTP2="directive")
        platform, site = self.load()
        proc = self.nginx_t(platform, [site])
        version = subprocess.run([NGINX, "-v"], capture_output=True, text=True).stderr
        if "nginx/1.24" in version:
            self.assertNotEqual(proc.returncode, 0)
        else:
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_tls_none_and_no_alias(self):
        platform, site = self.load(TLS="none", ALIASES=None)
        self.assertNginxOk(self.nginx_t(platform, [site]))

    def test_two_sites(self):
        platform, one = self.load()
        two = config.load_site(write_site(self.base, domain="boos.com.tr", SITE_USER="site-boos", CERT_NAME="example.com.tr"))
        self.assertNginxOk(self.nginx_t(platform, [one, two]))

    def test_default_server_on_empty_vps(self):
        self.platform_file = write_platform(self.base, MANAGE_DEFAULT_SERVER="yes")
        platform, site = self.load()
        self.assertNginxOk(self.nginx_t(platform, [site], etking=False))

    def test_booy_prod_inventory_renders(self):
        inv = REPO / "inventory" / "booy-prod"
        platform = config.load_platform(inv / "platform.conf")
        site = config.load_site(inv / "sites" / "etking.com.tr.conf")
        text = render.render_nginx_site(site, platform).content
        text = code(text)
        self.assertIn("listen 192.168.100.2:443 ssl;", text)
        self.assertNotIn("http2", text)
        self.assertIn("listen 192.168.100.2:80;", text)
        self.assertNotIn("8443", text)
        self.assertNotIn("api.booy.com.tr", text)
        self.assertNotIn("default_server", text)


if __name__ == "__main__":
    unittest.main()
