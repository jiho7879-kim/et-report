"""회귀 스크리닝 탭 — 숫자 열끼리 1차 회귀를 한꺼번에 돌려 유의 인자를 줄 세운다.

대상(Y)을 하나 고르면 나머지 숫자 열 전부를 X로, 비우면 모든 쌍을 맞춘다.
결과는 R² 순으로 표에 놓이고, 줄을 고르면 아래 캔버스가 그 산점도를 회귀선
('전체 하나')·R²·식과 함께 그린다 — 렌더러는 탐색·리포트와 같은 것이다.

계산(`model/correlation.py`)은 워커에서, 그리기는 UI 스레드에서 한다(matplotlib은
스레드 안전하지 않다). 지연 계산 규약대로 [적용]·제외·그룹이 바뀌면 버튼만
dirty가 되고 [스크리닝]을 눌러야 다시 계산한다 — 열이 많으면 수 초 걸린다.
"""
from __future__ import annotations

import math

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from etreport.model import correlation as corr
from etreport.model.state import AppState, StateBus
from etreport.ui.actionbar import ActionItems
from etreport.ui.tabs.common import StaleMixin, on_combo
from etreport.ui.widgets.autocomplete import AutoCompleteEdit
from etreport.ui.widgets.cards import Card, GhostButton, row
from etreport.ui.widgets.plot_canvas import PlotCanvas

#: 표 머리글 — 숫자 열은 정렬할 때 글자가 아니라 값으로 비교한다
HEADERS = ("순위", "Y", "X", "R²", "r", "기울기", "p", "n")

_IDX = Qt.UserRole + 1          # 0열에 담는 결과 번호(정렬해도 따라간다)


class _NumItem(QTableWidgetItem):
    """글자는 보기 좋게, 정렬은 값으로."""

    def __init__(self, text: str, value: float) -> None:
        super().__init__(text)
        self.setData(Qt.UserRole, value)
        self.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)

    def __lt__(self, other) -> bool:
        a, b = self.data(Qt.UserRole), other.data(Qt.UserRole)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            # NaN은 늘 뒤로
            if math.isnan(a):
                return False
            if math.isnan(b):
                return True
            return a < b
        return super().__lt__(other)


