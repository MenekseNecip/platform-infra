"""platform-node (PLAT-16) testleri: Node çalışma ortamının imza/sha256 doğrulamalı kurulumu,
atomik geçiş, geri alma ve silme. Gerçek Node yerine sahte bir dağıtım arşivi ve geçici bir GPG
anahtarıyla imzalanmış SHASUMS256.txt kullanılır; root, ağ ve /opt gerekmez."""

import hashlib
import io
import json
import os
import platform as _platform
import shutil
import stat
import subprocess
import tarfile
import unittest
from pathlib import Path

from helpers import REPO, TempCase

from platform_infra import runtime

GPG = shutil.which("gpg")
GPGV = shutil.which("gpgv")
ARCH = {"x86_64": "x64", "aarch64": "arm64"}.get(_platform.machine(), "x64")
CLI = REPO / "bin" / "platform-node"


def fake_dist(path: Path, version: str, *, reports: str | None = None, extra=None) -> None:
    top = f"node-{version}-linux-{ARCH}"
    with tarfile.open(path, "w:xz") as tar:
        def add(name, data=b"", mode=0o755, kind=tarfile.REGTYPE, link=""):
            info = tarfile.TarInfo(f"{top}/{name}" if name else top)
            info.type, info.mode, info.linkname = kind, mode, link
            info.size = len(data) if kind == tarfile.REGTYPE else 0
            tar.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)
        add("", kind=tarfile.DIRTYPE)
        add("bin", kind=tarfile.DIRTYPE)
        add("bin/node", f"#!/bin/sh\necho {reports or version}\n".encode())
        add("lib", kind=tarfile.DIRTYPE)
        add("lib/npm-cli.js", b"//", mode=0o664)
        add("bin/npm", kind=tarfile.SYMTYPE, link="../lib/npm-cli.js")
        if extra:
            extra(tar, top)


