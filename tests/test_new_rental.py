from dataclasses import replace
import threading
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from autodl_fresh.browser import AutoDLConsole, ConsoleError
from autodl_fresh.new_rental import NewRentalOptions, run_new_rental
from autodl_fresh.new_rental_browser import NewConfig, NewRentalConsole
from autodl_fresh.rental import StockLost, confirm_rental_result
from autodl_fresh.storage import Settings, Store


BASE = NewConfig("payg", "westDC", "西北B区", ("west-E",), 1, (), "basicImage",
                 {"image_uuid": "base-test", "image_cuda": "12.4"}, None, 1, 0)


def _choose_first_image(panel):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from autodl_fresh.image_picker import ImagePicker

    assert panel.image_button.isEnabled()
    handled = []

    def choose():
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, ImagePicker):
            dialog.table.selectRow(0)
            handled.append(True)
            dialog.confirm.click()
        elif dialog:
            dialog.reject()

    QTimer.singleShot(0, choose)
    panel.image_button.click()
    assert handled


def test_stock_rejection_rechecks_but_ambiguous_response_blocks_duplicate(tmp_path):
    calls = []
    store = Store(tmp_path)
    cancel = threading.Event()

    def find(config, *, refresh):
        calls.append(refresh)
        return "fixture-host"

    def submit(machine, config, submitted):
        submitted()
        if len(calls) == 1:
            raise StockLost("库存已变化")
        raise ConsoleError("响应不确定")

    adapter = SimpleNamespace(find_host=find, configure_host=lambda *_: None, submit_new=submit)
    result = run_new_rental(adapter, store, BASE, NewRentalOptions(), cancel, lambda _: None)
    assert result["phase"] == "uncertain" and calls == [False, True]
    with pytest.raises(ConsoleError, match="上一次"):
        run_new_rental(adapter, store, BASE, NewRentalOptions(), cancel, lambda _: None)
    assert confirm_rental_result(store, "new_checked", expected=result)["phase"] == "resolved"


def test_no_stock_until_cancel_submits_nothing(tmp_path):
    cancel = threading.Event()
    def find(*args, **kwargs):
        cancel.set()
        return None
    result = run_new_rental(SimpleNamespace(find_host=find), Store(tmp_path), BASE,
                            NewRentalOptions(), cancel, lambda _: None)
    assert result["phase"] == "cancelled" and result["attempts"] == 1


def test_prepaid_order_is_saved_for_payment_and_finishes_the_task(tmp_path):
    store = Store(tmp_path)
    calls = []

    def submit(machine, config, submitted):
        assert config.charge == "weekly"
        submitted()
        calls.append(machine)
        return "fixture-order-001"

    adapter = SimpleNamespace(find_host=lambda *args, **kwargs: "host1",
                              configure_host=lambda *_: None, submit_new=submit)
    result = run_new_rental(adapter, store, replace(BASE, charge="weekly"), NewRentalOptions(),
                            threading.Event(), lambda _: None)
    assert (result["phase"], result["order_id"], result["target_uuid"]) == ("order_ready", "fixture-order-001", "")
    assert calls == ["host1"] and store.read("rental-history.json")[0] == result


