from __future__ import annotations

import html
import json
import shutil
import tempfile
from dataclasses import asdict, replace
from pathlib import Path

from PySide6.QtCore import QEvent, QModelIndex, QSignalBlocker, Qt
from PySide6.QtGui import QAction, QIcon, QKeySequence, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget,
    QTextBrowser, QVBoxLayout, QWidget,
)

from .. import __version__
from ..core.channel_settings import read_channel_settings, write_channel_template
from ..core.dcr import assign_column, dcr_channel_order, numeric_value, parse_column, parse_dcr_table, read_dcr_sheet
from ..core.mapping import priority_value
from ..core.models import ChannelMapping, DcrRow, ReportConfig, ReportSettings
from ..core.project import load_project, save_project, validate_config
from ..jobs import JobRunner
from .help import HelpWindow
from .theme import apply_theme, section_title


def text_item(value, editable=True):
    item = QTableWidgetItem(str(value) if value is not None else "")
    if not editable:
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return item


def check_item(value):
    item = QTableWidgetItem()
    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
    item.setCheckState(Qt.CheckState.Checked if value else Qt.CheckState.Unchecked)
    return item


def make_table(headers, table_class=QTableWidget):
    table = table_class(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setAlternatingRowColors(True)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    table.horizontalHeader().setStretchLastSection(True)
    table.verticalHeader().setVisible(False)
    return table


def button(label, callback, primary=False):
    control = QPushButton(label)
    control.setProperty("primary", primary)
    control.clicked.connect(callback)
    return control


class PriorityTable(QTableWidget):
    def moveCursor(self, action, modifiers):
        if action in (self.CursorAction.MoveNext, self.CursorAction.MovePrevious):
            forward = action == self.CursorAction.MoveNext
            row = self.currentRow() + (1 if forward else -1)
            if 0 <= row < self.rowCount():
                return self.model().index(row, 1)
            QWidget.focusNextPrevChild(self, forward)
            return QModelIndex()
        return super().moveCursor(action, modifiers)


class PriorityDialog(QDialog):
    def __init__(self, priorities: dict[str, list[str]], enabled: bool, parent=None):
        super().__init__(parent)
        self.setWindowTitle("채널 순위 설정")
        available = QApplication.primaryScreen().availableGeometry()
        self.resize(min(660, available.width() - 40), min(480, available.height() - 80))
        self.setMinimumSize(380, 280)
        self.priorities = {}
        self.edited_rows = set()
        layout = QVBoxLayout(self)
        self.enabled = QCheckBox("PI·CAP·DCR 표와 개별 채널 상세 순서에 적용")
        self.enabled.setChecked(enabled)
        self.enabled.setStyleSheet("""
            QCheckBox::indicator:unchecked {
                border: 1px solid #a4aebb; background: #1d2025;
                border-radius: 2px; width: 14px; height: 14px;
            }
            QCheckBox::indicator:unchecked:focus { border-color: #8fc1ff; }
        """)
        note = QLabel("입력 칸을 클릭하세요. 숫자(1, 2)는 순위, 이름(보조 전원)은 구분입니다. 같은 순위도 가능하며 빈칸은 미순위입니다. Tab / Shift+Tab으로 다음 / 이전 채널에 입력합니다.")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = make_table(["사용 채널", "순위·구분명 입력", "기존 값 확인"], PriorityTable)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectItems)
        self.table.setEditTriggers(QTableWidget.EditTrigger.EditKeyPressed | QTableWidget.EditTrigger.AnyKeyPressed)
        self.table.cellClicked.connect(self.edit_rank_cell)
        self.table.setRowCount(len(priorities))
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setMinimumSectionSize(100)
        self.table.setColumnWidth(1, 170)
        for row, (channel, raw_values) in enumerate(priorities.items()):
            raw_values = list(dict.fromkeys(raw_values))
            normalized = []
            invalid = False
            for value in raw_values:
                try:
                    parsed = priority_value(value)
                    normalized.append("" if parsed is None else str(parsed))
                except ValueError:
                    normalized.append(value)
                    invalid = True
            conflict = len(set(normalized)) > 1
            channel_item = text_item(channel, False)
            channel_item.setToolTip(channel)
            self.table.setItem(row, 0, channel_item)
            item = text_item("" if conflict else normalized[0])
            item.setBackground(self.palette().button())
            item.setData(Qt.ItemDataRole.UserRole, conflict)
            self.table.setItem(row, 1, item)
            evidence = " / ".join(value or "(빈칸)" for value in raw_values)
            state = text_item("사이트별 값 다름" if conflict else "수정 필요" if invalid else "미입력" if not item.text() else "기존 입력값", False)
            state.setToolTip(evidence)
            item.setToolTip(evidence if conflict else "양의 정수 · 구분명 · 빈칸 중 하나")
            self.table.setItem(row, 2, state)
        self.table.itemChanged.connect(self.rank_edited)
        layout.addWidget(self.table, 1)
        self.clear_button = button("선택 채널 비우기", self.clear_selected)
        layout.addWidget(self.clear_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #8fc1ff;")
        layout.addWidget(self.error_label)
        preservation = QLabel("같은 채널의 모든 사이트에 저장합니다. 개별 채널의 그래프와 상세 시트도 이 순서로 표시합니다. 아래 체크를 꺼도 입력값은 초안으로 저장합니다.")
        preservation.setWordWrap(True)
        preservation.setProperty("muted", True)
        layout.addWidget(preservation)
        layout.addWidget(self.enabled)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("설정 저장")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setProperty("primary", True)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.enabled.toggled.connect(lambda _: self.error_label.clear())

    def edit_rank_cell(self, row, column):
        if column == 1:
            self.table.editItem(self.table.item(row, column))

    def rank_edited(self, item):
        if item.column() == 1:
            self.edited_rows.add(item.row())
            with QSignalBlocker(self.table):
                item.setData(Qt.ItemDataRole.UserRole, False)
                self.table.item(item.row(), 2).setText("입력 수정됨")
            self.error_label.clear()

    def clear_selected(self):
        for row in {index.row() for index in self.table.selectionModel().selectedIndexes()}:
            self.edited_rows.add(row)
            with QSignalBlocker(self.table):
                item = self.table.item(row, 1)
                item.setText("")
                item.setData(Qt.ItemDataRole.UserRole, False)
                self.table.item(row, 2).setText("미순위")
        self.error_label.clear()

    def accept(self):
        if self.enabled.isChecked() and not self.table.rowCount():
            self.error_label.setText("사용할 채널을 먼저 선택하세요. 우선순위 없이 진행하려면 사용을 끄세요.")
            return
        priorities = {}
        rows = range(self.table.rowCount()) if self.enabled.isChecked() else sorted(self.edited_rows)
        for row in rows:
            item = self.table.item(row, 1)
            channel = self.table.item(row, 0).text()
            try:
                if item.data(Qt.ItemDataRole.UserRole):
                    raise ValueError("사이트별 값이 다릅니다. 하나를 입력하거나 선택 채널 비우기를 누르세요.")
                value = priority_value(item.text())
                priorities[channel] = "" if value is None else str(value)
            except ValueError as exc:
                self.error_label.setText(f"{channel}: {exc}")
                self.table.setCurrentCell(row, 1)
                self.table.scrollToItem(item)
                return
        self.priorities = priorities
        super().accept()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"SPD Report Generator {__version__}")
        self.setWindowIcon(QIcon(str(Path(__file__).resolve().parents[1] / "assets" / "app.ico")))
        available = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1280, available.width()-40), min(850, available.height()-60))
        self.setMinimumSize(720, 460)
        self.config = ReportConfig()
        self.spd = self.ts = None
        self.project_path = None
        self.loaded_paths = {"spd": "", "touchstone": ""}
        self.pending_config = None
        self.loading_table = False
        self.action = ""
        self.preview_images = []
        self.temp = tempfile.TemporaryDirectory(prefix="spd-report-")
        self.preview_book = None
        self.runner = JobRunner(self)
        self.runner.progress.connect(self.on_progress)
        self.runner.finished.connect(self.on_finished)
        self.runner.failed.connect(self.on_failed)
        self.runner.busy_changed.connect(self.on_busy)
        self.make_menu()
        self.tabs = QTabWidget()
        input_scroll = QScrollArea()
        input_scroll.setWidgetResizable(True)
        input_scroll.setWidget(self.input_page())
        self.tabs.addTab(input_scroll, "1  입력")
        self.tabs.addTab(self.mapping_page(), "2  채널·그룹")
        self.tabs.addTab(self.cap_dcr_page(), "3  CAP·DCR")
        self.tabs.addTab(self.preview_page(), "4  미리보기·출력")
        self.tabs.currentChanged.connect(lambda index: self.sort_dcr_table(self.dcr_table) if index == 2 else None)
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.addWidget(self.tabs, 1)
        status_row = QHBoxLayout()
        self.status = QLabel("SPD·Touchstone 파일을 선택하거나 CAP·DCR 탭에서 DCR 표를 입력하세요.")
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(210)
        self.progress.setRange(0, 100)
        self.cancel_button = button("취소", self.runner.cancel)
        self.cancel_button.setEnabled(False)
        status_row.addWidget(self.status, 1)
        status_row.addWidget(self.progress)
        status_row.addWidget(self.cancel_button)
        layout.addLayout(status_row)
        self.log = QPlainTextEdit()
        self.log.setObjectName("output_log")
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(85)
        self.log.setPlaceholderText("입력 상태와 제외된 페이지의 사유가 여기에 표시됩니다.")
        layout.addWidget(self.log)
        self.setCentralWidget(root)
        apply_theme(self)
        self.saved_state = self.state_text()

    def make_menu(self):
        menu = self.menuBar().addMenu("파일")
        for label, shortcut, callback in (("새 프로젝트", "Ctrl+N", self.new_project), ("프로젝트 열기…", "Ctrl+O", self.open_project), ("프로젝트 저장…", "Ctrl+S", self.save_project)):
            action = QAction(label, self)
            action.setShortcut(QKeySequence(shortcut))
            action.triggered.connect(callback)
            menu.addAction(action)
        help_menu = self.menuBar().addMenu("Help")
        help_action = QAction("사용 설명서", self)
        help_action.setShortcut(QKeySequence("F1"))
        help_action.triggered.connect(self.open_help)
        help_menu.addAction(help_action)
        about = QAction("프로그램 정보", self)
        about.triggered.connect(lambda: QMessageBox.information(self, "프로그램 정보", f"SPD Report Generator {__version__}\nMIT License\n로컬 파일만 처리합니다.\nhttps://github.com/yunhyok/report-generator"))
        help_menu.addAction(about)

    def input_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(section_title("입력 파일 · 각 파일은 선택 사항입니다"))
        self.spd_path = QLineEdit()
        self.ts_path = QLineEdit()
        for label, field, filters in (("SPD", self.spd_path, "SPD (*.spd);;모든 파일 (*)"), ("Touchstone", self.ts_path, "Touchstone (*.s*p);;모든 파일 (*)")):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(field, 1)
            row.addWidget(button("찾기…", lambda checked=False, f=field, filt=filters: self.pick_file(f, filt)))
            layout.addLayout(row)
        self.load_button = button("파일 읽기", self.load_inputs, True)
        layout.addWidget(self.load_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(section_title("보고서 정보"))
        form = QFormLayout()
        self.title_input = QLineEdit(self.config.settings.title)
        self.product_input = QLineEdit()
        self.date_input = QLineEdit(self.config.settings.report_date)
        self.revision_input = QLineEdit()
        self.ground_input = QLineEdit("GND, DGND")
        self.plot_line_width = QDoubleSpinBox()
        self.plot_line_width.setRange(1.0, 5.0)
        self.plot_line_width.setDecimals(1)
        self.plot_line_width.setSingleStep(0.5)
        self.plot_line_width.setSuffix(" pt")
        self.plot_line_width.setValue(self.config.settings.plot_line_width_pt)
        self.plot_line_width.setAccessibleName("그래프 선 굵기")
        self.plot_line_width.setToolTip("임피던스 데이터 그래프의 선 굵기")
        self.plot_line_width.valueChanged.connect(self.clear_preview)
        self.match_plot_channel_color = QCheckBox("개별 그래프 선 색상에 맞춰 표의 채널 이름 글자색 적용")
        self.match_plot_channel_color.setChecked(self.config.settings.match_plot_channel_color)
        self.match_plot_channel_color.setAccessibleName("개별 그래프 채널 글자색 일치")
        self.match_plot_channel_color.setToolTip("개별 plot 시트에서 그래프 곡선 색상과 동일하게 표의 채널 이름 글자색을 지정합니다.")
        self.mirror = QCheckBox("Bottom을 하면에서 본 방향으로 좌우 반전")
        self.mirror.setChecked(True)
        for label, widget in (
            ("제목", self.title_input), ("제품명", self.product_input),
            ("그래프 선 굵기", self.plot_line_width),
            ("개별 그래프 색상", self.match_plot_channel_color),
            ("작성일", self.date_input), ("Revision", self.revision_input),
            ("접지 Net (쉼표 구분)", self.ground_input), ("Bottom 방향", self.mirror),
        ):
            form.addRow(label, widget)
        layout.addLayout(form)
        self.input_summary = QLabel("파일 읽기 → 채널·그룹 확인 → (선택) 채널 순위 설정 → 미리보기·Excel 저장. DCR만 입력할 때는 CAP·DCR 탭에서 시작하세요.")
        self.input_summary.setWordWrap(True)
        layout.addWidget(self.input_summary)
        layout.addStretch()
        return page

    def mapping_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        note = QLabel("Excel(.xlsx) 1개를 끌어 놓거나 불러오세요. net: 보고서 표시명(실제 연결 유지), priority: 순위·구분명, group: 한 그래프로 묶기(비워 두면 채널별 그래프). 빈칸 유지 · priority 입력 시 채널 순위 사용.")
        note.setWordWrap(True)
        layout.addWidget(note)
        row = QHBoxLayout()
        self.priority_button = button("채널 순위 설정…", self.edit_priorities)
        self.channel_template_button = button("Excel 양식 저장…", self.export_channel_template)
        self.channel_import_button = button("Excel 설정 불러오기…", self.import_channel_settings)
        self.channel_template_button.setToolTip("검색과 관계없이 사용 체크된 채널·사이트를 저장합니다. priority·group·net은 비워 둡니다.")
        self.channel_import_button.setToolTip("원래 채널명·사이트로 찾아 적용합니다. net은 보고서 표시명이며 실제 연결은 유지합니다.\n빈칸은 유지하며 priority 입력 시 채널 우선순위를 켭니다. Excel(.xlsx) 1개를 이 화면에 끌어 놓아도 됩니다.")
        self.priority_status = QLabel()
        self.priority_status.setWordWrap(False)
        self.priority_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.priority_status.setProperty("muted", True)
        row.addWidget(self.priority_button)
        row.addWidget(self.channel_template_button)
        row.addWidget(self.channel_import_button)
        row.addWidget(self.priority_status, 1)
        layout.addLayout(row)
        self.update_priority_status()
        row = QHBoxLayout()
        self.map_filter = QLineEdit()
        self.map_filter.setPlaceholderText("포트·실제 Net·보고서 표시명·사이트·채널 검색")
        self.map_filter.textChanged.connect(self.filter_mapping)
        row.addWidget(self.map_filter, 1)
        row.addWidget(button("채널 추가", self.add_mapping))
        row.addWidget(button("선택 행 삭제", self.delete_mapping))
        layout.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(button("검색 결과 사용", lambda: self.bulk_map(0, True)))
        row.addWidget(button("검색 결과 제외", lambda: self.bulk_map(0, False)))
        row.addWidget(button("선택 행 확인", lambda: self.bulk_map(2, True, selected_only=True)))
        self.group_input = QLineEdit()
        self.group_input.setPlaceholderText("선택 행에 적용할 그룹명 (빈 값 허용)")
        row.addWidget(self.group_input, 1)
        row.addWidget(button("그룹 적용", self.apply_group))
        layout.addLayout(row)
        self.mapping_table = make_table(["사용", "요약", "확인", "번호", "원본 포트", "SPD 포트", "SPD Net (실제 연결)", "사이트", "채널", "그룹", "Priority", "상태", "보고서 표시명"])
        self.mapping_table.horizontalHeader().moveSection(12, 7)
        self.mapping_table.horizontalHeaderItem(6).setToolTip("실제 SPD 연결에 사용하는 Net입니다. 보고서 이름만 바꾸려면 보고서 표시명을 수정하세요.")
        self.mapping_table.horizontalHeaderItem(12).setToolTip("Excel의 net 열. 실제 SPD Net·채널·사이트와 별도입니다. 빈칸이면 기존 이름을 표시합니다.")
        self.mapping_table.setColumnHidden(10, True)
        for index in range(4):
            self.mapping_table.setColumnWidth(index, 55)
        for index in (4, 5, 6, 8, 9, 12):
            self.mapping_table.setColumnWidth(index, 180)
        self.mapping_table.itemChanged.connect(self.mapping_edited)
        layout.addWidget(self.mapping_table, 1)
        self.channel_settings_page = page
        page.setAcceptDrops(True)
        for target in (page, self.mapping_table.viewport(), self.map_filter, self.group_input):
            target.installEventFilter(self)
        return page

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.ChildPolished and watched is self.mapping_table.viewport()
                and isinstance(event.child(), QLineEdit)):
            event.child().installEventFilter(self)
        if (event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop)
                and isinstance(watched, QWidget)
                and (watched is self.channel_settings_page or self.channel_settings_page.isAncestorOf(watched))
                and event.mimeData().hasUrls()):
            event.ignore()
            if (self.runner.busy or not self.channel_settings_page.isEnabled()
                    or self.tabs.currentWidget() is not self.channel_settings_page):
                return True
            urls = event.mimeData().urls()
            if len(urls) != 1 or not urls[0].isLocalFile() or urls[0].host():
                return True
            path = Path(urls[0].toLocalFile())
            if (path.suffix.casefold() != ".xlsx" or not path.is_absolute() or not path.is_file()
                    or not event.possibleActions() & Qt.DropAction.CopyAction):
                return True
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            if event.type() == QEvent.Type.Drop:
                self.channel_import_button.setFocus(Qt.FocusReason.OtherFocusReason)
                self.apply_channel_settings(path)
            return True
        return super().eventFilter(watched, event)

    def cap_dcr_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        tabs = QTabWidget()
        cap = QWidget()
        cap_layout = QVBoxLayout(cap)
        cap_header = QHBoxLayout()
        label = QLabel("CAP 제외: 수량·용량 색상·범례에서 제외. 프로젝트 저장으로 보관.\n집계: Automatic·Enabled. 용량 수정: 100 nF, 4.7 uF, 하단 + 상단 (예: 100 nF + 4.7 uF) · 빈칸: 자동.")
        label.setToolTip("용량은 공칭 주석 → 모델 이름 순으로 판독합니다. Double Stack은 앞이 하단(보드측), 뒤가 상단(추가 부착)입니다.")
        label.setWordWrap(True)
        cap_header.addWidget(label, 1)
        self.swap_ds_button = button("선택 행 상·하단 반전", self.swap_double_stack)
        self.swap_ds_button.setToolTip("선택한 Double Stack CAP 행의 하단(보드측)·상단(추가 부착) 순서를 바꿉니다.")
        cap_header.addWidget(self.swap_ds_button)
        cap_layout.addLayout(cap_header)
        self.cap_tabs = QTabWidget()
        self.model_table = make_table(["모델", "이름에서 판독", "모델 주석에서 판독", "수정 용량", "근거·상태", "CAP 제외"])
        self.model_table.horizontalHeader().moveSection(5, 1)
        self.model_table.itemChanged.connect(self.model_edited)
        self.cap_tabs.addTab(self.model_table, "모델별 일괄 수정")
        instances = QWidget()
        instance_layout = QVBoxLayout(instances)
        self.cap_filter = QLineEdit()
        self.cap_filter.setPlaceholderText("RefDes 또는 모델 검색 · 최대 500개 표시")
        self.cap_filter.textChanged.connect(self.fill_components)
        instance_layout.addWidget(self.cap_filter)
        self.component_count = QLabel()
        instance_layout.addWidget(self.component_count)
        self.component_table = make_table(["RefDes", "모델", "상태", "Net", "현재 용량", "개별 수정", "CAP 제외"])
        self.component_table.setMinimumHeight(110)
        self.component_table.horizontalHeader().moveSection(6, 1)
        self.component_table.itemChanged.connect(self.component_edited)
        instance_layout.addWidget(self.component_table)
        self.cap_tabs.addTab(instances, "부품별 수정")
        cap_layout.addWidget(self.cap_tabs)
        cap_scroll = QScrollArea()
        cap_scroll.setWidgetResizable(True)
        cap_scroll.setWidget(cap)
        tabs.addTab(cap_scroll, "CAP")
        dcr = QWidget()
        dcr_layout = QVBoxLayout(dcr)
        dcr_note = QLabel("<b>사이트와 원래 채널명 또는 보고서 표시명으로 매칭합니다.</b> Excel 파일이나 복사한 표를 가져오며, 붙여넣을 때는 머리글을 포함하세요. 숫자 한 열은 아래 순서로 대응합니다.")
        dcr_note.setWordWrap(True)
        dcr_layout.addWidget(dcr_note)
        row = QHBoxLayout()
        self.dcr_unit = QComboBox()
        self.dcr_unit.addItems(["mΩ", "Ω", "µΩ"])
        self.dcr_order = QComboBox()
        self.dcr_order.addItems(["사이트 → 채널", "채널 → 사이트"])
        row.addWidget(QLabel("입력 단위"))
        row.addWidget(self.dcr_unit)
        row.addWidget(QLabel("한 열 입력 순서"))
        row.addWidget(self.dcr_order)
        row.addWidget(button("붙여넣기", self.paste_dcr))
        row.addWidget(button("Excel 표 가져오기…", self.import_dcr))
        row.addStretch()
        dcr_layout.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(button("행 추가", self.add_dcr))
        row.addWidget(button("선택 행 삭제", self.delete_dcr))
        row.addStretch()
        dcr_layout.addLayout(row)
        self.dcr_table = make_table(["사이트", "채널", "DCR (mΩ)"])
        self.dcr_table.itemChanged.connect(lambda item: self.sort_dcr_table(self.dcr_table) if item.column() == 1 else None)
        dcr_layout.addWidget(self.dcr_table, 1)
        tabs.addTab(dcr, "DCR")
        layout.addWidget(tabs)
        return page

    def preview_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        row = QHBoxLayout()
        row.addWidget(button("미리보기 갱신", self.preview))
        row.addWidget(button("Excel 저장…", self.export, True))
        row.addWidget(button("현재 그림 저장…", self.save_image))
        row.addStretch()
        layout.addLayout(row)
        self.show_double_stack = QCheckBox("보고서에 Double Stack 표시 (해제 시 상단 부착 CAP 기준으로 기재)")
        self.show_double_stack.setChecked(self.config.settings.show_double_stack)
        self.show_double_stack.setAccessibleName("Double Stack 표시")
        self.show_double_stack.setToolTip("체크하면 Double Stack CAP를 별도 분류로 표시합니다. 해제하면 Double Stack 표기를 생략하고 상단(추가 부착) CAP 용량으로 집계·배치도에 표시합니다.")
        self.show_double_stack.toggled.connect(self.clear_preview)
        layout.addWidget(self.show_double_stack)
        self.page_summary = QLabel("입력과 연결을 확인한 뒤 미리보기를 갱신하세요.")
        self.page_summary.setWordWrap(True)
        layout.addWidget(self.page_summary)
        self.preview_selector = QComboBox()
        self.preview_selector.currentIndexChanged.connect(self.show_preview)
        layout.addWidget(self.preview_selector)
        self.preview_tabs = QTabWidget()
        self.preview_image = QLabel("도면과 그래프를 여기에 표시합니다.")
        self.preview_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_image.setMinimumHeight(260)
        self.preview_image.setStyleSheet("background: #15181d;")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.preview_image)
        self.preview_tabs.addTab(scroll, "그림")
        self.preview_table = QTextBrowser()
        self.preview_table.setStyleSheet("QTextBrowser { background-color: white; color: #222; selection-background-color: #345d8c; selection-color: white; }")
        self.preview_tabs.addTab(self.preview_table, "표 · 앞 40행")
        layout.addWidget(self.preview_tabs, 1)
        return page

    def error(self, error):
        self.log.appendPlainText(str(error))
        QMessageBox.warning(self, "확인할 내용", str(error))

    def pick_file(self, field, filters):
        path, _ = QFileDialog.getOpenFileName(self, "입력 파일 선택", field.text(), filters)
        if path:
            field.setText(path)

    def load_inputs(self):
        if self.runner.busy:
            return
        paths = {"spd": self.spd_path.text().strip(), "touchstone": self.ts_path.text().strip()}
        if not any(paths.values()):
            self.error("파일을 선택하세요. DCR만 입력할 때는 파일 읽기를 생략하세요.")
            return
        if self.pending_config is None and (self.spd or self.ts) and not self.confirm_unsaved():
            return
        self.action = "load"
        try:
            self.runner.start("load", paths)
        except Exception as exc:
            self.error(exc)

    def collect_mappings(self):
        rows = []
        for row in range(self.mapping_table.rowCount()):
            text = lambda col: self.mapping_table.item(row, col).text().strip()
            checked = lambda col: self.mapping_table.item(row, col).checkState() == Qt.CheckState.Checked
            rows.append(ChannelMapping(int(text(3)) if text(3) else None, text(4), text(5), text(6), text(7), text(8), checked(0), checked(1), text(9), text(10), text(11), checked(2), display_name=text(12)))
        return rows

    def collect_config(self, *, dcr=None):
        self.plot_line_width.interpretText()
        config = self.config if dcr is None else replace(self.config, dcr=dcr)
        config.settings = ReportSettings(
            title=self.title_input.text().strip(), product=self.product_input.text().strip(),
            report_date=self.date_input.text().strip(),
            revision=self.revision_input.text().strip(), bottom_mirror=self.mirror.isChecked(),
            ground_nets=[n.strip() for n in self.ground_input.text().split(",") if n.strip()],
            use_priority=self.config.settings.use_priority, plot_line_width_pt=self.plot_line_width.value(),
            match_plot_channel_color=self.match_plot_channel_color.isChecked(),
            show_double_stack=self.show_double_stack.isChecked(),
        )
        config.mappings = self.collect_mappings()
        if dcr is None:
            config.dcr = []
            for row in range(self.dcr_table.rowCount()):
                values = [self.dcr_table.item(row, col).text().strip() if self.dcr_table.item(row, col) else "" for col in range(3)]
                if not any(values):
                    continue
                try:
                    config.dcr.append(DcrRow(values[0], values[1], numeric_value(values[2])))
                except ValueError as exc:
                    raise ValueError(f"DCR {row+1}행 값을 확인하세요.") from exc
        validate_config(config)
        return config

    def fill_mappings(self):
        self.loading_table = True
        self.mapping_table.setRowCount(len(self.config.mappings))
        for row, mapping in enumerate(self.config.mappings):
            for col, value in enumerate((mapping.selected, mapping.summary, mapping.confirmed)):
                self.mapping_table.setItem(row, col, check_item(value))
            values = (mapping.port_index, mapping.source_name, mapping.spd_port, mapping.net, mapping.site, mapping.channel, mapping.group, mapping.priority, mapping.status, mapping.display_name)
            for col, value in enumerate(values, 3):
                self.mapping_table.setItem(row, col, text_item(value, col not in (3, 4, 10, 11)))
        self.loading_table = False
        self.filter_mapping()
        self.update_priority_status()

    def update_priority_status(self):
        state = "채널 순위 사용 중" if self.config.settings.use_priority else "채널 순위 사용 안 함"
        source = self.config.channel_settings_source_path
        detail = ("Excel: " + self.priority_status.fontMetrics().elidedText(Path(source).name, Qt.TextElideMode.ElideMiddle, 160)
                  if source else "개별 채널 상세 순서에 적용" if self.config.settings.use_priority else "입력값은 초안으로 보관")
        self.priority_status.setText(state + "\n" + detail)
        self.priority_status.setToolTip(source or "순위는 PI·CAP·DCR 표와 개별 채널의 상세 그래프·시트 순서에 적용합니다. 적용을 꺼도 입력값은 보관합니다.")

    def export_channel_template(self):
        path, _ = QFileDialog.getSaveFileName(self, "채널 설정 Excel 양식 저장", "channel_settings.xlsx", "Excel (*.xlsx)")
        if not path:
            return
        try:
            path = Path(path if path.lower().endswith(".xlsx") else path + ".xlsx").resolve()
            protected = [self.spd_path.text().strip(), self.ts_path.text().strip(), self.project_path,
                         self.config.dcr_source_path, self.config.channel_settings_source_path,
                         *self.loaded_paths.values(), *(source.path for source in (self.spd, self.ts) if source)]
            if any(path == Path(source).resolve() for source in protected if source):
                raise ValueError("입력 파일·프로젝트·불러온 설정 파일에는 양식을 덮어쓸 수 없습니다. 다른 이름으로 저장하세요.")
            write_channel_template(path, self.collect_mappings())
            self.status.setText(f"Excel 양식 저장 완료: {path.name}. priority·group·net 입력 후 Excel 설정 불러오기를 누르세요.")
        except Exception as exc:
            self.error(exc)

    def import_channel_settings(self):
        if self.runner.busy or not self.tabs.isEnabled():
            return
        path, _ = QFileDialog.getOpenFileName(self, "채널 설정 Excel 선택", "", "Excel (*.xlsx)")
        if path:
            self.apply_channel_settings(path)

    def apply_channel_settings(self, path):
        if self.runner.busy or not self.tabs.isEnabled():
            return
        try:
            mappings = self.collect_mappings()
            priorities, groups, nets = read_channel_settings(path, mappings)
            source = str(Path(path).resolve())
            updates = []
            for row, mapping in enumerate(mappings):
                channel, site = mapping.channel.strip().casefold(), mapping.site.strip().casefold()
                if channel in priorities:
                    updates.append((row, 10, priorities[channel]))
                if mapping.selected and (channel, site) in groups:
                    updates.append((row, 9, groups[channel, site]))
                if mapping.selected and (channel, site) in nets:
                    updates.append((row, 12, nets[channel, site]))
            changed = bool(priorities) and not self.config.settings.use_priority
            with QSignalBlocker(self.mapping_table):
                for row, column, value in updates:
                    item = self.mapping_table.item(row, column)
                    changed |= item.text() != value
                    item.setText(value)
            if priorities:
                self.config.settings.use_priority = True
            self.config.channel_settings_source_path = source
            self.update_priority_status()
            if changed:
                if priorities:
                    self.sort_dcr_table(self.dcr_table)
                self.clear_preview()
            mode = "채널 순위 사용 중" if self.config.settings.use_priority else "채널 순위 사용 안 함 유지"
            self.status.setText(f"Excel 적용: 순위 {len(priorities)}채널 · 그룹 {len(groups)}개 · 표시명 {len(nets)}개. {mode}. "
                                + ("미리보기를 갱신하세요." if changed else "기존 값과 같습니다."))
        except Exception as exc:
            self.error(exc)

    def edit_priorities(self):
        channels = {}
        for row in range(self.mapping_table.rowCount()):
            channel = self.mapping_table.item(row, 8).text().strip()
            if channel and self.mapping_table.item(row, 0).checkState() == Qt.CheckState.Checked:
                channels.setdefault(channel.casefold(), channel)
        priorities = {channel: [] for channel in channels.values()}
        for row in range(self.mapping_table.rowCount()):
            key = self.mapping_table.item(row, 8).text().strip().casefold()
            if key in channels:
                priorities[channels[key]].append(self.mapping_table.item(row, 10).text().strip())
        dialog = PriorityDialog(priorities, self.config.settings.use_priority, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        was_enabled = self.config.settings.use_priority
        changed = was_enabled != dialog.enabled.isChecked()
        self.config.settings.use_priority = dialog.enabled.isChecked()
        by_channel = {channel.casefold(): rank for channel, rank in dialog.priorities.items()}
        with QSignalBlocker(self.mapping_table):
            for row in range(self.mapping_table.rowCount()):
                channel = self.mapping_table.item(row, 8).text().strip().casefold()
                if channel in by_channel:
                    changed |= self.mapping_table.item(row, 10).text() != by_channel[channel]
                    self.mapping_table.item(row, 10).setText(by_channel[channel])
        self.update_priority_status()
        if changed:
            self.sort_dcr_table(self.dcr_table)
            self.clear_preview()
            if was_enabled or self.config.settings.use_priority:
                self.status.setText("채널 우선순위 설정을 저장했습니다. 미리보기를 갱신하세요.")
            else:
                self.status.setText("채널 우선순위 초안을 저장했습니다. 보고서에는 미적용입니다. 미리보기를 갱신하세요.")

    def mapping_edited(self, item):
        if self.loading_table:
            return
        if item.column() == 12:
            self.clear_preview()
            return
        if item.column() == 2:
            row = item.row()
            name = self.mapping_table.item(row, 5).text().strip()
            if item.checkState() == Qt.CheckState.Checked and self.spd and name and not any(p.name == name for p in self.spd.ports):
                with QSignalBlocker(self.mapping_table):
                    item.setCheckState(Qt.CheckState.Unchecked)
                self.mapping_table.item(row, 11).setText("SPD 포트를 찾을 수 없습니다. 전체 이름을 다시 입력하세요.")
            else:
                self.mapping_table.item(row, 11).setText("사용자 확인" if item.checkState() == Qt.CheckState.Checked else "연결 확인 필요")
            return
        if item.column() not in (5, 6, 7, 8):
            return
        self.loading_table = True
        row = item.row()
        message = "연결이 바뀌었습니다. Net·사이트·채널을 검토하고 확인을 체크하세요."
        if item.column() == 5 and self.spd:
            name = item.text().strip()
            port = next((p for p in self.spd.ports if p.name == name), None)
            if port:
                self.mapping_table.item(row, 6).setText(port.net)
            elif name:
                self.mapping_table.item(row, 6).setText("")
                message = "SPD 포트를 찾을 수 없습니다. 전체 이름을 다시 입력하세요."
        self.mapping_table.item(row, 2).setCheckState(Qt.CheckState.Unchecked)
        self.mapping_table.item(row, 11).setText(message)
        self.loading_table = False

    def filter_mapping(self):
        needle = self.map_filter.text().casefold()
        for row in range(self.mapping_table.rowCount()):
            text = " ".join(self.mapping_table.item(row, col).text() for col in range(4, self.mapping_table.columnCount()))
            self.mapping_table.setRowHidden(row, needle not in text.casefold())

    def selected_rows(self, table):
        return sorted({index.row() for index in table.selectionModel().selectedRows()})

    def bulk_map(self, column, state, selected_only=False):
        rows = self.selected_rows(self.mapping_table) if selected_only else range(self.mapping_table.rowCount())
        for row in rows:
            if not self.mapping_table.isRowHidden(row):
                self.mapping_table.item(row, column).setCheckState(Qt.CheckState.Checked if state else Qt.CheckState.Unchecked)
                if column == 2 and self.mapping_table.item(row, column).checkState() == Qt.CheckState.Checked:
                    self.mapping_table.item(row, 11).setText("사용자 확인")

    def apply_group(self):
        for row in self.selected_rows(self.mapping_table):
            if not self.mapping_table.isRowHidden(row):
                self.mapping_table.item(row, 9).setText(self.group_input.text().strip())

    def add_mapping(self):
        try:
            self.collect_config()
            self.config.mappings.append(ChannelMapping(site="SITE0", channel="", group=""))
            self.fill_mappings()
            self.mapping_table.scrollToBottom()
        except ValueError as exc:
            self.error(exc)

    def delete_mapping(self):
        for row in reversed(self.selected_rows(self.mapping_table)):
            self.mapping_table.removeRow(row)

    def fill_caps(self):
        from ..core.capacitance import format_capacitance
        self.loading_table = True
        cap_models = {c.model_name for c in self.spd.components if c.is_cap} if self.spd else set()
        models = [model for name, model in self.spd.models.items() if name in cap_models] if self.spd else []
        self.model_table.setRowCount(len(models))
        for row, model in enumerate(models):
            effective = self.config.model_overrides.get(model.name, model.capacitance_f)
            ds_note = (f"Double Stack (하단 {format_capacitance(effective[0])} / 상단 {format_capacitance(effective[1])}) · "
                       if isinstance(effective, tuple) else "")
            status_prefix = ("충돌 · " if model.conflict else "") + ds_note
            values = (model.name, format_capacitance(model.name_capacitance_f) if model.name_capacitance_f is not None else "미확인", format_capacitance(model.comment_capacitance_f) if model.comment_capacitance_f is not None else "미확인", format_capacitance(self.config.model_overrides[model.name]) if model.name in self.config.model_overrides else "", status_prefix + (model.evidence if model.valid else "빈 모델 / 미지정"))
            for col, value in enumerate(values):
                self.model_table.setItem(row, col, text_item(value, col == 3))
            excluded = check_item(model.name in self.config.excluded_cap_models)
            excluded.setToolTip("이 모델의 모든 부품을 CAP 수량 집계·용량 색상·범례에서 제외합니다. 배치 위치는 일반 부품으로 표시합니다.")
            self.model_table.setItem(row, 5, excluded)
        self.loading_table = False
        self.model_table.resizeColumnsToContents()
        self.model_table.setColumnWidth(0, 230)
        self.fill_components()

    def fill_components(self):
        from ..core.capacitance import format_capacitance, resolved_capacitance
        self.loading_table = True
        needle = self.cap_filter.text().casefold()
        components = [c for c in self.spd.components if c.is_cap and needle in (c.refdes + " " + c.model_name).casefold()] if self.spd else []
        self.component_count.setText(f"검색 결과 {len(components):,}개 · {min(500, len(components)):,}개 표시")
        self.component_table.setRowCount(min(500, len(components)))
        for row, component in enumerate(components[:500]):
            value = resolved_capacitance(component, self.spd, self.config)
            values = (component.refdes, component.model_name, component.status, ", ".join(component.nets), format_capacitance(value) if value is not None else "미확인", format_capacitance(self.config.component_overrides[component.refdes]) if component.refdes in self.config.component_overrides else "")
            for col, text in enumerate(values):
                cell = text_item(text, col == 5)
                if col == 4 and isinstance(value, tuple):
                    cell.setToolTip(f"하단(보드측): {format_capacitance(value[0])} / 상단(추가 부착): {format_capacitance(value[1])}")
                self.component_table.setItem(row, col, cell)
            parent_excluded = component.model_name in self.config.excluded_cap_models
            excluded = check_item(parent_excluded or component.refdes in self.config.excluded_cap_components)
            excluded.setToolTip("모델별 제외를 해제하면 개별 제외를 설정할 수 있습니다." if parent_excluded else "이 부품만 CAP 수량 집계·용량 색상·범례에서 제외합니다. 배치 위치는 일반 부품으로 표시합니다.")
            if parent_excluded:
                excluded.setFlags(excluded.flags() & ~Qt.ItemFlag.ItemIsEnabled & ~Qt.ItemFlag.ItemIsUserCheckable)
            self.component_table.setItem(row, 6, excluded)
        self.loading_table = False

    def swap_double_stack(self):
        if not self.spd:
            return
        from ..core.capacitance import format_capacitance, resolved_capacitance
        changed = False
        if self.cap_tabs.currentIndex() == 0:
            for row in self.selected_rows(self.model_table):
                name = self.model_table.item(row, 0).text()
                model = self.spd.models.get(name)
                current = self.config.model_overrides.get(name, model.capacitance_f if model else None)
                if isinstance(current, tuple):
                    self.config.model_overrides[name] = (current[1], current[0])
                    changed = True
        else:
            by_refdes = {c.refdes: c for c in self.spd.components}
            for row in self.selected_rows(self.component_table):
                refdes = self.component_table.item(row, 0).text()
                component = by_refdes.get(refdes)
                current = resolved_capacitance(component, self.spd, self.config) if component else None
                if isinstance(current, tuple):
                    self.config.component_overrides[refdes] = (current[1], current[0])
                    changed = True
        if not changed:
            self.error("Double Stack CAP 행을 선택한 뒤 상·하단 반전을 실행하세요.")
            return
        self.fill_caps()
        self.clear_preview()

    def update_cap_override(self, table, item, expected_column, overrides):
        if self.loading_table or item.column() != expected_column:
            return False
        from ..core.capacitance import parse_capacitances
        key = table.item(item.row(), 0).text()
        try:
            text = item.text().strip()
            if text:
                is_pair_syntax = "+" in text or "ds" in text.casefold()
                values = parse_capacitances(text, distinct=not is_pair_syntax)
                if len(values) == 1:
                    overrides[key] = values[0]
                elif len(values) == 2:
                    overrides[key] = (values[0], values[1])
                else:
                    raise ValueError("100 nF, 4.7 uF 또는 하단 + 상단(예: 100 nF + 4.7 uF) 형식으로 입력하세요.")
            else:
                overrides.pop(key, None)
            return True
        except ValueError as exc:
            self.error(exc)
            self.fill_caps()
            return False

    def model_edited(self, item):
        if self.loading_table:
            return
        if item.column() == 5:
            name = self.model_table.item(item.row(), 0).text()
            excluded = self.config.excluded_cap_models
            if item.checkState() == Qt.CheckState.Checked:
                if name not in excluded:
                    excluded.append(name)
            elif name in excluded:
                excluded.remove(name)
            self.fill_components()
            self.clear_preview()
            return
        if not self.update_cap_override(self.model_table, item, 3, self.config.model_overrides):
            return
        from ..core.capacitance import format_capacitance
        name = self.model_table.item(item.row(), 0).text()
        model = self.spd.models.get(name) if self.spd else None
        if model is not None:
            effective = self.config.model_overrides.get(name, model.capacitance_f)
            ds_note = (f"Double Stack (하단 {format_capacitance(effective[0])} / 상단 {format_capacitance(effective[1])}) · "
                       if isinstance(effective, tuple) else "")
            status_prefix = ("충돌 · " if model.conflict else "") + ds_note
            with QSignalBlocker(self.model_table):
                self.model_table.item(item.row(), 4).setText(status_prefix + (model.evidence if model.valid else "빈 모델 / 미지정"))
        self.fill_components()

    def component_edited(self, item):
        if self.loading_table:
            return
        if item.column() == 6:
            refdes = self.component_table.item(item.row(), 0).text()
            excluded = self.config.excluded_cap_components
            if item.checkState() == Qt.CheckState.Checked:
                if refdes not in excluded:
                    excluded.append(refdes)
            elif refdes in excluded:
                excluded.remove(refdes)
            self.clear_preview()
            return
        if not self.update_cap_override(self.component_table, item, 5, self.config.component_overrides):
            return
        from ..core.capacitance import format_capacitance, resolved_capacitance
        row = item.row()
        refdes = self.component_table.item(row, 0).text()
        component = next(c for c in self.spd.components if c.refdes == refdes)
        value = resolved_capacitance(component, self.spd, self.config)
        with QSignalBlocker(self.component_table):
            cell = self.component_table.item(row, 4)
            cell.setText(format_capacitance(value) if value is not None else "미확인")
            cell.setToolTip(f"하단(보드측): {format_capacitance(value[0])} / 상단(추가 부착): {format_capacitance(value[1])}" if isinstance(value, tuple) else "")

    def sort_dcr_table(self, table):
        header = table.verticalHeader()
        enabled = self.config.settings.use_priority
        if table.rowCount() < 2 or (not enabled and not header.sectionsMoved()):
            return
        channels = [item.text().strip() if (item := table.item(row, 1)) else "" for row in range(table.rowCount())]
        order = dcr_channel_order(channels, self.collect_mappings(), enabled)
        positions = {channel: index for index, channel in enumerate(order)}
        # Move the view only. Clipboard assignment, draft edits and project data keep their original rows.
        for visual, row in enumerate(sorted(range(len(channels)), key=lambda row: positions.get(channels[row], len(order)))):
            current = header.visualIndex(row)
            if current != visual:
                header.moveSection(current, visual)

    def fill_dcr(self):
        with QSignalBlocker(self.dcr_table):
            self.dcr_table.setRowCount(len(self.config.dcr))
            for row, entry in enumerate(self.config.dcr):
                for col, value in enumerate((entry.site, entry.channel, f"{entry.resistance_mohm:.12g}")):
                    self.dcr_table.setItem(row, col, text_item(value))
        self.sort_dcr_table(self.dcr_table)

    def add_dcr(self):
        row = self.dcr_table.rowCount()
        self.dcr_table.insertRow(row)
        for col, value in enumerate(("SITE0", "", "")):
            self.dcr_table.setItem(row, col, text_item(value))

    def delete_dcr(self):
        for row in reversed(self.selected_rows(self.dcr_table)):
            self.dcr_table.removeRow(row)

    def confirm_dcr(self, rows, source_path=""):
        config = self.collect_config(dcr=rows)
        config.dcr_source_path = source_path
        remaining = {}
        for mapping in config.mappings:
            if mapping.selected and mapping.site.strip() and mapping.channel.strip():
                key = (mapping.site.strip(), mapping.channel.strip())
                remaining.setdefault(key, mapping.display_name.strip() or mapping.channel)
        display_rows = []
        for entry in rows:
            key = (entry.site, entry.channel)
            name = remaining.pop(key, entry.channel)
            display_rows.append((entry.site, entry.channel, name, f"{entry.resistance_mohm:.12g}"))
        missing_count = len(remaining)
        display_rows.extend((site, channel, name, "미입력")
                            for (site, channel), name in remaining.items())
        dialog = QDialog(self)
        dialog.setWindowTitle("DCR 가져오기 확인")
        dialog.resize(900, 500)
        layout = QVBoxLayout(dialog)
        summary = QLabel(f"측정 {len(rows)}개 · 미입력 {missing_count}개\n확인하면 기존 DCR 표를 측정된 값 {len(rows)}개로 교체합니다. 미입력 대상의 기존 값도 제거됩니다.")
        summary.setWordWrap(True)
        layout.addWidget(summary)
        table = make_table(["사이트", "원본 채널", "보고서 표시명", "DCR (mΩ)"])
        table.setRowCount(len(display_rows))
        for index, row in enumerate(display_rows):
            for col, value in enumerate(row):
                table.setItem(index, col, text_item(value, False))
        table.resizeColumnsToContents()
        self.sort_dcr_table(table)
        layout.addWidget(table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.config = config
            self.fill_dcr()
            self.clear_preview()

    def paste_dcr(self):
        try:
            text = QApplication.clipboard().text()
            unit = self.dcr_unit.currentText()
            mappings = self.collect_mappings()
            if "\t" in text:
                rows = parse_dcr_table(text, mappings, unit)
            else:
                order = "site" if self.dcr_order.currentIndex() == 0 else "channel"
                rows = assign_column(parse_column(text, unit), mappings, order)
            self.confirm_dcr(rows)
        except ValueError as exc:
            self.error(exc)

    def import_dcr(self):
        path, _ = QFileDialog.getOpenFileName(self, "DCR Excel 선택", "", "Excel (*.xlsx)")
        if not path:
            return
        try:
            from openpyxl import load_workbook
            book = load_workbook(path, read_only=True)
            try:
                names = [ws.title for ws in book.worksheets]
            finally:
                book.close()
            if not names:
                raise ValueError("DCR을 읽을 워크시트가 없습니다.")
            sheet = next((name for name in names if name.casefold() == "dcr"), names[0])
            if len(names) > 1:
                sheet, ok = QInputDialog.getItem(self, "DCR 시트", "DCR 표가 있는 시트", names, names.index(sheet), False)
                if not ok:
                    return
            rows = read_dcr_sheet(path, sheet, self.collect_mappings(), self.dcr_unit.currentText())
            self.confirm_dcr(rows, str(Path(path).resolve()))
        except Exception as exc:
            self.error(exc)

    def start_report(self, action, path=None):
        if self.runner.busy:
            return
        try:
            chosen = {"spd": self.spd_path.text().strip(), "touchstone": self.ts_path.text().strip()}
            if chosen != self.loaded_paths:
                raise ValueError("입력 경로가 바뀌었습니다. 먼저 파일 읽기를 눌러 새 입력을 적용하세요.")
            config = self.collect_config()
            from ..core.mapping import validate_mappings
            if any(m.selected for m in config.mappings):
                validate_mappings(config, self.ts, self.spd)
            self.action = action
            self.runner.start(action, {"config": config, "spd": self.spd, "ts": self.ts, "path": path, "folder": self.temp.name})
        except Exception as exc:
            self.error(exc)

    def preview(self):
        self.start_report("preview")

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, "Excel 레포트 저장", "PI_Report.xlsx", "Excel (*.xlsx)")
        if path:
            self.start_report("export", path if path.lower().endswith(".xlsx") else path + ".xlsx")

    def on_busy(self, busy):
        self.tabs.setEnabled(not busy)
        self.menuBar().setEnabled(not busy)
        self.cancel_button.setEnabled(busy)
        if busy:
            self.progress.setRange(0, 0)
            self.status.setText("처리 중입니다. 취소할 수 있습니다.")
        else:
            self.progress.setRange(0, 100)

    def on_progress(self, message, current, total):
        self.status.setText(message)
        if total:
            self.progress.setRange(0, 100)
            self.progress.setValue(int(current / total * 100))

    def on_failed(self, error):
        self.pending_config = None
        self.status.setText("작업을 완료하지 못했습니다. 아래 내용을 확인하세요.")
        self.error(error)

    def on_finished(self, result):
        self.progress.setValue(100)
        if self.action == "load":
            self.clear_preview()
            self.loaded_paths = {"spd": self.spd_path.text().strip(), "touchstone": self.ts_path.text().strip()}
            before = [(v.path, v.signature) if v else None for v in (self.spd, self.ts)]
            self.spd, self.ts, mappings, errors = result
            after = [(v.path, v.signature) if v else None for v in (self.spd, self.ts)]
            if self.pending_config is not None:
                self.config = self.pending_config
                self.pending_config = None
            elif before != after:
                self.config.mappings = mappings
                self.config.channel_settings_source_path = ""
                self.config.model_overrides.clear()
                self.config.component_overrides.clear()
                if before[0] != after[0]:
                    self.config.excluded_cap_models.clear()
                    self.config.excluded_cap_components.clear()
                if any(before) and self.config.dcr:
                    self.config.dcr.clear()
                    self.log.appendPlainText("입력 파일이 바뀌어 이전 DCR 값을 비웠습니다. 새 입력에 맞는 DCR을 가져오세요.")
            self.fill_mappings()
            self.fill_caps()
            self.fill_dcr()
            summary = f"SPD 부품 {len(self.spd.components) if self.spd else 0:,}개 · Touchstone 포트 {len(self.ts.ports) if self.ts else 0:,}개 · 채널 연결 {len(mappings):,}개"
            self.input_summary.setText(summary)
            self.log.appendPlainText(summary)
            for warning in errors + (self.spd.warnings if self.spd else []) + (self.ts.warnings if self.ts else []):
                self.log.appendPlainText(warning)
            self.tabs.setCurrentIndex(1)
            ds_models = []
            if self.spd:
                counts = {}
                for comp in self.spd.components:
                    if comp.is_cap:
                        counts[comp.model_name] = counts.get(comp.model_name, 0) + 1
                ds_models = [(self.spd.models[name], counts[name]) for name in sorted(counts)
                             if (m := self.spd.models.get(name)) and m.double_stack]
            if errors:
                note = f" · Double Stack CAP {len(ds_models)}개 모델 인식" if ds_models else ""
                self.status.setText(f"일부 입력을 읽지 못했습니다. 아래 로그에서 실패한 파일을 확인하세요.{note}")
            elif ds_models:
                self.status.setText(f"파일을 읽었습니다. Double Stack CAP {len(ds_models)}개 모델을 자동 인식했습니다: " +
                                    ", ".join(model.name for model, _ in ds_models))
            else:
                self.status.setText("파일을 읽었습니다. 사용할 포트와 채널 연결을 확인하세요.")
            if ds_models and before[0] != after[0]:
                from ..core.capacitance import format_capacitance
                lines = "\n".join(
                    f"• {model.name} → {format_capacitance(model.capacitance_f)} "
                    f"(하단 {format_capacitance(model.capacitance_f[0])} / 상단 {format_capacitance(model.capacitance_f[1])}, {count:,}개)"
                    for model, count in ds_models
                )
                QMessageBox.information(
                    self, "Double Stack CAP 인식",
                    f"두 가지 용량이 혼재된 Double Stack CAP 모델 {len(ds_models)}개를 자동 인식했습니다.\n\n{lines}\n\n"
                    "하단(보드측)·상단(추가 부착) 구분은 '3 CAP·DCR' 탭에서 확인하거나 수정·반전할 수 있으며,\n"
                    "보고서 기재 여부는 '4 미리보기·출력' 탭에서 선택할 수 있습니다.",
                )
        else:
            if self.action == "preview":
                report, self.preview_images = result
                self.preview_book = report.path
                self.preview_selector.clear()
                for name, path in self.preview_images:
                    self.preview_selector.addItem(f"그림 · {name}", ("image", path))
                for sheet in report.sheets:
                    self.preview_selector.addItem(f"표 · {sheet}", ("table", sheet))
                self.show_preview()
                self.status.setText("미리보기를 갱신했습니다. 설정을 바꾸면 다시 갱신하세요.")
            else:
                report = result
                self.status.setText(f"저장 완료: {report.path}")
                QMessageBox.information(self, "저장 완료", f"{len(report.sheets)}개 페이지를 저장했습니다.\n{report.path}")
            self.page_summary.setText("포함: " + ", ".join(report.sheets))
            self.log.appendPlainText("포함 페이지: " + ", ".join(report.sheets))
            for name, reason in report.omitted.items():
                self.log.appendPlainText(f"제외 · {name}: {reason}")
            for warning in report.warnings:
                self.log.appendPlainText(warning)

    def show_preview(self):
        data = self.preview_selector.currentData()
        if not data:
            return
        kind, name = data
        if kind == "image":
            pixmap = QPixmap(name)
            self.preview_image.setPixmap(pixmap.scaled(max(400, self.preview_tabs.width()-35), max(300, self.preview_tabs.height()-65), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
            self.preview_tabs.setCurrentIndex(0)
        elif self.preview_book:
            from openpyxl import load_workbook
            book = load_workbook(self.preview_book, read_only=True, data_only=True)
            try:
                sheet = book[name]
                rows = []
                for row in sheet.iter_rows(min_row=1, max_row=min(40, sheet.max_row), max_col=min(40, sheet.max_column), values_only=True):
                    cells = "".join(f"<td>{html.escape(str(v) if v is not None else '')}</td>" for v in row)
                    rows.append(f"<tr>{cells}</tr>")
                self.preview_table.setHtml("<style>table{border-collapse:collapse;background:white;color:#222}td{border:1px solid #ccc;padding:5px;white-space:nowrap}</style><table>" + "".join(rows) + "</table>")
            finally:
                book.close()
            self.preview_tabs.setCurrentIndex(1)

    def clear_preview(self):
        self.preview_book = None
        self.preview_images = []
        self.preview_selector.clear()
        self.preview_image.clear()
        self.preview_table.clear()
        self.page_summary.setText("입력과 연결을 확인한 뒤 미리보기를 갱신하세요.")

    def save_image(self):
        data = self.preview_selector.currentData()
        if not data or data[0] != "image":
            self.error("미리보기에서 저장할 그림을 먼저 선택하세요.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "그림 저장", "placement.png", "PNG (*.png)")
        if path:
            try:
                shutil.copyfile(data[1], path if path.lower().endswith(".png") else path + ".png")
            except OSError as exc:
                self.error(exc)

    def apply_settings(self):
        settings = self.config.settings
        self.title_input.setText(settings.title)
        self.product_input.setText(settings.product)
        self.date_input.setText(settings.report_date)
        self.revision_input.setText(settings.revision)
        self.ground_input.setText(", ".join(settings.ground_nets))
        self.plot_line_width.setValue(settings.plot_line_width_pt)
        self.match_plot_channel_color.setChecked(settings.match_plot_channel_color)
        self.show_double_stack.setChecked(settings.show_double_stack)
        self.mirror.setChecked(settings.bottom_mirror)
        self.update_priority_status()

    def save_project(self):
        if self.runner.busy:
            return False
        path, _ = QFileDialog.getSaveFileName(self, "프로젝트 저장", self.project_path or "project.report.json", "프로젝트 (*.report.json)")
        if path:
            try:
                path = path if path.lower().endswith(".report.json") else path + ".report.json"
                sources = {"spd": self.spd_path.text().strip(), "touchstone": self.ts_path.text().strip()}
                signatures = {key: source.signature for key, source in (("spd", self.spd), ("touchstone", self.ts)) if source and sources[key] and Path(sources[key]).resolve() == Path(source.path).resolve()}
                save_project(path, self.collect_config(), sources, signatures)
                self.project_path = path
                self.status.setText(f"프로젝트 저장 완료: {path}")
                self.saved_state = self.state_text()
                return True
            except Exception as exc:
                self.error(exc)
        return False

    def state_text(self):
        return json.dumps({"config": asdict(self.collect_config()), "spd": self.spd_path.text(), "touchstone": self.ts_path.text()}, ensure_ascii=False, sort_keys=True)

    def confirm_unsaved(self):
        try:
            if self.state_text() == self.saved_state:
                return True
        except ValueError:
            pass
        choice = QMessageBox.question(self, "저장하지 않은 설정", "현재 프로젝트 설정을 저장할까요?", QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel)
        if choice == QMessageBox.StandardButton.Save:
            return self.save_project()
        return choice == QMessageBox.StandardButton.Discard

    def open_project(self):
        if self.runner.busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "프로젝트 열기", "", "프로젝트 (*.report.json)")
        if not path:
            return
        if not self.confirm_unsaved():
            return
        try:
            config, sources, _, changed = load_project(path)
            self.clear_preview()
            self.config = config
            self.project_path = path
            self.apply_settings()
            self.fill_mappings()
            self.fill_dcr()
            self.spd_path.setText(sources.get("spd", ""))
            self.ts_path.setText(sources.get("touchstone", ""))
            self.saved_state = self.state_text()
            self.spd = self.ts = None
            self.loaded_paths = {"spd": "", "touchstone": ""}
            self.fill_caps()
            if changed:
                self.config.dcr.clear()
                self.fill_dcr()
                self.log.appendPlainText("원본이 변경되었거나 없습니다. 파일을 다시 읽고 채널 연결과 CAP 수정값을 확인하세요.")
                self.log.appendPlainText("이전 원본에 연결된 DCR은 비웠습니다. 필요한 값은 다시 가져오세요.")
            if any(sources.values()):
                self.pending_config = config
                self.load_inputs()
            else:
                self.status.setText("프로젝트를 열었습니다.")
        except Exception as exc:
            self.error(exc)

    def new_project(self):
        if self.runner.busy:
            return
        if not self.confirm_unsaved():
            return
        self.config = ReportConfig()
        self.spd = self.ts = None
        self.project_path = None
        self.loaded_paths = {"spd": "", "touchstone": ""}
        self.spd_path.clear()
        self.ts_path.clear()
        self.apply_settings()
        self.fill_mappings()
        self.fill_caps()
        self.fill_dcr()
        self.clear_preview()
        self.log.clear()
        self.tabs.setCurrentIndex(0)
        self.saved_state = self.state_text()

    def open_help(self):
        if not hasattr(self, "help_window"):
            self.help_window = HelpWindow(self)
        if self.help_window.isMinimized():
            self.help_window.showNormal()
        self.help_window.show()
        self.help_window.raise_()
        self.help_window.activateWindow()

    def closeEvent(self, event):
        if self.runner.busy:
            if QMessageBox.question(self, "종료", "진행 중인 작업을 취소하고 종료할까요?") != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.runner.cleanup(force=True)
        if not self.confirm_unsaved():
            event.ignore()
            return
        self.temp.cleanup()
        event.accept()
