"""Sunucu kurulumu (add/remove/auto) testleri.

Gerçek ``useradd``, ``install``, ``nginx`` ve ``systemctl`` yerine PATH'in başına konan sahte
komutlar çağrıları bir günlüğe yazar. Tüm yollar geçici dizindedir; root gerekmez
(``PLATFORM_TEST_ALLOW_NONROOT``). Sunucudaki Nginx/systemd'ye hiçbir koşulda dokunulmaz.
"""

import os
import stat
from pathlib import Path

from helpers import TempCase, write_site

from platform_infra import config, provision, render

FAKES = {
    "getent": 'echo "getent $*" >> "$FAKE_LOG"; exit 2\n',
    "useradd": 'echo "useradd $*" >> "$FAKE_LOG"\n',
    "install": 'echo "install $*" >> "$FAKE_LOG"\nfor last; do :; done\nmkdir -p "$last"\n',
    "nginx": 'echo "nginx $*" >> "$FAKE_LOG"\nif [ -n "$FAKE_NGINX_FAIL" ]; then echo "emerg: bozuk" >&2; exit 1; fi\n',
    "systemctl": 'echo "systemctl $*" >> "$FAKE_LOG"\n',
}

ETKING_API_CONF = """server {
    listen 192.168.100.2:443 ssl http2;
    server_name api.booy.com.tr;
}
"""


