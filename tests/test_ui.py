from PySide6.QtWidgets import QApplication
from contextlib import nullcontext
from types import SimpleNamespace

from autodl_fresh.models import DAY, Instance, RunReport
from autodl_fresh.storage import Store
from autodl_fresh.ui import MainWindow


def test_preview_updates_page_progress_before_replacing_snapshot_and_appends_one_history_row(tmp_path, monkeypatch):
    from autodl_fresh import worker
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    store.write("auth.json", {})
    old = Instance("old-host", status="已关机")
    store.append_report(RunReport(instances=[old], scan_complete=True))
    window = MainWindow(store)
    window.timer.stop()
    original_cell = window.history_table.item(0, 0)
    new = Instance("new-host", status="已关机")

    class Console:
        def scan(self, cancel):
            self.scan_progress(1, 1, 2)
            assert window.progress.value() == 1 and window.progress.maximum() == 2
            assert "1 / 2" in window.operation_label.text()
            assert window.table.rowCount() == 1 and "old-host" in window.table.item(0, 0).text()
            self.scan_progress(2, 2, 2)
            return [old, new]

    context = SimpleNamespace(storage_state=lambda **kw: {"cookies": [], "origins": []})
    monkeypatch.setattr(worker, "browser_session", lambda *args, **kw: nullcontext((Console(), context)))
    monkeypatch.setattr(worker.BrowserWorker, "start", lambda job: None)
    try:
        window._start("preview")
        updates = []
        window.worker.updated.connect(lambda report: updates.append(report))
        window.worker.run()
        window._worker_finished()
        assert len(updates) == 1 and not updates[0].finished_at
        assert window.table.rowCount() == 2
        assert window.history_table.rowCount() == 2 and window.history_table.item(1, 0) is original_cell
        assert window.history == store.read("history.json")
    finally:
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


def test_rental_failure_preserves_saved_login(tmp_path, monkeypatch):
    from autodl_fresh import rental, rental_browser, worker
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    original = {"cookies": [{"name": "fixture"}], "origins": []}
    store.write("auth.json", original)
    context = SimpleNamespace(storage_state=lambda **kwargs: {"cookies": [], "origins": []})
    monkeypatch.setattr(worker, "browser_session", lambda *args, **kw: nullcontext((SimpleNamespace(), context)))
    monkeypatch.setattr(rental_browser, "CloneConsole", lambda *args, **kw: SimpleNamespace())
    monkeypatch.setattr(rental.RentalEngine, "run", lambda *args, **kw: {"phase": "failed", "message": "登录已过期"})
    job = worker.BrowserWorker(store.settings(), store, "rental")
    expired = []
    job.auth_expired.connect(lambda: expired.append(True))
    job.run()
    assert expired and store.read("auth.json") == original
    app.processEvents()


