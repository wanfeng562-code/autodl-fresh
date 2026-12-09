import json
import threading
from dataclasses import replace

import pytest

from autodl_fresh.browser import ActionRejected, AutoDLConsole, ConsoleError, LayoutChanged, SessionExpired
from autodl_fresh.inventory_run import run_inventory
from autodl_fresh.models import DAY, Instance
from autodl_fresh.storage import Settings, Store


FIRST = "d9d74196c3-551baa5a"
SECOND = "abcdefgh-12345678"
COMMAND = "ssh -p 48123 root@connect.westb.autodl.com"


class Console:
    settings = Settings()

    def __init__(self):
        self.rows = {
            FIRST: Instance(FIRST, "实验", "西北B区 / 824机", "已关机", remaining_seconds=4 * DAY, charge="按量计费"),
            SECOND: Instance(SECOND, "实验", "西北B区 / 825机", "运行中", no_gpu=False),
        }
        self.power = []
        self.access = (COMMAND, "fixture-password")
        self.start_error = None

    def scan(self, cancel):
        return list(self.rows.values())

    def get(self, uuid):
        return self.rows[uuid]

    def start_no_gpu(self, uuid, accepted, submitted, *, refresh_all, prepared):
        assert refresh_all
        prepared(self.rows[uuid])
        submitted()
        self.power.append(("start", uuid))
        if self.start_error:
            raise self.start_error
        self.rows[uuid] = replace(self.rows[uuid], status="运行中", no_gpu=True)
        accepted()

    def wait(self, uuid, predicate, label):
        current = self.get(uuid)
        if not predicate(current):
            raise ConsoleError(label)
        return current

    def stop(self, uuid):
        self.power.append(("stop", uuid))
        self.rows[uuid] = replace(self.rows[uuid], status="已关机", no_gpu=False, remaining_seconds=15 * DAY - 60)

    def inventory_connection(self, uuid):
        return self.rows[uuid], *self.access


def run(console, store, *, ids=(FIRST, SECOND), collect=None, manual=None, cancel=None):
    reports, logs = [], []

    def fake_collect(instance, command, password, *, require_identity):
        assert (command, password) == (COMMAND, "fixture-password")
        return {"entries": [{"path": "/root/model.pt"}], "require_identity": require_identity}

    summary = run_inventory(console, store, ids, collect or fake_collect,
                            lambda row, result: reports.append((row.uuid, row.region, result)),
                            cancel or threading.Event(), logs.append, manual_access=manual)
    assert "fixture-password" not in repr(logs) + repr(reports)
    return summary, reports


def test_inventory_same_name_different_hosts_keeps_running_job_and_restores_owned_instance(tmp_path):
    console, store = Console(), Store(tmp_path)
    summary, reports = run(console, store, ids=[FIRST, SECOND, FIRST])
    assert (summary["saved"], summary["partial"], summary["failed"], summary["cancelled"]) == (2, 0, 0, False)
    assert all(item["state"] == "complete" for item in summary["instances"].values())
    assert [(uuid, region) for uuid, region, data in reports] == [(FIRST, "西北B区 / 824机"), (SECOND, "西北B区 / 825机")]
    assert not any(data["require_identity"] for uuid, region, data in reports)
    assert console.power == [("start", FIRST), ("stop", FIRST)]
    assert not store.pending()


def test_cancel_while_reading_stops_owned_instance_and_skips_remaining_ids(tmp_path):
    console, store, cancel = Console(), Store(tmp_path), threading.Event()

    def collect(*args, **kwargs):
        cancel.set()
        raise ConsoleError("读取已停止")

    summary, reports = run(console, store, collect=collect, cancel=cancel)
    assert (summary["saved"], summary["partial"], summary["failed"], summary["cancelled"]) == (0, 0, 0, True)
    assert all(item["state"] == "not_started" for item in summary["instances"].values())
    assert not reports and not store.pending()
    assert console.power == [("start", FIRST), ("stop", FIRST)]


def test_partial_scan_and_refused_credentials_report_each_instance_and_continue(tmp_path):
    console = Console()
    console.access = (COMMAND, "")
    summary, reports = run(console, Store(tmp_path), manual=lambda row, command: (
        None if row.uuid == FIRST else (command, "fixture-password")
    ), collect=lambda *args, **kwargs: {"entries": [], "partial": True, "warnings": ["一个目录不可读"]})
    assert (summary["saved"], summary["partial"], summary["failed"], summary["cancelled"]) == (1, 1, 1, False)
    assert summary["instances"][FIRST]["state"] == "failed"
    assert summary["instances"][SECOND] == {"state": "partial", "reason": "一个目录不可读"}
    assert [row[0] for row in reports] == [SECOND]
    assert console.power == [("start", FIRST), ("stop", FIRST)]


@pytest.mark.parametrize("known_endpoint,same", [(True, True), (True, False), (False, True)])
def test_manual_connection_bound_to_site_endpoint_or_strict_remote_identity(tmp_path, known_endpoint, same):
    console = Console()
    console.access = (COMMAND if known_endpoint else "", "")
    def manual(row, default):
        return COMMAND if same else COMMAND.replace("48123", "48124"), "fixture-password"
    summary, reports = run(console, Store(tmp_path), ids=[SECOND], manual=manual)
    assert (summary["saved"], summary["failed"]) == ((1, 0) if same else (0, 1))
    if reports:
        assert reports[0][2]["require_identity"] is (not known_endpoint)
    assert not console.power


