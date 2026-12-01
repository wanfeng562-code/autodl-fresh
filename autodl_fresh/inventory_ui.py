from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QHeaderView, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from .inventory_archive import InventoryArchive
from .models import SHANGHAI


def _label(value, style="muted"):
    label = QLabel(value)
    label.setObjectName(style)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _table(headers, widths):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setWordWrap(False)
    table.setAlternatingRowColors(True)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(40)
    for column, width in enumerate(widths):
        if width is None:
            table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        else:
            table.setColumnWidth(column, width)
    return table


def _cell(text):
    item = QTableWidgetItem(text)
    item.setToolTip(text)
    return item


def _time(value):
    try:
        if isinstance(value, (float, int)):
            stamp = datetime.fromtimestamp(value, SHANGHAI)
        else:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo:
                stamp = stamp.astimezone(SHANGHAI)
        return stamp.strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return "—"


def _size(value):
    if not isinstance(value, int) or value < 0:
        return "—"
    if value < 1024:
        return f"{value} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"


class _SearchSignals(QObject):
    done = Signal(int, object, str)


class _ReadReports(QRunnable):
    """Load report bodies off the UI thread, after the user opens or searches them."""

    def __init__(self, archive, generation, query, summaries):
        super().__init__()
        self.archive = archive
        self.generation = generation
        self.query = query
        self.summaries = summaries
        self.signals = _SearchSignals()

    def run(self):
        limit = 300
        try:
            if self.query:
                rows, truncated = self.archive.search(self.query, self.summaries, limit=limit)
                detail = (f"匹配超过 {limit} 项，显示前 {limit} 项，可缩小关键词。"
                          if truncated else f"在 {len(self.summaries)} 台实例的最新清单中找到 {len(rows)} 项。")
            else:
                summary = self.summaries[0]
                report = self.archive.read(summary)
                entries = report["entries"]
                rows = [dict(item, instance_id=summary["instance_id"], name=summary["name"], region=summary["region"])
                        for item in entries[:limit]]
                detail = f"{summary['region']} · {summary['instance_id']} · {len(entries)} 项"
                if len(entries) > limit:
                    detail += f"，当前预览前 {limit} 项，可搜索或打开完整报告"
                if summary["partial"]:
                    detail += " · 部分完成"
                clues = report.get("clues", {})
                if clues:
                    detail += "\n" + "  ·  ".join(f"{title} {group['count']} 项" for title, group in clues.items())
                warnings = report.get("warnings", [])
                if warnings:
                    detail += f" · {str(warnings[0])[:140]}"
            self.signals.done.emit(self.generation, rows, detail)
        except Exception as exc:
            self.signals.done.emit(self.generation, [], f"读取本地清单失败：{exc}")


