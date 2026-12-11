import io
import json
import os
import stat
import subprocess
import tarfile
import time
import unittest

from helpers import CLI, SITE_FILES, TempCase, make_tar

from platform_infra import release


class ReleaseTests(TempCase):
    def setUp(self):
        super().setUp()
        self.platform, self.site = self.load()
        self.root = self.make_site_root(self.platform, self.site)
        self.paths = release.site_paths(self.site, self.platform)

    def archive(self, name="site.tar.gz", files=None, extra=None):
        path = self.base / name
        sha = make_tar(path, files or SITE_FILES, extra=extra)
        return path, sha

    def install(self, files=None, label=None, extra=None):
        path, sha = self.archive(files=files, extra=extra)
        return release.install_archive(self.site, self.platform, path, sha, label=label)

    def live_text(self, name="index.html"):
        return (self.paths.current / name).read_bytes()

    def test_install_activates_atomically_with_safe_permissions(self):
        result = self.install(label="v1.0.0")
        self.assertEqual(result["status"], "activated")
        self.assertIsNone(result["previous"])
        self.assertIn("v1.0.0", result["id"])
        self.assertEqual(os.readlink(self.paths.current), f"releases/{result['id']}")
        self.assertEqual(self.live_text(), SITE_FILES["index.html"])
        rel = self.paths.releases / result["id"]
        self.assertEqual(stat.S_IMODE(os.stat(rel).st_mode), 0o2750)
        self.assertEqual(stat.S_IMODE(os.stat(rel / "assets").st_mode), 0o2750)
        self.assertEqual(stat.S_IMODE(os.stat(rel / "index.html").st_mode), 0o640)
        meta = json.loads((self.paths.meta / f"{result['id']}.json").read_text())
        self.assertEqual(meta["sha256"], result["sha256"])
        history = self.paths.history.read_text().splitlines()
        self.assertEqual(json.loads(history[-1])["event"], "activate")
        # Durum ve gelen kutusu Nginx'e kapalı.
        self.assertEqual(stat.S_IMODE(os.stat(self.paths.state).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.paths.incoming).st_mode), 0o700)

    def test_same_content_is_not_reinstalled(self):
        first = self.install()
        again = self.install()
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(len(release.list_releases(self.paths)), 1)

    def test_sha_mismatch_changes_nothing(self):
        self.install()
        before = os.readlink(self.paths.current)
        path, _ = self.archive(files={"index.html": b"kotu"})
        with self.assertRaisesRegex(release.ReleaseError, "sha256 uyuşmuyor"):
            release.install_archive(self.site, self.platform, path, "0" * 64)
        self.assertEqual(os.readlink(self.paths.current), before)
        self.assertEqual(len(release.list_releases(self.paths)), 1)
        self.assertEqual([p.name for p in self.paths.releases.iterdir()], [before.split("/")[1]])

    def assertRejected(self, fragment, files=None, extra=None):
        path, sha = self.archive(files=files if files is not None else SITE_FILES, extra=extra)
        with self.assertRaisesRegex(release.ReleaseError, fragment):
            release.install_archive(self.site, self.platform, path, sha)
        self.assertFalse(self.paths.current.exists())
        leftovers = [p.name for p in self.paths.releases.iterdir()]
        self.assertEqual(leftovers, [], "yarım sürüm dizini kalmamalı")

    def test_unsafe_archives_are_rejected(self):
        def member(name, kind=tarfile.REGTYPE, linkname=""):
            def add(tar):
                info = tarfile.TarInfo(name)
                info.type = kind
                info.linkname = linkname
                tar.addfile(info, io.BytesIO(b"") if kind == tarfile.REGTYPE else None)
            return add

        self.assertRejected("güvenli olmayan yol", extra=member("../kacak.html"))
        self.assertRejected("güvenli olmayan yol", extra=member("/etc/kacak"))
        self.assertRejected("güvenli olmayan yol", extra=member("a/../../kacak"))
        self.assertRejected("bağlantı", extra=member("link", tarfile.SYMTYPE, "/etc/passwd"))
        self.assertRejected("bağlantı", extra=member("hard", tarfile.LNKTYPE, "index.html"))
        self.assertRejected("desteklenmeyen", extra=member("fifo", tarfile.FIFOTYPE))
        self.assertRejected("desteklenmeyen", extra=member("dev", tarfile.CHRTYPE))
        self.assertFalse((self.base / "kacak.html").exists())

    def test_required_file_and_nested_hint(self):
        self.assertRejected("index.html yok", files={"about.html": b"x"})
        self.assertRejected("'dist/' altında", files={"dist/index.html": b"x"})

    def test_limits(self):
        self.site = self.site.__class__(**{**self.site.__dict__, "max_files": 2})
        self.assertRejected("MAX_FILES", files={"index.html": b"x", "a": b"1", "b": b"2"})
        self.site = self.site.__class__(**{**self.site.__dict__, "max_files": 100, "max_archive_mb": 1})
        big = os.urandom(1024 * 1024 + 10)  # sıkışmaz: arşiv > 1 MB
        self.assertRejected("MAX_ARCHIVE_MB", files={"index.html": b"x", "big.bin": big})
        bomb = b"\0" * (5 * 1024 * 1024)  # sıkışır: arşiv küçük, açılmış hâli > 4 MB
        self.assertRejected("açılmış boyutu", files={"index.html": b"x", "bomb.bin": bomb})

    def test_corrupt_archive(self):
        path = self.base / "bozuk.tar.gz"
        path.write_bytes(b"not a tar")
        import hashlib
        with self.assertRaisesRegex(release.ReleaseError, "açılamadı"):
            release.install_archive(self.site, self.platform, path, hashlib.sha256(b"not a tar").hexdigest())

    def test_prune_keeps_n_and_never_the_live_release(self):
        ids = []
        for i in range(5):
            ids.append(self.install(files={**SITE_FILES, "index.html": f"v{i}".encode()}, label=f"v{i}")["id"])
            time.sleep(1.05)  # kurulum zamanı saniye çözünürlüklü
        names = [m["id"] for m in release.list_releases(self.paths)]
        self.assertEqual(names, ids[-3:])  # KEEP_RELEASES=3
        # Eski bir sürüme dönüldüğünde, yeni kurulumda yayındaki eski sürüm silinmez.
        release.rollback(self.site, self.platform, to=ids[2])
        new = self.install(files={**SITE_FILES, "index.html": b"v5"}, label="v5")
        names = [m["id"] for m in release.list_releases(self.paths)]
        self.assertIn(new["id"], names)
        self.assertEqual(len(names), 3)

    def test_rollback(self):
        a = self.install(files={**SITE_FILES, "index.html": b"A"}, label="a")["id"]
        time.sleep(1.05)
        b = self.install(files={**SITE_FILES, "index.html": b"B"}, label="b")["id"]
        self.assertEqual(self.live_text(), b"B")
        result = release.rollback(self.site, self.platform)
        self.assertEqual((result["status"], result["id"], result["previous"]), ("rolled_back", a, b))
        self.assertEqual(self.live_text(), b"A")
        with self.assertRaisesRegex(release.ReleaseError, "daha eski"):
            release.rollback(self.site, self.platform)
        self.assertEqual(release.rollback(self.site, self.platform, to=b)["id"], b)
        self.assertEqual(self.live_text(), b"B")
        with self.assertRaisesRegex(release.ReleaseError, "sürüm yok"):
            release.rollback(self.site, self.platform, to="20990101T000000Z-yok")
        with self.assertRaisesRegex(release.ReleaseError, "geçersiz"):
            release.rollback(self.site, self.platform, to="../../etc")

    def test_lock_blocks_concurrent_release(self):
        path, sha = self.archive()
        with release.site_lock(self.paths):
            with self.assertRaisesRegex(release.ReleaseError, "başka bir yayın"):
                release.install_archive(self.site, self.platform, path, sha)

    def test_missing_site_dir(self):
        self.root.rmdir()
        path, sha = self.archive()
        with self.assertRaisesRegex(release.ReleaseError, "platform-site add"):
            release.install_archive(self.site, self.platform, path, sha)

    def test_parse_sha256(self):
        hexval = "a" * 64
        self.assertEqual(release.parse_sha256(hexval), hexval)
        self.assertEqual(release.parse_sha256(f"{hexval.upper()}  site.tar.gz\n", "site.tar.gz"), hexval)
        self.assertEqual(release.parse_sha256(f"{hexval} *dist/site.tar.gz", "site.tar.gz"), hexval)
        for bad in ("abc", f"{hexval}  other.tar.gz", f"{hexval}\n{hexval}", f"{hexval} a b"):
            with self.subTest(bad=bad), self.assertRaises(release.ReleaseError):
                release.parse_sha256(bad, "site.tar.gz")


