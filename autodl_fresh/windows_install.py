"""Windows shell integration for the per-user installed build."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

AUMID = "wanfeng562.AutoDLFresh"
RUNNING_MUTEX = r"Local\wanfeng562.AutoDLFresh.Running"
UPDATE_MUTEX = r"Local\wanfeng562.AutoDLFresh.Updating"
INSTALL_KEY = r"Software\AutoDLFresh\Installation"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def create_mutex(name):
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        # Keep the handle until the owning process exits, including during Qt shutdown.
        return kernel.CreateMutexW(None, False, name)
    return None


def prepare_windows_shell():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        set_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        set_id.argtypes = (wintypes.LPCWSTR,)
        set_id(AUMID)
        create_mutex(RUNNING_MUTEX)


def _same_dir(left, right):
    return os.path.normcase(os.path.normpath(os.path.expandvars(left.strip().strip('"')))) == os.path.normcase(str(right))


def _registration(payload):
    import winreg

    if payload.name != "app":
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INSTALL_KEY) as key:
            root, _ = winreg.QueryValueEx(key, "Root")
            app_id, _ = winreg.QueryValueEx(key, "AppId")
    except FileNotFoundError:
        return None
    if _same_dir(root, payload.parent):
        return app_id
    return None


def update_installed_version(payload, version):
    if sys.platform != "win32":
        return
    import winreg

    try:
        app_id = _registration(payload)
        if app_id:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{UNINSTALL_KEY}\\{app_id}_is1",
                                0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
                where, _ = winreg.QueryValueEx(key, "InstallLocation")
                if _same_dir(where, payload.parent):
                    winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, version)
    except OSError:
        # Shell metadata is independent of the executable swap and startup check.
        pass


def _delete_value(reg, key, name):
    try:
        reg.DeleteValue(key, name)
    except FileNotFoundError:
        pass


def _update_path_entry(current, directory, *, add, owned):
    parts = current.split(";") if current else []
    present = any(_same_dir(part, directory) for part in parts)
    if add and not present:
        return ";".join([*parts, str(directory)]), True
    if not add and owned:
        return ";".join(part for part in parts if not _same_dir(part, directory)), False
    return current, owned and present


def configure_path(payload, *, enabled):
    import winreg

    if not _registration(payload):
        raise RuntimeError("Windows 安装登记与当前程序目录不匹配。")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INSTALL_KEY, 0, winreg.KEY_READ | winreg.KEY_WRITE) as state:
        try:
            managed, _ = winreg.QueryValueEx(state, "ManagedPath")
            owned = _same_dir(managed, payload)
        except FileNotFoundError:
            owned = False
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0,
                               winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
            try:
                current, kind = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                current, kind = "", winreg.REG_EXPAND_SZ
            if kind not in {winreg.REG_SZ, winreg.REG_EXPAND_SZ}:
                raise RuntimeError("用户 PATH 的注册表类型无法识别。")
            result, keep_ownership = _update_path_entry(current, payload, add=enabled, owned=owned)
            if result != current:
                winreg.SetValueEx(key, "Path", 0, kind, result)
            if keep_ownership:
                winreg.SetValueEx(state, "ManagedPath", 0, winreg.REG_SZ, str(payload))
            elif owned:
                _delete_value(winreg, state, "ManagedPath")


def remove_owned_startup(executable: Path):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            command, _ = winreg.QueryValueEx(key, "AutoDLFresh")
            if command.casefold() == subprocess.list2cmdline([str(executable), "--minimized"]).casefold():
                _delete_value(winreg, key, "AutoDLFresh")
    except FileNotFoundError:
        pass


def use_installed_startup(executable, *, enabled):
    if sys.platform == "win32" and enabled:
        from .platform_support import set_windows_startup

        try:
            if _registration(executable.parent):
                set_windows_startup(True)
        except OSError:
            pass
