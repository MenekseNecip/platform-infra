"""GitHub Release çekme testleri: gerçek GitHub yerine 127.0.0.1'de iki sahte sunucu.

* "api" sunucusu GitHub API'sini taklit eder; dosya isteğini başka bir ana makineye
  (ikinci sunucu, "depolama") yönlendirir — gerçek GitHub'daki gibi.
* Depolama sunucusu gelen istekte Authorization başlığı olmadığını kaydeder.
"""

import hashlib
import io
import json
import os
import subprocess
import tarfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers import CLI, SITE_FILES, TempCase, write_site

from platform_infra import fetch, release

TOKEN = "fake-test-token-not-a-secret-0123456789"  # gerçek belirteç biçiminde değil


class FakeGitHub:
    def __init__(self):
        self.releases = {}  # tag -> dict(prerelease, draft, assets{name: bytes})
        self.latest = None
        self.api_requests = []
        self.storage_requests = []
        self.redirect_override = None
        self.api = self._server(self._api_handler())
        self.storage = self._server(self._storage_handler())

    def _server(self, handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    @property
    def api_url(self):
        return f"http://127.0.0.1:{self.api.server_port}"

    def close(self):
        for srv in (self.api, self.storage):
            srv.shutdown()
            srv.server_close()

    def add_release(self, tag, files=None, *, sha=None, prerelease=False, draft=False, assets=None, latest=True):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, content in (files or SITE_FILES).items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        archive = buf.getvalue()
        real = hashlib.sha256(archive).hexdigest()
        all_assets = {"site.tar.gz": archive, "site.tar.gz.sha256": f"{sha or real}  site.tar.gz\n".encode()}
        if assets is not None:
            all_assets = {k: v for k, v in all_assets.items() if k in assets}
        self.releases[tag] = {"prerelease": prerelease, "draft": draft, "assets": all_assets}
        if latest:
            self.latest = tag
        return real

    def _asset_list(self, tag):
        names = sorted(self.releases[tag]["assets"])
        return [
            {"name": n, "url": f"{self.api_url}/repos/o/r/releases/assets/{tag}/{n}"}
            for n in names
        ]

    def _api_handler(self):
        gh = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                gh.api_requests.append((self.path, dict(self.headers)))
                parts = self.path.split("/")
                if self.path == "/repos/o/r/releases/latest" and gh.latest:
                    return self._release(gh.latest)
                if self.path.startswith("/repos/o/r/releases/tags/"):
                    tag = parts[-1]
                    if tag in gh.releases:
                        return self._release(tag)
                if self.path.startswith("/repos/o/r/releases/assets/"):
                    tag, name = parts[-2], parts[-1]
                    if tag in gh.releases and name in gh.releases[tag]["assets"]:
                        location = gh.redirect_override or f"http://localhost:{gh.storage.server_port}/blob/{tag}/{name}?sig=x"
                        self.send_response(302)
                        self.send_header("Location", location)
                        self.end_headers()
                        return
                self.send_response(404)
                self.end_headers()

            def _release(self, tag):
                rel = gh.releases[tag]
                body = json.dumps({"tag_name": tag, "prerelease": rel["prerelease"], "draft": rel["draft"],
                                   "assets": gh._asset_list(tag)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler

    def _storage_handler(self):
        gh = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                gh.storage_requests.append((self.path, dict(self.headers)))
                _, _, tag, name = self.path.split("?")[0].split("/")
                body = gh.releases[tag]["assets"][name]
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler


class FetchTests(TempCase):
    def setUp(self):
        super().setUp()
        self.gh = FakeGitHub()
        self.addCleanup(self.gh.close)
        token = self.base / "token"
        token.write_text(TOKEN + "\n")
        os.chmod(token, 0o600)
        self.site_file = write_site(self.base, SOURCE="github-release", GITHUB_REPO="o/r", GITHUB_TOKEN_FILE=str(token))
        self.platform, self.site = self.load(self.site_file)
        self.make_site_root(self.platform, self.site)
        self.paths = release.site_paths(self.site, self.platform)

    def fetch(self, **kw):
        return fetch.fetch_release(self.site, self.platform, api_base=self.gh.api_url, **kw)

    def downloads(self, name):
        return [p for p, _ in self.gh.storage_requests if f"/{name}?" in p]

    def test_latest_is_installed_and_token_never_leaves_api_host(self):
        sha = self.gh.add_release("v1.0.0")
        result = self.fetch()
        self.assertEqual((result["status"], result["tag"], result["sha256"]), ("activated", "v1.0.0", sha))
        self.assertIn("v1.0.0", result["id"])
        self.assertEqual((self.paths.current / "index.html").read_bytes(), SITE_FILES["index.html"])
        self.assertTrue(all(h.get("Authorization") == f"Bearer {TOKEN}" for _, h in self.gh.api_requests))
        self.assertTrue(self.gh.storage_requests)
        for _, headers in self.gh.storage_requests:
            self.assertNotIn("Authorization", headers)
        self.assertEqual([p.name for p in self.paths.state.glob(".download-*")], [])

    def test_unchanged_release_is_not_downloaded_again(self):
        self.gh.add_release("v1.0.0")
        self.fetch()
        before = len(self.downloads("site.tar.gz"))
        result = self.fetch()
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(len(self.downloads("site.tar.gz")), before)

    def test_new_release_and_explicit_older_tag(self):
        self.gh.add_release("v1", {**SITE_FILES, "index.html": b"1"})
        first = self.fetch()
        self.gh.add_release("v2", {**SITE_FILES, "index.html": b"2"})
        second = self.fetch()
        self.assertEqual(second["previous"], first["id"])
        self.assertEqual((self.paths.current / "index.html").read_bytes(), b"2")
        # Etiketle elle yayın: v1 içeriği diskte duruyor; yeniden açılmaz, ona geçilir.
        third = self.fetch(tag="v1")
        self.assertEqual((third["status"], third["id"], third.get("reused")), ("activated", first["id"], True))
        self.assertEqual((self.paths.current / "index.html").read_bytes(), b"1")

    def test_prerelease_and_draft(self):
        self.gh.add_release("v2-rc", prerelease=True)
        with self.assertRaisesRegex(fetch.FetchError, "prerelease"):
            self.fetch()
        self.assertEqual(self.fetch(tag="v2-rc")["status"], "activated")  # elle seçilirse olur
        self.gh.add_release("v3", draft=True)
        with self.assertRaisesRegex(fetch.FetchError, "draft"):
            self.fetch()

    def test_missing_checksum_asset(self):
        self.gh.add_release("v1", assets={"site.tar.gz"})
        with self.assertRaisesRegex(fetch.FetchError, "site.tar.gz.sha256"):
            self.fetch()
        self.assertFalse(self.paths.current.exists())

    def test_checksum_mismatch_installs_nothing(self):
        self.gh.add_release("v1", sha="0" * 64)
        with self.assertRaisesRegex(release.ReleaseError, "sha256 uyuşmuyor"):
            self.fetch()
        self.assertFalse(self.paths.current.exists())
        self.assertEqual(list(self.paths.releases.iterdir()), [])
        self.assertEqual([p.name for p in self.paths.state.glob(".download-*")], [])

    def test_size_limit(self):
        self.site = self.site.__class__(**{**self.site.__dict__, "max_archive_mb": 1})
        self.gh.add_release("v1", {"index.html": b"x", "big.bin": os.urandom(1024 * 1024 + 100)})
        with self.assertRaisesRegex(fetch.FetchError, "boyut sınırını"):
            self.fetch()
        self.assertFalse(self.paths.current.exists())

    def test_insecure_urls_are_refused(self):
        with self.assertRaisesRegex(fetch.FetchError, "https"):
            fetch.fetch_release(self.site, self.platform, api_base="http://api.example.com")
        self.gh.add_release("v1")
        self.gh.redirect_override = "http://storage.example.com/blob"  # https değil, yerel değil
        with self.assertRaisesRegex(fetch.FetchError, "https"):
            self.fetch()

    def test_manual_site_cannot_fetch(self):
        platform, site = self.load(write_site(self.base))
        with self.assertRaisesRegex(fetch.FetchError, "SOURCE=github-release"):
            fetch.fetch_release(site, platform, api_base=self.gh.api_url)

    def test_bad_token_file(self):
        (self.base / "token").write_text("two words\n")
        with self.assertRaisesRegex(fetch.FetchError, "belirteç dosyası geçersiz"):
            self.fetch()

    def test_cli_errors_never_print_the_token(self):
        env = {**os.environ, "PLATFORM_GITHUB_API": self.gh.api_url, "PLATFORM_CONFIG_DIR": str(self.base / "x")}
        args = [str(CLI), "--platform", str(self.platform_file), "--site", str(self.site_file), "fetch", "example.com.tr"]
        proc = subprocess.run(args, capture_output=True, text=True, env=env)  # Release yok -> 404
        self.assertEqual(proc.returncode, 1)
        self.assertIn("HTTP 404", proc.stderr)
        self.assertNotIn(TOKEN, proc.stdout + proc.stderr)
        self.gh.add_release("v1")
        proc = subprocess.run(args, capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "activated")
        self.assertNotIn(TOKEN, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