class CorrelationTab(StaleMixin, QWidget):
    stale_button_attr = "btn_run"
    stale_label_attr = "lbl_info"
    stale_message = "변경됨 — [스크리닝]"
    auto_refresh = False

    def __init__(self, state: AppState, bus: StateBus, parent=None) -> None:
        super().__init__(parent)
        self.state, self.bus = state, bus
        self.result: corr.ScreenResult | None = None
        #: 결과 줄 → 탐색에서 열기(워크스페이스가 탭 전환과 함께 채운다)
        self.on_open = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 14)
        lay.setSpacing(8)

        self.ed_filter = QLineEdit()
        self.ed_filter.setPlaceholderText("결과에서 item 이름으로 거르기")
        self.ed_filter.setClearButtonEnabled(True)
        self.ed_filter.textChanged.connect(self._apply_filter)
        lay.addWidget(self.ed_filter)

        self.table = QTableWidget(0, len(HEADERS))
        self.table.setHorizontalHeaderLabels(list(HEADERS))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.Interactive)
        self.table.itemSelectionChanged.connect(self._row_selected)
        self.table.cellDoubleClicked.connect(lambda *_: self._open_explore())

        self.canvas = PlotCanvas(state)
        self.empty = QLabel()
        self.empty.setObjectName("emptyHint")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        self.body = QStackedWidget()
        self.body.addWidget(self.canvas)
        self.body.addWidget(self.empty)

        # 위 = 결과 표, 아래 = 그림. 1366×768에서 그림이 눌리지 않게 그림 쪽에
        # 더 준다(표는 줄을 넘겨 보는 곳이라 몇 줄만 보여도 된다).
        self.split = QSplitter(Qt.Vertical)
        self.split.addWidget(self.table)
        self.split.addWidget(self.body)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 2)
        self.split.setSizes([200, 400])
        lay.addWidget(self.split, 1)

        self.btn_run = QPushButton("스크리닝")
        self.btn_run.setToolTip("숫자 열끼리 1차 회귀를 돌려 R² 순으로 줄 세웁니다"
                                " (Ctrl+Enter)")
        self.btn_run.clicked.connect(self.run)
        self.lbl_info = QLabel()
        self.lbl_info.setObjectName("hint")
        self.btn_copy = GhostButton("결과 복사")
        self.btn_copy.setToolTip("결과 표를 엑셀에 붙일 수 있게 복사합니다(TSV)")
        self.btn_copy.clicked.connect(self._copy)
        self.btn_explore = GhostButton("탐색에서 열기")
        self.btn_explore.setToolTip("고른 쌍을 탐색 탭으로 넘깁니다 — 점 제외·"
                                    "리포트 추가는 거기서 (줄 더블클릭과 같음)")
        self.btn_explore.clicked.connect(self._open_explore)
        for b in (self.btn_copy, self.btn_explore):
            b.setEnabled(False)

        self._sections = [self._setup_card()]
        for sig in (bus.data_changed, bus.groups_changed, bus.exclusion_changed):
            sig.connect(self.mark_stale)
        self._stale = True
        self.mark_stale()
        self._show_empty()

    # ── 워크스페이스에 넘기는 것 ─────────────────────────────
    def action_items(self) -> ActionItems:
        return ActionItems(primary=self.btn_run, status=self.lbl_info,
                           extra=[self.btn_copy, self.btn_explore])

    def inspector_sections(self) -> list[QWidget]:
        return self._sections

    def _setup_card(self) -> Card:
        card = Card("회귀 스크리닝")
        card.setObjectName("probeSection")
        self.ed_target = AutoCompleteEdit(lambda: corr.candidates(self.state),
                                          comma=False)
        self.ed_target.setPlaceholderText("비우면 모든 쌍")
        self.ed_target.setToolTip(
            "Y로 볼 item — 나머지 숫자 열 전부를 X로 맞춰 봅니다.\n"
            f"비우면 모든 쌍(열 {corr.MAX_PAIR_COLUMNS}개까지)을 맞춥니다.")
        self.ed_target.editingFinished.connect(self.mark_stale)
        card.body.addWidget(row("대상 Y", self.ed_target, stretch_at=1))

        self.cmb_mode = QComboBox()
        self.cmb_mode.addItems(list(corr.MODE_LABELS))
        self.cmb_mode.setToolTip("점 하나를 무엇으로 볼지 — 탐색 탭의 [점]과 같습니다.\n"
                                 "wafer 집계는 (그룹, lot, wafer)마다 한 점")
        on_combo(self.cmb_mode, self.mark_stale)
        card.body.addWidget(row("점", self.cmb_mode, stretch_at=1))

        self.spn_min_n = QSpinBox()
        self.spn_min_n.setRange(3, 100000)
        self.spn_min_n.setValue(corr.MIN_N)
        self.spn_min_n.setToolTip("x·y가 함께 있는 점이 이보다 적은 쌍은 뺍니다")
        self.spn_min_n.valueChanged.connect(self.mark_stale)
        card.body.addWidget(row("최소 점 수", self.spn_min_n, stretch_at=1))

        self.chk_linked = QCheckBox("수식으로 이어진 쌍 빼기")
        self.chk_linked.setChecked(True)
        self.chk_linked.setToolTip(
            "한쪽이 다른 쪽의 ADDP 수식 재료인 쌍(예: Idsat N/P와 Idsat N SVT)은\n"
            "측정이 아니라 정의가 만든 상관이라 뺍니다.")
        self.chk_linked.toggled.connect(self.mark_stale)
        card.body.addWidget(self.chk_linked)

        hint = QLabel("로그 축 item(로그 패턴)은 log10 공간에서 맞춥니다 —\n"
                      "그림 위 R²와 같은 값입니다.\n"
                      "제외·이상치 필터·숨긴 그룹은 빠집니다.")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        card.body.addWidget(hint)
        return card

    # ── 상태 ─────────────────────────────────────────────────
    def mode(self) -> str:
        i = self.cmb_mode.currentIndex()
        return corr.MODES[i] if 0 <= i < len(corr.MODES) else "site"

    def refresh(self) -> None:
        """탭을 켤 때 — 계산은 무거우므로 [스크리닝]을 눌러야만 한다."""
        if self.result is None:
            self._show_empty()

    def _show_empty(self) -> None:
        st = self.state
        if st.data is None:
            from etreport.ui import guidance
            self.empty.setText(guidance.empty_message(st, "plot"))
        else:
            n = len(corr.candidates(st))
            self.empty.setText(
                f"숫자 열 {n}개 — 대상 Y를 고르고(비우면 모든 쌍) [스크리닝]을\n"
                "누르세요. 결과 줄을 고르면 여기에 산점도가 그려집니다.")
        self.body.setCurrentWidget(self.empty)

    # ── 계산 ─────────────────────────────────────────────────
    def run(self) -> None:
        st = self.state
        self.mark_fresh()
        if st.data is None:
            self._show_empty()
            self.lbl_info.setText("데이터 없음")
            return
        target = self.ed_target.text().strip()
        mode = self.mode()
        min_n = self.spn_min_n.value()
        skip = self.chk_linked.isChecked()
        base = corr.plot_frame(st)          # 상태는 UI 스레드에서 읽는다
        cols = corr.candidates(st)

        def work(report):
            return corr.screen(st, target, cols=cols, mode=mode, min_n=min_n,
                               skip_linked=skip, base=base, report=report)

        from etreport.ui.widgets.worker import run_in_background
        self.btn_run.setEnabled(False)
        self.lbl_info.setText("계산 중…")
        run_in_background(self, "회귀 스크리닝", work, done=self._done,
                          with_progress=True,
                          always=lambda: self.btn_run.setEnabled(True))

    def _done(self, res: corr.ScreenResult) -> None:
        self.result = res
        self._fill_table()
        what = (f"{res.target} vs 나머지" if res.target else "모든 쌍")
        msg = f"{what} · 열 {res.columns}개 · 쌍 {res.pairs:,}개"
        if res.notes:
            msg += " — " + " · ".join(res.notes)
        self.lbl_info.setText(msg)
        self.lbl_info.setToolTip("\n".join(res.notes))
        has = bool(res.rows)
        self.btn_copy.setEnabled(has)
        self.btn_explore.setEnabled(has)
        if has:
            self.table.selectRow(0)
        else:
            self.empty.setText("맞출 수 있는 쌍이 없습니다\n" + "\n".join(res.notes))
            self.body.setCurrentWidget(self.empty)

    def _fill_table(self) -> None:
        t = self.table
        res = self.result
        t.setSortingEnabled(False)
        t.blockSignals(True)
        t.setRowCount(0)
        rows = res.rows if res else []
        t.setRowCount(len(rows))
        for i, f in enumerate(rows):
            rank = _NumItem(str(i + 1), i + 1)
            rank.setData(_IDX, i)
            x_txt = f"{f.x}  (log)" if f.logx else f.x
            y_txt = f"{f.y}  (log)" if f.logy else f.y
            cells = [rank, QTableWidgetItem(y_txt), QTableWidgetItem(x_txt),
                     _NumItem(f"{f.r2:.3f}", f.r2), _NumItem(f"{f.r:+.3f}", f.r),
                     _NumItem(f"{f.slope:.4g}", f.slope),
                     _NumItem(corr.fmt_p(f.p), f.p), _NumItem(f"{f.n:,}", f.n)]
            for c, item in enumerate(cells):
                t.setItem(i, c, item)
        t.blockSignals(False)
        t.setSortingEnabled(True)
        # 머리글의 기본 정렬 표시는 내림차순이라 켜는 순간 순위가 뒤집힌다
        t.sortItems(0, Qt.AscendingOrder)
        # 대상을 정했으면 Y 열은 전부 같은 값이다 — 자리를 X에 준다
        t.setColumnHidden(1, bool(res and res.target))
        t.resizeColumnsToContents()
        self._apply_filter(self.ed_filter.text())

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().lower()
        for r in range(self.table.rowCount()):
            hit = not needle or any(
                needle in (self.table.item(r, c).text().lower())
                for c in (1, 2) if self.table.item(r, c) is not None)
            self.table.setRowHidden(r, not hit)

    def current(self) -> corr.PairResult | None:
        res = self.result
        rows = self.table.selectionModel().selectedRows() if res else []
        if not rows:
            return None
        item = self.table.item(rows[0].row(), 0)
        i = item.data(_IDX) if item is not None else None
        return res.rows[i] if isinstance(i, int) and 0 <= i < len(res.rows) else None

    # ── 그리기 ───────────────────────────────────────────────
    def _row_selected(self) -> None:
        f = self.current()
        if f is None or self.result is None:
            return
        self.body.setCurrentWidget(self.canvas)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.canvas.draw_spec(corr.plot_spec(f, self.result.mode))
        finally:
            QApplication.restoreOverrideCursor()

    def _open_explore(self) -> None:
        f = self.current()
        if f is not None and self.result is not None and self.on_open:
            self.on_open(corr.plot_spec(f, self.result.mode))

    def _copy(self) -> None:
        if not self.result:
            return
        QApplication.clipboard().setText(corr.to_tsv(self.result))
        from etreport.ui.widgets.toast import toast
        toast(self, f"결과 {len(self.result.rows):,}줄을 복사했습니다")
