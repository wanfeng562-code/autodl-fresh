from __future__ import annotations

from contextlib import contextmanager
from itertools import chain
import re
import subprocess
import time
from typing import Callable
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from .models import DAY, INSTANCE_ID, Instance, compact, parse_countdown
from .storage import Settings, Store
from .native_browser import NativeBrowser, import_saved_state
from .browser_ui import background_work_window, close_empty_pages, create_work_page, is_empty_page


class ConsoleError(RuntimeError):
    pass


class SessionExpired(ConsoleError):
    pass


class LayoutChanged(ConsoleError):
    pass


class ActionRejected(ConsoleError):
    """Server explicitly rejected an action; no power-on was accepted."""


class InstanceChanged(ActionRejected):
    """The current row no longer meets the refresh conditions."""

    def __init__(self, current: Instance):
        super().__init__("实例状态或释放时间已变化，已跳过开机。")
        self.current = current


class Cancelled(ConsoleError):
    pass


class InventoryUnavailable(ConsoleError):
    """A temporary table read failed before any order was submitted."""


@contextmanager
def browser_session(settings: Settings, store: Store, *, login: bool = False, native=None, window_mode=None,
                    close_browser_on_exit=False):
    settings.validate()
    window_mode = "foreground" if login else window_mode or (
        "foreground" if settings.browser_visibility == "foreground" else "minimized")
    with sync_playwright() as playwright:
        if settings.browser_mode == "native":
            native = native or NativeBrowser(settings, store, window_mode=window_mode)
            newly_started = native.endpoint() is None
            endpoint = native.ensure_open(login=login, chromium_path=playwright.chromium.executable_path)
            browser = playwright.chromium.connect_over_cdp(endpoint, no_defaults=True)
            context = browser.contexts[0]
            context.set_default_timeout(12000)
            context.set_default_navigation_timeout(30000)
            original_empty = [page for page in context.pages if is_empty_page(page)]
            focus_messages = []
            startup = original_empty[0] if newly_started and not login and original_empty else None
            page = None
            console = None
            try:
                page = create_work_page(browser, context,
                                        foreground=not login and window_mode == "foreground",
                                        focus_warning=focus_messages.append, startup_page=startup)
                work_session = context.new_cdp_session(page)
                # Keep requestAnimationFrame/actionability checks working in a
                # background or minimized tab. Apply it only to our work page;
                # the user's visible tabs retain their normal focus state.
                work_session.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
                if not login and window_mode != "foreground":
                    background_work_window(browser, page, hidden=window_mode == "hidden")
                if not login and store.auth_path.exists():
                    import_saved_state(page, context, store)
                console = AutoDLConsole(page, settings)
                console.browser_warnings = focus_messages
                # Remove spare startup tabs as soon as a work tab exists, rather
                # than leaving a visible blank tab for the duration of the job.
                close_empty_pages(context, original_empty, protected=page)
                yield console, context
            finally:
                if close_browser_on_exit and newly_started and native.process is not None:
                    try:
                        browser.new_browser_cdp_session().send("Browser.close")
                    except Exception:
                        pass  # Already closed by the user or browser itself.
                    try:
                        native.finish_owned_process()
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        if console is not None:
                            console.log(f"专用浏览器进程未能确认退出：{exc}")
                else:
                    close_empty_pages(context, original_empty, protected=page)
                    # Non-rental jobs leave other dedicated-browser tabs intact.
                    if page is not None and not page.is_closed():
                        try:
                            page.close()
                        except Exception:
                            pass  # The user may close the ordinary browser themselves.
            return
        channel = None if settings.browser_channel == "chromium" else settings.browser_channel
        try:
            browser = playwright.chromium.launch(
                channel=channel, headless=window_mode == "hidden",
                args=["--disable-extensions", "--disable-sync", "--disable-features=msImplicitSignin",
                      *(["--start-minimized"] if window_mode == "minimized" else [])],
            )
        except Exception as exc:
            raise ConsoleError("浏览器无法启动。请安装所选 Edge / Chrome，或选择 Chromium 并先安装浏览器组件。") from exc
        context = None
        try:
            state = str(store.auth_path) if store.auth_path.exists() else None
            if not state and not login:
                raise SessionExpired("尚未保存登录态，请先点击“登录 AutoDL”。")
            context = browser.new_context(storage_state=state, viewport={"width": 1600, "height": 1000})
            context.set_default_timeout(12000)
            context.set_default_navigation_timeout(30000)
            page = context.new_page()
            session = context.new_cdp_session(page)
            session.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
            if window_mode == "minimized":
                background_work_window(browser, page)
            # Native JS confirm dialogs are NOT used by the supported AutoDL UI.
            # Never silently accept an unfamiliar dialog.
            page.on("dialog", lambda dialog: dialog.dismiss())
            yield AutoDLConsole(page, settings), context
        finally:
            if context is not None:
                context.close()
            browser.close()


