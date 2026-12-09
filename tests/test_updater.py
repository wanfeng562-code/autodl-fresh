from dataclasses import replace
from email.message import Message
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import socket
import ssl
import sys
import threading
from urllib.error import URLError
from urllib.response import addinfourl
import zipfile

import pytest
from PySide6.QtNetwork import QNetworkProxy

from autodl_fresh import updater
from autodl_fresh.updater import (
    GitHubHTTP, LATEST_API, LATEST_PAGE, RELEASES_URL, REPOSITORY, UpdateCancelled,
    UpdateError, UpdateNetworkError, check_latest, download_release, version_tuple,
)


def package_bytes():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(zipfile.ZipInfo("AutoDLFresh/AutoDLFresh.exe"), b"fixture only, never executed")
    return output.getvalue()


def release_payload(content, *, tag="v0.7.0"):
    name = f"AutoDLFresh-{tag[1:]}-windows-x64.zip"
    return {"tag_name": tag, "draft": False, "prerelease": False,
            "body": "新功能\n<script>untrusted release notes</script>",
            "assets": [{"name": name, "state": "uploaded", "size": len(content),
                        "browser_download_url": f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name}",
                        "digest": "sha256:" + hashlib.sha256(content).hexdigest()}]}


class FixtureHTTP:
    def __init__(self, data):
        self.data = data
        self.urls = []

    def open(self, url):
        self.urls.append(url)
        value = self.data[url]
        return value() if callable(value) else io.BytesIO(value)


def release_page_fallback(*, page_url=f"{RELEASES_URL}/tag/v0.7.0"):
    class Page(io.BytesIO):
        def geturl(self):
            return page_url

        def read(self, *_):
            pytest.fail("The fallback only needs the release tag, not the page body")

    def rate_limited():
        raise UpdateNetworkError("api.github.com HTTP 403")

    content = package_bytes()
    name = "AutoDLFresh-0.7.0-windows-x64.zip"
    base = f"{RELEASES_URL}/download/v0.7.0"
    digest = hashlib.sha256(content).hexdigest()
    return FixtureHTTP({LATEST_API: rate_limited, LATEST_PAGE: Page,
                        f"{base}/SHA256SUMS.txt": f"{digest}  {name}\n".encode(),
                        f"{base}/{name}": content})


def fixture_release(content=None):
    content = content if content is not None else package_bytes()
    payload = release_payload(content)
    url = payload["assets"][0]["browser_download_url"]
    http = FixtureHTTP({LATEST_API: json.dumps(payload).encode(), url: content})
    return check_latest("0.6.0", http=http).release, http


def test_numeric_versions_and_no_downgrade():
    assert version_tuple("v0.10.0") > version_tuple("0.9.99")
    release, http = fixture_release()
    assert check_latest("0.6.0", http=http).available
    assert not check_latest("0.7.0", http=http).available
    assert not check_latest("1.0.0", http=http).available
    assert release.version == "0.7.0"


@pytest.mark.parametrize("version", ["v0.7.0-rc.1", "latest", "../0.7.0", "0.07.0", "1.2", "1.2.3+build"])
def test_invalid_or_prerelease_version_tags_are_rejected(version):
    with pytest.raises(UpdateError):
        version_tuple(version)


@pytest.mark.parametrize("change", ["draft", "prerelease", "external_url", "other_repo", "duplicate", "bad_hash"])
def test_unpublished_or_untrusted_release_cannot_be_downloaded(change):
    payload = release_payload(package_bytes())
    if change in {"draft", "prerelease"}:
        payload[change] = True
    elif change == "external_url":
        payload["assets"][0]["browser_download_url"] = "https://example.com/update.zip"
    elif change == "other_repo":
        payload["assets"][0]["browser_download_url"] = payload["assets"][0]["browser_download_url"].replace(REPOSITORY, "other/project")
    elif change == "duplicate":
        payload["assets"].append(payload["assets"][0].copy())
    else:
        payload["assets"][0]["digest"] = "not a digest"
    with pytest.raises(UpdateError):
        check_latest("0.6.0", http=FixtureHTTP({LATEST_API: json.dumps(payload).encode()}))