def test_desktop_configuration_persists_exact_choices_and_blocks_missing_coupon(tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from autodl_fresh.new_rental_ui import NewRentalPanel

    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path)
    panel = NewRentalPanel(store)
    catalog = {"region": "westDC", "regions": [
        {"id": "westDC", "label": "西北B区", "signs": ["west-E"]},
        {"id": "beijingDC", "label": "北京B区", "signs": ["beijing-B"]},
    ], "models": ["RTX 4090", "RTX 4090D"], "images": [{"id": "private-test", "label": "实验镜像"}],
        "coupon_read": True, "coupons": [{"id": 3197, "label": "测试按包期券"}]}
    panel.charge.setCurrentIndex(panel.charge.findData("weekly"))
    panel.image_kind.setCurrentIndex(panel.image_kind.findData("customImage"))
    panel.catalog_ready(catalog)
    assert not panel.start_button.isEnabled()
    panel.gpus.item(1).setCheckState(Qt.CheckState.Checked)
    panel.count.setCurrentIndex(panel.count.findData(2))
    _choose_first_image(panel)
    panel.coupon.setCurrentIndex(1)
    panel.duration.setValue(3)
    panel.disk.setValue(20)
    panel.interval.setValue(2)
    panel.consent.setChecked(True)
    requests = []
    panel.start_requested.connect(requests.append)
    panel.start_button.click()
    config, options = requests[0]
    assert config == NewConfig("weekly", "westDC", "西北B区", ("west-E",), 2, ("RTX 4090D",), "customImage",
                               {"image_uuid": "private-test"}, 3197, 3, 20, "实验镜像")
    assert options.interval_seconds == 2

    restored = NewRentalPanel(store)
    assert restored.coupon.currentData() == 3197 and not restored.start_button.isEnabled()
    assert restored._gpu_names() == ["RTX 4090D"]
    assert restored.selected_image["id"] == "private-test"
    restored.catalog_ready({**catalog, "coupons": [], "models": ["RTX 4090"]})
    assert restored._gpu_names() == ["RTX 4090D"] and restored.coupon.currentIndex() == -1
    restored.consent.setChecked(True)
    assert not restored.start_button.isEnabled()
    panel.close()
    restored.close()
    app.processEvents()


