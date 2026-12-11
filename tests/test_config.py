import unittest

from helpers import REPO, TempCase, write_platform, write_site

from platform_infra import config


class ConfigTests(TempCase):
    def test_booy_prod_inventory_is_valid(self):
        inv = REPO / "inventory" / "booy-prod"
        platform = config.load_platform(inv / "platform.conf")
        self.assertEqual(platform.listen_addr, "192.168.100.2")
        self.assertIn(8443, platform.forbidden_ports)
        self.assertIn("api.booy.com.tr", platform.protected_hosts)
        self.assertFalse(platform.manage_default_server)
        site = config.load_site(inv / "sites" / "etking.com.tr.conf")
        config.check_site_against_platform(site, platform)
        self.assertEqual(site.redirect_hosts, ("www.etking.com.tr",))
        self.assertEqual(site.auto, "off")

    def test_defaults(self):
        platform, site = self.load(SITE_USER=None, KEEP_RELEASES=None)
        self.assertEqual(site.site_user, "site-example-com-tr")
        self.assertEqual(site.keep_releases, 5)
        self.assertEqual(site.canonical_host, "example.com.tr")
        self.assertEqual(platform.listen(443), "127.0.0.1:443")

    def test_quotes_are_stripped_not_executed(self):
        path = write_site(self.base, ALIASES='"www.example.com.tr"')
        self.assertEqual(config.load_site(path).aliases, ("www.example.com.tr",))

    def assertSiteRejected(self, fragment, **overrides):
        path = write_site(self.base, **overrides)
        with self.assertRaises(config.ConfigError) as ctx:
            config.load_site(path)
        self.assertIn(fragment, str(ctx.exception))

    def test_invalid_sites(self):
        self.assertSiteRejected("küçük harf", ALIASES="WWW.example.com.tr")
        self.assertSiteRejected("geçersiz alan adı", ALIASES="-x.example.com.tr")
        self.assertSiteRejected("geçersiz alan adı", ALIASES="localhost")
        self.assertSiteRejected("CANONICAL_HOST", CANONICAL_HOST="other.com.tr")
        self.assertSiteRejected("tekrar", ALIASES="example.com.tr")
        self.assertSiteRejected("SITE_USER", SITE_USER="root")
        self.assertSiteRejected("SITE_USER", SITE_USER="a;rm")
        self.assertSiteRejected("TLS", TLS="maybe")
        self.assertSiteRejected("KEEP_RELEASES", KEEP_RELEASES="1")
        self.assertSiteRejected("REQUIRED_FILE", REQUIRED_FILE="../x")
        self.assertSiteRejected("AUTO=pull", AUTO="pull")
        self.assertSiteRejected("GITHUB_REPO", SOURCE="github-release")
        self.assertSiteRejected("GITHUB_REPO", SOURCE="github-release", GITHUB_REPO="a/b/c")
        self.assertSiteRejected("GITHUB_ASSET", GITHUB_ASSET="site.zip")
        self.assertSiteRejected("bilinmeyen", ROOT_DIR="/")
        self.assertSiteRejected("GITHUB_TOKEN_FILE", GITHUB_TOKEN_FILE="relative/token")

    def test_nginx_injection_in_free_text_is_rejected(self):
        self.assertSiteRejected("CSP", CSP="default-src 'self'\" always; return 200 \"x")
        self.assertSiteRejected("CSP", CSP="default-src $host")
        self.assertSiteRejected("HSTS", HSTS="max-age=1\\")

    def test_file_name_must_match_domain(self):
        path = write_site(self.base)
        wrong = path.with_name("other.com.tr.conf")
        path.rename(wrong)
        with self.assertRaises(config.ConfigError):
            config.load_site(wrong)

    def test_duplicate_and_malformed_lines(self):
        path = write_site(self.base)
        path.write_text(path.read_text() + "TLS=none\n")
        with self.assertRaisesRegex(config.ConfigError, "iki kez"):
            config.load_site(path)
        path.write_text("DOMAIN example.com.tr\n")
        with self.assertRaisesRegex(config.ConfigError, "ANAHTAR=değer"):
            config.load_site(path)

    def test_protected_host_is_rejected(self):
        platform, _ = self.load()
        site = config.load_site(write_site(self.base, domain="booy.com.tr", ALIASES="api.booy.com.tr"))
        with self.assertRaisesRegex(config.ConfigError, "korunan"):
            config.check_site_against_platform(site, platform)

    def test_platform_validation(self):
        for overrides, fragment in (
            ({"HTTPS_PORT": "8443"}, "FORBIDDEN_PORTS"),
            ({"LISTEN_ADDR": "eth0"}, "LISTEN_ADDR"),
            ({"SITES_ROOT": "srv/sites"}, "SITES_ROOT"),
            ({"SITES_ROOT": "/srv/../etc"}, "SITES_ROOT"),
            ({"MANAGE_DEFAULT_SERVER": "maybe"}, "MANAGE_DEFAULT_SERVER"),
            ({"EXTRA": "1"}, "bilinmeyen"),
        ):
            with self.subTest(overrides=overrides):
                path = write_platform(self.base, **overrides)
                with self.assertRaisesRegex(config.ConfigError, fragment):
                    config.load_platform(path)

    def test_listen_addr_is_required_and_comes_from_inventory(self):
        with self.assertRaisesRegex(config.ConfigError, "LISTEN_ADDR zorunlu"):
            config.load_platform(write_platform(self.base, LISTEN_ADDR=None))
        platform = config.load_platform(write_platform(self.base, LISTEN_ADDR="10.1.2.3"))
        self.assertEqual(platform.listen(443), "10.1.2.3:443")
        platform = config.load_platform(write_platform(self.base, LISTEN_ADDR="*"))
        self.assertEqual(platform.listen(443), "443")

    def test_keep_releases_is_per_site_with_default_5(self):
        self.assertEqual(config.load_site(write_site(self.base, KEEP_RELEASES=None)).keep_releases, 5)
        a = config.load_site(write_site(self.base, domain="a.com.tr", SITE_USER="site-a", KEEP_RELEASES="2"))
        b = config.load_site(write_site(self.base, domain="b.com.tr", SITE_USER="site-b", KEEP_RELEASES="12"))
        self.assertEqual((a.keep_releases, b.keep_releases), (2, 12))
        self.assertSiteRejected("KEEP_RELEASES", KEEP_RELEASES="0")
        self.assertSiteRejected("KEEP_RELEASES", KEEP_RELEASES="51")
        self.assertSiteRejected("KEEP_RELEASES", KEEP_RELEASES="beş")

    def test_ipv6_listen(self):
        platform = config.load_platform(write_platform(self.base, LISTEN_ADDR="::1"))
        self.assertEqual(platform.listen(443), "[::1]:443")


if __name__ == "__main__":
    unittest.main()
