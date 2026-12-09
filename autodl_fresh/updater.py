"""Anonymous GitHub release checks and verified, atomic update downloads."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import tempfile
import threading
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener, getproxies_environment,
)
import zipfile

from PySide6.QtCore import QThread, QUrl, Signal
from PySide6.QtNetwork import QNetworkProxy, QNetworkProxyFactory, QNetworkProxyQuery

from . import __version__
from .update_install import VerifiedUpdate

REPOSITORY = "wanfeng562-code/autodl-fresh"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
LATEST_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
LATEST_PAGE = f"{RELEASES_URL}/latest"
MAX_ASSET_SIZE = 2_000_000_000
ALLOWED_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com",
                 "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


class UpdateError(RuntimeError):
    pass


class UpdateCancelled(UpdateError):
    pass


class UpdateNetworkError(UpdateError):
    """The endpoint could not be reached or returned a failing HTTP status."""


def version_tuple(text: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"[vV]?((?:0|[1-9]\d{0,8})\.(?:0|[1-9]\d{0,8})\.(?:0|[1-9]\d{0,8}))", text)
    if not match:
        raise UpdateError("版本号格式无法识别，请到 GitHub 发布页查看。")
    return tuple(int(part) for part in match[1].split("."))


def _trusted_url(url: str):
    try:
        parsed = urlsplit(url)
        trusted = (parsed.scheme == "https" and parsed.hostname in ALLOWED_HOSTS and parsed.username is None
                   and parsed.password is None and parsed.port in {None, 443})
    except ValueError:
        trusted = False
    if not trusted:
        raise UpdateError("更新地址不是受支持的 GitHub HTTPS 地址，已停止下载。")


class _GitHubRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _trusted_url(newurl)
        redirect = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirect is not None:
            redirect.remove_header("Proxy-authorization")
        return redirect


class _WindowsGitHubProxy(ProxyHandler):
    def __init__(self):
        super().__init__({})

    def https_open(self, request):
        # Resolve each destination, including redirects to release asset hosts.
        # Do not pass signed download query parameters to a PAC script.
        address = urlsplit(request.full_url)._replace(query="", fragment="").geturl()
        query = QNetworkProxyQuery(QUrl(address))
        proxies = QNetworkProxyFactory.systemProxyForQuery(query)
        direct_allowed = not proxies
        for proxy in proxies:
            if proxy.type() == QNetworkProxy.ProxyType.HttpProxy and proxy.hostName() and proxy.port():
                endpoint = QUrl()
                endpoint.setHost(proxy.hostName())
                endpoint.setPort(proxy.port())
                request.set_proxy(endpoint.authority(), "http")
                return None
            if proxy.type() in (QNetworkProxy.ProxyType.NoProxy, QNetworkProxy.ProxyType.DefaultProxy):
                direct_allowed = True
                break

        if proxy_url := getproxies_environment().get("https"):
            return self.proxy_open(request, proxy_url, "https")
        if not direct_allowed:
            raise UpdateNetworkError(f"{request.host} 的 Windows 系统代理未提供 HTTP 代理，请检查 VPN 的 HTTP 或混合代理设置。")
        return None


def _connection_error(url, exc):
    reason = getattr(exc, "reason", exc)
    host = urlsplit(url).hostname
    if isinstance(reason, ssl.SSLCertVerificationError):
        detail = "TLS 证书校验失败，请检查系统时间、受信任证书或 HTTPS 代理。"
    elif isinstance(reason, ssl.SSLError):
        detail = "TLS 连接失败，请检查 HTTPS 代理或网络。"
    elif isinstance(reason, socket.gaierror):
        detail = "域名解析失败，请检查 DNS 或代理。"
    elif isinstance(reason, TimeoutError):
        detail = "连接或读取超时，请检查网络或代理。"
    elif isinstance(reason, ConnectionRefusedError):
        detail = "连接被拒绝，请检查网络和代理设置。"
    elif "tunnel connection failed" in str(reason).lower():
        detail = "代理隧道连接失败，请检查系统代理及其认证设置。"
    else:
        detail = "连接中断，请检查网络或代理。"
    return UpdateNetworkError(f"{host} {detail}")


class GitHubHTTP:
    def __init__(self):
        handlers = [HTTPSHandler(context=ssl.create_default_context()), _GitHubRedirects()]
        if sys.platform == "win32":
            handlers.append(_WindowsGitHubProxy())
        self.opener = build_opener(*handlers)

    def open(self, url):
        _trusted_url(url)
        accept = ("application/vnd.github+json" if url == LATEST_API else
                  "text/html" if url == LATEST_PAGE else "application/octet-stream")
        request = Request(url, headers={"User-Agent": f"AutoDLFresh/{__version__}",
                                        "Accept": accept})
        try:
            return self.opener.open(request, timeout=8 if url in (LATEST_API, LATEST_PAGE) else 30)
        except HTTPError as exc:
            exc.close()
            if exc.code in {403, 429}:
                message = "请求受到限制，请稍后重试。"
            elif exc.code == 404:
                message = "未找到公开的正式版本或下载文件。"
            elif exc.code == 407:
                message = "代理要求认证，请检查系统代理设置。"
            else:
                message = "请求失败，请稍后重试。"
            raise UpdateNetworkError(f"{urlsplit(url).hostname} HTTP {exc.code}，{message}") from exc
        except (OSError, HTTPException) as exc:
            raise _connection_error(url, exc) from exc


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    size: int | None
    sha256: str = ""


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    version: str
    url: str
    notes: str
    asset: ReleaseAsset | None
    checksums: ReleaseAsset | None = None


@dataclass(frozen=True)
class UpdateCheck:
    current: str
    release: ReleaseInfo

    @property
    def available(self):
        return version_tuple(self.release.version) > version_tuple(self.current)


def _cancelled(cancel):
    if cancel and cancel.is_set():
        raise UpdateCancelled("更新任务已取消。")


def _read_small(http, url, limit, cancel):
    _cancelled(cancel)
    try:
        with http.open(url) as response:
            data = response.read(limit + 1)
    except (OSError, HTTPException) as exc:
        raise _connection_error(url, exc) from exc
    _cancelled(cancel)
    if len(data) > limit:
        raise UpdateError("GitHub 返回的更新信息过大，请打开发布页查看。")
    return data


def check_latest(current=__version__, *, http=None, cancel=None):
    version_tuple(current)
    http = http or GitHubHTTP()
    try:
        raw = _read_small(http, LATEST_API, 1024 * 1024, cancel)
    except UpdateNetworkError as api_error:
        _cancelled(cancel)
        try:
            return _check_release_page(current, http, cancel)
        except UpdateNetworkError as page_error:
            raise UpdateError(f"版本接口：{api_error}  备用发布页：{page_error}") from page_error
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("draft") is not False or data.get("prerelease") is not False:
            raise ValueError("not a stable release")
        tag = data["tag_name"]
        parts = version_tuple(tag)
        version = ".".join(map(str, parts))
        assets = data["assets"]
        if not isinstance(assets, list):
            raise ValueError("invalid asset list")

        def find_asset(name):
            matches = [item for item in assets if isinstance(item, dict) and item.get("name") == name]
            if not matches:
                return None
            if len(matches) != 1:
                raise ValueError("duplicate asset")
            asset = matches[0]
            expected_url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name}"
            if asset.get("browser_download_url") != expected_url or asset.get("state") != "uploaded":
                raise ValueError("invalid asset URL/state")
            size = asset.get("size")
            if type(size) is not int or not 0 < size <= MAX_ASSET_SIZE:
                raise ValueError("invalid asset size")
            digest = asset.get("digest") or ""
            if digest and not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
                raise ValueError("invalid asset digest")
            return ReleaseAsset(name, expected_url, size, digest[7:].lower() if digest else "")

        asset = find_asset(f"AutoDLFresh-{version}-windows-x64.zip")
        checksums = find_asset("SHA256SUMS.txt")
        notes = data.get("body") or "暂无发布说明。"
        if not isinstance(notes, str):
            raise ValueError("invalid notes")
        release = ReleaseInfo(tag, version, f"https://github.com/{REPOSITORY}/releases/tag/{tag}",
                              notes[:20000], asset, checksums)
        return UpdateCheck(current, release)
    except (KeyError, TypeError, ValueError) as exc:
        raise UpdateError("GitHub 更新信息格式不完整或下载地址异常，请打开发布页查看。") from exc


def _checksum_for(raw, name):
    try:
        lines = raw.decode("utf-8-sig").splitlines()
    except UnicodeError as exc:
        raise UpdateError("GitHub 发布的 SHA-256 校验文件编码异常，请打开发布页查看。") from exc
    matches = []
    for line in lines:
        match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(.+)", line.strip())
        if match and match[2] == name:
            matches.append(match[1].lower())
    if len(matches) > 1:
        raise UpdateError("GitHub 发布的 SHA-256 校验文件包含重复的更新包记录。")
    return matches[0] if matches else None


def _check_release_page(current, http, cancel):
    # GitHub redirects /latest to its designated stable tag. The page body is not needed.
    try:
        with http.open(LATEST_PAGE) as response:
            page_url = response.geturl()
    except (OSError, HTTPException) as exc:
        raise _connection_error(LATEST_PAGE, exc) from exc
    _cancelled(cancel)
    prefix = f"{RELEASES_URL}/tag/"
    if not page_url.startswith(prefix):
        raise UpdateError("GitHub 发布页未指向本仓库的正式版本。")
    tag = page_url[len(prefix):]
    parts = version_tuple(tag)
    version = ".".join(map(str, parts))
    notes = "可点击「GitHub 发布页」查看此版本的更新日志。"
    asset = None
    if parts > version_tuple(current):
        name = f"AutoDLFresh-{version}-windows-x64.zip"
        base = f"{RELEASES_URL}/download/{tag}"
        try:
            raw = _read_small(http, f"{base}/SHA256SUMS.txt", 65536, cancel)
        except UpdateNetworkError as exc:
            # The stable tag was already confirmed even if a release asset host is unavailable.
            notes += f" 暂时无法读取 Windows 更新包的校验文件。{exc}"
        else:
            digest = _checksum_for(raw, name)
            if digest:
                asset = ReleaseAsset(name, f"{base}/{name}", None, digest)
            else:
                notes += " 当前发布的校验文件缺少此 Windows 更新包的 SHA-256。"
    _cancelled(cancel)
    return UpdateCheck(current, ReleaseInfo(tag, version, page_url, notes, asset))


def _expected_hash(release, http, cancel):
    if release.asset.sha256:
        return release.asset.sha256
    if release.checksums:
        if release.checksums.url != f"{RELEASES_URL}/download/{release.tag}/SHA256SUMS.txt":
            raise UpdateError("校验文件与当前发布版本不匹配。")
        raw = _read_small(http, release.checksums.url, 65536, cancel)
        if release.checksums.sha256 and not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), release.checksums.sha256):
            raise UpdateError("更新校验文件不匹配，请稍后重新检查版本。")
        digest = _checksum_for(raw, release.asset.name)
        if digest:
            return digest
    raise UpdateError("此版本没有可用的 SHA-256 校验信息，请打开官方发布页下载。")


def _download_size(response, published_size):
    # Release API metadata includes exact size. The website's checksum manifest does not.
    length = getattr(response, "headers", {}).get("Content-Length")
    if length is None:
        return published_size
    if not re.fullmatch(r"[0-9]{1,10}", length):
        raise UpdateError("更新包的下载长度无效。")
    size = int(length)
    if not 0 < size <= MAX_ASSET_SIZE or (published_size is not None and size != published_size):
        raise UpdateError("更新包大小与发布信息不符，请重新检查版本。")
    return size


def download_release(release: ReleaseInfo, destination: Path, *, http=None, cancel=None, progress=None, verified=None):
    if release.asset is None:
        raise UpdateError("此版本尚未提供 Windows 更新包，请打开发布页查看。")
    destination = Path(destination)
    if not destination.is_absolute() or destination.suffix.lower() != ".zip":
        raise UpdateError("请选择完整的 ZIP 文件保存路径。")
    asset = release.asset
    if version_tuple(release.tag) != version_tuple(release.version):
        raise UpdateError("更新版本与发布标签不匹配。")
    expected_url = f"https://github.com/{REPOSITORY}/releases/download/{release.tag}/{asset.name}"
    if asset.url != expected_url or asset.name != f"AutoDLFresh-{release.version}-windows-x64.zip":
        raise UpdateError("更新包来源或名称不匹配，已停止下载。")
    http = http or GitHubHTTP()
    _cancelled(cancel)
    checksum = _expected_hash(release, http, cancel)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=f".{destination.name}.", suffix=".part",
                                         dir=destination.parent, delete=False) as output:
            temp = Path(output.name)
            digest, received = hashlib.sha256(), 0
            with http.open(asset.url) as response:
                size = _download_size(response, asset.size)
                while True:
                    _cancelled(cancel)
                    try:
                        chunk = response.read(256 * 1024)
                    except (OSError, HTTPException) as exc:
                        raise _connection_error(asset.url, exc) from exc
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > (size or MAX_ASSET_SIZE):
                        raise UpdateError("更新包大小与发布信息不符，请重新检查版本。")
                    output.write(chunk)
                    digest.update(chunk)
                    if progress:
                        progress(received, size or 0)
            _cancelled(cancel)
            if (size is not None and received != size) or not hmac.compare_digest(digest.hexdigest(), checksum):
                raise UpdateError("更新包不完整或 SHA-256 校验失败，已丢弃本次下载。")
            output.flush()
            os.fsync(output.fileno())
        with zipfile.ZipFile(temp) as archive:
            if "AutoDLFresh/AutoDLFresh.exe" not in archive.namelist():
                raise UpdateError("下载文件不是 AutoDL Fresh Windows 程序包。")
        _cancelled(cancel)
        # Preserve any existing user file until the new package is verified.
        os.replace(temp, destination)
        if verified is not None:
            verified(VerifiedUpdate(destination, release.version, checksum))
        return destination
    except zipfile.BadZipFile as exc:
        raise UpdateError("下载的 ZIP 压缩包格式无效。") from exc
    except OSError as exc:
        raise UpdateError("无法保存更新包，请检查可用空间和保存路径后重试。") from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


class UpdateWorker(QThread):
    checked = Signal(object)
    downloaded = Signal(object)
    progress = Signal(int, int)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, mode, *, release=None, destination=None, manual=True, parent=None):
        super().__init__(parent)
        self.mode, self.release, self.destination, self.manual = mode, release, destination, manual
        self.cancel = threading.Event()

    def run(self):
        try:
            if self.mode == "check":
                self.checked.emit(check_latest(cancel=self.cancel))
            elif self.mode == "download":
                download_release(self.release, self.destination, cancel=self.cancel,
                                 progress=self.progress.emit, verified=self.downloaded.emit)
            else:
                raise UpdateError("未知的更新任务。")
        except UpdateCancelled:
            self.cancelled.emit()
        except UpdateError as exc:
            if self.cancel.is_set():
                self.cancelled.emit()
            else:
                self.failed.emit(str(exc))
        except Exception:
            self.failed.emit("更新任务未完成，请稍后重试或打开 GitHub 发布页。")