def test_ui_settings_report_and_search(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = MainWindow(Store(tmp_path))
    window.timer.stop()
    assert window.stack.count() == window.nav.count() == 7
    assert [window.nav.item(i).text() for i in range(window.nav.count())] == [
        "实例总览", "租用新实例", "GPU 候租", "内容核查", "执行记录", "偏好设置", "使用指南",
    ]
    window._open_updates()
    assert window.stack.currentWidget() is window.preferences_page
    window._open_rental_result()
    assert window.stack.currentWidget() is window.rental_panel
    assert not window.settings.schedule_enabled
    report = RunReport(instances=[
        Instance(uuid="abcdefgh-12345678", name="训练环境", status="已关机", charge="按量计费", remaining_seconds=2*DAY),
        Instance(uuid="ijklmnop-12345678", name="其他环境", status="运行中"),
    ])
    window._receive_report(report)
    assert window.table.rowCount() == 2
    window._receive_report(RunReport(errors=["网络断开，未能读取列表"]))
    assert window.table.rowCount() == 2
    assert "上次快照" in window.operation_label.text()
    window.search.setText("训练")
    assert window.table.rowCount() == 1
    window.threshold.setValue(2)
    window._save_settings()
    assert window.store.settings().threshold_days == 2
    window._quitting = True
    window.tray.hide()
    window.close()
    app.processEvents()


def test_a_successful_empty_scan_can_clear_old_rows(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = MainWindow(Store(tmp_path))
    window.timer.stop()
    window._receive_report(RunReport(instances=[Instance(uuid="abcdefgh-12345678")], scan_complete=True))
    window._receive_report(RunReport(scan_complete=True))
    assert window.table.rowCount() == 0
    window._quitting = True
    window.tray.hide()
    window.close()
    app.processEvents()


def test_failed_history_uses_only_earlier_snapshots_including_empty_scans(tmp_path):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    old = Instance("old-host", status="已关机")
    for report in [RunReport(instances=[old], scan_complete=True), RunReport(scan_complete=True),
                   RunReport(errors=["网络超时"])]:
        store.append_report(report)
    window = MainWindow(store)
    window.timer.stop()
    try:
        assert window.table.rowCount() == 0
        assert window.rental_panel.source.count() == 0
        window._history_selected(2, 0)
        assert window.table.rowCount() == 1
        assert window.rental_panel.source.count() == 0
        window._receive_report(RunReport(errors=["网络仍未恢复"]))
        assert window.table.rowCount() == 0
        window._receive_report(RunReport(instances=[Instance("new-host", status="已关机")], scan_complete=True))
        window._history_selected(0, 0)
        assert window.table.rowCount() == 0
        assert window.rental_panel.source.currentData() == "new-host"
    finally:
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


def test_pending_rental_defers_daily_run_until_it_can_start(tmp_path, monkeypatch):
    from autodl_fresh.storage import Settings
    from autodl_fresh.worker import BrowserWorker
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    store.save_settings(Settings(schedule_enabled=True, daily_time="00:00"))
    store.write("auth.json", {})
    store.write("rental-task.json", {"phase": "uncertain"})
    starts = []
    monkeypatch.setattr(BrowserWorker, "start", lambda worker: starts.append(worker.mode))
    window = MainWindow(store)
    window.timer.stop()
    try:
        window._tick()
        assert not starts and not store.read("scheduler.json")
        store.write("rental-task.json", {"phase": "resolved"})
        window._tick()
        assert starts == ["refresh"] and store.read("scheduler.json")["last_attempt"]
        window._worker_finished()
        window._tick()
        assert starts == ["refresh"]
    finally:
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


def test_startup_repairs_only_proven_legacy_preflight_record(tmp_path):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    uuid = "abcdefgh-12345678"
    store.append_report(RunReport(started_at="2026-10-27T15:26:03+08:00",
                        finished_at="2026-10-27T15:26:11+08:00",
                        instances=[Instance(uuid=uuid)], errors=[f"无法唯一定位实例 {uuid}，已停止。"]))
    store.set_pending({"uuid": uuid, "phase": "intent", "created_at": "2026-10-27T15:26:09+08:00"})
    window = MainWindow(store)
    window.timer.stop()
    assert not store.pending()
    assert window.table.rowCount() == 1
    assert "已修复旧版" in window.logs.toPlainText()
    window._quitting = True
    window.tray.hide()
    window.close()
    app.processEvents()


def test_startup_recovers_last_nonempty_snapshot_from_history(tmp_path):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    store.append_report(RunReport(instances=[Instance(uuid="abcdefgh-12345678")]))
    store.append_report(RunReport(errors=["待核验失败"]))
    window = MainWindow(store)
    window.timer.stop()
    assert window.table.rowCount() == 1
    assert window.report.errors
    window._quitting = True
    window.tray.hide()
    window.close()
    app.processEvents()


def test_settings_can_copy_data_and_request_restart(tmp_path, monkeypatch):
    from autodl_fresh import ui
    from autodl_fresh.locations import configured_directory
    monkeypatch.delenv("AUTODL_FRESH_DATA_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "launcher"))
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path / "source")
    store.write("auth.json", {"cookies": [], "origins": []})
    target = tmp_path / "new"
    target.mkdir()
    window = MainWindow(store)
    window.timer.stop()
    restarted = []
    monkeypatch.setattr(window, "_restart_after_migration", lambda: restarted.append(True))
    monkeypatch.setattr(ui.QFileDialog, "getExistingDirectory", lambda *args: str(target))
    try:
        window._choose_data_directory()
        assert window.save_button.text() == "保存并重启"
        assert window.data_directory_field.text() == str(target)
        window.browser_visibility.setCurrentIndex(window.browser_visibility.findData("foreground"))
        window._save_settings()
        assert restarted == [True]
        assert not window.timer.isActive()
        assert window._directory_switch_pending
        assert configured_directory() == target
        assert Store(target).settings().browser_visibility == "foreground"
        assert (target / "auth.json").read_bytes() == store.auth_path.read_bytes()
        assert store.auth_path.exists()
        window._start("preview")
        assert window.worker is None  # Old process cannot run another job.
    finally:
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


def test_invalid_directory_does_not_request_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTODL_FRESH_DATA_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "launcher"))
    app = QApplication.instance() or QApplication([])
    target = tmp_path / "existing"
    target.mkdir()
    (target / "do-not-overwrite.txt").write_text("existing", encoding="utf-8")
    window = MainWindow(Store(tmp_path / "source"))
    window.timer.stop()
    window._pending_data_dir = target
    restarted = []
    monkeypatch.setattr(window, "_restart_after_migration", lambda: restarted.append(True))
    try:
        window._save_settings()
        assert "空文件夹" in window.save_feedback.text()
        assert not restarted and not window._directory_switch_pending
        assert window.timer.isActive()
        assert (target / "do-not-overwrite.txt").read_text(encoding="utf-8") == "existing"
    finally:
        window.timer.stop()
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


