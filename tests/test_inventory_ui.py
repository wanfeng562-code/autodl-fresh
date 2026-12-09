import threading
import time
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from autodl_fresh.inventory_archive import InventoryArchive
from autodl_fresh.inventory_ui import InventoryPanel
from autodl_fresh.models import Instance
from autodl_fresh.storage import Store


def instance(uuid, **kwargs):
    return Instance(uuid, **({"name": "同名实验", "region": "西北B区 / 824机", "status": "已关机",
                              "charge": "按量计费", "remaining_seconds": 15 * 86400} | kwargs))


def wait_until(app, predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(.01)
    assert predicate()


def save_report(archive, source, filename, *, partial=False):
    archive.save(source, {
        "roots": ["/root/test"], "partial": partial, "warnings": ["子目录无法访问"] if partial else [],
        "entries": [{"path": f"/root/test/{filename}", "type": "file", "size_bytes": 4096,
                     "mtime": "2026-12-01T22:30:00+00:00"}],
    })


def test_scan_selection_stays_attached_to_ids_and_requires_valid_roots_and_consent(tmp_path):
    app = QApplication.instance() or QApplication([])
    panel = InventoryPanel(Store(tmp_path))
    first = instance("d9d74196c3-551baa5a")
    second = instance("d9d74196c4-551baa5b", status="运行中")
    blocked = instance("d9d74196c5-551baa5c", blocked_reason="维护")
    panel.set_instances([first, blocked, second])
    panel.select_all.click()
    assert not panel.start_button.isEnabled()
    panel.set_instances([second, blocked, first])
    assert panel.instances.item(0, 0).checkState() == Qt.CheckState.Checked
    calls = []
    panel.start_requested.connect(calls.append)
    panel.consent.setChecked(True)
    panel.roots.setPlainText("/root/test/../../etc")
    panel.start_button.click()
    assert "绝对路径" in panel.status.text() and calls == []
    panel.roots.setPlainText("/root/autodl-tmp/\n/root/有 空格\n/root/autodl-tmp")
    panel.start_button.click()
    assert calls == [{"ids": [second.uuid, first.uuid], "roots": ["/root/autodl-tmp", "/root/有 空格"],
                      "auto_trust_host": True}]
    panel.set_busy(True, "preview")
    assert not panel.read_button.isEnabled() and not panel.stop_button.isEnabled()
    panel.set_busy(True, "inventory")
    stopped = []
    panel.stop_requested.connect(lambda: stopped.append(True))
    panel.stop_button.click()
    assert stopped == [True] and not panel.stop_button.isEnabled()
    panel.set_busy(False)
    assert not panel.consent.isChecked() and panel.read_button.isEnabled()
    panel.close()
    app.processEvents()


def test_search_latest_reports_in_background_and_keep_identical_paths_distinguishable(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    archive = InventoryArchive(store.root)
    first = instance("d9d74196c3-551baa5a")
    second = instance("d9d74196c4-551baa5b", region="西北B区 / 777机")
    save_report(archive, first, "retired.pth")
    save_report(archive, first, "weights.pth")
    save_report(archive, second, "weights.pth", partial=True)
    readers = []
    real_read = InventoryArchive.iter_entries

    def read(self, summary, **options):
        readers.append(threading.current_thread())
        return real_read(self, summary, **options)

    monkeypatch.setattr(InventoryArchive, "iter_entries", read)
    panel = InventoryPanel(store)
    assert panel.catalog.rowCount() == 2 and not readers
    assert "部分" in panel.catalog.item(0, 4).text()
    panel.tabs.setCurrentIndex(1)
    wait_until(app, lambda: panel._active_read is None)
    assert "子目录无法访问" in panel.lookup_detail.text()
    assert "模型与权重" in panel.lookup_detail.text()
    panel.query.setText("WEIGHTS.PTH")
    panel.search_button.click()
    wait_until(app, lambda: panel._active_read is None)
    assert panel.files.rowCount() == 2
    assert {panel.files.item(i, 1).text() for i in (0, 1)} == {
        f"{first.uuid}\n{first.region}", f"{second.uuid}\n{second.region}",
    }
    assert panel.files.item(0, 4).text() == "2026-12-02 06:30"
    assert all(t is not threading.current_thread() for t in readers)
    panel.files.setCurrentCell(1, 0)
    assert panel.query.text() == "WEIGHTS.PTH" and panel._selected_report()["instance_id"] == first.uuid
    copied, opened = [], []
    monkeypatch.setattr(QApplication, "clipboard", lambda: SimpleNamespace(setText=copied.append))
    monkeypatch.setattr("autodl_fresh.inventory_ui.QDesktopServices.openUrl", lambda url: opened.append(url) or True)
    panel.copy_json.click()
    panel.open_index.click()
    assert Path(copied[0]) == archive.paths(panel._selected_report())[0]
    assert Path(opened[0].toLocalFile()) == archive.root / "index.json"
    panel.query.setText("retired.pth")
    panel.search_button.click()
    wait_until(app, lambda: panel._active_read is None)
    assert panel.files.rowCount() == 0
    panel.close()
    app.processEvents()


def test_late_read_does_not_override_latest_selected_server(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    archive = InventoryArchive(store.root)
    first, second = instance("d9d74196c3-551baa5a"), instance("d9d74196c4-551baa5b")
    save_report(archive, first, "first.pt")
    save_report(archive, second, "second.pt")
    panel = InventoryPanel(store)
    started, release = threading.Event(), threading.Event()
    real_read = panel.archive.iter_entries

    def delayed(summary, **options):
        if summary["instance_id"] == second.uuid:
            started.set()
            assert release.wait(5)
        return real_read(summary, **options)

    monkeypatch.setattr(panel.archive, "iter_entries", delayed)
    panel.tabs.setCurrentIndex(1)
    try:
        wait_until(app, started.is_set)
        panel.catalog.setCurrentCell(1, 0)
    finally:
        release.set()
    wait_until(app, lambda: panel._active_read is None)
    assert panel.files.rowCount() == 1 and panel.files.item(0, 1).text().startswith(first.uuid)
    assert panel.files.item(0, 0).text().endswith("/first.pt")
    panel.close()
    app.processEvents()


def test_result_details_and_retry_keep_only_unfinished_instances_selected(tmp_path):
    app = QApplication.instance() or QApplication([])
    panel = InventoryPanel(Store(tmp_path))
    first = instance("d9d74196c3-551baa5a")
    second = instance("d9d74196c4-551baa5b")
    third = instance("d9d74196c5-551baa5c")
    panel.set_instances([first, second, third])
    panel.select_all.click()
    panel.show_batch_result({
        "roots": ["/root/autodl-tmp"], "saved": 2, "partial": 1, "failed": 1,
        "cancelled": False, "blocked": "",
        "instances": {
            first.uuid: {"state": "complete", "reason": ""},
            second.uuid: {"state": "partial", "reason": "一个目录无权限"},
            third.uuid: {"state": "failed", "reason": "确认主机指纹超时"},
        },
    })
    assert "完整 1、部分 1" in panel.status.text()
    panel.details_button.click()
    assert all(uuid in panel.batch_details.toPlainText() for uuid in (second.uuid, third.uuid))
    panel.retry_selection.click()
    assert panel._selected_ids() == [second.uuid, third.uuid]
    panel.close()
    app.processEvents()


def test_can_go_past_first_page_in_both_preview_and_search(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    source = instance("d9d74196c3-551baa5a")
    InventoryArchive(store.root).save(source, {
        "roots": ["/root/test"], "partial": False, "warnings": [],
        "entries": [{"path": f"/root/test/demo{number}.txt", "type": "file", "size_bytes": 0, "mtime": None}
                    for number in range(5)],
    })
    monkeypatch.setattr("autodl_fresh.inventory_ui.PAGE_SIZE", 2)
    panel = InventoryPanel(store)
    panel.tabs.setCurrentIndex(1)
    wait_until(app, lambda: panel._active_read is None)
    assert panel.next_page.isEnabled()
    panel.next_page.click()
    wait_until(app, lambda: panel._active_read is None)
    assert panel.files.item(0, 0).text().endswith("demo2.txt")
    panel.query.setText("demo")
    panel.search_button.click()
    wait_until(app, lambda: panel._active_read is None)
    for _ in range(2):
        assert panel.next_page.isEnabled()
        panel.next_page.click()
        wait_until(app, lambda: panel._active_read is None)
    assert panel.files.rowCount() == 1 and panel.files.item(0, 0).text().endswith("demo4.txt")
    assert not panel.next_page.isEnabled()
    panel.close()
    app.processEvents()