class InventoryPanel(QWidget):
    start_requested = Signal(object)
    stop_requested = Signal()
    read_requested = Signal()

    def __init__(self, store):
        super().__init__()
        self.archive = InventoryArchive(store.root)
        self.summaries = []
        self._sources = []
        self._busy = False
        self._generation = 0
        self._active_read = None
        self._queued_read = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_label("内容核查", "title"))
        layout.addWidget(_label("按实例 ID 保存文件清单，可按文件名或路径在多台服务器之间查找数据。"))
        self.tabs = QTabWidget()
        self.tabs.addTab(self._scan_tab(), "核查实例")
        self.tabs.addTab(self._reports_tab(), "已保存的清单")
        layout.addWidget(self.tabs, 1)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.reload_reports()
        self._update_actions()

    def _scan_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        actions = QHBoxLayout()
        self.selection_label = _label("已选 0 台", "cardTitle")
        actions.addWidget(self.selection_label)
        actions.addStretch()
        self.select_all = QPushButton("全选可核查实例")
        self.select_all.clicked.connect(lambda: self._select(True))
        actions.addWidget(self.select_all)
        self.clear_selection = QPushButton("清除选择")
        self.clear_selection.clicked.connect(lambda: self._select(False))
        actions.addWidget(self.clear_selection)
        self.read_button = QPushButton("读取实例")
        self.read_button.clicked.connect(self.read_requested.emit)
        actions.addWidget(self.read_button)
        layout.addLayout(actions)
        self.instances = _table(["实例名称", "实例 ID", "地区 / 主机", "状态"], [None, 193, 154, 116])
        self.instances.itemChanged.connect(self._update_actions)
        layout.addWidget(self.instances, 1)
        self.source_hint = _label("点击“读取实例”获取当前账号的实例。")
        layout.addWidget(self.source_hint)
        layout.addWidget(_label("核查目录（每行一个绝对路径）", "cardTitle"))
        self.roots = QPlainTextEdit("/root/autodl-tmp")
        self.roots.setAccessibleName("核查目录")
        self.roots.setMaximumHeight(75)
        self.roots.setPlaceholderText("/root/autodl-tmp\n/root/项目目录")
        layout.addWidget(self.roots)
        self.consent = QCheckBox("允许逐台无卡启动已关机实例并按平台规则计费，核查后关机")
        self.consent.toggled.connect(self._update_actions)
        layout.addWidget(self.consent)
        bottom = QHBoxLayout()
        self.start_button = QPushButton("开始核查")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self._start)
        bottom.addWidget(self.start_button)
        self.stop_button = QPushButton("停止核查")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._stop)
        bottom.addWidget(self.stop_button)
        bottom.addStretch()
        layout.addLayout(bottom)
        self.status = _label("已在运行的实例核查后保持运行。")
        layout.addWidget(self.status)
        return page

    def _reports_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        tools = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setClearButtonEnabled(True)
        self.query.setPlaceholderText("在所有实例中查找文件名或路径")
        self.query.returnPressed.connect(self._search)
        self.query.textChanged.connect(self._query_changed)
        tools.addWidget(self.query, 1)
        self.search_button = QPushButton("搜索全部清单")
        self.search_button.clicked.connect(self._search)
        tools.addWidget(self.search_button)
        self.open_index = QPushButton("打开总索引")
        self.open_index.setToolTip("查看包含所有实例 ID、主机及最新清单位置的 index.json")
        self.open_index.clicked.connect(lambda: self._open_file(self.archive.root / "index.json"))
        tools.addWidget(self.open_index)
        layout.addLayout(tools)
        self.catalog = _table(
            ["实例名称", "实例 ID", "地区 / 主机", "核查时间", "报告"],
            [None, 186, 137, 152, 132],
        )
        self.catalog.currentCellChanged.connect(self._catalog_changed)
        layout.addWidget(self.catalog, 2)
        links = QHBoxLayout()
        self.lookup_detail = _label("尚无已保存的清单。")
        links.addWidget(self.lookup_detail, 1)
        self.open_markdown = QPushButton("打开报告")
        self.open_markdown.clicked.connect(lambda: self._open_report(1))
        links.addWidget(self.open_markdown)
        self.open_json = QPushButton("打开 JSON")
        self.open_json.clicked.connect(lambda: self._open_report(0))
        links.addWidget(self.open_json)
        self.copy_json = QPushButton("复制 JSON 路径")
        self.copy_json.setToolTip("可将所选实例清单的路径粘贴给 Codex 或其他工具")
        self.copy_json.clicked.connect(self._copy_json)
        links.addWidget(self.copy_json)
        layout.addLayout(links)
        self.files = _table(["文件路径", "实例 ID / 主机", "类型", "大小", "修改时间"], [None, 196, 78, 94, 150])
        self.files.verticalHeader().setDefaultSectionSize(56)
        self.files.currentCellChanged.connect(self._select_file_owner)
        layout.addWidget(self.files, 3)
        return page

    def set_instances(self, instances):
        sources = []
        for item in instances:
            eligible = (not item.blocked_reason and item.status == "运行中") or item.eligible(7, refresh_all=True)
            reason = "" if eligible else item.blocked_reason or item.reason(7, refresh_all=True)
            sources.append((item.uuid, item.name, item.region, item.status, eligible, reason))
        if sources == self._sources:
            return
        checked = set(self._selected_ids())
        self._sources = sources
        self.instances.blockSignals(True)
        try:
            self.instances.setRowCount(len(sources))
            for row, (uuid, name, region, status, eligible, reason) in enumerate(sources):
                choice = _cell(name or "未命名实例")
                choice.setData(Qt.ItemDataRole.UserRole, uuid)
                if eligible:
                    choice.setFlags(choice.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    choice.setCheckState(Qt.CheckState.Checked if uuid in checked else Qt.CheckState.Unchecked)
                else:
                    choice.setFlags(choice.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                    choice.setToolTip(reason)
                for col, cell in enumerate((choice, _cell(uuid), _cell(region), _cell(status))):
                    self.instances.setItem(row, col, cell)
        finally:
            self.instances.blockSignals(False)
        self.source_hint.setText("已读取的实例中没有可核查项。" if sources else "点击“读取实例”获取当前账号的实例。")
        self.source_hint.setVisible(not any(source[4] for source in sources))
        self._update_actions()

    def _selected_ids(self):
        return [uuid for row, (uuid, _, _, _, eligible, _) in enumerate(self._sources)
                if eligible and self.instances.item(row, 0).checkState() == Qt.CheckState.Checked]

    def _select(self, checked):
        self.instances.blockSignals(True)
        try:
            for row, source in enumerate(self._sources):
                if source[4]:
                    self.instances.item(row, 0).setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        finally:
            self.instances.blockSignals(False)
        self._update_actions()

    def _update_actions(self):
        ids = self._selected_ids()
        self.selection_label.setText(f"已选 {len(ids)} 台")
        self.clear_selection.setEnabled(not self._busy and bool(ids))
        self.select_all.setEnabled(not self._busy and any(source[4] for source in self._sources))
        self.start_button.setEnabled(not self._busy and bool(ids) and self.consent.isChecked())

    def _start(self):
        if not self.start_button.isEnabled():
            return
        from .inventory_ssh import normalize_roots
        try:
            roots = normalize_roots([line.strip() for line in self.roots.toPlainText().splitlines() if line.strip()])
        except ValueError as exc:
            self.show_progress(str(exc))
            return
        self.start_requested.emit({"ids": self._selected_ids(), "roots": roots})

    def set_busy(self, busy, mode="inventory"):
        self._busy = busy
        for control in (self.read_button, self.instances, self.roots, self.consent):
            control.setEnabled(not busy)
        self.stop_button.setEnabled(busy and mode == "inventory")
        if busy and mode == "inventory":
            self.consent.setChecked(False)
        self._update_actions()

    def _stop(self):
        self.stop_button.setEnabled(False)
        self.stop_requested.emit()

    def show_progress(self, message):
        self.status.setText(message)

    def _selected_report(self):
        row = self.catalog.currentRow()
        return self.summaries[row] if 0 <= row < len(self.summaries) else None

    def reload_reports(self):
        previous = self._selected_report() or {}
        try:
            summaries = self.archive.list_reports()
        except Exception as exc:
            self.lookup_detail.setText(f"读取本地清单目录失败：{exc}")
            return
        self.summaries = summaries
        chosen = 0
        self.catalog.blockSignals(True)
        try:
            self.catalog.setRowCount(len(summaries))
            for row, report in enumerate(summaries):
                if report["instance_id"] == previous.get("instance_id"):
                    chosen = row
                state = ("部分完成" if report["partial"] else "完整") + f" · {report['entry_count']} 项"
                for col, value in enumerate((report["name"] or "未命名实例", report["instance_id"],
                                             report["region"], _time(report["scanned_at"]), state)):
                    self.catalog.setItem(row, col, _cell(value))
            if summaries:
                self.catalog.setCurrentCell(chosen, 0)
        finally:
            self.catalog.blockSignals(False)
        self.open_markdown.setEnabled(bool(summaries))
        self.open_json.setEnabled(bool(summaries))
        self.copy_json.setEnabled(bool(summaries))
        self.open_index.setEnabled(bool(summaries))
        self.search_button.setEnabled(bool(summaries))
        self.query.setEnabled(bool(summaries))
        self._search()

    def _open_report(self, index):
        summary = self._selected_report()
        if not summary:
            return
        try:
            self._open_file(self.archive.paths(summary)[index])
        except (ValueError, OSError) as exc:
            self.lookup_detail.setText(f"无法打开报告：{exc}")

    def _open_file(self, path):
        if not path.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.lookup_detail.setText(f"无法打开文件，可在数据目录查看：{path}")

    def _copy_json(self):
        summary = self._selected_report()
        if not summary:
            return
        try:
            path, _ = self.archive.paths(summary)
            if not path.is_file():
                raise FileNotFoundError(path)
            QApplication.clipboard().setText(str(path.resolve()))
            self.lookup_detail.setText(f"已复制 {summary['instance_id']} 的 JSON 路径。")
        except (ValueError, OSError) as exc:
            self.lookup_detail.setText(f"无法复制清单路径：{exc}")

    def _select_file_owner(self, row, *args):
        owner = self.files.item(row, 1) if row >= 0 else None
        if owner is None:
            return
        instance_id = owner.data(Qt.ItemDataRole.UserRole)
        for index, summary in enumerate(self.summaries):
            if summary["instance_id"] == instance_id:
                self.catalog.blockSignals(True)
                self.catalog.setCurrentCell(index, 0)
                self.catalog.blockSignals(False)
                break

    def _catalog_changed(self, *args):
        if self.query.text():
            self.query.clear()
        else:
            self._search()

    def _tab_changed(self, index):
        if index == 1:
            self._search()

    def _query_changed(self, text):
        if not text:
            self._search()

    def _search(self):
        self._generation += 1
        self._queued_read = None
        if not self.summaries:
            self.files.setRowCount(0)
            self.lookup_detail.setText("尚无已保存的清单。")
            return
        if self.tabs.currentIndex() != 1:
            return
        query = self.query.text().strip()
        summary = self._selected_report()
        summaries = list(self.summaries) if query else [summary] if summary else []
        self.files.setRowCount(0)
        if not summaries:
            self.lookup_detail.setText("请选择一份清单。")
            return
        self.lookup_detail.setText("正在搜索所有清单…" if query else "正在读取所选实例的清单…")
        self._queued_read = (self._generation, query, summaries)
        self._start_read()

    def _start_read(self):
        if self._active_read is None and self._queued_read:
            task = _ReadReports(self.archive, *self._queued_read)
            self._queued_read = None
            self._active_read = task
            task.signals.done.connect(self._read_finished)
            QThreadPool.globalInstance().start(task)

    @Slot(int, object, str)
    def _read_finished(self, generation, rows, message):
        self._active_read = None
        if generation == self._generation:
            self.lookup_detail.setText(message)
            self.files.setUpdatesEnabled(False)
            try:
                self.files.setRowCount(len(rows))
                types = {"file": "文件", "directory": "目录", "dir": "目录", "symlink": "链接", "other": "其他"}
                for row, data in enumerate(rows):
                    owner = data["instance_id"] + "\n" + data["region"]
                    values = (data["path"], owner, types.get(data.get("type"), "其他"),
                              _size(data.get("size_bytes")), _time(data.get("mtime")))
                    for col, value in enumerate(values):
                        cell = _cell(value)
                        if col == 1:
                            cell.setData(Qt.ItemDataRole.UserRole, data["instance_id"])
                            cell.setToolTip(f"{data['name']}\n{owner}")
                        self.files.setItem(row, col, cell)
            finally:
                self.files.setUpdatesEnabled(True)
        self._start_read()
