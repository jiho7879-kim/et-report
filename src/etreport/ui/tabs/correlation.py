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
    QHBoxLayout,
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
HEADERS = ("순위", "Y", "X", "R²", "r", "기울기", "p", "n", "2차 계수")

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
        self.ed_filter.setPlaceholderText(
            "item 이름으로 거르기 — * 와일드카드 (예: AA*S*)")
        self.ed_filter.setToolTip(
            "X·Y 어느 쪽이든 맞으면 남깁니다. * = 아무 글자, ? = 한 글자.\n"
            "AA*S* → AA 뒤 어딘가에 S가 있는 이름 (대소문자 무시)")
        self.ed_filter.setClearButtonEnabled(True)
        self.ed_filter.textChanged.connect(self._apply_filter)
        lay.addWidget(self.ed_filter)
        lay.addLayout(self._filter_bar())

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
        self.canvas.bus = bus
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
        self.btn_report = GhostButton("리포트로 보내기")
        self.btn_report.setToolTip(
            "보이는 결과 위에서 N쌍(인스펙터 [보낼 개수])을 리포트 구성의\n"
            "새 페이지로 더합니다(6개씩 한 장). PPT에도 그대로 들어갑니다.")
        self.btn_report.clicked.connect(self.send_to_report)
        for b in (self.btn_copy, self.btn_explore, self.btn_report):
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
                           extra=[self.btn_copy, self.btn_report,
                                  self.btn_explore])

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

        self.chk_linked = QCheckBox("계산항목 제외")
        self.chk_linked.setChecked(True)
        self.chk_linked.setToolTip(
            "한쪽이 다른 쪽을 계산하는 재료인 쌍(ADDP 수식 — 예: Idsat N/P와\n"
            "Idsat N SVT)을 뺍니다. 측정이 아니라 정의가 만든 상관입니다.")
        self.chk_linked.toggled.connect(self.mark_stale)
        card.body.addWidget(self.chk_linked)
        self.chk_siblings = QCheckBox("R² 1인 경우 제외")
        self.chk_siblings.setToolTip(
            "같은 값을 두 번 변환한 수식끼리라 R²가 1에 붙는 쌍을 뺍니다.\n"
            "기준: 둘 다 ADDP이고 재료를 하나라도 함께 쓰는 쌍\n"
            "(예: Vt 편차 근사와 Exp 항은 둘 다 Vt delta N의 변환).")
        self.chk_siblings.toggled.connect(self.mark_stale)
        card.body.addWidget(self.chk_siblings)

        from etreport.model.specs import FIT_METHOD_LABELS
        self.cmb_method = QComboBox()
        self.cmb_method.addItems(list(FIT_METHOD_LABELS))
        self.cmb_method.setToolTip(
            "최소제곱 (1차) — 보통의 직선 회귀\n"
            "로버스트 (Huber) — 튀는 점에 끌려가지 않는 직선, R²는 가중 R²\n"
            f"  (모든 쌍이면 최소제곱 위 {corr.MAX_ROBUST_REFIT:,}쌍만 다시 맞춤)\n"
            "2차 — y = a·x² + b·x + c, p는 F 검정\n"
            "그림의 회귀선도 같은 방식으로 그립니다.")
        on_combo(self.cmb_method, self.mark_stale)
        card.body.addWidget(row("방식", self.cmb_method, stretch_at=1))

        self.cmb_fit = QComboBox()
        self.cmb_fit.addItems(["전체 하나", "범례(그룹)마다"])
        self.cmb_fit.setToolTip(
            "전체 하나 — 보이는 점 전체로 한 줄(표의 R²와 같은 맞춤)\n"
            "범례(그룹)마다 — 그룹마다 그룹 색 톤으로 한 줄씩")
        on_combo(self.cmb_fit, self._redraw_current)
        card.body.addWidget(row("회귀선", self.cmb_fit, stretch_at=1))

        self.spn_send = QSpinBox()
        self.spn_send.setRange(1, 60)
        self.spn_send.setValue(6)
        self.spn_send.setToolTip("[리포트로 보내기]가 보이는 결과 위에서 몇 쌍을 보낼지\n"
                                 "(6개가 리포트 한 장)")
        card.body.addWidget(row("보낼 개수", self.spn_send, stretch_at=1))

        hint = QLabel("로그 축 item(로그 패턴)은 log10 공간에서 맞춥니다 —\n"
                      "그림 위 R²와 같은 값입니다.\n"
                      "제외·이상치 필터·숨긴 그룹은 빠집니다.\n"
                      "점의 그룹·색·심볼은 아래 [그룹] 절에서 고칩니다\n"
                      "(바꾼 뒤 [스크리닝] — 숨긴 그룹은 표에서도 빠집니다).")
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
        sib = self.chk_siblings.isChecked()
        from etreport.model.specs import FIT_METHODS
        method = FIT_METHODS[max(0, self.cmb_method.currentIndex())]
        base = corr.plot_frame(st)          # 상태는 UI 스레드에서 읽는다
        cols = corr.candidates(st)

        def work(report):
            return corr.screen(st, target, cols=cols, mode=mode, min_n=min_n,
                               skip_linked=skip, method=method,
                               skip_siblings=sib, base=base, report=report)

        from etreport.ui.widgets.worker import run_in_background
        self.btn_run.setEnabled(False)
        self.lbl_info.setText("계산 중…")
        run_in_background(self, "회귀 스크리닝", work, done=self._done,
                          with_progress=True,
                          always=lambda: self.btn_run.setEnabled(True))

    def _done(self, res: corr.ScreenResult) -> None:
        keep = self.current()            # 다시 계산해도 보던 쌍을 그대로 고른다
        self.result = res
        self._fill_table()
        from etreport.model.specs import FIT_METHOD_LABELS, FIT_METHODS
        what = (f"{res.target} vs 나머지" if res.target else "모든 쌍")
        what += f" · {FIT_METHOD_LABELS[FIT_METHODS.index(res.method)]}"
        msg = f"{what} · 열 {res.columns}개 · 쌍 {res.pairs:,}개"
        if res.notes:
            msg += " — " + " · ".join(res.notes)
        self.lbl_info.setText(msg)
        self.lbl_info.setToolTip("\n".join(res.notes))
        has = bool(res.rows)
        self.btn_copy.setEnabled(has)
        self.btn_explore.setEnabled(has)
        self.btn_report.setEnabled(has)
        if has:
            self._select_pair(keep)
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
                     _NumItem(corr.fmt_p(f.p), f.p), _NumItem(f"{f.n:,}", f.n),
                     _NumItem(f"{f.curv:.4g}", f.curv)]
            for c, item in enumerate(cells):
                t.setItem(i, c, item)
        t.blockSignals(False)
        t.setSortingEnabled(True)
        # 머리글의 기본 정렬 표시는 내림차순이라 켜는 순간 순위가 뒤집힌다
        t.sortItems(0, Qt.AscendingOrder)
        # 대상을 정했으면 Y 열은 전부 같은 값이다 — 자리를 X에 준다
        t.setColumnHidden(1, bool(res and res.target))
        # 2차 계수는 2차일 때만, r은 2차일 때 부호가 없는 다중 상관(√R²)이다
        t.setColumnHidden(8, not (res and res.method == "quad"))
        t.resizeColumnsToContents()
        self._apply_filter(self.ed_filter.text())

    # ── 거르기 — 검색어(와일드카드) + 열 필터(AND) ────────────
    def _filter_bar(self) -> QHBoxLayout:
        """[열 ▾][연산 ▾][값][＋ 필터] 그리고 걸려 있는 필터 칩(✕로 뺀다)."""
        self.filters: list[corr.RowFilter] = []
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(6)
        self.cmb_fcol = QComboBox()
        self.cmb_fcol.addItems(list(corr.FILTER_COLUMNS))
        self.cmb_fcol.setToolTip("거를 열 — |r|은 r의 절댓값")
        self.cmb_fop = QComboBox()
        self.ed_fval = QLineEdit()
        self.ed_fval.setPlaceholderText("값")
        self.ed_fval.setMaximumWidth(140)
        self.ed_fval.returnPressed.connect(self._add_filter)
        self.btn_fadd = GhostButton("＋ 필터")
        self.btn_fadd.setToolTip("조건을 더합니다 — 여러 개면 전부 맞는 줄만(AND)")
        self.btn_fadd.clicked.connect(self._add_filter)
        on_combo(self.cmb_fcol, self._sync_ops, delay=0)
        self._sync_ops()
        for w in (QLabel("열 필터"), self.cmb_fcol, self.cmb_fop, self.ed_fval,
                  self.btn_fadd):
            bar.addWidget(w)
        self.chips = QHBoxLayout()
        self.chips.setContentsMargins(0, 0, 0, 0)
        self.chips.setSpacing(4)
        bar.addLayout(self.chips)
        bar.addStretch(1)
        self.lbl_shown = QLabel()
        self.lbl_shown.setObjectName("hint")
        bar.addWidget(self.lbl_shown)
        return bar

    def _sync_ops(self) -> None:
        """글자 열은 포함·같음…, 숫자 열은 부등호."""
        col = self.cmb_fcol.currentText()
        ops = corr.TEXT_OPS if col in corr.TEXT_COLUMNS else corr.NUM_OPS
        self.cmb_fop.clear()
        self.cmb_fop.addItems(list(ops))
        self.ed_fval.setPlaceholderText(
            "이름 (* 가능)" if col in corr.TEXT_COLUMNS else "숫자 (1e-3 가능)")

    def add_filter(self, column: str, op: str, value: str) -> bool:
        f = corr.RowFilter(column, op, value.strip())
        if not f.valid() or f in self.filters:
            return False
        self.filters.append(f)
        btn = GhostButton(f"{f.label()}  ✕")
        btn.setToolTip("눌러서 이 필터를 뺍니다")
        btn.clicked.connect(lambda _=False, f=f, b=btn: self._drop_filter(f, b))
        self.chips.addWidget(btn)
        self._apply_filter()
        return True

    def _add_filter(self) -> None:
        if self.add_filter(self.cmb_fcol.currentText(),
                           self.cmb_fop.currentText(), self.ed_fval.text()):
            self.ed_fval.clear()
        else:
            self.ed_fval.selectAll()

    def _drop_filter(self, f: corr.RowFilter, btn) -> None:
        if f in self.filters:
            self.filters.remove(f)
        from etreport.ui.tabs.common import detach
        detach(btn)
        self._apply_filter()

    def clear_filters(self) -> None:
        self.filters.clear()
        from etreport.ui.tabs.common import detach
        while self.chips.count():
            w = self.chips.takeAt(0).widget()
            if w is not None:
                detach(w)
        self._apply_filter()

    def _apply_filter(self, *_args) -> None:
        res = self.result
        search = self.ed_filter.text()
        shown = 0
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            i = item.data(_IDX) if item is not None else None
            hit = (res is not None and isinstance(i, int)
                   and corr.keep_row(res.rows[i], search, self.filters))
            self.table.setRowHidden(r, not hit)
            shown += bool(hit)
        # 보던 줄이 걸러져 사라졌으면 남은 첫 줄로 — 숨은 쌍의 그림이 남지 않게
        sel = self.table.selectionModel().selectedRows()
        if res is not None and shown and (not sel or self.table.isRowHidden(sel[0].row())):
            self._select_pair(None)
        total = self.table.rowCount()
        self.lbl_shown.setText(f"{shown:,} / {total:,}줄" if total and shown != total
                               else "")

    def _select_pair(self, keep: corr.PairResult | None) -> None:
        """같은 (X, Y) 줄이 보이면 그것을, 아니면 보이는 첫 줄을 고른다."""
        first = None
        for r in range(self.table.rowCount()):
            if self.table.isRowHidden(r):
                continue
            i = self.table.item(r, 0).data(_IDX)
            row = self.result.rows[i]
            if first is None:
                first = r
            if keep is not None and (row.x, row.y) == (keep.x, keep.y):
                self.table.selectRow(r)
                return
        if first is not None:
            self.table.selectRow(first)

    def current(self) -> corr.PairResult | None:
        res = self.result
        rows = self.table.selectionModel().selectedRows() if res else []
        if not rows:
            return None
        item = self.table.item(rows[0].row(), 0)
        i = item.data(_IDX) if item is not None else None
        return res.rows[i] if isinstance(i, int) and 0 <= i < len(res.rows) else None

    # ── 그리기 ───────────────────────────────────────────────
    def spec_for(self, f: corr.PairResult):
        spec = corr.plot_spec(f, self.result.mode, self.result.method)
        if self.cmb_fit.currentIndex() == 1:
            spec.fit_scope = "group"
        return spec

    def _row_selected(self) -> None:
        f = self.current()
        if f is None or self.result is None:
            return
        self.body.setCurrentWidget(self.canvas)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.canvas.draw_spec(self.spec_for(f))
        finally:
            QApplication.restoreOverrideCursor()

    def _redraw_current(self) -> None:
        """그림 설정(회귀선 범위)만 바뀜 — 계산은 그대로, 보던 그림만 다시."""
        self._row_selected()

    def _open_explore(self) -> None:
        f = self.current()
        if f is not None and self.result is not None and self.on_open:
            self.on_open(self.spec_for(f))

    def _copy(self) -> None:
        if not self.result:
            return
        rows = self.visible_rows()
        QApplication.clipboard().setText(corr.to_tsv(self.result, rows))
        from etreport.ui.widgets.toast import toast
        toast(self, f"결과 {len(rows):,}줄을 복사했습니다(보이는 순서·거른 결과)")

    def send_to_report(self) -> int:
        """보이는 결과 위 N쌍 → 리포트 새 페이지. 더한 페이지 수를 돌려준다."""
        from etreport.ui.widgets.toast import toast
        st = self.state
        rows = self.visible_rows()[:self.spn_send.value()]
        if not rows or self.result is None:
            return 0
        if st.report is None:
            toast(self, "리포트가 없습니다 — 레일에서 Plot 템플릿을 고르고 [적용]")
            return 0
        res = self.result
        title = (f"회귀 스크리닝 · {res.target}" if res.target
                 else "회귀 스크리닝 · 모든 쌍")
        start = max((p.number for p in st.report.pages), default=0) + 1
        pages = corr.report_pages(rows, res.mode, res.method, start, title)
        if self.cmb_fit.currentIndex() == 1:
            for pg in pages:
                for s in pg.slots:
                    if s is not None:
                        s.fit_scope = "group"
        st.report.pages.extend(pages)
        self.bus.report_changed.emit()
        toast(self, f"{len(rows)}쌍을 리포트 {len(pages)}장(Page {start}~)에 더했습니다")
        return len(pages)

    def visible_rows(self) -> list[corr.PairResult]:
        """화면에 보이는 줄 — 정렬 순서 그대로, 거른 줄은 빼고."""
        if not self.result:
            return []
        out = []
        for r in range(self.table.rowCount()):
            if not self.table.isRowHidden(r):
                out.append(self.result.rows[self.table.item(r, 0).data(_IDX)])
        return out