def test_new_release_without_windows_asset_is_still_reported():
    payload = release_payload(b"")
    payload["assets"] = []
    check = check_latest("0.6.0", http=FixtureHTTP({LATEST_API: json.dumps(payload).encode()}))
    assert check.available and check.release.asset is None


def test_verified_package_is_saved_atomically_and_reports_progress(tmp_path):
    release, http = fixture_release()
    target = tmp_path / release.asset.name
    target.write_bytes(b"previous file")
    progress = []
    result = download_release(release, target, http=http, progress=lambda *values: progress.append(values))
    assert result == target
    assert target.read_bytes() == package_bytes()
    assert progress[-1] == (release.asset.size, release.asset.size)
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("failure", ["hash", "truncated", "oversized", "connection", "cancel"])
def test_failed_download_preserves_existing_file_and_cleans_temporary_file(tmp_path, failure):
    release, http = fixture_release()
    target = tmp_path / release.asset.name
    target.write_bytes(b"keep my existing file")
    cancel = threading.Event()
    progress = None
    if failure == "hash":
        release = replace(release, asset=replace(release.asset, sha256="0" * 64))
    elif failure == "truncated":
        http.data[release.asset.url] = package_bytes()[:-5]
    elif failure == "oversized":
        http.data[release.asset.url] = package_bytes() + b"extra"
    elif failure == "connection":
        class BrokenStream(io.BytesIO):
            def read(self, size=-1):
                raise OSError("fixture disconnect")
        http.data[release.asset.url] = lambda: BrokenStream(b"")
    else:
        def progress(*_):
            cancel.set()
    expected_error = UpdateCancelled if failure == "cancel" else UpdateError
    with pytest.raises(expected_error):
        download_release(release, target, http=http, cancel=cancel, progress=progress)
    assert target.read_bytes() == b"keep my existing file"
    assert not list(tmp_path.glob("*.part"))


def test_checksum_file_fallback_and_absent_hash_rejection(tmp_path):
    content = package_bytes()
    payload = release_payload(content)
    payload["assets"][0].pop("digest")
    file_name = payload["assets"][0]["name"]
    checksum = f"{hashlib.sha256(content).hexdigest()}  {file_name}\n".encode()
    checksum_url = f"https://github.com/{REPOSITORY}/releases/download/v0.7.0/SHA256SUMS.txt"
    payload["assets"].append({"name": "SHA256SUMS.txt", "browser_download_url": checksum_url,
                              "size": len(checksum), "state": "uploaded"})
    http = FixtureHTTP({LATEST_API: json.dumps(payload).encode(), checksum_url: checksum,
                        payload["assets"][0]["browser_download_url"]: content})
    release = check_latest("0.6.0", http=http).release
    download_release(release, tmp_path / file_name, http=http)
    assert checksum_url in http.urls
    with pytest.raises(UpdateError, match="校验信息"):
        download_release(replace(release, checksums=None), tmp_path / "new.zip", http=http)
    assert not (tmp_path / "new.zip").exists()


def test_tls_redirects_and_rate_limits_do_not_weaken_download_rules():
    from urllib.error import HTTPError
    from urllib.request import Request
    from autodl_fresh.updater import _GitHubRedirects
    redirects = _GitHubRedirects()
    with pytest.raises(UpdateError):
        redirects.redirect_request(Request(LATEST_API), None, 302, "Found", {}, "http://github.com/file.zip")
    with pytest.raises(UpdateError):
        redirects.redirect_request(Request(LATEST_API), None, 302, "Found", {}, "https://evil.example/file.zip")
    class Limited:
        def open(self, request, **kwargs):
            assert "Authorization" not in request.headers
            raise HTTPError(request.full_url, 403, "rate limit", {}, None)
    http = GitHubHTTP()
    http.opener = Limited()
    with pytest.raises(UpdateError, match="请求受到限制"):
        http.open(LATEST_API)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows system proxy")
