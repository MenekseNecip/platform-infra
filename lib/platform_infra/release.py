"""Site sürümleri: doğrula -> aç -> atomik geçiş -> (Node: yeniden başlat + sağlık) -> temizle -> geri al.

Bütün yayın yolları (elle yerel arşiv, elle GitHub Release, otomatik çekme, otomatik itme)
sonunda ``install_archive`` çağırır; doğrulama ve geçiş kuralları tek yerdedir.

Dizin düzeni (``<kök>/<alan>/``):

    current        -> releases/<sürüm>   (Nginx'in kökü; sembolik bağlantı, atomik değişir)
    releases/<id>/                       (açılmış sürümler; son KEEP_RELEASES tanesi tutulur)
    incoming/                            (itme ve elle kopyalama için gelen kutusu; Nginx göremez)
    state/                               (kilit, sürüm kayıtları, geçmiş; Nginx göremez)

Node sitesinde (TYPE=node) aynı düzen bileşen başına bir alt dizindedir:
``<alan>/app/`` (Node süreci; ``current`` yeniden başlatmada okunur) ve isteğe bağlı
``<alan>/static/`` (Nginx'in sunduğu dosyalar). ``app`` bileşeninde geçişten sonra servis
yeniden başlatılır ve sağlık denetimi yapılır; başarısızsa ``current`` önceki sürüme döner,
servis yeniden başlatılır ve yayın hata ile biter (otomatik geri dönüş).

Bu modül site kullanıcısı olarak çalışır; root gerektirmez ve root olarak çalışmayı reddeder
(CLI'da ``--allow-root`` ile açıkça izin verilmedikçe).
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import hashlib
import hmac
import json
import os
import re
import shutil
import tarfile
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from . import service
from .config import Platform, Site

_RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_READ_CHUNK = 1024 * 1024


class ReleaseError(Exception):
    pass


@dataclass(frozen=True)
class SitePaths:
    root: Path

    @property
    def current(self) -> Path:
        return self.root / "current"

    @property
    def releases(self) -> Path:
        return self.root / "releases"

    @property
    def incoming(self) -> Path:
        return self.root / "incoming"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def meta(self) -> Path:
        return self.state / "releases"

    @property
    def history(self) -> Path:
        return self.state / "history.jsonl"

    @property
    def lock(self) -> Path:
        return self.state / "lock"


def site_paths(site: Site, platform: Platform, component: str = "") -> SitePaths:
    """Bir sitenin (statik) ya da Node sitesindeki bir bileşenin (``app``/``static``) sürüm dizini."""
    root = platform.sites_root / site.domain
    if not site.is_node:
        if component:
            raise ReleaseError(f"{site.domain} statik bir site; bileşen (--component) verilmez")
        return SitePaths(root)
    if not component:
        raise ReleaseError(f"{site.domain} bir Node sitesi; bileşen gerekli: {', '.join(site.components)}")
    if component not in site.components:
        raise ReleaseError(f"{site.domain}: bilinmeyen bileşen '{component}' (geçerli: {', '.join(site.components)})")
    return SitePaths(root / component)


def required_file(site: Site, component: str = "") -> str:
    if component == "app":
        assert site.node is not None
        return site.node.entry
    return site.required_file


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_READ_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sha256(text: str, expected_name: str | None = None) -> str:
    """``sha256sum`` çıktısını ('<hex>  <ad>') ya da yalın hex'i kabul eder."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) != 1:
        raise ReleaseError("sha256 dosyası tek satır olmalı")
    parts = lines[0].split()
    value = parts[0].lower()
    if not _SHA_RE.match(value):
        raise ReleaseError("sha256 değeri 64 haneli onaltılık olmalı")
    if len(parts) > 2:
        raise ReleaseError("sha256 satırı beklenmeyen biçimde")
    if len(parts) == 2 and expected_name is not None:
        name = parts[1].lstrip("*")
        if Path(name).name != expected_name:
            raise ReleaseError(f"sha256 dosyası başka bir dosyayı tarif ediyor: '{name}'")
    return value