class IncomingTests(TempCase):
    def setUp(self):
        super().setUp()
        self.platform, self.site = self.load()
        self.make_site_root(self.platform, self.site)
        self.paths = release.site_paths(self.site, self.platform)
        self.paths.incoming.mkdir(mode=0o700)

    def drop(self, name, content, *, sha=None, age=0):
        path = self.paths.incoming / f"{name}.tar.gz"
        real = make_tar(path, {**SITE_FILES, "index.html": content})
        marker = path.with_name(path.name + ".sha256")
        marker.write_text(f"{sha or real}  {path.name}\n")
        t = time.time() - age
        os.utime(path, (t, t))
        os.utime(marker, (t, t))
        return path

    def test_empty(self):
        self.assertEqual(release.ingest_incoming(self.site, self.platform)["status"], "empty")

    def test_newest_complete_pair_wins_and_inbox_is_cleaned(self):
        self.drop("v1", b"1", age=20)
        self.drop("v2", b"2", age=10)
        (self.paths.incoming / ".v3.tar.gz.partial").write_bytes(b"yaziliyor")
        (self.paths.incoming / "v4.tar.gz").write_bytes(b"sha dosyasi yok, tamamlanmamis")
        result = release.ingest_incoming(self.site, self.platform)
        self.assertEqual(result["status"], "activated")
        self.assertIn("v2", result["id"])
        self.assertEqual(result["skipped_older"], ["v1.tar.gz"])
        self.assertEqual((self.paths.current / "index.html").read_bytes(), b"2")
        left = sorted(p.name for p in self.paths.incoming.iterdir())
        self.assertEqual(left, [".v3.tar.gz.partial", "v4.tar.gz"])

    def test_bad_upload_goes_to_failed(self):
        self.drop("kotu", b"x", sha="0" * 64)
        with self.assertRaisesRegex(release.ReleaseError, "gelen kutusu: sha256"):
            release.ingest_incoming(self.site, self.platform)
        failed = sorted(p.name for p in (self.paths.incoming / "failed").iterdir())
        self.assertEqual(failed, ["kotu.tar.gz", "kotu.tar.gz.sha256"])
        self.assertFalse(self.paths.current.exists())
        self.assertEqual(release.ingest_incoming(self.site, self.platform)["status"], "empty")

    def test_marker_without_archive_or_symlink_archive(self):
        (self.paths.incoming / "yok.tar.gz.sha256").write_text("a" * 64)
        with self.assertRaisesRegex(release.ReleaseError, "arşiv yok"):
            release.ingest_incoming(self.site, self.platform)
        target = self.base / "disarida.tar.gz"
        sha = make_tar(target, SITE_FILES)
        (self.paths.incoming / "link.tar.gz").symlink_to(target)
        (self.paths.incoming / "link.tar.gz.sha256").write_text(sha)
        with self.assertRaisesRegex(release.ReleaseError, "arşiv yok"):
            release.ingest_incoming(self.site, self.platform)