def test_pagination_search_size_and_shrinking_result(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    window = MainWindow(store)
    window.timer.stop()
    report = RunReport(scan_complete=True, instances=[
        Instance(uuid=f"uuid-{index:03d}", name=f"实例{index}", page=index // 10 + 1) for index in range(23)
    ])
    try:
        window._receive_report(report)
        assert window.table.rowCount() == 10
        assert window.metrics[0].text() == "23"
        assert not window.previous_page.isEnabled() and window.next_page.isEnabled()
        window.next_page.click()
        assert "uuid-010" in window.table.item(0, 0).text()
        window.page_number.setValue(3)
        assert window.table.rowCount() == 3
        assert "uuid-020" in window.table.item(0, 0).text()
        assert not window.next_page.isEnabled()
        window.search.setText("uuid-022")
        assert window._current_page == 1 and window.table.rowCount() == 1
        assert "uuid-022" in window.table.item(0, 0).text()
        window.search.clear()
        window.page_size.setCurrentIndex(window.page_size.findData(20))
        assert store.settings().page_size == 20
        assert window.table.rowCount() == 20 and window._current_page == 1
        window.next_page.click()
        assert window.table.rowCount() == 3
        window._receive_report(RunReport(scan_complete=True, instances=report.instances[:2]))
        assert window._current_page == 1 and window.table.rowCount() == 2
        assert not window.next_page.isEnabled() and not window.previous_page.isEnabled()
        calls = []
        monkeypatch.setattr(window, "_start", lambda mode: calls.append(mode))
        window.run_all_button.click()
        assert calls == ["refresh_all"]
    finally:
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


def test_full_refresh_counts_all_pages_and_records_the_mode(tmp_path):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    window = MainWindow(store)
    window.timer.stop()
    report = RunReport(scan_complete=True, refresh_all=True, instances=[
        Instance(uuid=f"uuid-{index:03d}", status="已关机", charge="按量计费", remaining_seconds=4 * DAY)
        for index in range(12)
    ], outcomes={"uuid-000": "刷新成功", "uuid-001": "刷新成功"})
    try:
        window._receive_report(report)
        assert window.table.rowCount() == 10
        assert window.metrics[0].text() == "12"
        assert window.metrics[1].text() == "10"
        assert window.table.item(2, 4).text() == "待刷新"
        store.append_report(report)
        window._load_history()
        assert window.history_table.item(0, 1).text() == "全部刷新"
    finally:
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


def test_overview_writes_only_changed_cells_and_clears_old_deadline_color(tmp_path):
    from copy import deepcopy
    from PySide6.QtCore import Qt
    app = QApplication.instance() or QApplication([])
    window = MainWindow(Store(tmp_path))
    window.timer.stop()
    try:
        report = RunReport(scan_complete=True, instances=[
            Instance(f"row-{i}", status="已关机", charge="按量计费", remaining_seconds=DAY) for i in range(10)
        ])
        window._receive_report(report)
        original = window.table.item(3, 4)
        assert window.table.item(3, 3).foreground().color().name() == "#b36b35"
        writes = []
        window.table.itemChanged.connect(lambda item: writes.append((item.row(), item.column())))
        window._receive_report(deepcopy(report))
        assert writes == []
        report.outcomes["row-3"] = "开机中"
        window._receive_report(report)
        assert writes == [(3, 4)]
        assert original is window.table.item(3, 4) and original.toolTip() == "开机中"
        report.outcomes["row-3"] = "刷新成功"
        writes.clear()
        window._receive_report(report)
        assert writes == [(3, 3), (3, 4)]
        assert window.table.item(3, 3).data(Qt.ItemDataRole.ForegroundRole) is None
        assert window.metrics[1].text() == "9" and window.metrics[2].text() == "1"
    finally:
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


def test_reordered_overview_keeps_selection_and_scroll_attached_to_visible_ids(tmp_path):
    from PySide6.QtCore import QItemSelectionModel
    app = QApplication.instance() or QApplication([])
    window = MainWindow(Store(tmp_path))
    window.timer.stop()
    try:
        instances = [Instance(f"row-{i:02d}") for i in range(35)]
        window._receive_report(RunReport(instances=instances, scan_complete=True))
        window.page_size.setCurrentIndex(window.page_size.findData(20))
        window.show()
        app.processEvents()
        table = window.table
        table.setCurrentCell(7, 1)
        select = QItemSelectionModel.SelectionFlag
        table.selectionModel().select(table.model().index(10, 0), select.Rows | select.Select)
        table.scrollToItem(table.item(4, 0), table.ScrollHint.PositionAtTop)
        app.processEvents()
        anchor = table.item(table.rowAt(0), 0).text()
        selected = {table.item(i.row(), 0).text() for i in table.selectionModel().selectedRows()}
        assert len(selected) == 2
        reordered = [Instance("new-first"), *instances]
        window._receive_report(RunReport(instances=reordered, scan_complete=True))
        assert table.item(table.rowAt(0), 0).text() == anchor
        assert (table.currentRow(), table.currentColumn()) == (8, 1)
        assert {table.item(i.row(), 0).text() for i in table.selectionModel().selectedRows()} == selected
        window.next_page.click()
        assert not table.selectionModel().selectedRows() and table.currentRow() == -1
        assert table.verticalScrollBar().value() == 0
        window.search.setText("row-04")
        assert table.rowCount() == 1 and "row-04" in table.item(0, 0).text()
    finally:
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()