def validate_release_id(release_id: str) -> str:
    if not _RELEASE_ID_RE.match(release_id) or release_id.startswith((".", "-")):
        raise ReleaseError(f"geçersiz sürüm adı: '{release_id}'")
    return release_id


def sanitize_release_label(label: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip(".-")
    return clean[:50] or "release"


def refuse_root(allow_root: bool) -> None:
    if os.geteuid() == 0 and not allow_root:
        raise ReleaseError(
            "root olarak çalıştırılmaz: site kullanıcısıyla çalıştırın "
            "(sudo -u <SITE_USER> ...) ya da bilerek --allow-root verin"
        )


@contextmanager
def site_lock(paths: SitePaths) -> Iterator[None]:
    _check_layout(paths)
    with open(paths.lock, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseError("bu site için başka bir yayın işlemi sürüyor") from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _check_layout(paths: SitePaths) -> None:
    if not paths.root.is_dir():
        raise ReleaseError(f"site dizini yok: {paths.root} (önce 'platform-site add')")
    # Normalde 'platform-site add' bunları doğru sahip ve izinle açar; yoksa burada açılır.
    # Site kökü setgid olduğundan alt dizinler bu biti miras alır: izin açıkça yazılır.
    for sub, mode in ((paths.releases, 0o2750), (paths.incoming, 0o700), (paths.state, 0o700), (paths.meta, 0o700)):
        try:
            sub.mkdir()
        except FileExistsError:
            continue
        os.chmod(sub, mode)


def current_release(paths: SitePaths) -> str | None:
    try:
        target = os.readlink(paths.current)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ReleaseError(f"{paths.current} sembolik bağlantı değil ({exc.strerror})") from None
    target_path = Path(target)
    if target_path.parent != Path("releases"):
        raise ReleaseError(f"{paths.current} beklenmeyen hedefi gösteriyor: {target}")
    return target_path.name


def _read_meta(paths: SitePaths, release_id: str) -> dict:
    try:
        return json.loads((paths.meta / f"{release_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"id": release_id}


def list_releases(paths: SitePaths) -> list[dict]:
    """Kurulum zamanına göre eskiden yeniye sürümler (yalnız diskte duranlar)."""
    if not paths.releases.is_dir():
        return []
    items = []
    for entry in paths.releases.iterdir():
        if entry.is_dir() and not entry.is_symlink() and _RELEASE_ID_RE.match(entry.name):
            meta = _read_meta(paths, entry.name)
            meta.setdefault("installed_at", "")
            items.append(meta)
    items.sort(key=lambda m: (m.get("installed_at", ""), m["id"]))
    return items


def _append_history(paths: SitePaths, event: dict) -> None:
    with open(paths.history, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")


def _switch_current(paths: SitePaths, release_id: str) -> None:
    target = Path("releases") / release_id
    if not (paths.root / target).is_dir():
        raise ReleaseError(f"sürüm yok: {release_id}")
    tmp_link = paths.root / f".current-{os.getpid()}"
    try:
        tmp_link.unlink()
    except FileNotFoundError:
        pass
    os.symlink(target, tmp_link)
    os.replace(tmp_link, paths.current)  # rename(2): atomik; Nginx hiçbir an boş kök görmez


class _Limits:
    def __init__(self, max_bytes: int, max_files: int) -> None:
        self.max_bytes = max_bytes
        self.max_files = max_files
        self.bytes = 0
        self.files = 0


def _safe_members(tar: tarfile.TarFile, limits: _Limits) -> Iterator[tarfile.TarInfo]:
    for member in tar:
        name = member.name
        if name in (".", "./"):
            continue
        parts = Path(name).parts
        if name.startswith("/") or ".." in parts or "\\" in name or "\x00" in name:
            raise ReleaseError(f"arşivde güvenli olmayan yol: '{name}'")
        if member.issym() or member.islnk():
            raise ReleaseError(f"arşivde bağlantı (link) kabul edilmez: '{name}'")
        if not (member.isfile() or member.isdir()):
            raise ReleaseError(f"arşivde desteklenmeyen dosya türü: '{name}'")
        if member.isfile():
            limits.files += 1
            limits.bytes += member.size
            if limits.files > limits.max_files:
                raise ReleaseError(f"arşivde {limits.max_files} dosyadan fazlası var (MAX_FILES)")
            if limits.bytes > limits.max_bytes:
                raise ReleaseError("arşivin açılmış boyutu sınırı aşıyor (MAX_ARCHIVE_MB x 4)")
        yield member


def _extract(archive: Path, dest: Path, site: Site) -> None:
    limits = _Limits(max_bytes=site.max_archive_mb * 4 * 1024 * 1024, max_files=site.max_files)
    try:
        with tarfile.open(archive, mode="r:*") as tar:
            # Ek koruma: Python'un 'data' süzgeci de yolları ve izinleri temizler.
            tar.extractall(dest, members=_safe_members(tar, limits), filter="data")
    except tarfile.TarError as exc:
        raise ReleaseError(f"arşiv açılamadı: {exc}") from None
    # İzinleri sabitle: dizinler 2750, dosyalar 0640; grup üst dizinden (setgid) gelir.
    for dirpath, dirnames, filenames in os.walk(dest):
        os.chmod(dirpath, 0o2750)
        for name in filenames:
            os.chmod(os.path.join(dirpath, name), 0o640)


def install_archive(
    site: Site,
    platform: Platform,
    archive: Path,
    expected_sha256: str,
    *,
    label: str | None = None,
    source: str = "manual",
    component: str = "",
) -> dict:
    """Arşivi doğrular, yeni sürüm olarak açar ve ``current``'ı ona çevirir.

    Aynı içerik (aynı sha256) zaten yayındaysa hiçbir şey yapmaz. Node uygulamasında
    (``component="app"``) yeni sürüm sağlıklı açılmazsa önceki sürüme dönülür ve
    ``ReleaseError`` yükseltilir.
    """
    paths = site_paths(site, platform, component)
    needed = required_file(site, component)
    _check_layout(paths)
    expected = parse_sha256(expected_sha256)
    archive = Path(archive)
    if not archive.is_file():
        raise ReleaseError(f"arşiv bulunamadı: {archive}")
    if archive.stat().st_size > site.max_archive_mb * 1024 * 1024:
        raise ReleaseError(f"arşiv {site.max_archive_mb} MB sınırını aşıyor (MAX_ARCHIVE_MB)")

    with site_lock(paths):
        actual = sha256_file(archive)
        if not hmac.compare_digest(actual, expected):
            raise ReleaseError("sha256 uyuşmuyor: arşiv bozuk ya da değiştirilmiş; yayın yapılmadı")

        live = current_release(paths)
        if live is not None and _read_meta(paths, live).get("sha256") == actual:
            return {"status": "unchanged", "id": live, "sha256": actual}
        # Aynı içerik diskte (tutulan eski sürümlerden biri) duruyorsa yeniden açılmaz; ona geçilir.
        for meta in reversed(list_releases(paths)):
            if meta.get("sha256") == actual:
                _switch_current(paths, meta["id"])
                _append_history(paths, {"event": "activate", "at": _now(), "id": meta["id"], "previous": live, "source": source, "reused": True})
                health = _activate(site, platform, paths, component, meta["id"], live, source)
                result = {"status": "activated", "id": meta["id"], "sha256": actual, "previous": live, "pruned": [], "reused": True}
                return _with_health(result, health)

        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base = f"{stamp}-{sanitize_release_label(label)}" if label else stamp
        release_id = validate_release_id(f"{base}-{actual[:12]}")
        final = paths.releases / release_id
        if final.exists():
            raise ReleaseError(f"sürüm dizini zaten var: {release_id}")

        tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=paths.releases))
        try:
            _extract(archive, tmp, site)
            required = tmp / needed
            if not required.is_file():
                hint = ""
                entries = [e for e in tmp.iterdir()]
                if len(entries) == 1 and entries[0].is_dir() and (entries[0] / needed).is_file():
                    hint = f" (dosyalar '{entries[0].name}/' altında; arşiv kökünde olmalı)"
                raise ReleaseError(f"arşiv kökünde {needed} yok{hint}")
            os.chmod(tmp, 0o2750)
            os.rename(tmp, final)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

        meta = {
            "id": release_id,
            "sha256": actual,
            "installed_at": _now(),
            "source": source,
            "label": label or "",
            "archive_bytes": archive.stat().st_size,
        }
        if component:
            meta["component"] = component
        (paths.meta / f"{release_id}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _switch_current(paths, release_id)
        _append_history(paths, {"event": "activate", "at": meta["installed_at"], "id": release_id, "previous": live, "source": source})
        health = _activate(site, platform, paths, component, release_id, live, source)
        removed = _prune(paths, site.keep_releases)
        return _with_health({"status": "activated", "id": release_id, "sha256": actual, "previous": live, "pruned": removed}, health)


def _with_health(result: dict, health: service.Health | None) -> dict:
    if health is not None:
        result["health"] = health.detail
    return result


def _write_meta(paths: SitePaths, release_id: str, **changes) -> None:
    meta = _read_meta(paths, release_id)
    meta.update(changes)
    for key in [k for k, v in changes.items() if v is None]:
        meta.pop(key, None)
    (paths.meta / f"{release_id}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _restart_and_check(site: Site, platform: Platform) -> service.Health:
    try:
        service.restart(site, platform)
        return service.wait_healthy(site, platform)
    except service.ServiceError as exc:
        return service.Health(False, str(exc))


def _activate(
    site: Site, platform: Platform, paths: SitePaths, component: str, release_id: str, previous: str | None, source: str
) -> service.Health | None:
    """``current`` yeni sürümü gösterdikten sonra: Node uygulamasını yeniden başlat ve sağlığını denetle.

    Sağlıksızsa: sürüm "failed" işaretlenir, ``current`` önceki sürüme döner (ilk yayında
    kaldırılır ve servis durdurulur), servis yeniden başlatılır ve ``ReleaseError`` yükseltilir.
    Statik dosyalarda (statik site ya da ``static`` bileşeni) yapılacak bir şey yoktur.
    """
    if component != "app":
        return None
    health = _restart_and_check(site, platform)
    if health.ok:
        _write_meta(paths, release_id, failed=None, failure=None)
        return health

    _write_meta(paths, release_id, failed=True, failure=health.detail)
    event = {"event": "auto_rollback", "at": _now(), "failed": release_id, "reason": health.detail, "source": source}
    if previous is not None and previous != release_id and (paths.releases / previous).is_dir():
        _switch_current(paths, previous)
        back = _restart_and_check(site, platform)
        event.update({"id": previous, "previous_healthy": back.ok})
        _append_history(paths, event)
        state = "sağlıklı" if back.ok else f"SAĞLIKSIZ: {back.detail}"
        raise ReleaseError(
            f"yeni sürüm {release_id} sağlıklı açılmadı ({health.detail}); "
            f"önceki sürüme ({previous}) geri dönüldü, servis {state}"
        )
    paths.current.unlink(missing_ok=True)
    service.stop(site, platform)
    event["id"] = None
    _append_history(paths, event)
    raise ReleaseError(
        f"ilk sürüm {release_id} sağlıklı açılmadı ({health.detail}); yayında sürüm yok, servis durduruldu"
    )


def _prune(paths: SitePaths, keep: int) -> list[str]:
    live = current_release(paths)
    releases = list_releases(paths)
    removed = []
    excess = len(releases) - keep
    for meta in releases:
        if excess <= 0:
            break
        if meta["id"] == live:
            continue
        shutil.rmtree(paths.releases / meta["id"])
        try:
            (paths.meta / f"{meta['id']}.json").unlink()
        except FileNotFoundError:
            pass
        removed.append(meta["id"])
        excess -= 1
    return removed


def rollback(site: Site, platform: Platform, to: str | None = None, component: str = "") -> dict:
    """``to`` verilmezse yayındakinden bir önceki (kurulum zamanına göre) sürüme döner.

    Başarısız işaretli sürümler kendiliğinden seçilmez (``--to`` ile açıkça seçilebilir).
    Node uygulamasında geri dönülen sürüm de sağlık denetiminden geçer; geçmezse yayındaki
    sürüme dönülür ve hata verilir.
    """
    paths = site_paths(site, platform, component)
    _check_layout(paths)
    with site_lock(paths):
        live = current_release(paths)
        releases = list_releases(paths)
        ids = [m["id"] for m in releases if not m.get("failed") or m["id"] == live]
        if to is None:
            if live not in ids or ids.index(live) == 0:
                raise ReleaseError("geri dönülecek daha eski bir sürüm yok")
            target = ids[ids.index(live) - 1]
        else:
            target = validate_release_id(to)
            if target not in [m["id"] for m in releases]:
                raise ReleaseError(f"sürüm yok: {target}")
        if target == live:
            return {"status": "unchanged", "id": live}
        _switch_current(paths, target)
        _append_history(paths, {"event": "rollback", "at": _now(), "id": target, "previous": live})
        health = _activate(site, platform, paths, component, target, live, "rollback")
        return _with_health({"status": "rolled_back", "id": target, "previous": live}, health)


def ingest_incoming(site: Site, platform: Platform, component: str = "") -> dict:
    """Gelen kutusundaki en yeni tam çifti (``X.tar.gz`` + ``X.tar.gz.sha256``) yayınlar.

    Kural: yazan taraf önce arşivi, **en son** .sha256 dosyasını koyar; .sha256 dosyası
    "yükleme tamam" işaretidir. Nokta ile başlayan (yazılmakta olan) dosyalar yok sayılır.
    İşlenen çiftler silinir; hatalı olanlar ``incoming/failed/`` altına taşınır.
    """
    paths = site_paths(site, platform, component)
    _check_layout(paths)
    markers = sorted(
        (p for p in paths.incoming.glob("*.tar.gz.sha256") if p.is_file() and not p.name.startswith(".")),
        key=lambda p: p.stat().st_mtime,
    )
    if not markers:
        return {"status": "empty"}

    newest = markers[-1]
    archive = newest.with_name(newest.name[: -len(".sha256")])
    stale = markers[:-1]
    result: dict
    failed_dir = paths.incoming / "failed"
    try:
        if not archive.is_file() or archive.is_symlink():
            raise ReleaseError(f"{newest.name} için arşiv yok: {archive.name}")
        if newest.stat().st_size > 1024:
            raise ReleaseError("sha256 dosyası çok büyük")
        expected = parse_sha256(newest.read_text(encoding="utf-8", errors="replace"), archive.name)
        label = archive.name[: -len(".tar.gz")]
        result = install_archive(site, platform, archive, expected, label=label, source="incoming", component=component)
        for p in (archive, newest):
            p.unlink(missing_ok=True)
    except ReleaseError as exc:
        failed_dir.mkdir(mode=0o700, exist_ok=True)
        for p in (archive, newest):
            if p.exists():
                os.replace(p, failed_dir / p.name)
        _prune_failed(failed_dir)
        raise ReleaseError(f"gelen kutusu: {exc}") from None
    for marker in stale:  # daha eski, artık geçersiz yüklemeler
        marker.with_name(marker.name[: -len(".sha256")]).unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
    result["skipped_older"] = [m.name[: -len(".sha256")] for m in stale]
    return result


def _prune_failed(failed_dir: Path, keep: int = 10) -> None:
    files = sorted(failed_dir.iterdir(), key=lambda p: p.stat().st_mtime)
    for p in files[:-keep] if len(files) > keep else []:
        p.unlink(missing_ok=True)
