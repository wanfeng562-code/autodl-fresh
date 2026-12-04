"""Stage and replace a Windows portable build outside the running application."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import sys
import tempfile
import time
from zipfile import ZipFile

from . import __version__
from .locations import configuration_directory, configured_directory
from .platform_support import external_environment, launch_external
from .windows_install import (
    UPDATE_MUTEX, configure_path, create_mutex, remove_owned_startup, update_installed_version,
)

PROGRAM = "AutoDLFresh.exe"
INSTALLER = "AutoDLFreshUpdater.exe"
MANIFEST = "AutoDLFresh.install.json"
PENDING = ".update-pending"
PREFIX = ".autodl-fresh-update-"
MAX_FILES = 20_000
MAX_UNPACKED_BYTES = 4 * 1024**3
REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")


class InstallError(RuntimeError):
    pass


@dataclass(frozen=True)
class VerifiedUpdate:
    path: Path
    version: str
    sha256: str


def write_json(path, contents):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(contents, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def overlaps(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def safe_entry(path, *, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE_POINT:
        raise InstallError(f"更新目录包含链接或不受支持的文件：{path.name}")


def package_files(root):
    safe_entry(root, directory=True)
    files = set()
    for folder, dirs, names in os.walk(root, onerror=_raise_walk_error):
        parent = Path(folder)
        for name in dirs:
            safe_entry(parent / name, directory=True)
        for name in names:
            path = parent / name
            safe_entry(path)
            files.add(path.relative_to(root).as_posix())
    return files


def _raise_walk_error(error):
    raise error


def validate_package(root, version, *, exact=False):
    files = package_files(root)
    manifest = read_json(root / MANIFEST)
    listed = manifest.get("files")
    if manifest.get("version") != version or not isinstance(listed, list) or any(not isinstance(x, str) for x in listed):
        raise InstallError("程序清单与当前更新版本不匹配。")
    owned = {MANIFEST, *listed}
    if not {PROGRAM, INSTALLER, MANIFEST}.issubset(files) or not any(p.startswith("_internal/") for p in files):
        raise InstallError("程序目录缺少完整的 Windows 便携版文件。")
    if files - owned:
        raise InstallError("程序文件夹含有清单之外的文件，请移出个人文件后再安装更新。")
    if exact and files != owned:
        raise InstallError("更新包缺少清单中列出的文件。")


def validate_locations(target, archive):
    for protected in (configured_directory().resolve(), configuration_directory().resolve()):
        if overlaps(target, protected):
            raise InstallError("程序目录与数据目录重叠。请在偏好设置中将数据迁移到独立目录后重试。")
    if overlaps(target, archive):
        raise InstallError("请把更新压缩包保存到程序目录之外，再使用一键安装。")


def one_click_available():
    return sys.platform == "win32" and getattr(sys, "frozen", False) and (
        Path(sys.executable).with_name(INSTALLER).is_file() and Path(sys.executable).with_name(MANIFEST).is_file()
    )


def launch_install(update: VerifiedUpdate):
    if not one_click_available():
        raise InstallError("请从完整的 Windows 便携包运行软件。")
    executable = Path(sys.executable).resolve()
    target = executable.parent
    archive = update.path.resolve(strict=True)
    if executable.name != PROGRAM or target == target.parent:
        raise InstallError("无法确认当前程序目录。")
    validate_locations(target, archive)
    safe_entry(target / INSTALLER)
    safe_entry(target / MANIFEST)
    work = Path(tempfile.mkdtemp(prefix=PREFIX, dir=target.parent))
    try:
        runner = work / INSTALLER
        shutil.copy2(target / INSTALLER, runner)
        write_json(work / "request.json", {
            "target": target.name, "archive": str(archive), "version": update.version,
            "sha256": update.sha256, "parent": os.getpid(),
        })
        env = external_environment()
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        launch_external([str(runner)], cwd=work.parent, env=env)
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise


def archive_parts(info):
    name = info.orig_filename.rstrip("/")
    parts = name.split("/")
    if (parts[0] != "AutoDLFresh" or (len(parts) == 1 and not info.is_dir())
            or any(not part or part in {".", ".."} or part.endswith((".", " "))
                   or re.search(r'[<>:"\\|?*\x00-\x1f]', part) or PureWindowsPath(part).is_reserved()
                   for part in parts)
            or stat.S_IFMT(info.external_attr >> 16) not in {0, stat.S_IFREG, stat.S_IFDIR}):
        raise InstallError("更新包包含不安全的路径或文件类型。")
    return parts[1:]


def extract_update(update, destination):
    with update.path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if not hmac.compare_digest(digest, update.sha256):
            raise InstallError("下载后的更新包已变更，请重新下载。")
        stream.seek(0)
        with ZipFile(stream) as archive:
            members = archive.infolist()
            if len(members) > MAX_FILES or sum(info.file_size for info in members) > MAX_UNPACKED_BYTES:
                raise InstallError("更新包解压后的大小超出限制。")
            seen = set()
            destination.mkdir()
            for info in members:
                parts = archive_parts(info)
                key = tuple(part.casefold() for part in parts)
                if key in seen:
                    raise InstallError("更新包含有重复的文件路径。")
                seen.add(key)
                target = destination.joinpath(*parts)
                if info.is_dir():
                    target.mkdir(exist_ok=True, parents=True)
                else:
                    target.parent.mkdir(exist_ok=True, parents=True)
                    with archive.open(info) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
    validate_package(destination, update.version, exact=True)


def wait_for_exit(pid, *, milliseconds=30_000):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        if ctypes.get_last_error() == 87:  # The process has already exited.
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(handle, milliseconds) != 0:
            raise InstallError("旧程序尚未退出，安装已暂停。")
    finally:
        kernel.CloseHandle(handle)


def start_app(target, work, *, probe):
    env = external_environment()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    role = "--update-probe" if probe else "--update-result"
    return launch_external([str(target / PROGRAM), role, str(work)], cwd=target.parent, env=env)


def startup_confirmed(process, work, version, *, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and process.poll() is None:
        try:
            receipt = read_json(work / "ready.json")
        except (FileNotFoundError, PermissionError):
            time.sleep(.15)
            continue
        return receipt == {"version": version, "pid": process.pid} and process.poll() is None
    return False


def remove_tree(path):
    if path.exists():
        package_files(path)
        shutil.rmtree(path)


def install_from(work):
    safe_entry(work, directory=True)
    request = read_json(work / "request.json")
    name = request["target"]
    version = request["version"]
    pid = request["parent"]
    if (not name or Path(name).name != name or name in {".", ".."} or not work.name.startswith(PREFIX)
            or not VERSION.fullmatch(version) or not re.fullmatch(r"[a-f0-9]{64}", request["sha256"])
            or tuple(map(int, version.split("."))) <= tuple(map(int, __version__.split(".")))
            or type(pid) is not int or pid <= 0):
        raise InstallError("一键安装请求无效。")
    target = work.parent / name
    prepared, backup = work / "new", work / "previous"
    process = None
    swapped = False
    old_exited = False
    try:
        wait_for_exit(pid)
        old_exited = True
        update = VerifiedUpdate(Path(request["archive"]).resolve(strict=True), version, request["sha256"])
        validate_locations(target, update.path)
        validate_package(target, __version__)
        extract_update(update, prepared)
        (prepared / PENDING).write_text(work.name, encoding="utf-8")
        target.rename(backup)
        prepared.rename(target)
        swapped = True
        process = start_app(target, work, probe=True)
        if not startup_confirmed(process, work, version):
            raise InstallError("新版没有通过启动确认。")
        # Commit before pruning the backup. A cleanup problem never rolls back a working app.
        (target / PENDING).unlink()
    except Exception as error:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=15)
        if swapped:
            target.rename(prepared)
        if backup.is_dir():
            backup.rename(target)
        outcome = f"更新未完成，已保留旧版。{error}"
        try:
            remove_tree(prepared)
        except (OSError, InstallError):
            outcome += f" 临时文件保留在 {work}。"
        write_json(work / "result.json", {"message": outcome, "version": __version__, "ok": False})
        if old_exited:
            start_app(target, work, probe=False)
            return
        raise InstallError(outcome) from error

    message = f"已安装并启动 {version}，旧版程序已清理。"
    update_installed_version(target, version)
    try:
        validate_package(backup, __version__)
        shutil.rmtree(backup)
    except (OSError, InstallError):
        message = f"已安装并启动 {version}。旧版暂留在 {backup}，稍后可清理。"
    write_json(work / "result.json", {"message": message, "version": version, "ok": True})


def app_session(raw_path, executable):
    target = executable.resolve().parent
    work = Path(raw_path).resolve(strict=True)
    if work.parent != target.parent or not work.name.startswith(PREFIX):
        raise InstallError("无法识别更新会话。")
    safe_entry(work, directory=True)
    request = read_json(work / "request.json")
    if request["target"] != target.name:
        raise InstallError("更新会话与当前程序不匹配。")
    return work


def discard_session(work):
    """Only the updater's private scratch files are removed here."""
    owned = (INSTALLER, "ready.json", "request.json", "result.json")
    try:
        if any(child.name not in owned for child in work.iterdir()):
            return True  # Keep recovery information with any retained backup.
        for name in owned:
            (work / name).unlink(missing_ok=True)
        work.rmdir()
    except OSError:
        return False
    return True


