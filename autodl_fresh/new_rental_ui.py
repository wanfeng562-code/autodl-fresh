from PySide6.QtCore import QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from .new_rental import NewRentalOptions
from .new_rental_browser import BILLING, IMAGE_LABELS, ORDER_ID, NewConfig
from .image_picker import ImagePicker, image_key
from .rental import GPU_COUNTS, PENDING_PHASES
from .rental_ui import text
from .widgets import protect_settings_scroll


PREFERENCES = "new-rental-options.json"
DURATION = {"payg": (1, ""), "daily": (6, " 日"), "weekly": (3, " 周"), "monthly": (12, " 月")}


def _combo(options):
    combo = QComboBox()
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(12)
    for label, value in options:
        combo.addItem(label, value)
    return combo


def _spin(low, high, suffix, value=None):
    spin = QSpinBox()
    spin.setRange(low, high)
    spin.setSuffix(suffix)
    spin.setValue(low if value is None else value)
    return spin


class NewRentalPanel(QWidget):
    catalog_requested = Signal(object)
    start_requested = Signal(object)
    stop_requested = Signal()
    resolve_requested = Signal()

    def __init__(self, store):
        super().__init__()
        self.store = store
        self.busy = False
        self.task = store.read("rental-task.json", {})
        self.loaded_key = None
        self.catalog = {}
        self.selected_image = None
        draft = store.read(PREFERENCES, {})
        request = draft.get("request", {})

        layout = QVBoxLayout(self)
        layout.addWidget(text("租用新实例", "title"))
        layout.addWidget(text("在这里选好配置，库存满足时自动提交一笔租用。", "muted"))
        scroller = QScrollArea()
        scroller.setWidgetResizable(True)
        scroller.setFrameShape(QScrollArea.Shape.NoFrame)
        config = QWidget()
        cfg = QVBoxLayout(config)
        cfg.setContentsMargins(0, 0, 10, 0)
        choices = QHBoxLayout()
        choices.setSpacing(12)
        cfg.addLayout(choices)

        hardware = QGroupBox("主机与计费")
        form = QFormLayout(hardware)
        form.setContentsMargins(18, 22, 18, 16)
        self.charge = _combo((label, key) for key, label in BILLING.items())
        self.region = _combo([("西北B区", None)])
        self.count = _combo((f"{n} 卡", n) for n in sorted(GPU_COUNTS))
        self.duration = _spin(1, 12, "", draft.get("duration", 1))
        self.disk = _spin(0, 10000, " GB", draft.get("disk", 0))
        self.gpus = QListWidget()
        self.gpus.setMaximumHeight(112)
        self.gpus.setAccessibleName("GPU 型号")
        form.addRow("计费方式", self.charge)
        form.addRow("地区", self.region)
        form.addRow("GPU 型号", self.gpus)
        form.addRow("", text("未勾选时接受所有型号。", "muted"))
        form.addRow("GPU 数量", self.count)
        form.addRow("额外数据盘", self.disk)
        form.addRow("包期时长", self.duration)
        self.duration_label = form.labelForField(self.duration)
        choices.addWidget(hardware, 1)

        environment = QGroupBox("镜像与优惠券")
        env = QFormLayout(environment)
        env.setContentsMargins(18, 22, 18, 16)
        self.image_kind = _combo((label, key) for key, label in IMAGE_LABELS.items())
        self.community_kind = _combo([("社区镜像", "image"), ("社区应用", "app")])
        self.query = QLineEdit(request.get("query", ""))
        self.query.setPlaceholderText("留空查看热门版本")
        self.image_summary = text("", "muted")
        self.image_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.image_summary.setWordWrap(True)
        image_field = QWidget()
        image_layout = QVBoxLayout(image_field)
        image_layout.setContentsMargins(0, 0, 0, 0)
        image_layout.setSpacing(5)
        image_layout.addWidget(self.image_summary)
        self.image_button = QPushButton("选择镜像…")
        self.image_button.clicked.connect(self._choose_image)
        image_layout.addWidget(self.image_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.coupon = _combo([("不使用优惠券", None)])
        self.option_status = text("读取 AutoDL 选项后即可选择当前账号可用的镜像与优惠券。", "muted")
        self.option_status.setWordWrap(True)
        env.addRow("镜像类型", self.image_kind)
        self.searches = QWidget()
        search_row = QHBoxLayout(self.searches)
        search_row.setContentsMargins(0, 0, 0, 0)
        search_row.addWidget(self.community_kind)
        search_row.addWidget(self.query, 1)
        env.addRow("社区搜索", self.searches)
        self.search_label = env.labelForField(self.searches)
        env.addRow("镜像版本", image_field)
        env.addRow("优惠券", self.coupon)
        env.addRow("", self.option_status)
        choices.addWidget(environment, 1)

        monitoring = QGroupBox("候租设置")
        monitor = QFormLayout(monitoring)
        monitor.setContentsMargins(18, 22, 18, 16)
        self.interval = _spin(1, 3600, " 秒", draft.get("interval", 1))
        self.minutes = _spin(1, 1440, " 分钟", draft.get("minutes", 120))
        monitor.addRow("库存检查间隔", self.interval)
        monitor.addRow("最长候租时间", self.minutes)
        cfg.addWidget(monitoring)
        cfg.addStretch()
        scroller.setWidget(config)
        layout.addWidget(scroller, 1)
        self.config = config
        self.wheel_filter = protect_settings_scroll(config)

        self.consent = QCheckBox("同意按以上配置自动提交一笔租用")
        self.consent.toggled.connect(self._actions)
        layout.addWidget(self.consent)
        actions = QHBoxLayout()
        self.read_button = QPushButton("读取 AutoDL 选项")
        self.read_button.clicked.connect(self._probe)
        self.save_button = QPushButton("保存配置")
        self.save_button.clicked.connect(self._save_only)
        self.start_button = QPushButton("开始候租")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self._start)
        self.stop_button = QPushButton("停止候租")
        self.stop_button.clicked.connect(self._stop)
        for control in (self.read_button, self.save_button, self.start_button, self.stop_button):
            actions.addWidget(control)
        actions.addStretch()
        layout.addLayout(actions)

        self.status = text("", "cardTitle")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        self.summary = text("", "muted")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        self.payment = QPushButton("打开 AutoDL 订单")
        self.payment.clicked.connect(self._payment)
        self.resolve = QPushButton("已在网页核对订单与实例")
        self.resolve.clicked.connect(self.resolve_requested.emit)
        layout.addWidget(self.payment, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.resolve, alignment=Qt.AlignmentFlag.AlignLeft)

        for combo, selection in ((self.charge, request.get("charge")), (self.image_kind, request.get("tab")),
                                 (self.community_kind, request.get("community_kind")), (self.count, draft.get("count"))):
            i = combo.findData(selection)
            if i >= 0:
                combo.setCurrentIndex(i)
        saved_options = draft.get("catalog")
        if isinstance(saved_options, dict) and saved_options.get("regions"):
            self.catalog_ready(saved_options, draft=draft)
            self.option_status.setText("已载入上次保存的配置。需要新选项时可以重新读取。")
        for control in (self.charge, self.region, self.count, self.image_kind, self.community_kind, self.coupon):
            control.currentIndexChanged.connect(self._edited)
        for control in (self.duration, self.disk, self.interval, self.minutes):
            control.valueChanged.connect(self._edited)
        self.query.textEdited.connect(self._edited)
        self.query.returnPressed.connect(self._probe)
        self.gpus.itemChanged.connect(self._edited)
        self._edited()
        self.set_busy(False)
        if self.task.get("kind") == "new":
            self.show_task(self.task)

    def _request(self):
        tab = self.image_kind.currentData()
        return {"charge": self.charge.currentData(), "region": self.region.currentData(), "tab": tab,
                "community_kind": self.community_kind.currentData() if tab == "CodeWithGPU" else None,
                "query": self.query.text().strip() if tab == "CodeWithGPU" else ""}

    def _gpu_names(self):
        return [self.gpus.item(i).text() for i in range(self.gpus.count())
                if self.gpus.item(i).checkState() == Qt.CheckState.Checked]

    def _edited(self, *_):
        self.consent.setChecked(False)
        prepaid = self.charge.currentData() != "payg"
        maximum, suffix = DURATION[self.charge.currentData()]
        with QSignalBlocker(self.duration):
            self.duration.setMaximum(maximum)
            self.duration.setSuffix(suffix)
        self.duration.setVisible(prepaid)
        self.duration_label.setVisible(prepaid)
        community = self.image_kind.currentData() == "CodeWithGPU"
        self.searches.setVisible(community)
        self.search_label.setVisible(community)
        self._actions()

    def _probe(self):
        if self.read_button.isEnabled():
            self.catalog_requested.emit({**self._request(), "models": self._gpu_names(), "count": self.count.currentData()})

    def catalog_ready(self, catalog, *, draft=None):
        prior = draft or {"models": self._gpu_names(), "image": self.selected_image,
                          "coupon": self.coupon.currentData()}
        self.catalog = catalog
        missing_models = set(prior.get("models", ())) - set(catalog["models"])
        previous_coupon = prior.get("coupon")
        missing_coupon = previous_coupon is not None and previous_coupon not in {c["id"] for c in catalog["coupons"]}
        with QSignalBlocker(self.region), QSignalBlocker(self.gpus), QSignalBlocker(self.coupon):
            self.region.clear()
            for region in catalog["regions"]:
                self.region.addItem(region["label"], region["id"])
            self.region.setCurrentIndex(self.region.findData(catalog["region"]))
            self.gpus.clear()
            for model in [*catalog["models"], *sorted(missing_models)]:
                item = QListWidgetItem(model, self.gpus)
                item.setCheckState(Qt.CheckState.Checked if model in prior.get("models", ()) else Qt.CheckState.Unchecked)
                if model in missing_models:
                    item.setToolTip("当前地区暂无此型号。请取消勾选或更换地区。")
            self.coupon.clear()
            self.coupon.addItem("不使用优惠券", None)
            for coupon in catalog["coupons"]:
                self.coupon.addItem(coupon["label"], coupon["id"])
            self.coupon.setCurrentIndex(-1 if missing_coupon else max(0, self.coupon.findData(previous_coupon)))
        image = prior.get("image")
        self.selected_image = next((item for item in catalog["images"] if image and image_key(item) == image_key(image)), None)
        self.loaded_key = self._request()
        if not catalog["coupon_read"]:
            coupon_status = "优惠券读取失败，可重新读取"
        else:
            coupon_status = f'{len(catalog["coupons"])} 张对应计费方式的券，提交前核对适用主机'
        detail = f'{len(catalog["models"])} 种 GPU · {len(catalog["images"])} 个镜像版本 · {coupon_status}'
        if missing_models:
            detail += "。有已勾选的型号当前不可用，请调整勾选。"
        if missing_coupon:
            detail += "。原优惠券未找到，请重新选择。"
        if image and self.selected_image is None:
            detail += "。原镜像版本未找到，请重新选择。"
        self.option_status.setText(detail)
        self._edited()

    def _choose_image(self):
        if not self.image_button.isEnabled():
            return
        dialog = ImagePicker(self, self.catalog["images"], self.image_kind.currentData(), self.selected_image)
        try:
            if dialog.exec() == ImagePicker.DialogCode.Accepted:
                self.selected_image = dialog.selected_image()
                self._edited()
        finally:
            dialog.deleteLater()

    def _actions(self):
        pending = self.task.get("phase") in PENDING_PHASES
        current = self._request() == self.loaded_key
        ready = (current and self.selected_image is not None and self.coupon.currentIndex() >= 0
                 and set(self._gpu_names()).issubset(self.catalog.get("models", ())))
        image = self.selected_image if current else None
        self.image_summary.setText(image["label"] if image else "")
        self.image_summary.setVisible(bool(image))
        self.image_button.setText("更换镜像…" if image else "选择镜像…")
        self.image_button.setEnabled(current and not self.busy and bool(self.catalog.get("images")))
        self.read_button.setEnabled(not self.busy)
        for control in (self.coupon, self.gpus):
            control.setEnabled(current and not self.busy)
        self.save_button.setEnabled(ready and not self.busy)
        self.consent.setEnabled(ready and not self.busy and not pending)
        self.start_button.setEnabled(self.consent.isEnabled() and self.consent.isChecked())
        self.resolve.setVisible(not self.busy and pending and self.task.get("kind") == "new")
        self.payment.setVisible(not self.busy and self.task.get("kind") == "new"
                                and bool(ORDER_ID.fullmatch(self.task.get("order_id") or "")))
        if not self.busy and not current:
            self.option_status.setText("地区、计费或镜像筛选已改变，请读取对应的 AutoDL 选项。" if self.loaded_key
                                       else "读取 AutoDL 选项后即可选择当前账号的镜像与优惠券。")

    def _save(self):
        request = self._request()
        data = {"request": request, "catalog": self.catalog, "models": self._gpu_names(), "image": self.selected_image,
                "coupon": self.coupon.currentData(), "count": self.count.currentData(), "disk": self.disk.value(),
                "duration": self.duration.value(), "interval": self.interval.value(), "minutes": self.minutes.value()}
        try:
            self.store.write(PREFERENCES, data)
        except OSError:
            self.status.setText("无法保存新实例配置，请检查应用数据目录后再试。")
            return None
        return data

    def _save_only(self):
        if self._save():
            self.status.setText("新实例租用配置已保存。")

    def _start(self):
        if not self.start_button.isEnabled():
            return
        data = self._save()
        if data is None:
            return
        request = data["request"]
        region = next(r for r in self.catalog["regions"] if r["id"] == request["region"])
        image = data["image"]
        community = image if request["tab"] == "CodeWithGPU" else None
        config = NewConfig(request["charge"], region["id"], region["label"], tuple(region["signs"]), data["count"],
                           tuple(data["models"]), request["tab"], {} if community else {"image_uuid": image["id"]},
                           data["coupon"], data["duration"], data["disk"], image["label"], community)
        self.start_requested.emit((config, NewRentalOptions(data["interval"], data["minutes"])))

    def _stop(self):
        self.stop_button.setEnabled(False)
        self.stop_requested.emit()

    def set_busy(self, busy, mode="", task=None):
        self.busy = busy
        self.config.setEnabled(not busy)
        self.stop_button.setEnabled(busy and mode in {"new_rental", "new_rental_probe"})
        self.stop_button.setText("停止读取" if mode == "new_rental_probe" else "停止候租")
        if busy and mode == "new_rental_probe":
            self.status.setText("正在后台读取 AutoDL 选项…")
        if not busy:
            self.consent.setChecked(False)
        if task is not None:
            self.task = task
        self._actions()

    def show_task(self, task):
        if task.get("kind") == "new":
            self.task = task
        config = task.get("configuration")
        self.summary.setText(
            f"{config['计费']} · {config['地区']} · {config['GPU']} × {config['卡数']} 卡 · "
            f"扩容 {config['额外数据盘 GB']} GB · {config['镜像']}" if config else ""
        )
        message = task["message"]
        if not self.busy and task["phase"] == "monitoring":
            message = "上次候租已中断，可使用已保存的配置重新开始。"
        self.status.setText(message)
        self._actions()

    def _payment(self):
        order = self.task.get("order_id") or ""
        if ORDER_ID.fullmatch(order):
            QDesktopServices.openUrl(QUrl(f"https://www.autodl.com/order-detail/{order}"))
