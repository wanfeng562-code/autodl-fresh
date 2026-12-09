from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
import socket
import stat
import threading

import paramiko
import pytest

from autodl_fresh import inventory_ssh as inventory
from autodl_fresh.browser import Cancelled


def attrs(name, mode, size=0):
    result = paramiko.SFTPAttributes()
    result.filename = name
    result.st_mode = mode | 0o644
    result.st_size = size
    result.st_mtime = result.st_atime = 1700000000
    return result


class Files(paramiko.SFTPServerInterface):
    def __init__(self, server, calls, hostname):
        super().__init__(server)
        self.calls, self.hostname = calls, hostname

    def lstat(self, path):
        return attrs("hostname", stat.S_IFREG, len(self.hostname)) if path == "/etc/hostname" else paramiko.SFTP_NO_SUCH_FILE

    def open(self, path, flags, attr):
        self.calls.append(("open", path, flags))
        assert path == "/etc/hostname" and flags == 0
        handle = paramiko.SFTPHandle(flags)
        handle.readfile = BytesIO(self.hostname.encode("ascii"))
        return handle

    def list_folder(self, path):
        self.calls.append(("list", path))
        folders = {
            "/work": [attrs("实验", stat.S_IFDIR), attrs("link", stat.S_IFLNK), attrs("held", stat.S_IFDIR)],
            "/work/实验": [attrs("模型.pt", stat.S_IFREG, 123456)],
            "/work/held": paramiko.SFTP_PERMISSION_DENIED,
        }
        return folders.get(path, paramiko.SFTP_NO_SUCH_FILE)


class Server(paramiko.ServerInterface):
    def __init__(self, calls):
        self.calls = calls

    def check_auth_password(self, username, password):
        self.calls.append(("auth", username))
        return paramiko.AUTH_SUCCESSFUL if (username, password) == ("testuser", "test-pass") else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


@contextmanager
def local_server(key, *, hostname="autodl-container-sourceaa-12345678", peer_rejects_key=False, accept_timeout=4):
    calls = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(accept_timeout)
        port = listener.getsockname()[1]

        def serve():
            conn, _ = listener.accept()
            try:
                with conn, paramiko.Transport(conn) as transport:
                    transport.add_server_key(key)
                    transport.set_subsystem_handler("sftp", paramiko.SFTPServer, Files, calls, hostname)
                    transport.start_server(server=Server(calls))
                    while transport.is_active():
                        transport.join(0.05)
            except (ConnectionResetError, EOFError):
                if not peer_rejects_key or calls:
                    raise

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield port, calls
        finally:
            thread.join(5)


@pytest.fixture(scope="module")
def key():
    return paramiko.RSAKey.generate(2048)


def access(port, path, **kwargs):
    return inventory.SSHAccess("127.0.0.1", port, "testuser", "test-pass", path,
                               expected_uuid="sourceaa-12345678", **kwargs)


def test_real_loopback_sftp_pins_before_auth_and_only_opens_hostname(tmp_path, key):
    pins = tmp_path / "known_hosts"
    pins.write_text("# user-supplied entries\n", encoding="ascii")
    prompts, progress = [], []
    with local_server(key) as (port, calls):
        def confirm(host, algorithm, fingerprint):
            assert not calls
            prompts.append((host, algorithm, fingerprint))
            return True

        config = access(port, pins, confirm_host=confirm, require_identity=True)
        assert config.password not in repr(config)
        report = inventory.collect_inventory(config, ["/work"], threading.Event(), progress.append)
        endpoint = f"[127.0.0.1]:{port}"
    assert progress and prompts == [(endpoint, key.get_name(), key.fingerprint)]
    assert paramiko.HostKeys(str(pins)).check(endpoint, key)
    assert pins.read_text("ascii").startswith("# user-supplied entries\n")
    assert report["remote_hostname"] == "autodl-container-sourceaa-12345678"
    assert report["hostname_matches_instance"] is True and report["partial"]
    assert any("/work/held" in warning for warning in report["warnings"])
    assert [entry for entry in report["entries"] if entry["type"] == "file"] == [
        {"path": "/work/实验/模型.pt", "type": "file", "size_bytes": 123456, "mtime": "2023-11-14T22:13:20+00:00"}
    ]
    assert ("list", "/work/link") not in calls
    assert [call for call in calls if call[0] == "open"] == [("open", "/etc/hostname", 0)]
    assert "test-pass" not in str(report)


