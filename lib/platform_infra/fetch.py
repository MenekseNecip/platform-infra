"""GitHub Release'ten sürüm çekme (elle ``--tag`` ile ya da timer ile otomatik).

Sözleşme (site deposunun CI'ı bunu üretir): Release'te iki dosya bulunur:

    <GITHUB_ASSET>            ör. site.tar.gz  (dosyalar arşiv kökünde, kökte index.html)
    <GITHUB_ASSET>.sha256     sha256sum çıktısı ya da yalın 64 haneli hex

Node sitesinde (TYPE=node) Release'te bileşen başına bir çift bulunur: ``GITHUB_ASSET`` (``app``,
Node uygulaması) ve STATIC=yes ise ``GITHUB_STATIC_ASSET`` (``static``). Önce ``app`` yayınlanır
(sağlık denetimi ve gerekirse otomatik geri dönüşle); ``app`` başarısızsa ``static``'e dokunulmaz.

Akış: Release bilgisi -> önce küçük .sha256 dosyası -> yayındakiyle aynıysa dur (indirme yok)
-> arşivi sınırlı boyutla geçici dosyaya indir -> ``release.install_archive`` (sha256 tekrar
doğrulanır, atomik geçiş).

Güvenlik:
* Belirteç (salt okunur; yalnız özel depolar için gerekir) yalnız dosyadan okunur ve yalnız
  ``Authorization`` başlığında, yalnız GitHub API ana makinesine gönderilir. Yönlendirme başka
  bir ana makineye giderse (GitHub dosyaları ayrı depolama adresinden verir) başlık düşürülür.
* Yalnız ``https``; test için yalnız ``127.0.0.1``/``localhost`` üzerinde ``http`` kabul edilir.
* Belirteç hiçbir çıktıya, hata iletisine veya günlüğe yazılmaz.
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import Platform, Site
from .release import (
    ReleaseError,
    _check_layout,
    _read_meta,
    current_release,
    install_archive,
    parse_sha256,
    site_paths,
)

DEFAULT_API = "https://api.github.com"
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
_TIMEOUT = 30
_USER_AGENT = "platform-infra-site-fetch"


class FetchError(ReleaseError):
    pass


def _check_url(url: str) -> urllib.parse.SplitResult:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https":
        return parts
    if parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS:
        return parts
    raise FetchError(f"yalnız https adreslerine izin verilir: {parts.scheme}://{parts.hostname}")


class _StripAuthOnHostChange(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802 (urllib API)
        _check_url(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        old_netloc = urllib.parse.urlsplit(req.full_url).netloc
        new_netloc = urllib.parse.urlsplit(newurl).netloc
        if old_netloc != new_netloc:
            for key in list(new.headers):
                if key.lower() == "authorization":
                    del new.headers[key]
            new.unredirected_hdrs.pop("Authorization", None)
        return new


def _opener() -> urllib.request.OpenerDirector:
    # Ortamdaki vekil (proxy) ayarları yok sayılır: belirteç beklenmeyen bir ara sunucuya gitmesin.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _StripAuthOnHostChange())


def _read_token(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise FetchError(f"belirteç dosyası okunamadı: {path} ({exc.strerror})") from None
    if not token or any(c.isspace() for c in token):
        raise FetchError(f"belirteç dosyası geçersiz: {path}")
    return token


class GitHubClient:
    def __init__(self, api_base: str, token: str | None) -> None:
        _check_url(api_base)
        self.api_base = api_base.rstrip("/")
        self._token = token
        self._opener = _opener()

    def _request(self, url: str, accept: str) -> urllib.request.Request:
        _check_url(url)
        req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": _USER_AGENT})
        if self._token and urllib.parse.urlsplit(url).netloc == urllib.parse.urlsplit(self.api_base).netloc:
            req.add_header("Authorization", f"Bearer {self._token}")
            req.add_header("X-GitHub-Api-Version", "2022-11-28")
        return req

    def _open(self, req: urllib.request.Request):
        try:
            return self._opener.open(req, timeout=_TIMEOUT)
        except urllib.error.HTTPError as exc:
            where = urllib.parse.urlsplit(req.full_url)
            raise FetchError(f"GitHub isteği başarısız: HTTP {exc.code} ({where.hostname}{where.path})") from None
        except urllib.error.URLError as exc:
            raise FetchError(f"GitHub'a bağlanılamadı: {exc.reason}") from None

    def release(self, repo: str, tag: str | None) -> dict:
        if tag is None:
            url = f"{self.api_base}/repos/{repo}/releases/latest"
        else:
            url = f"{self.api_base}/repos/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}"
        with self._open(self._request(url, "application/vnd.github+json")) as resp:
            data = resp.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise FetchError("Release yanıtı beklenmedik derecede büyük")
        try:
            return json.loads(data)
        except ValueError:
            raise FetchError("Release yanıtı JSON değil") from None

    def download(self, asset: dict, dest, max_bytes: int) -> int:
        url = asset.get("url")
        if not isinstance(url, str):
            raise FetchError("Release dosyasının API adresi yok")
        with self._open(self._request(url, "application/octet-stream")) as resp:
            total = 0
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise FetchError("indirilen dosya boyut sınırını aşıyor")
                dest.write(chunk)
        return total


def _asset(release: dict, name: str) -> dict:
    for asset in release.get("assets") or []:
        if isinstance(asset, dict) and asset.get("name") == name:
            return asset
    raise FetchError(f"Release '{release.get('tag_name', '?')}' içinde '{name}' dosyası yok")


def asset_name(site: Site, component: str) -> str:
    if component == "static":
        assert site.node is not None
        return site.node.github_static_asset
    return site.github_asset


def fetch_release(
    site: Site,
    platform: Platform,
    *,
    tag: str | None = None,
    api_base: str | None = None,
    component: str | None = None,
) -> dict:
    if site.source != "github-release" or site.github_repo is None:
        raise FetchError(f"{site.domain}: SOURCE=github-release değil; 'fetch' kullanılamaz")
    if component is not None and component not in site.components:
        raise FetchError(f"{site.domain}: bilinmeyen bileşen '{component}' (geçerli: {', '.join(c for c in site.components if c) or 'yok'})")
    components = [component] if component is not None else list(site.components)
    for comp in components:
        _check_layout(site_paths(site, platform, comp))
    api = api_base or os.environ.get("PLATFORM_GITHUB_API", DEFAULT_API)
    client = GitHubClient(api, _read_token(site.github_token_file))

    release = client.release(site.github_repo, tag)
    if release.get("draft"):
        raise FetchError("taslak (draft) Release yayınlanmaz")
    if tag is None and release.get("prerelease"):
        raise FetchError("en son Release bir ön sürüm (prerelease); otomatik yayınlanmaz")
    tag_name = str(release.get("tag_name") or "untagged")

    # Bütün bileşenlerin dosyaları yayından ÖNCE denetlenir: eksik dosyalı bir Release yarım yayınlanmaz.
    assets = {comp: (_asset(release, asset_name(site, comp)), _asset(release, asset_name(site, comp) + ".sha256")) for comp in components}
    if not site.is_node:
        return _fetch_component(client, site, platform, "", assets[""], tag_name)
    results = {}
    for comp in components:
        results[comp] = _fetch_component(client, site, platform, comp, assets[comp], tag_name)
    changed = any(r["status"] != "unchanged" for r in results.values())
    return {"status": "activated" if changed else "unchanged", "tag": tag_name, "components": results}


def _fetch_component(client: GitHubClient, site: Site, platform: Platform, component: str, pair, tag_name: str) -> dict:
    archive_asset, sha_asset = pair
    name = asset_name(site, component)
    paths = site_paths(site, platform, component)
    with tempfile.TemporaryFile(dir=paths.state) as fh:
        client.download(sha_asset, fh, max_bytes=1024)
        fh.seek(0)
        expected = parse_sha256(fh.read().decode("utf-8", errors="replace"), name)

    live = current_release(paths)
    if live is not None and _read_meta(paths, live).get("sha256") == expected:
        return {"status": "unchanged", "id": live, "tag": tag_name, "sha256": expected}

    fd, tmp_name = tempfile.mkstemp(prefix=".download-", suffix=".tar.gz", dir=paths.state)
    try:
        with os.fdopen(fd, "wb") as out:
            client.download(archive_asset, out, max_bytes=site.max_archive_mb * 1024 * 1024)
        result = install_archive(
            site, platform, Path(tmp_name), expected, label=tag_name, source=f"github-release:{tag_name}", component=component
        )
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    result["tag"] = tag_name
    return result