@pytest.mark.parametrize("uuid,ready,saved,attempts", [(FIRST, True, 1, 2), (SECOND, True, 0, 1), (FIRST, False, 0, 10)])
def test_only_owned_cold_boot_retries_ssh_startup_with_bounded_wait(tmp_path, monkeypatch, uuid, ready, saved, attempts):
    from autodl_fresh.inventory_ssh import InventorySSHNotReady

    console, cancel = Console(), threading.Event()
    elapsed, calls = [], []
    monkeypatch.setattr("autodl_fresh.inventory_run.monotonic", lambda: sum(elapsed))
    monkeypatch.setattr(cancel, "wait", lambda seconds: elapsed.append(seconds))

    def collect(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1 or not ready:
            raise InventorySSHNotReady("SSH 启动中")
        return {"entries": []}

    summary, _ = run(console, Store(tmp_path), ids=[uuid], collect=collect, cancel=cancel)
    assert summary["saved"] == saved and len(calls) == attempts
    assert console.power == ([("start", FIRST), ("stop", FIRST)] if uuid == FIRST else [])


def test_uncertain_start_is_kept_and_stops_batch_and_restart_never_duplicates(tmp_path):
    console, store = Console(), Store(tmp_path)
    console.start_error = ConsoleError("连接提前结束")
    for _ in range(2):
        with pytest.raises(ConsoleError, match="未确认"):
            run(console, store)
        assert store.pending()["phase"] == "submitted" and store.pending()["purpose"] == "inventory"
    assert console.power == [("start", FIRST)]


def test_known_rejection_skips_instance_and_recovery_closes_only_acknowledged_owned_instance(tmp_path):
    console, store = Console(), Store(tmp_path)
    console.start_error = ActionRejected("无卡模式不可用")
    summary, reports = run(console, store)
    assert summary["failed"] == 1 and [r[0] for r in reports] == [SECOND] and not store.pending()
    store.set_pending({"uuid": FIRST, "purpose": "inventory", "phase": "accepted", "before_seconds": DAY,
                       "retention_days": 15, "refresh_all": True})
    console.rows[FIRST] = replace(console.rows[FIRST], status="运行中", no_gpu=True)
    console.power.clear()
    summary, reports = run(console, store, ids=[SECOND])
    assert summary["saved"] == 1 and console.power == [("stop", FIRST)] and not store.pending()


def test_existing_user_no_gpu_instance_can_be_audited_without_stopping_it(tmp_path):
    console = Console()
    console.rows[SECOND] = replace(console.rows[SECOND], no_gpu=True)
    summary, reports = run(console, Store(tmp_path))
    assert [r[0] for r in reports] == [SECOND]
    assert summary["failed"] == 1 and summary["saved"] == 1 and not console.power


def test_shutdown_failure_keeps_report_and_journal_and_blocks_next_instance(tmp_path, monkeypatch):
    console, store, saved = Console(), Store(tmp_path), []

    def failed_stop(uuid):
        raise ConsoleError("关机未确认")

    monkeypatch.setattr(console, "stop", failed_stop)
    with pytest.raises(ConsoleError, match="关机未确认"):
        run_inventory(console, store, [FIRST, SECOND], lambda *args, **kwargs: {"entries": []},
                      lambda row, data: saved.append(row.uuid), threading.Event(), lambda msg: None)
    assert saved == [FIRST]
    assert store.pending()["phase"] == "accepted" and store.pending()["uuid"] == FIRST


def test_browser_binds_masked_row_to_exact_id_in_its_ordinary_list_response():
    from playwright.sync_api import sync_playwright
    from test_browser import FakeSite

    site = FakeSite()
    page_number = 2
    selected = site.items[2]["uuid"]
    other = site.items[3]["uuid"]
    records = [{"uuid": other, "status": "running", "ssh_command": COMMAND, "root_password": "other"},
               {"uuid": selected, "status": "running", "ssh_command": COMMAND, "root_password": "selected"}]
    render = site.render

    def delayed_render(page):
        markup = json.dumps(render(page).split("<script>")[0])
        return ("<body><script>fetch('/api/v1/instance',{method:'POST',headers:{'Content-Type':'application/json'},"
                f"body:JSON.stringify({{page_index:{page}}})}}).then(r=>r.json()).then(() => "
                f"document.body.insertAdjacentHTML('beforeend',{markup}));</script></body>")

    site.render = delayed_render
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page()
            page.route("**/*", site.route)
            page.route("**/api/v1/instance", lambda route: route.fulfill(json={"code": "Success", "data": {"list": records}}))
            c = AutoDLConsole(page, Settings(console_url="http://127.0.0.1:18937/console/instance/list"))
            c.locations[selected] = page_number
            row, command, password = c.inventory_connection(selected)
            assert row.uuid == selected and (command, password) == (COMMAND, "selected")
            records.append(dict(records[-1]))
            with pytest.raises(LayoutChanged, match="不一致"):
                c.inventory_connection(selected)
            page.route("**/api/v1/instance", lambda route: route.fulfill(status=403, json={}))
            with pytest.raises(SessionExpired, match="权限"):
                c.inventory_connection(selected)
        finally:
            browser.close()