class ProvisionTests(TempCase):
    def setUp(self):
        super().setUp()
        bindir = self.base / "fakebin"
        bindir.mkdir()
        for name, body in FAKES.items():
            path = bindir / name
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o755)
        self.log = self.base / "calls.log"
        self.log.touch()
        self.env_backup = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.env_backup)))
        os.environ.update({
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "PLATFORM_TEST_ALLOW_NONROOT": "1",
        })
        os.environ.pop("FAKE_NGINX_FAIL", None)
        self.site_file = write_site(self.base)
        self.platform, self.site = self.load(self.site_file)
        cert = self.platform.cert_dir / self.site.cert_name
        cert.mkdir(parents=True)
        (cert / "fullchain.pem").write_text("x")
        # Sunucudaki Etking dosyasının taklidi (platform dışı, işaretsiz).
        self.platform.nginx_available.mkdir(parents=True)
        self.platform.nginx_enabled.mkdir(parents=True)
        self.etking = self.platform.nginx_available / "booy-api"
        self.etking.write_text(ETKING_API_CONF)
        (self.platform.nginx_enabled / "booy-api").symlink_to(self.etking)

    def calls(self):
        return self.log.read_text().splitlines()

    def add(self, apply=True):
        return provision.add_site(self.site, self.platform, self.site_file, self.platform_file, apply=apply)

    def test_plan_changes_nothing(self):
        plan = self.add(apply=False)
        self.assertFalse(plan.apply)
        self.assertEqual(self.calls(), [])
        self.assertFalse(render.nginx_site_path(self.site, self.platform).exists())
        joined = "\n".join(plan.steps)
        self.assertIn("useradd --system", joined)
        self.assertIn("nginx -t", joined)
        self.assertIn("systemctl reload nginx", joined)
        self.assertEqual(self.etking.read_text(), ETKING_API_CONF)

    def test_apply_creates_site_and_reloads_after_test(self):
        self.add()
        calls = self.calls()
        self.assertIn("getent passwd site-example", calls)
        self.assertTrue(any(c.startswith("useradd --system --user-group --no-create-home") for c in calls))
        self.assertTrue(any("-m 2750 -o site-example -g www-data" in c and c.endswith("/example.com.tr") for c in calls))
        self.assertTrue(any("-m 0700 -o site-example -g site-example" in c and c.endswith("/incoming") for c in calls))
        self.assertLess(calls.index("nginx -t"), calls.index("systemctl reload nginx"))
        self.assertIn("systemctl daemon-reload", calls)
        self.assertFalse(any("enable" in c for c in calls), "otomatik yayın kendiliğinden açılmamalı")
        conf = render.nginx_site_path(self.site, self.platform)
        link = render.nginx_enabled_link(self.site, self.platform)
        self.assertTrue(conf.read_text().startswith(render.MANAGED_MARKER))
        self.assertEqual(Path(os.readlink(link)), conf)
        self.assertTrue((self.platform.nginx_snippets / "platform-acme.conf").exists())
        self.assertFalse((self.platform.nginx_available / "platform-default.conf").exists())
        server_site = config.load_site(self.platform.config_dir / "sites" / "example.com.tr.conf")
        self.assertEqual(server_site, self.site)
        self.assertEqual(config.load_platform(self.platform.config_dir / "platform.conf").sites_root, self.platform.sites_root)
        self.assertEqual(stat.S_IMODE(conf.stat().st_mode), 0o644)
        self.assertEqual(self.etking.read_text(), ETKING_API_CONF)  # Etking dosyası değişmedi

    def test_second_apply_is_idempotent(self):
        self.add()
        self.log.write_text("")
        plan = self.add()
        calls = self.calls()
        self.assertNotIn("nginx -t", calls)
        self.assertNotIn("systemctl reload nginx", calls)
        self.assertIn("= Nginx değişmedi; reload gerekmiyor", plan.steps)

    def test_failed_nginx_test_rolls_back(self):
        os.environ["FAKE_NGINX_FAIL"] = "1"
        with self.assertRaisesRegex(provision.ProvisionError, "geri alındı"):
            self.add()
        self.assertNotIn("systemctl reload nginx", self.calls())
        self.assertFalse(render.nginx_site_path(self.site, self.platform).exists())
        self.assertFalse(render.nginx_enabled_link(self.site, self.platform).is_symlink())
        self.assertFalse((self.platform.nginx_snippets / "platform-acme.conf").exists())
        self.assertEqual(sorted(p.name for p in self.platform.nginx_enabled.iterdir()), ["booy-api"])

    def test_failed_update_restores_previous_version(self):
        self.add()
        conf = render.nginx_site_path(self.site, self.platform)
        before = conf.read_text()
        self.site_file = write_site(self.base, ALIASES=None)
        self.platform, self.site = self.load(self.site_file)
        os.environ["FAKE_NGINX_FAIL"] = "1"
        with self.assertRaises(provision.ProvisionError):
            self.add()
        self.assertEqual(conf.read_text(), before)
        self.assertTrue(render.nginx_enabled_link(self.site, self.platform).is_symlink())

    def test_conflict_with_unmanaged_server_name(self):
        other = self.platform.nginx_available / "eski-site"
        other.write_text("server {\n    server_name  www.example.com.tr other.tld;\n}\n")
        (self.platform.nginx_enabled / "eski-site").symlink_to(other)
        with self.assertRaisesRegex(provision.ProvisionError, "platform dışı bir Nginx dosyasında"):
            self.add()
        self.assertEqual(self.calls(), [])

    def test_protected_host(self):
        self.site_file = write_site(self.base, domain="booy.com.tr", ALIASES="api.booy.com.tr")
        self.platform, self.site = self.load(self.site_file)
        with self.assertRaisesRegex(provision.ProvisionError, "korunan"):
            self.add()
        self.assertEqual(self.calls(), [])

    def test_refuses_to_overwrite_unmanaged_file(self):
        conf = render.nginx_site_path(self.site, self.platform)
        conf.write_text("# elle yazılmış\n")
        with self.assertRaisesRegex(provision.ProvisionError, "platform-infra'ya ait değil"):
            self.add()
        self.assertEqual(conf.read_text(), "# elle yazılmış\n")

    def test_missing_certificate(self):
        (self.platform.cert_dir / self.site.cert_name / "fullchain.pem").unlink()
        with self.assertRaisesRegex(provision.ProvisionError, "sertifika yok"):
            self.add()
        self.site_file = write_site(self.base, TLS="none")
        self.platform, self.site = self.load(self.site_file)
        self.add()  # TLS=none sertifikasız açılabilir
        self.assertNotIn("ssl", render.nginx_site_path(self.site, self.platform).read_text())

    def test_remove_keeps_data(self):
        self.add()
        root = self.platform.sites_root / self.site.domain
        (root / "releases" / "eski").mkdir(parents=True)
        self.log.write_text("")
        provision.remove_site(self.site, self.platform, apply=True)
        calls = self.calls()
        self.assertFalse(render.nginx_enabled_link(self.site, self.platform).exists())
        self.assertTrue(render.nginx_site_path(self.site, self.platform).exists())
        self.assertTrue((root / "releases" / "eski").is_dir())
        self.assertIn("systemctl reload nginx", calls)
        self.assertIn("systemctl disable --now platform-example-com-tr-pull.timer", calls)
        self.assertTrue((self.platform.nginx_enabled / "booy-api").is_symlink())

    def test_auto_modes(self):
        with self.assertRaisesRegex(provision.ProvisionError, "github-release"):
            provision.set_auto(self.site, self.platform, "pull", apply=True)
        self.site_file = write_site(self.base, SOURCE="github-release", GITHUB_REPO="o/r")
        self.platform, self.site = self.load(self.site_file)
        self.add()
        self.log.write_text("")
        provision.set_auto(self.site, self.platform, "pull", apply=True)
        self.assertEqual(self.calls(), [
            "systemctl enable --now platform-example-com-tr-pull.timer",
            "systemctl disable --now platform-example-com-tr-ingest.path",
        ])
        self.log.write_text("")
        provision.set_auto(self.site, self.platform, "incoming", apply=True)
        self.assertIn("systemctl enable --now platform-example-com-tr-ingest.path", self.calls())
        self.log.write_text("")
        plan = provision.set_auto(self.site, self.platform, "off", apply=False)
        self.assertEqual(self.calls(), [])
        self.assertEqual(len([s for s in plan.steps if s.startswith("$ systemctl disable")]), 2)

    def test_apply_requires_root_outside_tests(self):
        del os.environ["PLATFORM_TEST_ALLOW_NONROOT"]
        if os.geteuid() == 0:
            self.skipTest("root olarak çalışıyor")
        with self.assertRaisesRegex(provision.ProvisionError, "root"):
            self.add()
        self.add(apply=False)  # plan root istemez
