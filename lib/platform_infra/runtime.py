"""Node çalışma ortamının sunucuya kurulması (PLAT-16): resmi ikili, imza ve sha256 doğrulamalı,
sürüm başına dizin, atomik geçiş ve geri alma.

Düzen (``root`` varsayılan ``/opt``):

    <root>/node/v26.15.0/         açılmış resmi dağıtım (root:root, başkaları yazamaz)
    <root>/node-26 -> node/v26.15.0   kullanılan sürüm (Node sitelerinin NODE_BIN'i: <root>/node-26/bin/node)
    <root>/node/.state-26.json    geçiş geçmişi (geri alma için)

Kurallar:
* Yalnız nodejs.org'un resmi ``node-vX.Y.Z-linux-<arch>.tar.xz`` dosyası kabul edilir.
* ``SHASUMS256.txt``'nin GPG imzası verilen anahtarlıkla (Node.js yayın anahtarları,
  ``nodejs/release-keys``) ``gpgv`` ile doğrulanır; arşivin sha256'sı bu dosyayla karşılaştırılır.
* Sunucuda derleme yapılmaz; PATH, ``/usr/bin`` ve servisler değişmez; ağ kullanılmaz.
* Varsayılan **yalnız plan**dır; ``apply=True`` root gerektirir.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import platform as _platform
import re
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

_TARBALL_RE = re.compile(r"^node-(v(\d+)\.(\d+)\.(\d+))-linux-(x64|arm64)\.tar\.xz$")
_VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+$")
_ARCH = {"x86_64": "x64", "aarch64": "arm64"}


class RuntimeError_(Exception):
    pass


@dataclass
class Plan:
    apply: bool
    steps: list[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        self.steps.append(text)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_root(apply: bool) -> None:
    if apply and os.geteuid() != 0 and not os.environ.get("PLATFORM_TEST_ALLOW_NONROOT"):
        raise RuntimeError_("--apply root gerektirir (sudo)")


def parse_tarball_name(name: str) -> tuple[str, int, str]:
    m = _TARBALL_RE.match(name)
    if not m:
        raise RuntimeError_(f"resmi Node dağıtım adı bekleniyordu (node-vX.Y.Z-linux-x64.tar.xz): '{name}'")
    return m.group(1), int(m.group(2)), m.group(5)


def verify_signature(shasums: Path, signature: Path, keyring: Path) -> str:
    """``gpgv`` ile imza doğrulaması; imzalayan anahtarın parmak izini döndürür."""
    gpgv = shutil.which("gpgv")
    if gpgv is None:
        raise RuntimeError_("gpgv bulunamadı (gnupg)")
    proc = subprocess.run(
        [gpgv, "--status-fd", "1", "--keyring", str(keyring.resolve()), str(signature), str(shasums)],
        capture_output=True, text=True,
    )
    valid = [ln.split()[2] for ln in proc.stdout.splitlines() if ln.startswith("[GNUPG:] VALIDSIG")]
    if proc.returncode != 0 or not valid:
        detail = (proc.stderr.strip().splitlines() or ["?"])[-1]
        raise RuntimeError_(f"SHASUMS256.txt imzası doğrulanamadı: {detail}")
    return valid[0]


def expected_sha256(shasums: Path, name: str) -> str:
    for line in shasums.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == name and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0]
    raise RuntimeError_(f"SHASUMS256.txt içinde {name} yok")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _link(root: Path, major: int) -> Path:
    return root / f"node-{major}"


def _state_file(root: Path, major: int) -> Path:
    return root / "node" / f".state-{major}.json"


def _read_state(root: Path, major: int) -> dict:
    try:
        return json.loads(_state_file(root, major).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"history": []}


def _write_state(root: Path, major: int, state: dict) -> None:
    path = _state_file(root, major)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def live_version(root: Path, major: int) -> str | None:
    try:
        target = os.readlink(_link(root, major))
    except FileNotFoundError:
        return None
    name = Path(target).name
    if Path(target).parent != Path("node") or not _VERSION_RE.match(name):
        raise RuntimeError_(f"{_link(root, major)} beklenmeyen hedefi gösteriyor: {target}")
    return name


def missing_libraries(binary: Path) -> list[str]:
    """``ldd`` çıktısında bulunamayan paylaşımlı kitaplıklar (ör. resmi Node 26 için libatomic.so.1)."""
    ldd = shutil.which("ldd")
    if ldd is None:
        return []
    proc = subprocess.run([ldd, str(binary)], capture_output=True, text=True)
    return [ln.split("=>")[0].strip() for ln in proc.stdout.splitlines() if "not found" in ln]


def node_version(binary: Path) -> str:
    try:
        proc = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError_(f"{binary} çalıştırılamadı: {exc}") from None
    if proc.returncode == 0:
        return proc.stdout.strip()
    first = (proc.stderr.strip().splitlines() or [""])[0][:200]
    return f"hata({proc.returncode}: {first})"


def _switch(root: Path, major: int, version: str | None) -> None:
    link = _link(root, major)
    if version is None:
        link.unlink(missing_ok=True)
        return
    tmp = root / f".node-{major}.{os.getpid()}.tmp"
    tmp.unlink(missing_ok=True)
    os.symlink(Path("node") / version, tmp)
    os.replace(tmp, link)  # rename(2): atomik


def _check_live(root: Path, major: int, version: str) -> None:
    got = node_version(_link(root, major) / "bin" / "node")
    if got != version:
        raise RuntimeError_(f"{_link(root, major)}/bin/node --version: {got} (beklenen {version})")


def _safe_extract(archive: Path, dest: Path, top: str) -> None:
    with tarfile.open(archive, mode="r:xz") as tar:
        members = []
        for m in tar.getmembers():
            parts = Path(m.name).parts
            if not parts or parts[0] != top or m.name.startswith("/") or ".." in parts:
                raise RuntimeError_(f"arşivde beklenmeyen yol: '{m.name}'")
            if not (m.isfile() or m.isdir() or m.issym()):
                raise RuntimeError_(f"arşivde desteklenmeyen dosya türü: '{m.name}'")
            members.append(m)
        # Resmi dağıtımda npm/npx/corepack için göreli sembolik bağlantılar vardır; 'data' süzgeci
        # arşiv dışını gösteren bağlantıları ve tehlikeli izinleri reddeder.
        tar.extractall(dest, members=members, filter="data")


def install(
    archive: Path,
    *,
    shasums: Path,
    signature: Path,
    keyring: Path,
    root: Path = Path("/opt"),
    apply: bool = False,
) -> Plan:
    plan = Plan(apply)
    _require_root(apply)
    version, major, arch = parse_tarball_name(archive.name)
    host_arch = _ARCH.get(_platform.machine())
    if arch != host_arch:
        raise RuntimeError_(f"mimari uyuşmuyor: arşiv {arch}, sunucu {host_arch}")
    fpr = verify_signature(shasums, signature, keyring)
    plan.note(f"✓ SHASUMS256.txt imzası geçerli (anahtar {fpr})")
    want = expected_sha256(shasums, archive.name)
    got = sha256_file(archive)
    if not hmac.compare_digest(want, got):
        raise RuntimeError_(f"sha256 uyuşmuyor: {archive.name}")
    plan.note(f"✓ sha256 {got}")

    node_dir = root / "node"
    target = node_dir / version
    previous = live_version(root, major)
    plan.note(f"  şu an: {_link(root, major)} -> {previous or 'yok'}")
    if previous == version:
        plan.note(f"= {version} zaten kullanımda; değişiklik yok")
        return plan

    if target.exists():
        plan.note(f"= {target} zaten açılmış (yeniden kullanılır)")
    else:
        plan.note(f"+ {target} (root:root, başkaları yazamaz)")
        if apply:
            node_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
            tmp = Path(tempfile.mkdtemp(prefix=f".tmp-{version}-", dir=node_dir))
            try:
                top = archive.name[: -len(".tar.xz")]
                _safe_extract(archive, tmp, top)
                extracted = tmp / top
                for dirpath, dirnames, filenames in os.walk(extracted):
                    for name in [*dirnames, *filenames]:
                        p = os.path.join(dirpath, name)
                        if os.geteuid() == 0:
                            os.lchown(p, 0, 0)
                        if not os.path.islink(p):
                            os.chmod(p, os.stat(p).st_mode & 0o755)
                os.chmod(extracted, 0o755)
                if os.geteuid() == 0:
                    os.chown(extracted, 0, 0)
                missing = missing_libraries(extracted / "bin" / "node")
                if missing:
                    raise RuntimeError_(
                        "eksik sistem kitaplığı: " + ", ".join(missing)
                        + " (Ubuntu: libatomic.so.1 için 'apt-get install libatomic1'); hiçbir şey değişmedi"
                    )
                got_version = node_version(extracted / "bin" / "node")
                if got_version != version:
                    raise RuntimeError_(f"açılan ikili {got_version} diyor (beklenen {version})")
                os.rename(extracted, target)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    plan.note(f"~ {_link(root, major)} -> node/{version} (atomik)")
    if apply:
        _switch(root, major, version)
        try:
            _check_live(root, major, version)
        except RuntimeError_:
            _switch(root, major, previous)
            raise
        state = _read_state(root, major)
        state["history"].append({"at": _now(), "event": "install", "version": version, "previous": previous, "sha256": got})
        _write_state(root, major, state)
        plan.note(f"✓ {_link(root, major)}/bin/node --version = {version}")
    plan.note("  PATH, /usr/bin ve servisler değişmez; geri almak: platform-node rollback --major " + str(major))
    return plan


def rollback(major: int, *, root: Path = Path("/opt"), apply: bool = False) -> Plan:
    """Bağlantıyı bir önceki kuruluma döndürür; ilk kurulumdaysa bağlantı kaldırılır (dizinler kalır)."""
    plan = Plan(apply)
    _require_root(apply)
    live = live_version(root, major)
    if live is None:
        raise RuntimeError_(f"{_link(root, major)} yok; geri alınacak kurulum yok")
    state = _read_state(root, major)
    entries = [e for e in state["history"] if e.get("version") == live and e.get("event") == "install"]
    previous = entries[-1].get("previous") if entries else None
    if previous is not None and not (root / "node" / previous).is_dir():
        raise RuntimeError_(f"önceki sürümün dizini yok: {root / 'node' / previous}")
    plan.note(f"~ {_link(root, major)}: {live} -> {previous or '(kaldırılır)'}")
    if apply:
        _switch(root, major, previous)
        if previous is not None:
            _check_live(root, major, previous)
        state["history"].append({"at": _now(), "event": "rollback", "version": previous, "previous": live})
        _write_state(root, major, state)
    plan.note(f"  {root / 'node' / live} yerinde kalır (silmek: platform-node remove {live})")
    return plan


def remove(version: str, *, root: Path = Path("/opt"), apply: bool = False) -> Plan:
    plan = Plan(apply)
    _require_root(apply)
    if not _VERSION_RE.match(version):
        raise RuntimeError_(f"geçersiz sürüm: '{version}'")
    major = int(version[1:].split(".")[0])
    if live_version(root, major) == version:
        raise RuntimeError_(f"{version} kullanımda ({_link(root, major)}); önce rollback")
    target = root / "node" / version
    if not target.is_dir():
        plan.note(f"= {target} yok")
        return plan
    plan.note(f"- {target}")
    if apply:
        shutil.rmtree(target)
    return plan


def status(root: Path = Path("/opt")) -> list[str]:
    lines = []
    node_dir = root / "node"
    installed = sorted(p.name for p in node_dir.iterdir() if p.is_dir() and _VERSION_RE.match(p.name)) if node_dir.is_dir() else []
    majors = sorted({int(v[1:].split(".")[0]) for v in installed})
    for major in majors:
        live = live_version(root, major)
        ver = node_version(_link(root, major) / "bin" / "node") if live else "-"
        lines.append(f"{_link(root, major)} -> {live or 'yok'}  (çalışan: {ver})")
    lines.append("kurulu: " + (", ".join(installed) or "yok"))
    return lines