def test_desktop_start_uses_background_worker_without_a_web_configuration_prompt(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from PySide6.QtWidgets import QApplication
    from autodl_fresh import new_rental_browser, worker
    from autodl_fresh.ui import MainWindow
    import time

    store = Store(tmp_path)
    store.write("auth.json", {"cookies": [], "origins": []})
    events = []
    catalog = {"region": "westDC", "regions": [{"id": "westDC", "label": "西北B区", "signs": ["west-E"]}],
               "models": ["RTX 4090"], "images": [{"id": "base-test", "label": "PyTorch"}],
               "coupon_read": True, "coupons": []}

    @contextmanager
    def session(settings, store, **kwargs):
        assert settings.browser_visibility == "background" and settings.headless
        events.append("background")
        yield SimpleNamespace(), None

    class FakeAdapter:
        def __init__(self, console, cancel):
            pass

        def prepare_new(self):
            events.append("open")

        def read_catalog(self, request):
            events.append("read")
            assert request["charge"] == "payg"
            return catalog

        def find_host(self, config, *, refresh):
            events.append(("stock", refresh, config.region, config.models))
            return "host1" if refresh else None

        def configure_host(self, machine, config):
            events.append(("configure", config.count, config.expand, config.image["image_uuid"]))
            return config

        def submit_new(self, machine, config, submitted):
            submitted()
            events.append("submitted")
            return "fixtureid-11223344"

    def wait_for_job(app, window):
        deadline = time.monotonic() + 5
        while window.worker and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert window.worker is None

    monkeypatch.setattr(worker, "browser_session", session)
    monkeypatch.setattr(worker.BrowserWorker, "_refresh_saved_login", lambda *args: None)
    monkeypatch.setattr(new_rental_browser, "NewRentalConsole", FakeAdapter)
    app = QApplication.instance() or QApplication([])
    window = MainWindow(store)
    window.timer.stop()
    try:
        panel = window.new_rental_panel
        panel.read_button.click()
        wait_for_job(app, window)
        _choose_first_image(panel)
        panel.disk.setValue(20)
        panel.consent.setChecked(True)
        panel.start_button.click()
        wait_for_job(app, window)
        assert events == ["background", "open", "read", "background", "open", ("stock", False, "westDC", ()),
                          ("stock", True, "westDC", ()), ("configure", 1, 20, "base-test"), "submitted"]
        assert "fixtureid-11223344" in panel.status.text()
        assert store.read("rental-task.json")["phase"] == "completed"
    finally:
        if window.worker:
            window._cancel()
            window.worker.wait(5000)
        window._quitting = True
        window.tray.hide()
        window.close()
        app.processEvents()


@pytest.mark.parametrize("charge", ["payg", "weekly"])
def test_create_guard_only_accepts_one_exact_matching_order(charge):
    config = replace(BASE, charge=charge, coupon=3197, duration=2, expand=20)
    path = f"/api/v1/order/instance/create/{'payg' if charge == 'payg' else 'prepay'}"
    body = {
        "instance_info": {"machine_id": "host1", "charge_type": charge, "req_gpu_amount": 1,
                          "base_image_uuid": "base-test", "expand_data_disk": 20 * 1024**3},
        "price_info": {"machine_id": "host1", "charge_type": charge, "num": 1, "expand_data_disk": 20 * 1024**3,
                       "duration": 2, "coupon_id_list": [3197]},
    }
    events = []
    adapter = object.__new__(NewRentalConsole)
    adapter.console = SimpleNamespace(settings=Settings())
    adapter.cancel = threading.Event()
    adapter.order_attempt = {"path": path, "config": config, "machine": "host1", "forwarded": None}

    def route(method, url, data):
        return SimpleNamespace(request=SimpleNamespace(method=method, url="https://www.autodl.com" + url,
                                                       post_data_json=data),
                               fallback=lambda: events.append("allow"), abort=lambda: events.append("abort"))

    adapter._guard_order(route("POST", path, {**body, "clone_code": "source-copy"}))
    adapter._guard_order(route("POST", path, {**body, "price_info": {**body["price_info"], "coupon_id_list": []}}))
    adapter._guard_order(route("POST", path, {**body, "instance_info": {**body["instance_info"], "base_image_uuid": "old"}}))
    adapter._guard_order(route("PUT", "/api/v1/order/pay", body))
    adapter._guard_order(route("POST", path, body))
    adapter._guard_order(route("POST", path, body))
    assert events == ["abort", "abort", "abort", "abort", "allow", "abort"]


PAGE = r"""
<div id="app"><main class="create-wrap">
  <label><input name=bill type=radio value=payg checked>按量计费</label>
  <section class="select-server"><div class="list-filter">
    <div class="filter-item"><span class="filter-label">选择地区:</span>
      <label><input name=region type=radio value=westDC checked>西北B区</label></div>
    <div class="filter-item"><span class="filter-label">GPU型号:</span>
      <label><input type=checkbox value="RTX 4090">RTX 4090</label></div>
    <div class="filter-item"><span class="filter-label">GPU数量:</span>
      <label><input name=count type=radio value=1 checked>1</label></div>
  </div></section>
  <div class="machine-table"><div class="el-table__header-wrapper"><table><thead><tr>
    <th>ID</th><th>算力型号/显存</th><th>空闲GPU</th><th>价格</th>
  </tr></thead></table></div><div class="el-table__body-wrapper"><table><tbody></tbody></table></div></div>
  <div id=tabs></div><div id=coupon></div><div class="basic-image"><div id=cascade></div></div>
  <div class="pay-wrap"><button>创建并开机</button></div>
</main></div>
<script>
const body = {
    page_index: 1, charge_type:'payg', region_sign_list:['west-E'], gpu_idle_num:1, gpu_type_name:[]
};
const options = [
    {label_name:'PyTorch', children:[{label_name:'2.5', children:[
      {label_name:'3.12', children:[{label_name:{uuid:'base-test',v:'12.4'}}]}
    ]}]}
];
function post(path,data) {
    return fetch('/api/v1/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})
      .then(r=>r.json());
}
const by = selector => document.querySelector(selector);
const image = {image_uuid: sessionStorage.getItem('fixture_image') || '', image_cuda:'12.4'};
const leaf = (sel,props={},type={}) => ({el:by(sel),props,type});
const noop = () => {};
by('#app')._vnode={children:[
    leaf('.list-filter',{image,onFilterChange:noop}),
    leaf('.filter-item',{options:[{value:'westDC',region_sign:['west-E'],label:'西北B区'}]}),
    leaf('#tabs',{modelValue:'basicImage',options:[{value:'basicImage'},{value:'customImage'}],'onUpdate:modelValue':noop}),
    leaf('#coupon',{modelValue:null,totalPrice:{},'onUpdate:modelValue':noop},{__name:'select-coupon'}),
    leaf('.basic-image',{type:'create-instance','onUpdate:image_uuid':v=>image.image_uuid=v}),
    leaf('#cascade',{value:'label_name',options,'onUpdate:modelValue':noop,onChange:v=>image.image_uuid=v[3].uuid})
]};
// Seeta's cascader is a fragment anchored to a text node.
const imageAnchor=document.createTextNode('');
by('.basic-image').prepend(imageAnchor);
by('#app')._vnode.children.at(-1).el=imageAnchor;
const price = {machine_id:'host1', charge_type:'payg',num:1,expand_data_disk:0,duration:1,coupon_id_list:[]};
async function inventory() {
    body.gpu_type_name = by('input[type=checkbox]').checked ? ['RTX 4090'] : [];
    const result=await post('user/machine/list',body);
    by('tbody').innerHTML = result.data.list.map(o =>
       '<tr class="el-table__row"><td><label><input type=radio value=host1></label></td>'
       +'<td>RTX 4090</td><td>'+o.gpu_idle_num+' / 8</td><td>￥1/时</td></tr>').join('');
    by('tbody tr').onclick = () => {
        by('tbody input').checked=true;
        post('order/price/preview',price);
    };
}
by('input[type=checkbox]').addEventListener('change',inventory);
by('button').onclick=()=>post('order/instance/create/payg',{
    instance_info:{machine_id:'host1',charge_type:'payg',req_gpu_amount:1,base_image_uuid:image.image_uuid,
                   expand_data_disk:0},
    price_info:price
});
inventory();
</script>
"""


@pytest.mark.parametrize("selected", [False, True])
def test_browser_reloads_stock_and_restores_gpu_and_image_before_creating(tmp_path, selected):
    events = []
    visits = 0

    def site(route):
        nonlocal visits
        from urllib.parse import urlsplit
        path = urlsplit(route.request.url).path
        if path == "/console/instance/list":
            route.fulfill(body='<button onclick="location.href=\'/create\'">租用新实例</button>',
                          content_type="text/html; charset=utf-8")
        elif path == "/create":
            visits += 1
            route.fulfill(body=PAGE, content_type="text/html; charset=utf-8")
        elif path.endswith("/user/machine/list"):
            events.append(route.request.post_data_json["gpu_type_name"])
            host = {"machine_id": "host1", "gpu_name": "RTX 4090", "region_sign": "west-E",
                    "gpu_idle_num": 0 if visits == 1 else 2}
            route.fulfill(json={"code": "Success", "data": {"list": [host]}})
        elif path.endswith("price/preview"):
            route.fulfill(json={"code": "Success", "data": {"discount_list": [
                {"product_type": "instance", "origin_price": 1000, "total_reduction": 0},
            ]}})
        elif path.endswith("instance/create/payg"):
            data = route.request.post_data_json
            events.append(data)
            route.fulfill(json={"code": "Success", "data": "fixtureid-11223344"})
        else:
            route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(4000)
            page.route("**/*", site)
            console = AutoDLConsole(page, Settings(console_url="http://127.0.0.1:18937/console/instance/list"))
            console.open = lambda: page.goto(console.settings.console_url)
            cancel = threading.Event()
            adapter = NewRentalConsole(console, cancel)
            adapter.prepare_new()
            config = replace(BASE, models=("RTX 4090",) if selected else ())
            adapter.apply_filters(config)
            metadata = adapter._form("catalog")["images"][0]
            assert (metadata["id"], metadata["framework"], metadata["python_target"], metadata["accelerator"]) == (
                "base-test", "PyTorch", "3.12", "12.4",
            )
            assert adapter.find_host(config, refresh=False) is None
            match = adapter.find_host(config, refresh=True)
            assert visits == 2 and match == "host1"
            assert events[-1] == (["RTX 4090"] if selected else [])
            assert adapter._form("read")["image"]["image_uuid"] == ""
            adapter.configure_host(match, config)
            assert adapter.submit_new(match, config, lambda: None) == "fixtureid-11223344"
            assert [e["instance_info"]["base_image_uuid"] for e in events if isinstance(e, dict)] == ["base-test"]
        finally:
            browser.close()