@pytest.mark.parametrize(("hostname", "strict"), [("autodl-container-wrongaaa-87654321", False), ("custom", True)])
def test_mismatched_or_unverifiable_manual_target_never_listed(tmp_path, key, hostname, strict):
    with local_server(key, hostname=hostname) as (port, calls):
        known = tmp_path / "known_hosts"
        known.write_text(f"[127.0.0.1]:{port} {key.get_name()} {key.get_base64()}\n", encoding="ascii")
        with pytest.raises(inventory.InventorySSHError, match="实例 ID"):
            inventory.collect_inventory(access(port, known, require_identity=strict), ["/work"], threading.Event())
    assert not [call for call in calls if call[0] == "list"]


def test_changed_key_never_authenticates_or_overwrites_pin(tmp_path, key):
    pins = tmp_path / "known_hosts"
    other = paramiko.RSAKey.generate(2048)
    with local_server(key, peer_rejects_key=True) as (port, calls):
        original = f"[127.0.0.1]:{port} {other.get_name()} {other.get_base64()}\n"
        pins.write_text(original, encoding="ascii")
        with pytest.raises(inventory.InventorySSHError, match="指纹"):
            inventory.collect_inventory(access(port, pins, confirm_host=lambda *_: pytest.fail("unexpected prompt")),
                                        ["/work"], threading.Event())
    assert pins.read_text("ascii") == original and not calls


def test_untrusted_host_aborts_before_password(tmp_path, key):
    pins = tmp_path / "known_hosts"
    with local_server(key, peer_rejects_key=True) as (port, calls):
        with pytest.raises(inventory.InventorySSHError, match="信任"):
            inventory.collect_inventory(access(port, pins), ["/work"], threading.Event())
    assert not calls and not pins.exists()


def test_refused_port_is_temporarily_not_ready_but_wrong_password_is_terminal(tmp_path, key):
    # Bound without listening: no service can race us to this loopback port.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        config = access(reserved.getsockname()[1], tmp_path / "known_hosts")
        with pytest.raises(inventory.InventorySSHNotReady):
            inventory.collect_inventory(config, ["/work"], threading.Event())
    with local_server(key) as (port, calls):
        config = access(port, tmp_path / "known_hosts", confirm_host=lambda *_: True)
        with pytest.raises(inventory.InventorySSHError, match="登录失败") as error:
            inventory.collect_inventory(replace(config, password="wrong"), ["/work"], threading.Event())
        assert not isinstance(error.value, inventory.InventorySSHNotReady)
    assert calls == [("auth", "testuser")]


@pytest.mark.parametrize("command", [
    "ssh -p 0 root@a.autodl.com", "ssh -o ProxyCommand=bad root@a.autodl.com",
    "ssh root@a.autodl.com ls", "ssh root@example.com", "ssh root@notautodl.com",
    "ssh -p22 root@a.autodl.com; id", "ssh -p22222 root@a.autodl.com -p22",
])
def test_reject_unrelated_hosts_shell_or_forwarding(command):
    with pytest.raises(ValueError):
        inventory.parse_ssh_command(command)


def test_standard_autodl_commands_and_root_normalization():
    assert inventory.parse_ssh_command("ssh -p 12345 root@connect.nmb1.seetacloud.com") == (
        "connect.nmb1.seetacloud.com", 12345, "root")
    assert inventory.parse_ssh_command("ssh root@region-1.autodl.com -p22222")[1] == 22222
    assert inventory.normalize_roots([" /root/work/ ", "/root/work/./", "", "/root/第二"]) == ["/root/work", "/root/第二"]
    for invalid in ([], ["/work/../root"], ["~/work"], ["work"], ["/work\nx"]):
        with pytest.raises(ValueError):
            inventory.normalize_roots(invalid)


def test_full_scan_exceeds_former_count_depth_and_time_limits(monkeypatch):
    from itertools import count

    class ManyFiles:
        def normalize(self, path):
            return path

        def listdir_iter(self, path, read_aheads):
            assert read_aheads == 1
            depth = path.count("/") - 1
            if depth == 0:
                for index in range(20_100):
                    yield attrs(str(index), stat.S_IFREG)
            if depth < 14:
                yield attrs("nested", stat.S_IFDIR)
            else:
                yield attrs(".hidden", stat.S_IFREG)

    clock = count()
    monkeypatch.setattr(inventory.time, "monotonic", lambda: next(clock))
    cancel = threading.Event()
    report = inventory._scan(ManyFiles(), ["/work"], cancel, lambda message: None)
    assert len(report["entries"]) == 20_115 and not report["partial"]
    assert report["entries"][-1]["path"] == "/work" + "/nested" * 14 + "/.hidden"
    assert next(clock) > 120
    with pytest.raises(Cancelled):
        inventory._scan(ManyFiles(), ["/work"], cancel, lambda message: cancel.set())
