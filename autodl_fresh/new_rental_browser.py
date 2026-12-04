"""Drive the official new-instance form in an isolated browser work page."""
from dataclasses import dataclass, replace
import re
import time
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from .browser import ActionRejected, ConsoleError, InventoryUnavailable, LayoutChanged, SessionExpired
from .rental import StockLost
from .rental_browser import CloneConsole


BILLING = {"payg": "按量计费", "daily": "包日", "weekly": "包周", "monthly": "包月"}
IMAGE_FIELDS = (
    "image_uuid", "image_cuda", "image_arch", "cg_type", "cg_image_id", "cg_image_uuid",
    "cg_application_uuid", "cg_application_info",
)
IMAGE_LABELS = {"basicImage": "基础镜像", "customImage": "我的镜像", "CodeWithGPU": "社区镜像"}
ORDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,79}")
MACHINE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
GIB = 1024**3


# Element Plus renders some option IDs as labels only. Read the currently
# mounted form's typed values and use the same update callbacks as its controls.
# The component bridge never calls payment, inventory or order endpoints.
FORM = r"""({action, value}) => {
    const app = document.querySelector('#app'), root = document.querySelector('.create-wrap');
    if (!app?._vnode || !root) return null;
    const nodes = [], seen = new Set();
    function visit(n) {
        if (!n || typeof n !== 'object' || seen.has(n)) return;
        seen.add(n);
        if (n.props) nodes.push(n);
        visit(n.component?.subTree);
        visit(n.suspense?.activeBranch);
        if (Array.isArray(n.children)) n.children.forEach(visit);
    }
    visit(app._vnode);
    // Vue fragments anchor some Element Plus widgets to an empty text node.
    const inside = (n, selector) =>
        (n.el?.nodeType === 1 ? n.el : n.el?.parentElement)?.closest(selector);
    const pick = test => {
        const found = nodes.filter(test);
        // Wrapper VNodes may forward the same props. Deduplicate their DOM roots.
        return new Set(found.map(n => n.el)).size === 1 ? found[0].props : null;
    };
    const nameOf = n => n.type?.__name || n.type?.name;
    const tabs = pick(n => typeof n.props['onUpdate:modelValue'] === 'function'
        && Array.isArray(n.props.options) && n.props.options.some(o => o.value === 'basicImage')
        && n.props.options.some(o => o.value === 'customImage') && inside(n, '.create-wrap'));
    const imageUI = pick(n => n.props.type === 'create-instance'
        && typeof n.props['onUpdate:image_uuid'] === 'function' && inside(n, '.create-wrap'));
    const filter = pick(n => n.props.image && typeof n.props.onFilterChange === 'function'
        && inside(n, '.list-filter'));
    const coupon = pick(n => n.props.totalPrice && typeof n.props['onUpdate:modelValue'] === 'function'
        && (n.type?.__name === 'select-coupon' || n.type?.name === 'select-coupon'));
    const duration = pick(n => inside(n, '.rent-deadline') && typeof n.props['onUpdate:modelValue'] === 'function'
        && Array.isArray(n.props.options));
    const disk = pick(n => inside(n, '.data-disk') && n.props.class === 'disk-size'
        && typeof n.props['onUpdate:modelValue'] === 'function');
    const enumValue = (element) => element?.value || '';
    const charge = enumValue([...root.querySelectorAll('input[type=radio]:checked')]
        .find(e => ['payg','daily','weekly','monthly'].includes(e.value)));
    const regionGroup = [...root.querySelectorAll('.list-filter .filter-item')]
        .filter(e => e.classList.contains('second-region') || e.querySelector('.filter-label')?.textContent.includes('选择地区'));
    const region = regionGroup.flatMap(e => [...e.querySelectorAll('input[type=radio]:checked')])[0];
    const regionOptions = nodes.flatMap(n => inside(n, '.list-filter') && Array.isArray(n.props.options)
        ? n.props.options : []).filter(o => Array.isArray(o.region_sign));
    const regionOption = regionOptions.find(o => o.value === region?.value);
    const countGroup = [...root.querySelectorAll('.list-filter .filter-item')]
        .find(e => e.querySelector('.filter-label')?.textContent.includes('GPU数量'));
    const expanded = !!root.querySelector('.data-disk input[type=checkbox]:checked');
    if (!tabs || !filter || !coupon || !charge || !region || !regionOption || !countGroup) return null;
    const cascade = () => pick(n => n.props.value === 'label_name' && Array.isArray(n.props.options)
        && typeof n.props.onChange === 'function' && inside(n, '.basic-image'));
    const privateImages = () => pick(n => n.props['value-key'] === 'image_uuid' && Array.isArray(n.props.options)
        && n.props['onUpdate:modelValue'] && inside(n, '.custom-image'));
    function baseLeaves(items, path=[], result=[]) {
        for (const item of items) {
            if (item.disabled || item.disable) continue;
            const next=[...path,item.label_name];
            if (item.label_name?.uuid) result.push({id:item.label_name.uuid, path:next,
                label:[...path,item.label || item.label_name.v].join(' / ')});
            if (Array.isArray(item.children)) baseLeaves(item.children,next,result);
        }
        return result;
    }
    function communityVersions() {
        const results=[];
        for (const n of nodes) {
            const name=nameOf(n), p=n.props;
            if (!['cgimage-item','cgapp-item'].includes(name) || !p.image || typeof p.onConfirm !== 'function') continue;
            const i=p.image, kind=name==='cgapp-item' ? 'app' : 'image';
            const id=kind==='app' ? i.id : i.uuid;
            for (const version of (kind==='app' ? i.version_info : i.children) || []) {
                const v=kind==='app' ? version.image_version : version.version;
                if (!id || v == null) continue;
                results.push({p,i,version,item:{id:String(id),kind,version:String(v),
                    label:(i.name || i.uuid || id)+' / v'+v}});
            }
        }
        return results;
    }
    if (action === 'catalog') {
        const regions=Object.values(Object.fromEntries(regionOptions.filter(o=>!o.hidden && !o.disable && !o.disabled)
            .map(o=>[o.value,{id:o.value,label:o.region_name || o.label || o.value,signs:o.region_sign}])));
        const gpuGroup=[...root.querySelectorAll('.list-filter .filter-item')]
            .find(e=>e.querySelector('.filter-label')?.textContent.includes('GPU型号'));
        const models=[...(gpuGroup?.querySelectorAll('input[type=checkbox]') || [])]
            .map(e=>e.value).filter(v=>v && v!=='false' && v!=='true');
        const baseControl=cascade();
        const accelerator_name=String(baseControl?.title?.[3] || '').replace(/版本$/, '');
        const basic=baseLeaves(baseControl?.options || []).map(({id,label,path})=>({
            id,label, framework:String(path[0] || ''), framework_version:String(path[1] || ''),
            python_target:String(path[2] || ''), accelerator:String(path[3]?.v || ''),
            accelerator_name
        }));
        const personal=(privateImages()?.options || []).filter(i=>i.image_uuid && !i.disabled)
            .map(i=>({id:i.image_uuid,label:i.name || i.image_uuid}));
        return {region:region.value,regions,models,tab:tabs.modelValue,
                images:tabs.modelValue==='basicImage' ? basic : tabs.modelValue==='customImage' ? personal
                    : communityVersions().map(x=>x.item)};
    }
    if (action === 'community-open') {
        const search=pick(n=>nameOf(n)==='cgimage-search' && typeof n.props['onUpdate:modelValue']==='function');
        if (!search) return false;
        if (!search.modelValue) search['onUpdate:modelValue'](true);
        return true;
    }
    if (action === 'community-select') {
        const entry=communityVersions().find(({item})=>item.id===value.id && item.kind===value.kind
            && item.version===value.version);
        if (!entry) return false;
        entry.p.onUpdateImage(entry.i,entry.version);
        entry.p.onConfirm();
        return true;
    }
    if (action === 'coupons') {
        const store=app.__vue_app__?.config?.globalProperties?.$store;
        if (!store || !Array.isArray(store.state?.coupon?.userCouponList)) return false;
        store.dispatch('getUserCouponList');
        return true;
    }
    if (action === 'read') return {
        charge, region: region.value, region_signs: regionOption.region_sign,
        region_label: regionOption.region_name || regionOption.label || region.value,
        count: Number(countGroup.querySelector('input:checked')?.value),
        models: [...root.querySelectorAll('.list-filter input[type=checkbox]:checked')]
            .map(e=>e.value).filter(v=>v !== 'false' && v !== 'true'),
        tab: tabs.modelValue, image: JSON.parse(JSON.stringify(filter.image)),
        coupon: coupon.modelValue ?? null, duration: Number(duration?.modelValue || 1),
        expand: expanded ? Number(disk?.modelValue || 0) : 0,
    };
    if (action === 'tab') {
        tabs['onUpdate:modelValue'](value);
        if (typeof tabs.onChange === 'function') tabs.onChange(value);
        return true;
    }
    if (action === 'image') {
        if (!imageUI) return false;
        if (tabs.modelValue === 'basicImage') {
            const control=cascade();
            const selection=baseLeaves(control?.options || []).find(i=>i.id===value.image_uuid)?.path;
            if (!selection) return false;
            control['onUpdate:modelValue'](selection);
            control.onChange(selection);
            return true;
        }
        if (tabs.modelValue === 'customImage') {
            const select = privateImages();
            const option = select?.options.find(o => o.image_uuid === value.image_uuid);
            if (!option) return false;
            for (const update of [select['onUpdate:modelValue']].flat()) update(option);
            return true;
        }
        for (const [k, v] of Object.entries(value)) {
            if (typeof imageUI['onUpdate:' + k] === 'function') imageUI['onUpdate:' + k](v);
        }
        return true;
    }
    if (action === 'duration') {
        if (!duration?.options.some(x => +x.value === value && !x.disabled && !x.disable)) return false;
        duration['onUpdate:modelValue'](value);
        return true;
    }
    if (action === 'disk' && disk && Number(disk.max) >= value) {
        disk['onUpdate:modelValue'](value);
        return true;
    }
    return false;
}"""