@unittest.skipUnless(GPG and GPGV, "gpg/gpgv yok")
class RuntimeTests(TempCase):
    def setUp(self):
        super().setUp()
        self.gnupg = self.base / "gnupg"
        self.gnupg.mkdir(mode=0o700)
        self.env = {**os.environ, "GNUPGHOME": str(self.gnupg)}
        subprocess.run([GPG, "--batch", "--passphrase", "", "--quick-gen-key", "test-release <t@example.invalid>",
                        "ed25519", "sign", "1d"], env=self.env, check=True, capture_output=True)
        self.keyring = self.base / "release-keys.gpg"
        self.keyring.write_bytes(subprocess.run([GPG, "--export"], env=self.env, check=True, capture_output=True).stdout)
        self.root = self.base / "opt"
        self.root.mkdir()
        os.environ["PLATFORM_TEST_ALLOW_NONROOT"] = "1"
        self.addCleanup(os.environ.pop, "PLATFORM_TEST_ALLOW_NONROOT", None)

    def dist(self, version, **kw):
        d = self.base / "dist" / version
        d.mkdir(parents=True, exist_ok=True)
        archive = d / f"node-{version}-linux-{ARCH}.tar.xz"
        fake_dist(archive, version, **kw)
        sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        (d / "SHASUMS256.txt").write_text(f"{'0' * 64}  node-{version}.tar.gz\n{sha}  {archive.name}\n")
        subprocess.run([GPG, "--batch", "--yes", "--detach-sign", "-o", str(d / "SHASUMS256.txt.sig"), str(d / "SHASUMS256.txt")],
                       env=self.env, check=True, capture_output=True)
        return archive

    def install(self, archive, apply=True, **kw):
        d = archive.parent
        args = {"shasums": d / "SHASUMS256.txt", "signature": d / "SHASUMS256.txt.sig", "keyring": self.keyring}
        args.update(kw)
        return runtime.install(archive, root=self.root, apply=apply, **args)

    def link(self):
        return os.readlink(self.root / "node-26")

    def test_plan_changes_nothing(self):
        plan = self.install(self.dist("v26.15.0"), apply=False)
        self.assertFalse(plan.apply)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(any("imzası geçerli" in s for s in plan.steps))

    def test_install_switch_rollback_remove(self):
        self.install(self.dist("v26.15.0"))
        self.assertEqual(self.link(), "node/v26.15.0")
        node = self.root / "node-26" / "bin" / "node"
        self.assertEqual(subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip(), "v26.15.0")
        self.assertEqual(os.readlink(self.root / "node" / "v26.15.0" / "bin" / "npm"), "../lib/npm-cli.js")
        # Başkaları yazamaz (arşivdeki 0664 -> 0644).
        self.assertEqual(stat.S_IMODE(os.stat(self.root / "node" / "v26.15.0" / "lib" / "npm-cli.js").st_mode), 0o644)
        self.assertEqual(self.install(self.dist("v26.15.0")).steps[-1], "= v26.15.0 zaten kullanımda; değişiklik yok")

        self.install(self.dist("v26.16.0"))
        self.assertEqual(self.link(), "node/v26.16.0")
        with self.assertRaisesRegex(runtime.RuntimeError_, "kullanımda"):
            runtime.remove("v26.16.0", root=self.root, apply=True)

        runtime.rollback(26, root=self.root, apply=True)
        self.assertEqual(self.link(), "node/v26.15.0")
        runtime.remove("v26.16.0", root=self.root, apply=True)
        self.assertFalse((self.root / "node" / "v26.16.0").exists())
        # İlk kurulumdan geri alma: bağlantı kaldırılır, dizin kalır (sunucu Node'suz eski hâline döner).
        runtime.rollback(26, root=self.root, apply=True)
        self.assertFalse((self.root / "node-26").is_symlink())
        self.assertTrue((self.root / "node" / "v26.15.0").is_dir())
        history = json.loads((self.root / "node" / ".state-26.json").read_text())["history"]
        self.assertEqual([h["event"] for h in history], ["install", "install", "rollback", "rollback"])
        self.assertIn("kurulu: v26.15.0", runtime.status(self.root)[-1])

    def test_rejects_bad_signature_wrong_key_and_sha(self):
        archive = self.dist("v26.15.0")
        shas = archive.parent / "SHASUMS256.txt"
        shas.write_text(shas.read_text().replace("0" * 64, "1" * 64))
        with self.assertRaisesRegex(runtime.RuntimeError_, "imzası doğrulanamadı"):
            self.install(archive)
        archive = self.dist("v26.15.0")
        other = self.base / "empty.gpg"
        other.write_bytes(b"")
        with self.assertRaisesRegex(runtime.RuntimeError_, "imzası doğrulanamadı"):
            self.install(archive, keyring=other)
        archive = self.dist("v26.15.0")
        with open(archive, "ab") as fh:
            fh.write(b"x")
        with self.assertRaisesRegex(runtime.RuntimeError_, "sha256 uyuşmuyor"):
            self.install(archive)
        self.assertFalse((self.root / "node").exists())

    def test_rejects_unofficial_name_and_other_arch(self):
        archive = self.dist("v26.15.0")
        renamed = archive.with_name("node-latest.tar.xz")
        archive.rename(renamed)
        with self.assertRaisesRegex(runtime.RuntimeError_, "resmi Node dağıtım adı"):
            self.install(renamed)
        other = "arm64" if ARCH == "x64" else "x64"
        foreign = archive.with_name(f"node-v26.15.0-linux-{other}.tar.xz")
        renamed.rename(foreign)
        with self.assertRaisesRegex(runtime.RuntimeError_, "mimari uyuşmuyor"):
            self.install(foreign)

    def test_binary_reporting_other_version_is_not_activated(self):
        self.install(self.dist("v26.15.0"))
        with self.assertRaisesRegex(runtime.RuntimeError_, "v26.99.0 diyor"):
            self.install(self.dist("v26.16.0", reports="v26.99.0"))
        self.assertEqual(self.link(), "node/v26.15.0")
        self.assertEqual(sorted(p.name for p in (self.root / "node").iterdir() if not p.name.startswith(".state")), ["v26.15.0"])

    def test_rejects_path_escape_in_archive(self):
        def evil(tar, top):
            info = tarfile.TarInfo(f"{top}/../../escape")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        with self.assertRaisesRegex(runtime.RuntimeError_, "beklenmeyen yol"):
            self.install(self.dist("v26.15.0", extra=evil))
        self.assertFalse((self.base / "escape").exists())

    def test_apply_requires_root(self):
        os.environ.pop("PLATFORM_TEST_ALLOW_NONROOT")
        if os.geteuid() == 0:
            self.skipTest("root")
        with self.assertRaisesRegex(runtime.RuntimeError_, "root gerektirir"):
            self.install(self.dist("v26.15.0"))

    def test_cli_plan_and_status(self):
        archive = self.dist("v26.15.0")
        shutil.copy(self.keyring, archive.parent / "release-keys.kbx")
        proc = subprocess.run([str(CLI), "--root", str(self.root), "install", str(archive)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("PLAN (hiçbir şey değişmedi", proc.stdout)
        proc = subprocess.run([str(CLI), "--root", str(self.root), "status"], capture_output=True, text=True)
        self.assertIn("kurulu: yok", proc.stdout)


if __name__ == "__main__":
    unittest.main()