def test_windows_system_proxy_is_selected_again_for_release_redirect(monkeypatch):
    asset_url = "https://release-assets.githubusercontent.com/package.zip?sig=fixture"
    queries = []
    requests = []

    def resolve(query):
        queries.append(query.url().toString())
        proxy = "127.0.0.1" if query.peerHostName() == "api.github.com" else "::1"
        return [QNetworkProxy(QNetworkProxy.ProxyType.HttpProxy, proxy, 8123)]

    def https_open(handler, request):
        assert handler._context.verify_mode == ssl.CERT_REQUIRED and handler._context.check_hostname
        requests.append((request.full_url, request.host, request._tunnel_host))
        headers = Message()
        is_redirect = request.full_url == LATEST_API
        if is_redirect:
            headers["Location"] = asset_url
        result = addinfourl(io.BytesIO(b"ok"), headers, request.full_url, 302 if is_redirect else 200)
        result.msg = "Found" if is_redirect else "OK"
        return result

    monkeypatch.setattr(updater.QNetworkProxyFactory, "systemProxyForQuery", resolve)
    monkeypatch.setattr(updater, "getproxies_environment", lambda: {"https": "http://old-proxy.invalid:8123"})
    monkeypatch.setattr(updater.HTTPSHandler, "https_open", https_open)
    with GitHubHTTP().open(LATEST_API) as result:
        assert result.read() == b"ok"
    assert queries == [LATEST_API, asset_url.partition("?")[0]]
    assert requests == [(LATEST_API, "127.0.0.1:8123", "api.github.com"),
                        (asset_url, "[::1]:8123", "release-assets.githubusercontent.com")]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows system proxy")
def test_windows_update_connects_via_resolved_system_proxy(monkeypatch):
    connects = []

    class Proxy(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            connects.append(self.path)
            self.send_error(407)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Proxy) as server:
        proxy = QNetworkProxy(QNetworkProxy.ProxyType.HttpProxy, "127.0.0.1", server.server_port)
        monkeypatch.setattr(updater.QNetworkProxyFactory, "systemProxyForQuery", lambda query: [proxy])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(UpdateNetworkError, match="代理隧道连接失败"):
                GitHubHTTP().open(LATEST_API)
            assert connects == ["api.github.com:443"]
        finally:
            server.shutdown()
            thread.join()


def test_environment_proxy_fallback_and_no_proxy_authorization_on_redirect(monkeypatch):
    from urllib.request import Request

    direct = QNetworkProxy(QNetworkProxy.ProxyType.NoProxy)
    monkeypatch.setattr(updater.QNetworkProxyFactory, "systemProxyForQuery", lambda query: [direct])
    monkeypatch.setattr(updater, "getproxies_environment", lambda: {"https": "http://user:pass@127.0.0.1:8123"})
    monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
    request = Request(LATEST_API)
    updater._WindowsGitHubProxy().https_open(request)
    assert request.host == "127.0.0.1:8123"
    assert request.has_header("Proxy-authorization")
    redirected = updater._GitHubRedirects().redirect_request(request, None, 302, "Found", {}, LATEST_PAGE)
    assert not redirected.has_header("Proxy-authorization")


