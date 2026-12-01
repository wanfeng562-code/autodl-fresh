"""Read-only AutoDL inventory via SFTP. Credentials live only in the active worker."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import os
from pathlib import Path
import posixpath
import re
import shlex
import stat
import tempfile
import threading
import time

import paramiko

from .browser import AutoDLConsole, Cancelled


MAX_ENTRIES = 20_000
MAX_DEPTH = 8
MAX_SECONDS = 120
IO_TIMEOUT = 10
_KEY_LOCK = threading.Lock()
_DOMAIN = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_USER = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9._-]{0,63}")


class InventorySSHError(RuntimeError):
    pass


class InventorySSHNotReady(InventorySSHError):
    """The SSH endpoint didn't accept a connection or present its protocol banner."""


@dataclass(frozen=True)
class SSHAccess:
    host: str
    port: int
    username: str
    password: str = field(repr=False)
    known_hosts: Path
    confirm_host: Callable[[str, str, str], bool] | None = field(default=None, repr=False)
    expected_uuid: str = ""
    require_identity: bool = False


def _valid_host(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return "%" not in host
    except ValueError:
        return len(host) <= 253 and all(_DOMAIN.fullmatch(part) for part in host.split("."))


def parse_ssh_command(command: str) -> tuple[str, int, str]:
    """Parse the standard console command as data. Never run it through a shell."""
    error = "无法识别 SSH 登录指令，请使用 ssh -p 端口 用户@主机 格式。"
    try:
        parts = shlex.split(command)
    except ValueError:
        raise ValueError(error) from None
    if not parts or parts.pop(0) not in {"ssh", "ssh.exe"}:
        raise ValueError(error)
    port = None
    destination = ""
    while parts:
        token = parts.pop(0)
        if token.startswith("-p") and port is None:
            value = parts.pop(0) if token == "-p" and parts else token[2:]
            if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
                raise ValueError(error)
            port = int(value)
        elif "@" in token and not destination:
            destination = token
        else:
            raise ValueError(error)
    username, _, host = destination.partition("@")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not _USER.fullmatch(username) or not _valid_host(host):
        raise ValueError(error)
    if not host.lower().endswith((".autodl.com", ".seetacloud.com")):
        raise ValueError("SSH 指令中的主机不属于 AutoDL 连接域名。")
    return host, port or 22, username


def normalize_roots(paths: Iterable[str]) -> list[str]:
    if isinstance(paths, (bytes, str)):
        raise ValueError("请逐项指定需要核查的绝对目录路径。")
    roots = []
    for raw in paths:
        if not isinstance(raw, str):
            raise ValueError("核查目录必须是绝对路径。")
        path = raw.strip()
        if not path:
            continue
        if (not path.startswith("/") or len(path) > 4096 or ".." in path.split("/")
                or any(ord(char) < 32 for char in path)):
            raise ValueError("核查目录须为 Linux 绝对路径，且不能包含 .. 路径段或控制字符。")
        path = posixpath.normpath("/" + path.lstrip("/"))
        if path not in roots:
            roots.append(path)
    if not roots:
        raise ValueError("请至少指定一个核查目录。")
    return roots


validate_roots = normalize_roots


def _check_cancel(cancel):
    if cancel.is_set():
        raise Cancelled("已停止文件核查")


class _ConfirmHost(paramiko.MissingHostKeyPolicy):
    def __init__(self, access, cancel):
        self.access = access
        self.cancel = cancel

    def missing_host_key(self, client, hostname, key):
        _check_cancel(self.cancel)
        confirm = self.access.confirm_host
        trusted = confirm is not None and confirm(hostname, key.get_name(), key.fingerprint)
        _check_cancel(self.cancel)
        if not trusted:
            raise InventorySSHError("尚未信任此 SSH 主机指纹，已结束本次连接。")
        path = Path(self.access.known_hosts)
        with _KEY_LOCK:
            # Keep existing OpenSSH entries and comments, including user-managed keys.
            keys = paramiko.HostKeys()
            if path.exists():
                keys.load(str(path))
                if hostname in keys:
                    if not keys.check(hostname, key):
                        raise InventorySSHError("SSH 主机指纹与已保存记录不符，已停止核查。")
                    return
            path.parent.mkdir(parents=True, exist_ok=True)
            original = path.read_bytes() if path.exists() else b""
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                tmp = Path(temp.name)
            try:
                with tmp.open("wb") as output:
                    output.write(original)
                    if original and not original.endswith(b"\n"):
                        output.write(b"\n")
                    output.write(f"{hostname} {key.get_name()} {key.get_base64()}\n".encode("ascii"))
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)


