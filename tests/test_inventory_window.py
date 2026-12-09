from contextlib import nullcontext
import time

import pytest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit

from autodl_fresh import inventory_ssh, worker
from autodl_fresh.models import Instance, RunReport
from autodl_fresh.storage import Store
from autodl_fresh.ui import MainWindow


@pytest.mark.parametrize(("auto_trust", "has_address"), [(False, True), (True, True), (True, False)])
def test_panel_runs_worker_handles_instance_scoped_ssh_questions_and_indexes_reports(
    tmp_path, monkeypatch, auto_trust, has_address
):
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    store.write("auth.json", {})
    sources = [Instance("d9d74196c3-551baa5a", name="实验", region="西北B区 / 824机", status="运行中"),
               Instance("d9d74196c4-551baa5b", name="实验", region="西北B区 / 777机", status="运行中")]
    by_id = {item.uuid: item for item in sources}
    connection_calls, collected, answered = [], [], []

    class Console:
        settings = store.settings()

        def scan(self, cancel):
            return sources

        def get(self, uuid):
            return by_id[uuid]

        def inventory_connection(self, uuid):
            connection_calls.append(uuid)
            command = "ssh -p 12345 root@fixture.seetacloud.com"
            if uuid == sources[0].uuid:
                return by_id[uuid], command if has_address else "", ""
            return by_id[uuid], command, "platform-pass"

    def read_files(access, roots, cancel, progress):
        collected.append((access.expected_uuid, access.password, tuple(roots)))
        assert access.require_identity == (access.expected_uuid == sources[0].uuid and not has_address)
        assert access.confirm_host("fixture.seetacloud.com:12345", "ssh-ed25519", "SHA256:test")
        return {"roots": roots, "partial": False, "warnings": [],
                "entries": [{"path": "/root/项目/weights.pth", "type": "file", "size_bytes": 4096, "mtime": None}]}

    monkeypatch.setattr(worker, "browser_session", lambda *args, **kwargs: nullcontext((Console(), None)))
    monkeypatch.setattr(inventory_ssh, "collect_inventory", read_files)
    window = MainWindow(store)
    window.timer.stop()
    panel = window.inventory_panel
    try:
        window._receive_report(RunReport(instances=sources, scan_complete=True))
        window.nav.setCurrentRow(window.stack.indexOf(panel))
        panel.select_all.click()
        panel.roots.setPlainText("/root/项目\n/root/autodl-tmp")
        panel.auto_trust_host.setChecked(auto_trust)
        panel.consent.setChecked(True)
        panel.start_button.click()
        assert window.worker and window.worker.mode == "inventory" and panel.stop_button.isEnabled()
        deadline = time.monotonic() + 12
        while window.worker is not None and time.monotonic() < deadline:
            app.processEvents()
            dialog = window.inventory_dialog
            if dialog and dialog.isVisible():
                text = dialog.findChild(QLabel).text()
                uuid = next(item.uuid for item in sources if item.uuid in text and item.region in text)
                fields = dialog.findChildren(QLineEdit)
                if fields:
                    command, password = fields
                    assert command.isReadOnly() == has_address
                    if has_address:
                        assert command.text() == "ssh -p 12345 root@fixture.seetacloud.com"
                    else:
                        command.setText("ssh -p 12345 root@fixture.seetacloud.com")
                    assert password.echoMode() == QLineEdit.EchoMode.Password
                    password.setText("manual-pass")
                else:
                    assert "SHA256:test" in text
                answered.append((uuid, bool(fields)))
                dialog.accept()
            time.sleep(.01)
        assert window.worker is None
        assert connection_calls == list(by_id)
        expected = [(sources[0].uuid, True)]
        if not auto_trust or not has_address:
            expected.append((sources[0].uuid, False))
        if not auto_trust:
            expected.append((sources[1].uuid, False))
        assert answered == expected
        assert collected == [(sources[0].uuid, "manual-pass", ("/root/项目", "/root/autodl-tmp")),
                             (sources[1].uuid, "platform-pass", ("/root/项目", "/root/autodl-tmp"))]
        assert {s["instance_id"] for s in panel.summaries} == set(by_id)
        assert panel.catalog.rowCount() == 2 and not panel.stop_button.isEnabled()
        assert "已保存 2 份" in panel.status.text()
        for path in tmp_path.rglob("*"):
            if path.is_file() and path.suffix in {".md", ".json", ".log"}:
                text = path.read_text(encoding="utf-8")
                assert "manual-pass" not in text and "platform-pass" not in text
    finally:
        if window.worker is not None:
            window._cancel()
            window.worker.wait(5000)
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()
