from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import time

from PySide6.QtCore import QLockFile, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from .storage import Store
from .locations import configuration_directory
from .ui import MainWindow
from .display import prepare_display, application_font
from . import __version__
from .update_install import PENDING, InstallError, app_session, discard_session, read_json, write_json
from .windows_install import prepare_windows_shell, use_installed_startup


def _finish_update_startup(window, work, *, probe):
    """Confirm that the real application reached its event loop and loaded its data."""
    window.timer.stop()
    if probe:
        window.setEnabled(False)
        window._open_updates()
        window.update_status_label.setText("正在确认新版本启动并清理旧版…")
    deadline = time.monotonic() + 120

    def cleanup(attempt=0):
        if not discard_session(work) and attempt < 30:
            QTimer.singleShot(500, lambda: cleanup(attempt + 1))

    def finish():
        try:
            info = read_json(work / "result.json")
            if info["version"] != __version__:
                raise InstallError("一键安装结果与运行版本不匹配。")
        except (FileNotFoundError, PermissionError):
            if time.monotonic() < deadline:
                QTimer.singleShot(250, finish)
                return
            info = {"message": f"启动已响应，更新进程未返回结果。更新工作目录：{work}", "ok": False}
        except (OSError, ValueError, KeyError, InstallError) as error:
            info = {"message": f"无法读取一键安装结果。{error}", "ok": False}
        else:
            QTimer.singleShot(500, cleanup)
        if probe and (Path(sys.executable).resolve().parent / PENDING).exists():
            QMessageBox.warning(window, "AutoDL Fresh 更新", info["message"])
            QApplication.quit()
            return
        window.setEnabled(True)
        window.timer.start()
        window._open_updates()
        window.update_status_label.setText(info["message"])
        window._log(info["message"])
        window.tray.showMessage("AutoDL Fresh 更新", info["message"])

    def ready():
        try:
            write_json(work / "ready.json", {"version": __version__, "pid": os.getpid()})
        except OSError:
            QApplication.quit()
            return
        finish()

    QTimer.singleShot(800 if probe else 0, ready if probe else finish)


def main():
    parser = argparse.ArgumentParser(description="AutoDL Fresh 桌面实例保活助手")
    parser.add_argument("--minimized", action="store_true", help="启动后留在系统托盘")
    parser.add_argument("--restart", action="store_true", help=argparse.SUPPRESS)
    update = parser.add_mutually_exclusive_group()
    update.add_argument("--update-probe", help=argparse.SUPPRESS)
    update.add_argument("--update-result", help=argparse.SUPPRESS)
    args = parser.parse_args()
    prepare_display()
    prepare_windows_shell()
    app = QApplication(sys.argv[:1])
    app.setApplicationName("AutoDL Fresh")
    app.setApplicationVersion(__version__)
    app.setOrganizationName("AutoDLFresh")
    app.setStyle("Fusion")
    app.setFont(application_font())
    app.setQuitOnLastWindowClosed(True)
    try:
        executable = Path(sys.executable)
        marker = executable.resolve().parent / PENDING
        work = None
        if args.update_probe or args.update_result:
            work = app_session(args.update_probe or args.update_result, executable)
        if args.update_probe:
            if marker.read_text(encoding="utf-8") != work.name or read_json(work / "request.json")["version"] != __version__:
                raise InstallError("待安装版本与启动版本不匹配。")
        elif getattr(sys, "frozen", False) and marker.is_file():
            raise InstallError("正在安装更新，请等待更新程序启动新版。")
        store = Store()
        # Lock at the stable launcher location, not the movable data directory.
        # Otherwise changing data directories could create two active schedulers.
        lock_root = configuration_directory()
        lock_root.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(lock_root / "app.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(10000 if args.restart else 100):
            if args.update_probe:
                sys.exit(1)
            QMessageBox.information(None, "AutoDL Fresh", "应用已经在运行，请双击系统托盘中的 Fresh 图标。")
            return
        window = MainWindow(store)
        if getattr(sys, "frozen", False) and not args.update_probe:
            use_installed_startup(executable.resolve(), enabled=window.settings.start_with_windows)
    except Exception as exc:
        if args.update_probe:
            sys.exit(1)
        QMessageBox.critical(None, "AutoDL Fresh 无法启动", str(exc))
        return
    # Keep the lock alive for the entire process, preventing duplicate automatic jobs.
    app._instance_lock = lock
    app.aboutToQuit.connect(lock.unlock)
    if not args.minimized or not window.tray.isVisible():
        window.show()
    if work:
        _finish_update_startup(window, work, probe=bool(args.update_probe))
    else:
        QTimer.singleShot(2500, window.check_updates_automatically)
    sys.exit(app.exec())