def save_auth(context, store: Store) -> None:
    state = context.storage_state(indexed_db=True)
    # Keep authentication limited to AutoDL; do not export unrelated browser state.
    state["cookies"] = [c for c in state["cookies"] if c["domain"].lstrip(".") == "autodl.com"
                        or c["domain"].lstrip(".").endswith(".autodl.com")]
    state["origins"] = [o for o in state["origins"] if urlsplit(o["origin"]).hostname in
                        {"www.autodl.com", "autodl.com"}]
    store.write("auth.json", state)


class AutoDLConsole:
    """DOM-only actions, with passive observation of each power request's acknowledgement.

    Selectors were checked against AutoDL's published Vue/Element Plus frontend.
    Any unrecognised table, dialog, countdown or pagination fails closed.
    """

    # Vue passes `class` both to the wrapper and to its inner el-table.
    # Select the loading-box wrapper so pagination stays in scope and rows aren't duplicated.
    TABLE = ".loading-box.instance-table"
    ROWS = ".el-table__body-wrapper tbody tr.el-table__row"
    ID_RE = INSTANCE_ID

    def __init__(self, page: Page, settings: Settings, log: Callable[[str], None] | None = None):
        self.page = page
        self.settings = settings
        self.log = log or (lambda _: None)
        self.locations: dict[str, int] = {}
        self.scan_progress: Callable[[int, int, int | None], None] | None = None

    def _check_origin(self):
        current = urlsplit(self.page.url)
        if current[:2] != urlsplit(self.settings.console_url)[:2]:
            raise SessionExpired("页面已离开 AutoDL 控制台，请重新登录。")
        if "/login" in current.path:
            raise SessionExpired("登录已过期，请重新登录 AutoDL。")

    def open(self, page_number: int = 1):
        # Fresh unfiltered route: include all statuses, tags and subaccounts.
        url = self.settings.console_url + f"?page_index={page_number}&page_size=10"
        list_url = urlsplit(url)._replace(path="/api/v1/instance", query="").geturl()
        latest_request = finished_request = None

        def started(request):
            nonlocal latest_request, finished_request
            if request.url.partition("?")[0] == list_url and request.method == "POST":
                latest_request, finished_request = request, None

        def finished(request):
            nonlocal finished_request
            if request is latest_request:
                finished_request = request

        def confirmed_empty():
            nonlocal finished_request
            if finished_request is None:
                return False
            request, finished_request = finished_request, None
            try:
                query = request.post_data_json
                if not isinstance(query, dict) or query.get("name") or str(query.get("page_index")) != str(page_number):
                    return False
                response = request.response()
                if not response or response.status != 200:
                    return False
                payload = response.json()
                data = payload.get("data") if isinstance(payload, dict) and payload.get("code") == "Success" else None
                if not isinstance(data, dict) or data.get("list") != []:
                    return False
                total = str(data.get("result_total"))
                # A cached later page may now be past the last page. get()
                # can relocate its target from page one after this read.
                return total.isdecimal() and int(total) <= (page_number - 1) * 10
            except (ValueError, PlaywrightError):
                return False

        self.page.on("request", started)
        self.page.on("requestfinished", finished)
        try:
            self.page.goto(url, wait_until="domcontentloaded")
            self.wait_ready(confirmed_empty)
        finally:
            self.page.remove_listener("request", started)
            self.page.remove_listener("requestfinished", finished)

    def wait_ready(self, confirmed_empty=None):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            self._check_origin()
            if self.page.locator(self.TABLE).count() == 1:
                table = self.page.locator(self.TABLE)
                self._wait_loading()
                if table.locator(self.ROWS).count():
                    return
                if table.locator(".el-table__empty-block").is_visible() and confirmed_empty and confirmed_empty():
                    return
            self.page.wait_for_timeout(200)
        if self.page.locator(self.TABLE).locator(".el-table__empty-block").is_visible():
            raise LayoutChanged("网页暂时显示空表，未能确认本次实例列表已完整返回，请重试。")
        raise LayoutChanged("未找到实例表格。请确认已登录普通“容器实例”，并在网页列设置中显示状态、付费方式、释放时间及操作列。")

    def _wait_loading(self):
        masks = self.page.locator(self.TABLE).locator(".el-loading-mask:visible")
        deadline = time.monotonic() + 30
        while masks.count():
            if time.monotonic() >= deadline:
                raise LayoutChanged("实例列表仍在加载，请检查网络后重试")
            self.page.wait_for_timeout(100)

    @staticmethod
    def _headers(headers: list[str]) -> dict[str, int]:
        result = {}
        for index, header in enumerate(headers):
            label = compact(header)
            if label.startswith("规格详情"):
                result["spec"] = index
            for key, pattern in {"id": "实例ID", "status": "状态", "release": "释放时间", "charge": "付费方式",
                                 "action": "操作", "health": "健康状态"}.items():
                if label.startswith(pattern):
                    result[key] = index
        if not {"id", "status", "release", "charge", "action"}.issubset(result):
            raise LayoutChanged("实例表格缺少必要列。请在 AutoDL 网页的列设置中显示：实例ID、状态、付费方式、释放时间、操作。")
        return result

    def _read_page(self, page_number: int) -> list[Instance]:
        self._check_origin()
        snapshot = self.page.locator(self.TABLE).evaluate("""(table, selector) => ({
            headers: Array.from(table.querySelectorAll('.el-table__header-wrapper th'), cell => cell.innerText),
            rows: Array.from(table.querySelectorAll(selector), row => Array.from(row.cells, cell => cell.innerText))
        })""", self.ROWS)
        headers = self._headers(snapshot["headers"])
        result = []
        for cells in snapshot["rows"]:
            if len(cells) <= max(headers.values()):
                raise LayoutChanged("表格行与表头不匹配，已停止操作。")
            identity = cells[headers["id"]]
            match = self.ID_RE.search(identity)
            if not match:
                raise LayoutChanged("有实例行无法识别唯一 ID，已停止操作。")
            uuid = match[0]
            lines = [line.strip() for line in identity.splitlines() if line.strip()]
            after = identity[match.end():].strip()
            status_text = compact(cells[headers["status"]])
            health = compact(cells[headers["health"]]) if "health" in headers else ""
            status = next((value for value in ("开机中", "关机中", "运行中", "已关机") if value in status_text), "未知")
            release_text = cells[headers["release"]]
            blocked = ""
            all_text = compact(" ".join(cells))
            if any(word in all_text for word in ("下架", "租期截止")):
                blocked = "主机下架倒计时，需人工处理"
            elif any(word in status_text + health for word in ("异常", "失败", "宕机", "错误", "维护", "重置", "迁移", "故障", "离线")):
                blocked = "实例异常或维护中，需人工处理"
            retention = re.search(r"关机(\d+)天后释放", compact(release_text))
            spec = re.search(r"(.+?)\s*\*\s*(\d+)\s*卡", cells[headers["spec"]], re.S) if "spec" in headers else None
            instance = Instance(
                uuid=uuid, name=after, region=lines[0] if lines else "",
                status=status, release_text=release_text,
                remaining_seconds=parse_countdown(release_text), no_gpu="无卡模式" in status_text,
                charge=compact(cells[headers["charge"]]).split("余额")[0], page=page_number,
                blocked_reason=blocked, retention_days=int(retention[1]) if retention else 15,
                gpu_name=spec[1].strip() if spec else "", gpu_count=int(spec[2]) if spec else 0,
            )
            result.append(instance)
        return result

    def _total(self) -> int | None:
        text = " ".join(self.page.locator(self.TABLE).locator(".el-pagination, .el-pagination__total").all_inner_texts())
        match = re.search(r"共\s*(\d+)\s*条", text)
        return int(match[1]) if match else None

    def _pages(self, cancel=None, *, report_progress=False):
        """Start at page one and validate each batch before handing it to the caller."""
        if cancel and cancel.is_set():
            raise Cancelled("已停止检查")
        self.open()
        seen = set()
        total = self._total()
        signatures = set()
        rows = self._read_page(1)
        for page_number in range(1, 1001):
            if cancel and cancel.is_set():
                raise Cancelled("已停止检查")
            signature = tuple(row.uuid for row in rows)
            if signature in signatures and rows:
                raise LayoutChanged("翻页后实例列表没有变化，无法确认已检查所有分页。")
            signatures.add(signature)
            for row in rows:
                if row.uuid in seen:
                    raise LayoutChanged("分页出现重复实例，列表可能发生变化，请重新检查。")
                seen.add(row.uuid)
            if report_progress:
                self.log(f"已读取第 {page_number} 页，共发现 {len(seen)} 个实例")
                if self.scan_progress:
                    self.scan_progress(page_number, len(seen), total)
            yield rows
            next_button = self.page.locator(self.TABLE).locator(".el-pagination .btn-next")
            if not next_button.count():
                if total is None or total > len(seen):
                    raise LayoutChanged("未识别到分页控件，无法证明列表已完整读取。")
                break
            if not next_button.is_enabled() or next_button.get_attribute("aria-disabled") == "true":
                break
            before = signature
            next_button.click()
            deadline = time.monotonic() + 20
            read_error = None
            while time.monotonic() < deadline:
                if cancel and cancel.is_set():
                    raise Cancelled("已停止检查")
                try:
                    self._wait_loading()
                    rows = self._read_page(page_number + 1)
                except (LayoutChanged, PlaywrightTimeoutError) as exc:
                    # A full-page navigation can briefly replace the table and
                    # its headers. Only retry reads, and only while paginating.
                    read_error, rows = exc, []
                except PlaywrightError as exc:
                    if not any(message in str(exc).lower() for message in
                               ("context was destroyed", "cannot find context with specified id", "frame was detached")):
                        raise
                    read_error, rows = exc, []
                if rows and tuple(r.uuid for r in rows) != before:
                    break
                self.page.wait_for_timeout(200)
            else:
                if read_error:
                    raise LayoutChanged(f"翻页后无法读取完整实例表格：{read_error}") from read_error
                raise LayoutChanged("分页加载超时，请检查网络。")
        else:
            raise LayoutChanged("分页数量超过上限，已停止。")
        if total is not None and len(seen) != total:
            raise LayoutChanged(f"网页显示 {total} 个实例，但只读取到 {len(seen)} 个；本轮不执行开关机。")

    def scan(self, cancel=None) -> list[Instance]:
        instances = [item for rows in self._pages(cancel, report_progress=True) for item in rows]
        self.locations = {item.uuid: item.page for item in instances}
        return instances

    def get(self, uuid: str) -> Instance:
        # First try the last known page. On a miss, walk from page one and
        # leave the browser on the page where we found the exact ID.
        pages = self._pages()
        hint = self.locations.get(uuid, 1)
        if hint != 1:
            self.open(hint)
            pages = chain((self._read_page(hint),), pages)
        for rows in pages:
            for instance in rows:
                if instance.uuid == uuid:
                    self._focus_row(uuid)
                    self.locations[uuid] = instance.page
                    return instance
        raise ConsoleError(f"找不到实例 {uuid}，可能列表或账号发生变化。")

    def _row(self, uuid: str):
        # Element Plus puts ID and name in adjacent divs. textContent joins them
        # (e.g. "...e3af4a7bRAMP5"), so regex word boundaries on the whole row fail.
        # Match the ID element itself, then locate its containing table row.
        identity = self.page.get_by_text(uuid, exact=True)
        rows = self.page.locator(self.TABLE).locator(self.ROWS).filter(has=identity)
        if rows.count() != 1:
            raise LayoutChanged(f"无法唯一定位实例 {uuid}，已停止。")
        return rows

    def inventory_connection(self, uuid: str):
        """Observe the control panel's ordinary list read; bind SSH details to the visible running row."""
        endpoint = urlsplit(self.settings.console_url)._replace(path="/api/v1/instance", query="").geturl()
        pages = {}

        def listed(response):
            request = response.request
            if response.url.partition("?")[0] != endpoint or request.method != "POST":
                return
            try:
                query = request.post_data_json
                pages[int(query["page_index"])] = response
            except (TypeError, ValueError, KeyError, PlaywrightError):
                pass

        self.page.on("response", listed)
        try:
            current = self.get(uuid)
        finally:
            self.page.remove_listener("response", listed)
        if current.uuid != uuid or current.status != "运行中" or current.blocked_reason:
            raise ConsoleError(f"{uuid} 当前未处于可核查的运行状态。")
        response = pages.get(current.page)
        command = password = ""
        if response and response.status in {401, 403}:
            raise SessionExpired("当前账户无法读取实例的连接信息，请核对登录状态和权限。")
        if response and response.status == 200:
            try:
                payload = response.json()
            except (ValueError, PlaywrightError):
                payload = None
            if isinstance(payload, dict) and payload.get("code") == "AuthorizeFailed":
                raise SessionExpired("登录已过期，请重新登录后核查实例内容。")
            if isinstance(payload, dict) and payload.get("code") == "Success":
                data = payload.get("data")
                rows = data.get("list") if isinstance(data, dict) else None
                if isinstance(rows, list):
                    matches = [r for r in rows if isinstance(r, dict) and r.get("uuid") == uuid]
                    if len(matches) != 1 or matches[0].get("status") != "running":
                        raise LayoutChanged(f"{uuid} 的页面行与本次列表响应不一致，请重新核查。")
                    row = matches[0]
                    command = row.get("ssh_command")
                    if not isinstance(command, str) or not command.strip() or "*" in command:
                        host, port = row.get("proxy_host"), row.get("ssh_port")
                        command = f"ssh -p {port} root@{host}" if isinstance(host, str) and host and str(port).isdigit() else ""
                    password = row.get("root_password")
                    if not isinstance(password, str) or not password.strip("*"):
                        password = ""
        return current, command.strip(), password

    def _focus_row(self, uuid: str):
        row = self._row(uuid)
        # Center the complete row in all scrolling ancestors, rather than just
        # letting a button click reveal a small part of the row at the edge.
        row.evaluate("element => element.scrollIntoView({block:'center', inline:'nearest', behavior:'instant'})")
        return row

    def _dialog(self, action: str, uuid: str):
        dialog = self.page.locator(".el-message-box:visible")
        dialog.wait_for(state="visible", timeout=8000)
        text = compact(dialog.inner_text())
        if action == "start":
            valid = "确认无卡模式开机吗" in text and "无GPU卡" in text
        else:
            valid = "确认关机吗" in text and uuid in text
        if not valid:
            raise LayoutChanged("出现非预期的确认弹窗，请在浏览器中人工检查；本轮已停止。")
        button = dialog.get_by_role("button", name=re.compile(r"^(确定|确认)$"))
        if button.count() != 1:
            raise LayoutChanged("未识别到唯一的操作确认按钮。")
        return button

    def _submit(self, action: str, uuid: str, button, accepted: Callable[[], None], submitted=None):
        endpoint = "/api/v1/instance/power_on" if action == "start" else "/api/v1/instance/power_off"

        def matches(response):
            request = response.request
            url = urlsplit(response.url)
            origin = urlsplit(self.settings.console_url)
            if (url.scheme, url.netloc, url.path) != (origin.scheme, origin.netloc, endpoint) or request.method != "POST":
                return False
            try:
                body = request.post_data_json
            except Exception:
                return False
            return isinstance(body, dict) and body.get("instance_uuid") == uuid and (action != "start" or body.get("payload") == "non_gpu")

        uncertain = "操作已提交但未能确认平台响应，已保存待核验记录；请重新检查，勿重复开机。"
        try:
            # Observe the website's request, do not directly invoke any private endpoint.
            with self.page.expect_response(matches, timeout=20000) as response_info:
                if submitted:
                    # Persist BEFORE attempting the irreversible confirmation click.
                    # Errors finding the row/menu/dialog are still only preflight.
                    submitted()
                button.click()
            response = response_info.value
            payload = response.json()
        except (PlaywrightError, ValueError) as exc:
            raise ConsoleError(uncertain) from exc
        code = payload.get("code") if isinstance(payload, dict) else None
        if response.status != 200 or not isinstance(code, str) or not code.strip():
            raise ConsoleError(uncertain)
        if code != "Success":
            # Deliberately avoid including full server responses (may contain credentials).
            raise ActionRejected(f"平台拒绝{'无卡开机' if action == 'start' else '关机'}操作（{code}），请在网页检查余额、权限或无卡实例占用。")
        accepted()

    def start_no_gpu(self, uuid: str, accepted: Callable[[], None], submitted=None, *,
                     refresh_all=False, prepared: Callable[[Instance], None] | None = None):
        current = self.get(uuid)
        if not current.eligible(self.settings.threshold_days, refresh_all=refresh_all):
            raise InstanceChanged(current)
        if prepared:
            prepared(current)
        self._row(uuid).get_by_role("button", name="更多", exact=True).click()
        item = self.page.locator(".el-dropdown-menu:visible").get_by_text("无卡模式开机", exact=True)
        item.wait_for(state="visible")
        disabled = item.evaluate("el => !!el.closest('.is-disabled, [aria-disabled=\"true\"]')")
        if disabled:
            raise ActionRejected("该实例的无卡模式开机不可用。")
        item.click()
        self._submit("start", uuid, self._dialog("start", uuid), accepted, submitted)

    def stop(self, uuid: str):
        current = self.get(uuid)
        if current.status == "已关机":
            return
        if current.status != "运行中" or not current.no_gpu:
            raise ConsoleError("待关机实例不是运行中的无卡实例，已停止自动操作。")
        self._row(uuid).get_by_role("button", name="关机", exact=True).click()
        self._submit("stop", uuid, self._dialog("stop", uuid), lambda: None)

    def wait(self, uuid: str, predicate: Callable[[Instance], bool], label: str) -> Instance:
        deadline = time.monotonic() + self.settings.timeout_seconds
        while time.monotonic() < deadline:
            current = self.get(uuid)
            if predicate(current):
                return current
            self.page.wait_for_timeout(self.settings.poll_seconds * 1000)
        raise ConsoleError(f"等待{label}超时（{self.settings.timeout_seconds} 秒），请检查实例 {uuid}。")


def reset_verified(instance: Instance, retention_days: int, before_seconds: int, *, accepted_full_refresh=False) -> bool:
    # An accepted full refresh may begin with an already fresh countdown. The
    # page rounds to minutes, so a verified start/stop need not increase it.
    # Ambiguous/unacknowledged requests ALWAYS retain the strict-increase rule.
    near_full_before = accepted_full_refresh and before_seconds >= retention_days * DAY - 900
    return (instance.status == "已关机" and instance.remaining_seconds is not None
            and instance.remaining_seconds >= retention_days * DAY - 900
            and (instance.remaining_seconds > before_seconds or near_full_before))