@pytest.mark.parametrize("content_length", [True, False])
def test_api_limit_falls_back_to_tagged_checksum_and_verified_download(tmp_path, content_length):
    http = release_page_fallback()
    check = check_latest("0.6.0", http=http)
    assert check.available and check.release.tag == "v0.7.0"
    assert check.release.url == f"{RELEASES_URL}/tag/v0.7.0"
    asset = check.release.asset
    assert asset.size is None
    assert http.urls == [LATEST_API, LATEST_PAGE, f"{RELEASES_URL}/download/v0.7.0/SHA256SUMS.txt"]
    content = package_bytes()
    stream = io.BytesIO(content)
    stream.headers = {"Content-Length": str(len(content))} if content_length else {}
    http.data[asset.url] = lambda: stream
    progress = []
    target = download_release(check.release, tmp_path / asset.name, http=http,
                              progress=lambda *values: progress.append(values))
    assert target.read_bytes() == content
    assert progress[-1] == (len(content), len(content) if content_length else 0)


def test_fallback_checks_current_version_without_downloading_any_asset():
    http = release_page_fallback()
    assert not check_latest("0.7.0", http=http).available
    assert http.urls == [LATEST_API, LATEST_PAGE]


@pytest.mark.parametrize("tag_url", [
    f"{RELEASES_URL}/tag/v0.7.0-rc.1", f"{RELEASES_URL}/tag/v0.7.0?x",
    "https://github.com/someone/else/releases/tag/v0.7.0", LATEST_PAGE,
])
def test_fallback_requires_same_repository_stable_tag(tag_url):
    http = release_page_fallback(page_url=tag_url)
    with pytest.raises(UpdateError):
        check_latest("0.6.0", http=http)
    assert http.urls == [LATEST_API, LATEST_PAGE]


def test_fallback_hash_mismatch_preserves_download_and_missing_hash_disables_download(tmp_path):
    http = release_page_fallback()
    release = check_latest("0.6.0", http=http).release
    target = tmp_path / release.asset.name
    target.write_bytes(b"previous package")
    http.data[release.asset.url] = b"truncated"
    with pytest.raises(UpdateError, match="SHA-256"):
        download_release(release, target, http=http)
    assert target.read_bytes() == b"previous package"
    assert not list(tmp_path.glob("*.part"))
    http.data[f"{RELEASES_URL}/download/v0.7.0/SHA256SUMS.txt"] = b"no hash for windows"
    assert check_latest("0.6.0", http=http).release.asset is None


def test_stable_tag_still_reported_when_checksum_host_is_offline():
    http = release_page_fallback()
    def offline():
        raise UpdateNetworkError("校验文件读取超时")
    http.data[f"{RELEASES_URL}/download/v0.7.0/SHA256SUMS.txt"] = offline
    checked = check_latest("0.6.0", http=http)
    assert checked.available and checked.release.asset is None
    assert "校验文件读取超时" in checked.release.notes


def test_fallback_reports_both_unavailable_hosts_and_honors_cancellation():
    http = release_page_fallback()
    def timeout():
        raise URLError(TimeoutError("fixture"))
    http.data[LATEST_PAGE] = timeout
    with pytest.raises(UpdateError, match=r"api.github.com HTTP 403.*github.com.*超时"):
        check_latest("0.6.0", http=http)

    cancel = threading.Event()
    def cancelled():
        cancel.set()
        raise URLError(socket.gaierror("fixture"))
    http.data[LATEST_API] = cancelled
    http.urls.clear()
    with pytest.raises(UpdateCancelled):
        check_latest("0.6.0", http=http, cancel=cancel)
    assert http.urls == [LATEST_API]


@pytest.mark.parametrize(("reason", "hint"), [
    (ssl.SSLCertVerificationError("fixture"), "证书校验失败"),
    (socket.gaierror("fixture"), "域名解析失败"), (TimeoutError("fixture"), "超时"),
    (OSError("tunnel connection failed: credentials@example.com"), "代理隧道连接失败"),
])
def test_connection_errors_describe_cause_without_proxy_secrets(reason, hint):
    class Broken:
        def open(self, request, **kwargs):
            raise URLError(reason)
    http = GitHubHTTP()
    http.opener = Broken()
    with pytest.raises(UpdateNetworkError, match=hint) as result:
        http.open(LATEST_API)
    assert "api.github.com" in str(result.value) and "credentials" not in str(result.value)