def _remote_hostname(sftp):
    # This fixed OS metadata is the only file body accessed by the collector.
    try:
        attrs = sftp.lstat("/etc/hostname")
        if not stat.S_ISREG(attrs.st_mode or 0) or (attrs.st_size or 0) > 255:
            return None
        with sftp.open("/etc/hostname", "rb") as stream:
            data = stream.read(256)
        hostname = data.decode("ascii").strip()
        return hostname if len(data) <= 255 and _valid_host(hostname) else None
    except (OSError, UnicodeError):
        return None


def _entry(path, attrs):
    mode = attrs.st_mode or 0
    if stat.S_ISREG(mode):
        kind = "file"
    elif stat.S_ISDIR(mode):
        kind = "directory"
    elif stat.S_ISLNK(mode):
        kind = "symlink"
    else:
        kind = "other"
    modified = None
    if attrs.st_mtime is not None:
        try:
            modified = datetime.fromtimestamp(attrs.st_mtime, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return {"path": path, "type": kind, "size_bytes": attrs.st_size if kind == "file" else None, "mtime": modified}


def _scan(sftp, roots, cancel, progress):
    """Breadth first, so each chosen root gets a turn before scanning subtrees."""
    pending = deque((root, 0) for root in roots)
    visited = set()
    entries = {}
    warnings = []
    deadline = time.monotonic() + MAX_SECONDS
    last_update = 0.0
    truncated_depth = False

    def warn(message):
        if len(warnings) < 48:
            warnings.append(message)
        elif len(warnings) == 48:
            warnings.append("另有目录无法完整读取，详细提示已达记录上限。")

    try:
        while pending:
            _check_cancel(cancel)
            if time.monotonic() >= deadline:
                break
            directory, depth = pending.popleft()
            if directory in visited:
                continue
            visited.add(directory)
            if progress and time.monotonic() - last_update > 0.4:
                progress(f"正在核查 {directory} · 已记录 {len(entries)} 项")
                last_update = time.monotonic()
            try:
                if sftp.normalize(directory) != directory:
                    warn(f"{directory} 指向符号链接，已跳过目录内容。")
                    continue
                for attrs in sftp.listdir_iter(directory, read_aheads=1):
                    _check_cancel(cancel)
                    if time.monotonic() >= deadline:
                        break
                    name = attrs.filename
                    if not name or name in {".", ".."} or "/" in name or "\x00" in name:
                        warn(f"{directory} 包含无法识别的目录项，已跳过该项。")
                        continue
                    path = posixpath.join(directory, name)
                    if path in entries:
                        continue
                    if len(entries) >= MAX_ENTRIES:
                        warn(f"已达到 {MAX_ENTRIES} 项记录上限。")
                        pending.clear()
                        break
                    record = _entry(path, attrs)
                    entries[path] = record
                    if record["type"] == "directory" and path not in visited:
                        if depth + 1 < MAX_DEPTH:
                            pending.append((path, depth + 1))
                        else:
                            truncated_depth = True
                if time.monotonic() >= deadline:
                    break
            except (FileNotFoundError, NotADirectoryError):
                warn(f"{directory} 不存在、已移动或并非目录。")
            except PermissionError:
                warn(f"{directory} 无读取权限。")
            except (TimeoutError, ConnectionError):
                warn(f"读取 {directory} 时连接中断或超时。")
                break
            except OSError:
                warn(f"{directory} 读取失败。")
    except (EOFError, paramiko.SSHException, paramiko.SFTPError, UnicodeError):
        warn("SFTP 会话中断或目录编码无法识别，已保留此前读取的条目。")
    _check_cancel(cancel)
    if time.monotonic() >= deadline:
        warn(f"已达到本次 {MAX_SECONDS} 秒的目录扫描时限。")
    if truncated_depth:
        warn(f"嵌套目录达到 {MAX_DEPTH} 层，已记录目录名称并跳过更深内容。")
    return {"roots": roots, "entries": sorted(entries.values(), key=lambda item: item["path"]),
            "partial": bool(warnings), "warnings": warnings}


@contextmanager
def _sftp_session(client, cancel):
    # open_sftp() waits for the server's subsystem/version reply before the caller can
    # set a channel read timeout. Close this session if it stalls or the user stops it.
    finished = threading.Event()
    opened = threading.Event()
    deadline = time.monotonic() + IO_TIMEOUT

    def interrupt():
        while not finished.wait(0.2):
            if cancel.is_set() or (not opened.is_set() and time.monotonic() >= deadline):
                client.close()
                return

    watcher = threading.Thread(target=interrupt, daemon=True)
    watcher.start()
    try:
        with client.open_sftp() as sftp:
            opened.set()
            sftp.get_channel().settimeout(IO_TIMEOUT)
            yield sftp
    finally:
        finished.set()
        watcher.join(timeout=1)


def collect_inventory(access: SSHAccess, roots, cancel, progress=None):
    roots = normalize_roots(roots)
    _check_cancel(cancel)
    if (not _valid_host(access.host) or not _USER.fullmatch(access.username)
            or type(access.port) is not int or not 1 <= access.port <= 65535 or not access.password):
        raise InventorySSHError("实例 SSH 连接信息不完整。")
    with paramiko.SSHClient() as client:
        try:
            if Path(access.known_hosts).exists():
                client.load_host_keys(str(access.known_hosts))
            client.set_missing_host_key_policy(_ConfirmHost(access, cancel))
            try:
                client.connect(access.host, port=access.port, username=access.username, password=access.password,
                               timeout=IO_TIMEOUT, banner_timeout=IO_TIMEOUT, auth_timeout=IO_TIMEOUT,
                               channel_timeout=IO_TIMEOUT, allow_agent=False, look_for_keys=False)
            except (paramiko.ssh_exception.NoValidConnectionsError, TimeoutError, ConnectionRefusedError):
                _check_cancel(cancel)
                raise InventorySSHNotReady("SSH 端口尚未就绪。") from None
            except paramiko.SSHException as exc:
                if str(exc).startswith("Error reading SSH protocol banner"):
                    _check_cancel(cancel)
                    raise InventorySSHNotReady("SSH 服务尚未返回协议标识。") from None
                raise
            _check_cancel(cancel)
            with _sftp_session(client, cancel) as sftp:
                hostname = _remote_hostname(sftp)
                _check_cancel(cancel)
                name = (hostname or "").lower()
                identity = name.removeprefix("autodl-container-") if name.startswith("autodl-container-") else ""
                matched = None
                if access.expected_uuid and AutoDLConsole.ID_RE.fullmatch(identity):
                    matched = identity.casefold() == access.expected_uuid.casefold()
                    if not matched:
                        raise InventorySSHError("远程主机名中的实例 ID 与所选实例不一致，已停止核查。")
                if access.require_identity and not matched:
                    raise InventorySSHError("手动输入的 SSH 地址未能通过主机名确认实例 ID，已停止核查。")
                result = _scan(sftp, roots, cancel, progress)
                result.update(remote_hostname=hostname, hostname_matches_instance=matched)
                return result
        except paramiko.BadHostKeyException:
            raise InventorySSHError("SSH 主机指纹与此地址已保存的指纹不符，请核对后再连接。") from None
        except paramiko.AuthenticationException:
            raise InventorySSHError("实例 SSH 登录失败，请核对平台显示的当前登录信息。") from None
        except (OSError, EOFError, paramiko.SSHException, paramiko.SFTPError):
            _check_cancel(cancel)
            raise InventorySSHError("SSH / SFTP 连接或主机指纹文件读取失败，请检查连接、服务和指纹记录。") from None