@dataclass(frozen=True)
class NewConfig:
    charge: str
    region: str
    region_label: str
    region_signs: tuple
    count: int
    models: tuple
    tab: str
    image: dict
    coupon: int | None
    duration: int
    expand: int
    image_label: str = ""
    community: dict | None = None

    def summary(self):
        return {"计费": BILLING[self.charge], "地区": self.region_label, "GPU": "、".join(self.models) or "全部型号",
                "卡数": self.count, "额外数据盘 GB": self.expand,
                "镜像": self.image_label or self.image.get("cg_application_uuid") or self.image.get("image_uuid"),
                "优惠券": self.coupon is not None, "租用时长": self.duration}

    def price_matches(self, price, machine):
        return (price.get("machine_id"), price.get("charge_type"), price.get("num"),
                price.get("expand_data_disk", 0), price.get("duration"), price.get("coupon_id_list", [])) == (
                    machine, self.charge, self.count, self.expand * GIB,
                    self.duration, [] if self.coupon is None else [self.coupon])

    def image_matches(self, info):
        application = self.tab == "CodeWithGPU" and self.image.get("cg_type") == "app"
        key = {"basicImage": "base_image_uuid", "customImage": "private_image_uuid",
               "CodeWithGPU": "cg_application_uuid" if application else "reproduction_uuid"}[self.tab]
        expected = self.image.get("cg_application_uuid" if application else "image_uuid")
        if not expected or info.get(key) != expected:
            return False
        if any(info.get(k) for k in {"base_image_uuid", "private_image_uuid", "reproduction_uuid",
                                     "cg_application_uuid"} - {key}):
            return False
        if application:
            selected = self.image.get("cg_application_info") or {}
            sent = info.get("cg_application_info") or {}
            return bool(selected.get("current_version_id")) and all(
                sent.get(k) == selected.get(k) for k in ("current_version_id", "image_id"))
        return self.tab != "CodeWithGPU" or info.get("reproduction_id") == self.image.get("cg_image_id")