def _remove_installed_files(payload, owned):
    existing = package_files(payload)
    protected = (configuration_directory().resolve(), configured_directory().resolve())
    parents = set()
    for name in existing.intersection(owned) - {INSTALLER, MANIFEST}:
        file = payload / name
        if not any(file.is_relative_to(directory) for directory in protected):
            file.unlink()
            parents.update(directory for directory in file.parents if directory.is_relative_to(payload)
                           and directory != payload)
    for directory in sorted(parents, key=lambda path: len(path.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass


def configure_installed(payload, arguments):
    if arguments == ["--check-installed-uninstall"]:
        validate_locations(payload, payload.parent / "unins000.exe")
    elif arguments[:1] == ["--configure-installed"] and len(arguments) in {2, 3} and arguments[1] in {"0", "1"}:
        configure_path(payload, enabled=arguments[1] == "1")
        if len(arguments) == 3 and (previous := Path(arguments[2])).is_file():
            before = set(read_json(previous)["files"])
            current = set(read_json(payload / MANIFEST)["files"])
            _remove_installed_files(payload, before - current)
    elif arguments == ["--uninstall-installed"]:
        validate_locations(payload, payload.parent / "unins000.exe")
        configure_path(payload, enabled=False)
        remove_owned_startup(payload / PROGRAM)
        manifest = payload / MANIFEST
        if manifest.is_file():
            _remove_installed_files(payload, read_json(manifest)["files"])
    else:
        raise InstallError("无法识别安装集成请求。")


def installer_main():
    work = Path(sys.executable).resolve().parent
    if sys.argv[1:]:
        try:
            configure_installed(work, sys.argv[1:])
        except (InstallError, OSError, ValueError, RuntimeError, KeyError):
            return 1
        return 0
    import ctypes

    create_mutex(UPDATE_MUTEX)
    try:
        install_from(work)
    except Exception as error:
        ctypes.windll.user32.MessageBoxW(
            None, f"一键安装未完成。\n{error}\n\n更新工作目录：{work}",
            "AutoDL Fresh 更新", 0x10,
        )
        return 1
    return 0