class CliReleaseTests(TempCase):
    def run_cli(self, *args):
        env = {**os.environ, "PLATFORM_CONFIG_DIR": str(self.base / "nope")}
        return subprocess.run([str(CLI), "--platform", str(self.platform_file), "--site", str(self.site_file), *args],
                              capture_output=True, text=True, env=env)

    def test_manual_install_list_rollback(self):
        from helpers import write_site
        self.site_file = write_site(self.base)
        self.platform, self.site = self.load(self.site_file)
        self.make_site_root(self.platform, self.site)
        a = self.base / "a.tar.gz"
        sha_a = make_tar(a, {**SITE_FILES, "index.html": b"A"})
        proc = self.run_cli("release", "install", "example.com.tr", str(a), "--sha256", sha_a, "--label", "v1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "activated")
        time.sleep(1.05)
        b = self.base / "b.tar.gz"
        sha_b = make_tar(b, {**SITE_FILES, "index.html": b"B"})
        (self.base / "b.tar.gz.sha256").write_text(f"{sha_b}  b.tar.gz\n")
        proc = self.run_cli("release", "install", "example.com.tr", str(b), "--sha256-file", str(self.base / "b.tar.gz.sha256"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        listing = self.run_cli("release", "list", "example.com.tr").stdout.splitlines()
        self.assertEqual(len(listing), 2)
        self.assertTrue(listing[1].startswith("*"))
        proc = self.run_cli("release", "rollback", "example.com.tr")
        self.assertEqual(json.loads(proc.stdout)["status"], "rolled_back")
        proc = self.run_cli("release", "install", "example.com.tr", str(b))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--sha256", proc.stderr)
        proc = self.run_cli("release", "list", "other.com.tr")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("'example.com.tr' sitesini tanımlıyor", proc.stderr)


if __name__ == "__main__":
    unittest.main()
