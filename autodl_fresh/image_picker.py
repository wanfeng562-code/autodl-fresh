"""Search and compare exact image versions from the already loaded catalog."""

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)


def image_key(image):
    return image.get("kind"), image.get("id"), image.get("version")


def image_columns(image, basic):
    label = image["label"]
    if not basic:
        version = image.get("version")
        if version:
            suffix = f" / v{version}"
            return label.removesuffix(suffix), str(version)
        return (label,)

    # Saved catalogs from 0.8.2 only contain the platform's display label.
    legacy = label.split(" / ", maxsplit=3)
    if len(legacy) < 3 and "framework" not in image:
        return label, "", "", "", ""
    framework, version, target, accelerator = (legacy + ["", "", "", ""])[:4]
    target = image.get("python_target") or target
    python, sep, distro = target.partition("(")
    runtime = image.get("accelerator") or accelerator
    runtime_name = image.get("accelerator_name", "")
    if runtime_name and runtime and not runtime.casefold().startswith(runtime_name.casefold()):
        runtime = f"{runtime_name} {runtime}"
    return (image.get("framework") or framework, image.get("framework_version") or version, python.strip(),
            distro.removesuffix(")").strip() if sep else "", runtime)


class ImagePicker(QDialog):
    def __init__(self, parent, images, tab, current=None):
        super().__init__(parent)
        self.setWindowTitle("选择镜像")
        self.setMinimumSize(640, 360)
        viewport = self.screen().availableGeometry()
        self.resize(min(920, viewport.width() - 40), min(520, viewport.height() - 48))
        self.basic = tab == "basicImage"
        self.rows = [(image, image_columns(image, self.basic)) for image in images]
        self.visible_rows = []
        self._restore_image = current

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        search_row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setAccessibleName("搜索镜像")
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索框架、版本或系统，例如 pytorch 3.12 12.4" if self.basic else "搜索镜像名称或版本")
        self.search.installEventFilter(self)
        self.search.textChanged.connect(self._render)
        search_row.addWidget(self.search, 1)
        self.clear = QPushButton("清除筛选")
        self.clear.clicked.connect(self._reset_filters)
        search_row.addWidget(self.clear)
        layout.addLayout(search_row)

        self.filters = []
        if self.basic:
            row = QHBoxLayout()
            for title, index in (("框架", 0), ("框架版本", 1), ("Python", 2), ("加速环境", 4)):
                field = QFormLayout()
                field.setContentsMargins(0, 0, 0, 0)
                combo = QComboBox()
                combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                combo.setMinimumContentsLength(4)
                combo.currentIndexChanged.connect(self._render)
                field.addRow(title, combo)
                row.addLayout(field, 1)
                self.filters.append((index, combo))
            layout.addLayout(row)

        columns = ("框架", "框架版本", "Python", "系统", "加速环境") if self.basic else (
            ("镜像名称", "版本") if tab == "CodeWithGPU" else ("镜像名称",))
        self.table = QTableWidget(0, len(columns))
        self.table.setAccessibleName("镜像版本列表")
        self.table.setHorizontalHeaderLabels(columns)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch if self.basic else QHeaderView.ResizeMode.Interactive)
        if not self.basic:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            if len(columns) > 1:
                self.table.setColumnWidth(1, 180)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.itemDoubleClicked.connect(lambda _: self._accept_current())
        layout.addWidget(self.table, 1)

        footer = QHBoxLayout()
        self.match_count = QLabel()
        self.match_count.setObjectName("muted")
        footer.addWidget(self.match_count, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.confirm.setText("使用所选镜像")
        self.confirm.setObjectName("primary")
        self.confirm.setDefault(True)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._accept_current)
        buttons.rejected.connect(self.reject)
        footer.addWidget(buttons)
        layout.addLayout(footer)
        self.search.returnPressed.connect(self._accept_current)
        self._render()
        self.search.setFocus()

    def selected_image(self):
        rows = self.table.selectionModel().selectedRows()
        return self.visible_rows[rows[0].row()][0] if rows else None

    def _accept_current(self):
        if self.selected_image() is not None:
            self.accept()

    def _selection_changed(self):
        self.confirm.setEnabled(self.selected_image() is not None)

    def _reset_filters(self):
        for _, control in self.filters:
            control.blockSignals(True)
            control.setCurrentIndex(0)
            control.blockSignals(False)
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self._render()
        self.search.setFocus()

    def _render(self):
        current = self._restore_image or self.selected_image()
        self._restore_image = None
        rows = self.rows
        for index, control in self.filters:
            old_value = control.currentData()
            choices = dict.fromkeys(cols[index] for _, cols in rows if cols[index])
            control.blockSignals(True)
            control.clear()
            control.addItem("全部", None)
            for value in choices:
                control.addItem(value, value)
            control.setCurrentIndex(max(0, control.findData(old_value)))
            control.blockSignals(False)
            if value := control.currentData():
                rows = [row for row in rows if row[1][index] == value]
        terms = self.search.text().casefold().split()
        if terms:
            searchable = ((row, self._searchable(row)) for row in rows)
            rows = [row for row, haystack in searchable if all(word in haystack for word in terms)]

        self.table.blockSignals(True)
        self.table.clearSelection()
        self.table.setRowCount(len(rows))
        self.visible_rows = rows
        restored = 0 if len(rows) == 1 else -1
        for index, (image, cols) in enumerate(rows):
            for column, value in enumerate(cols):
                cell = QTableWidgetItem(value or "—")
                cell.setToolTip(image["label"])
                self.table.setItem(index, column, cell)
            if current and image_key(image) == image_key(current):
                restored = index
        if restored >= 0:
            self.table.selectRow(restored)
            self.table.scrollToItem(self.table.item(restored, 0))
        else:
            self.table.scrollToTop()
        self.table.blockSignals(False)
        self.match_count.setText(f"{len(rows)} / {len(self.rows)} 个版本" if rows else "没有符合条件的镜像")
        self.clear.setEnabled(bool(terms or any(control.currentData() for _, control in self.filters)))
        self._selection_changed()

    def _searchable(self, row):
        image, cols = row
        details = f'Python {cols[2]} Python{cols[2]} {cols[4].replace(" ", "")}' if self.basic else ""
        return f"{image['label']} {image.get('id', '')} {' '.join(cols)} {details}".casefold()

    def eventFilter(self, watched, event):
        if watched is self.search and event.type() == QEvent.Type.KeyPress and self.visible_rows:
            if event.key() in {Qt.Key.Key_Down, Qt.Key.Key_Up}:
                active = self.table.selectionModel().selectedRows()
                step = 1 if event.key() == Qt.Key.Key_Down else -1
                row = (active[0].row() + step) if active else (0 if step > 0 else len(self.visible_rows) - 1)
                row = min(max(row, 0), len(self.visible_rows) - 1)
                self.table.selectRow(row)
                self.table.scrollToItem(self.table.item(row, 0))
                return True
        return super().eventFilter(watched, event)