class NewRentalConsole(CloneConsole):
    CREATE_PATH = "/create"

    def __init__(self, console, cancel):
        super().__init__(console)
        self.cancel = cancel
        self.preview_body = None
        self.hosts = {}
        self.skip_until = {}
        self.page.route("**/api/v1/order/**", self._guard_order)

    def _assert_page(self):
        self.console._check_origin()
        url = urlsplit(self.page.url)
        if url.path.rstrip("/") != self.CREATE_PATH or url.query:
            raise LayoutChanged("已离开普通容器的新实例租用页，请重新打开配置。")

    def prepare_new(self):
        self.console.open()
        self.page.get_by_role("button", name="租用新实例", exact=True).click()
        self.page.wait_for_url(lambda url: urlsplit(url).path.rstrip("/") == self.CREATE_PATH)
        self._assert_page()
        self.page.locator(self.ROOT).wait_for(state="visible")

    def read_catalog(self, request):
        self._wait_table()
        current = self._form("catalog")
        if not current or not current["regions"]:
            raise InventoryUnavailable("AutoDL 地区列表尚未加载，请重新读取。")
        region = next((r for r in current["regions"] if r["id"] == request.get("region")), None)
        if region is None and not request.get("region"):
            region = next((r for r in current["regions"] if r["label"] == "西北B区"), current["regions"][0])
        if region is None:
            raise LayoutChanged("所选地区已不在 AutoDL 列表，请重新选择地区。")
        config = NewConfig(request["charge"], region["id"], region["label"], tuple(region["signs"]), 1, (),
                           request["tab"], {}, None, 1, 0)
        self.apply_filters(config)
        region_options = self._form("catalog") or {}
        models = tuple(name for name in request.get("models", ()) if name in region_options.get("models", ()))
        if models or request.get("count", 1) != 1:
            config = replace(config, models=models, count=request.get("count", 1))
            self.apply_filters(config)
        self._image_tab(config.tab)
        if config.tab == "CodeWithGPU":
            self._open_community(request["community_kind"], request.get("query", ""))
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            self._check_cancel(self.cancel)
            current = self._form("catalog")
            if current and current["region"] == config.region and current["tab"] == config.tab and current["images"]:
                break
            self.page.wait_for_timeout(150)
        if not current or current["region"] != config.region or current["tab"] != config.tab:
            raise InventoryUnavailable("地区或镜像列表暂未加载，请重新读取。")
        if config.tab == "CodeWithGPU":
            for item in current["images"]:
                item["query"] = request.get("query", "")
        current["coupons"], current["coupon_read"] = self._read_coupons(config.charge)
        return current

    def _read_coupons(self, charge):
        try:
            with self.page.expect_response(
                lambda r: urlsplit(r.url)[:2] == urlsplit(self.console.settings.console_url)[:2]
                and urlsplit(r.url).path == "/api/v1/user_coupon"
                and r.request.method == "POST",
                timeout=6000,
            ) as event:
                if not self._form("coupons"):
                    raise InventoryUnavailable("优惠券列表组件未加载。")
            response = event.value
            if response.status in {401, 403}:
                raise SessionExpired("优惠券查询登录已失效，请重新登录。")
            payload = response.json()
            data = payload.get("data") if isinstance(payload, dict) else None
            if response.status != 200 or not isinstance(data, dict) or not isinstance(data.get("list"), list):
                return [], False
        except (PlaywrightError, ValueError, TypeError, AttributeError, InventoryUnavailable):
            return [], False
        category = "payg" if charge == "payg" else "prepay"
        result = []
        for row in data["list"]:
            if not isinstance(row, dict) or type(row.get("id")) is not int:
                continue
            coupon = row.get("coupon")
            if not isinstance(coupon, dict) or coupon.get("use_charge_type") != category:
                continue
            label = str(coupon.get("title") or "优惠券")[:150]
            expiry = str(coupon.get("valid_end") or row.get("valid_end") or "")[:19]
            result.append({"id": row["id"], "label": f"{label} · {expiry}" if expiry else label})
        return result, True

    def _image_tab(self, tab):
        selected = self._form("read")
        if not selected:
            raise InventoryUnavailable("网页镜像配置区尚未就绪。")
        if selected["tab"] != tab:
            self._form("tab", tab)
            self.page.wait_for_timeout(100)

    def _open_community(self, kind, query):
        dialog = self.page.locator(".cg-image-dialog:visible")
        suffix = "application" if kind == "app" else "image"
        parameters = urlsplit(self.console.settings.console_url)
        path = f"/api/v1/{suffix}/codewithgpu/" + ("list" if query else "runtime_week")

        def matching(response):
            url = urlsplit(response.url)
            return url[:2] == parameters[:2] and url.path == path

        if not dialog.count():
            # Vue can open the selector automatically when this tab mounts.
            with self.page.expect_response(matching, timeout=12000) as event:
                if not self._form("community-open"):
                    raise InventoryUnavailable("AutoDL 社区镜像选择器尚未就绪。")
                self._community_controls(dialog, kind, query)
            self._check_community_response(event.value)
        else:
            field = dialog.locator('.cg-image-search input[placeholder]')
            option = dialog.locator(f'input[type=radio][value="{kind}"]')
            if field.input_value() != query or not option.is_checked():
                with self.page.expect_response(matching, timeout=12000) as event:
                    self._community_controls(dialog, kind, query)
                self._check_community_response(event.value)
        self.page.wait_for_timeout(200)

    def _community_controls(self, dialog, kind, query):
        dialog.wait_for(state="visible")
        self._click_input(dialog.locator(f'input[type=radio][value="{kind}"]'))
        field = dialog.locator('.cg-image-search input[placeholder]')
        if field.input_value() != query:
            field.fill(query)

    @staticmethod
    def _check_community_response(response):
        if response.status in {401, 403}:
            raise SessionExpired("社区镜像登录态已失效，请重新登录。")
        if response.status != 200 or response.json().get("code") != "Success":
            raise InventoryUnavailable("社区镜像列表暂未成功，请重新读取。")

    def _machine_body(self):
        try:
            return self.machine_latest.post_data_json or {} if self.machine_latest else {}
        except (ValueError, PlaywrightError):
            return {}

    def _machine_request(self, request):
        if urlsplit(request.url).path == self.MACHINE_PATH:
            try:
                if (request.post_data_json or {}).get("machine_id"):
                    return  # The form also queries its currently selected host.
            except (ValueError, TypeError, AttributeError, PlaywrightError):
                pass
        super()._machine_request(request)

    def _observe_quote(self, response):
        super()._observe_quote(response)
        if response.request is self.price_latest and self.price_key:
            self.preview_body = response.request.post_data_json

    def _observe_idle_sort(self, response, payload):
        super()._observe_idle_sort(response, payload)
        body = self._machine_body()
        if body.get("page_index") in {None, 1}:
            self.hosts.clear()
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("list"), list):
            self.hosts.update({row["machine_id"]: row for row in data["list"]
                               if isinstance(row, dict) and isinstance(row.get("machine_id"), str)})

    def _form(self, action, value=None):
        self._assert_page()
        return self.page.evaluate(FORM, {"action": action, "value": value})

    def _request_matches(self, config):
        body = self._machine_body()
        return (body.get("charge_type") == config.charge
                and set(body.get("region_sign_list", ())) == set(config.region_signs)
                and set(body.get("gpu_type_name", ())) == set(config.models)
                and body.get("gpu_idle_num") == config.count)

    def _host_matches(self, machine, config, model=None):
        host = self.hosts.get(machine, {})
        name = host.get("gpu_name")
        idle = host.get("gpu_idle_num")
        return (host.get("region_sign") in config.region_signs and isinstance(name, str) and bool(name)
                and (model is None or name == model) and (not config.models or name in config.models)
                and type(idle) is int and idle >= config.count)

    def _filter_input(self, kind, value):
        selector_value = self.page.evaluate("s=>CSS.escape(String(s))", value)
        return self.page.locator(self.FILTER).locator(f'input[type="{kind}"][value={selector_value}]')

    def _click_input(self, control):
        if control.count() != 1 or not control.is_enabled():
            raise LayoutChanged("已保存的租用筛选项不再可用，请重新配置。")
        if not control.is_checked():
            control.locator("xpath=ancestor::label[1]").click()

    def _ready_inventory(self, config):
        self._wait_table()
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self._check_cancel(self.cancel)
            if self._request_matches(config) and self.machine_loaded is self.machine_latest:
                return
            self.page.wait_for_timeout(100)
        raise InventoryUnavailable("未收到所选地区、计费方式、型号及卡数对应的库存")

    def _restore_filters(self, config):
        self._new_table_round()
        self.page.reload(wait_until="domcontentloaded")
        self.apply_filters(config)

    def apply_filters(self, config):
        self._assert_page()
        self.page.locator(self.FILTER).wait_for(state="visible")
        region = self._filter_input("radio", config.region)
        region.locator("xpath=ancestor::label[1]").wait_for(state="visible")
        self._click_input(region)
        charge = self.page.locator(self.ROOT).locator(f'input[type=radio][value="{config.charge}"]')
        # The create page owns one billing selector outside the machine filters.
        self._click_input(charge)
        if config.models:
            self._filter_input("checkbox", config.models[0]).locator("xpath=ancestor::label[1]").wait_for(state="visible")
        self._set_models(config.models)
        count = self.page.locator(self.FILTER).locator(".filter-item").filter(has_text="GPU数量")
        self._click_input(count.locator(f'input[type=radio][value="{config.count}"]'))
        self._ready_inventory(config)

    def find_host(self, config, *, refresh):
        try:
            now = time.monotonic()
            self.skip_until = {host: end for host, end in self.skip_until.items() if end > now}
            if refresh:
                self._restore_filters(config)
            elif not self._request_matches(config):
                self.apply_filters(config)
            self._ready_inventory(config)
            header = self.page.locator(self.TABLE).locator(".el-table__header-wrapper th").nth(self._headers()["idle"])
            descending = header.locator(".sort-caret.descending")
            if descending.count() == 1 and "descending" not in (header.get_attribute("class") or ""):
                baseline = self.machine_sequence
                descending.click()
                self._wait_table(after=baseline)
            rows = self.page.locator(self.TABLE).locator(self.ROWS)
            columns = self._stock_columns()
            for _ in range(300):
                self._ready_inventory(config)
                snapshot = rows.evaluate_all("""(rows, cols)=>rows.map(row=>{
                    const r=row.querySelector('input[type=radio]');
                    return [r?.value,r?.disabled || !!r?.closest('.is-disabled'),row.cells[cols.gpu]?.innerText,
                            row.cells[cols.idle]?.innerText];
                })""", columns)
                for machine, disabled, model, idle in snapshot:
                    n = re.fullmatch(r"\s*(\d+)\s*/\s*\d+\s*", idle or "")
                    name = (model or "").split("\n")[0].strip()
                    if (machine and machine not in self.skip_until and MACHINE_ID.fullmatch(machine)
                            and not disabled and n and int(n[1]) >= config.count
                            and self._host_matches(machine, config, name)):
                        return machine
                if self.sorted_idle_floor is not None and self.sorted_idle_floor < config.count:
                    return None
                before = self.machine_sequence
                self.page.locator(self.TABLE).locator(".el-table__body-wrapper").evaluate(
                    "e=>{e.scrollTop=e.scrollHeight;e.dispatchEvent(new Event('scroll'))}")
                self.page.wait_for_timeout(250)
                if self.machine_sequence == before:
                    return None
            return None
        except PlaywrightTimeoutError as exc:
            self._assert_page()
            raise InventoryUnavailable("库存页面暂未加载完成") from exc

    def _stock_columns(self):
        headers = self._headers()
        return {"gpu": headers["gpu"], "idle": headers["idle"]}

    def _incompatible_host(self, machine, message):
        self.skip_until[machine] = time.monotonic() + 30
        raise InventoryUnavailable(message)

    def _restore_coupon(self, machine, config):
        if config.coupon is None:
            raise LayoutChanged("页面自动选中了优惠券，与你确认的配置不同，请核对。")
        card = self.page.locator(self.ROOT).locator(".card").filter(
            has=self.page.locator(".label").get_by_text(re.compile(r"^优惠券[：:]$")))
        card.locator(".el-select").click()
        coupon = self.page.locator(f'.selectWrap:visible input[type=radio][value="{config.coupon}"]')
        try:
            coupon.locator("xpath=ancestor::label[1]").wait_for(state="visible", timeout=2500)
        except PlaywrightTimeoutError:
            self._incompatible_host(machine, "当前主机无法使用指定优惠券，正在寻找其他主机")
        if coupon.count() != 1 or not coupon.is_enabled():
            self._incompatible_host(machine, "当前主机无法使用指定优惠券，正在寻找其他主机")
        self._click_input(coupon)

    def configure_host(self, machine, config):
        try:
            return self._configure_host(machine, config)
        except PlaywrightTimeoutError as exc:
            self._assert_page()
            raise InventoryUnavailable("选机或恢复下单配置暂未完成") from exc

    def _configure_host(self, machine, config):
        self._assert_page()
        row = self._machine_row(machine)
        if not row.locator("input[type=radio]").is_checked():
            row.click()
        host_count = self.page.locator(".gpu-num")
        if host_count.count():
            gpu = host_count.locator(f'input[type=radio][value="{config.count}"]')
            if gpu.count() != 1 or not gpu.is_enabled():
                self._incompatible_host(machine, "当前主机暂不支持指定卡数，正在寻找其他主机")
            self._click_input(gpu)
        if config.expand:
            expansion = self.page.locator(".data-disk .needExpand input[type=checkbox]")
            self._click_input(expansion)
            if not self._form("disk", config.expand):
                self._incompatible_host(machine, "当前主机无法满足指定扩容量，正在寻找其他主机")
        if config.charge != "payg" and not self._form("duration", config.duration):
            self._incompatible_host(machine, "当前主机无法满足指定租期，正在寻找其他主机")
        current = self._form("read")
        if not current:
            raise InventoryUnavailable("主机配置区仍在更新")
        self._image_tab(config.tab)
        if config.community:
            config = replace(config, image=self._apply_community(config.community))
        else:
            deadline = time.monotonic() + 10
            while not self._form("image", config.image):
                self._check_cancel(self.cancel)
                if time.monotonic() >= deadline:
                    self._incompatible_host(machine, "当前主机未加载到指定镜像，正在寻找其他主机")
                self.page.wait_for_timeout(125)
        self.page.wait_for_timeout(100)
        current = self._form("read")
        if current and current["coupon"] != config.coupon:
            self._restore_coupon(machine, config)
        deadline = time.monotonic() + self.QUOTE_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            self._check_cancel(self.cancel)
            if self.price_auth_failed:
                raise SessionExpired("AutoDL 登录态已过期，请重新登录。")
            if self.price_key and self.preview_body and config.price_matches(self.preview_body, machine):
                return config
            self.page.wait_for_timeout(100)
        raise InventoryUnavailable("未收到与主机、计费、租期、优惠券及磁盘匹配的最新报价")

    def _apply_community(self, choice):
        self._open_community(choice["kind"], choice.get("query", ""))
        selected = self._form("community-select", choice)
        if not selected:
            self._open_community(choice["kind"], choice["id"])
            if not self._form("community-select", choice):
                raise InventoryUnavailable("当前主机未加载到指定社区镜像版本")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self._check_cancel(self.cancel)
            value = (self._form("read") or {}).get("image", {})
            if choice["kind"] == "app":
                info = value.get("cg_application_info") or {}
                match = (value.get("cg_application_uuid") and str(info.get("image_id")) == choice["id"]
                         and str(info.get("current_version")) == choice["version"])
            else:
                match = value.get("cg_image_id") and value.get("image_uuid") == f"{choice['id']}:v{choice['version']}"
            if match and not self.page.locator(".cg-image-dialog:visible").count():
                return {key: value[key] for key in IMAGE_FIELDS if key in value}
            self.page.wait_for_timeout(125)
        raise InventoryUnavailable("AutoDL 未确认所选社区镜像版本，正在等待其他可用主机")

    def _guard_order(self, route):
        req = route.request
        url = urlsplit(req.url)
        if req.method in {"GET", "HEAD"} or url.path == self.PRICE_PATH:
            route.fallback()
            return
        attempt = self.order_attempt
        if attempt and not self.cancel.is_set() and not attempt["forwarded"] and (
                req.method == "POST" and url.path == attempt["path"]
                and url[:2] == urlsplit(self.console.settings.console_url)[:2]):
            try:
                data = req.post_data_json
                info, price = data["instance_info"], data["price_info"]
                config, machine = attempt["config"], attempt["machine"]
                if (not any(data.get(k) for k in ("instance_uuid", "clone_code"))
                        and not info.get("copy_data_disk_after_clone")
                        and info.get("machine_id") == machine and info.get("charge_type") == config.charge
                        and info.get("req_gpu_amount") == config.count and info.get("expand_data_disk", 0) == config.expand * GIB
                        and config.price_matches(price, machine) and config.image_matches(info)):
                    attempt["forwarded"] = req
                    route.fallback()
                    return
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
        route.abort()

    def submit_new(self, machine, config, submitted):
        self._assert_page()
        self._check_cancel(self.cancel)
        current = self._form("read")
        if not current or (current["charge"], current["region"], current["count"], set(current["models"])) != (
                config.charge, config.region, config.count, set(config.models)):
            raise StockLost("网页上的租用筛选已变化")
        if (not self._request_matches(config) or not self._host_matches(machine, config)
                or not self._machine_row(machine).locator("input[type=radio]").is_checked()):
            raise StockLost("主机或库存筛选已变化")
        path = "/api/v1/order/instance/create/" + ("payg" if config.charge == "payg" else "prepay")
        attempt = {"path": path, "machine": machine, "config": config, "forwarded": None}
        self.order_attempt = attempt
        try:
            submitted()
            name = "创建并开机" if config.charge == "payg" else "提交订单"
            with self.page.expect_response(
                lambda r: attempt["forwarded"] is not None and r.request == attempt["forwarded"],
                timeout=self.RESPONSE_TIMEOUT,
            ) as event:
                self.page.locator(".pay-wrap").get_by_role("button", name=name, exact=True).click(timeout=2500)
            response = event.value
            payload = response.json()
            if response.status != 200 or not isinstance(payload, dict) or not isinstance(payload.get("code"), str):
                raise ConsoleError("平台响应无法确认")
            data = payload.get("data")
            if payload["code"] == "Success":
                identifier = data if config.charge == "payg" else data.get("uuid") if isinstance(data, dict) else None
                pattern = self.console.ID_RE if config.charge == "payg" else ORDER_ID
                if isinstance(identifier, str) and pattern.fullmatch(identifier):
                    return identifier
                raise ConsoleError("平台未返回可核验的新实例或订单编号")
            if data not in (None, "", {}, []):
                raise ConsoleError("平台拒绝响应含有结果数据")
            if self._stock_rejection(payload["code"], payload.get("msg")):
                raise StockLost("平台未接受本次创建，目标主机库存可能已变化")
            code = re.sub(r"[^A-Za-z0-9_.-]", "", payload["code"])[:60]
            if code == "OrderUnpaidMoreThanThree":
                raise ActionRejected("账户未付款订单已达到平台上限，请先到 AutoDL 处理已有订单。")
            raise ActionRejected(f"平台拒绝创建（{code or '未知原因'}），请核对余额、权限与镜像。")
        except PlaywrightTimeoutError as exc:
            if attempt["forwarded"] is None:
                raise ActionRejected("网页未发出与确认配置一致的订单，请检查页面校验或余额提示。") from exc
            raise ConsoleError("创建响应超时") from exc
        finally:
            self.order_attempt = None
