"""리포트 구성 탭 — 슬롯 배치·미리보기·PPT 생성.

슬롯을 드래그해 order를 바꾸고, [템플릿에 저장]으로 plot 템플릿 엑셀에 되쓴다.
미리보기는 [미리보기]를 누를 때(또는 이 화면을 보고 있을 때) 그린다.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from etreport.model.specs import (
    FIT_METHOD_LABELS,
    FIT_METHODS,
    FIT_SCOPE_LABELS,
    FIT_SCOPES,
    GEOM_COLUMNS,
    PLOT_TYPE_LABELS,
    PLOT_TYPES,
    POINT_MODES,
)
from etreport.model.state import AppState, StateBus
from etreport.ui.actionbar import ActionItems
from etreport.ui.tabs.common import StaleMixin, detach, on_combo
from etreport.ui.widgets.autocomplete import AutoCompleteEdit
from etreport.ui.widgets.cards import ChromeSection, GhostButton, row
from etreport.ui.widgets.page_strip import PageStrip
from etreport.ui.widgets.plot_canvas import PlotCanvas
from etreport.ui.widgets.slot_grid import SlotFrame, swap_slots
from etreport.ui.widgets.toast import toast
from etreport.ui.widgets.worker import run_in_background

#: 예전 이름 — 이 모듈의 섹션 위젯은 cards.ChromeSection 하나로 합쳤다.
_ChromeSection = ChromeSection


class ReportTab(StaleMixin, QWidget):
    """슬롯을 드래그로 재배치하고, 슬롯 안에서 바로 점을 제외할 수 있다.

    order(=슬롯 위치)를 화면에서 바꾸면 [템플릿에 저장]으로 엑셀에 되쓴다.
    """

    stale_button_attr = "btn_draw"

    def __init__(self, state: AppState, bus: StateBus, parent=None) -> None:
        super().__init__(parent)
        self.state, self.bus = state, bus
        self.page_idx = 0
        self.sel_slot: int | None = None
        self._frames: list[SlotFrame] = []
        self._canvases: dict[int, PlotCanvas] = {}   # 슬롯 index → 살아 있는 캔버스

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 14)
        lay.setSpacing(8)

        # 페이지는 **가로 스트립**이다 — 세로 목록(158px)을 슬라이드에 돌려준다
        # (설계 §2). 3장이면 전부 보이고 30장이어도 세로 높이는 36px 그대로다.
        self.pages = PageStrip()
        self.pages.currentRowChanged.connect(self._page_changed)
        lay.addWidget(self.pages)

        mid = QVBoxLayout()
        bar = QHBoxLayout()
        self.ed_title = QLineEdit()
        self.ed_title.textEdited.connect(self._title_changed)
        bar.addWidget(QLabel("페이지 제목"))
        bar.addWidget(self.ed_title, 1)
        mid.addLayout(bar)

        # [미리보기]·[PPT 생성]·[템플릿에 저장]은 하단 액션바가 갖는다
        # (설계 §1 규칙 3 — 주 동작은 움직이지 않고, 결과는 오른쪽 끝에서 꺼낸다).
        self.btn_draw = QPushButton("미리보기")
        self.btn_draw.setToolTip("이 페이지의 슬롯을 다시 그립니다 (Ctrl+Enter)")
        self.btn_draw.clicked.connect(self.rebuild)
        self.btn_save_tpl = GhostButton("템플릿에 저장")
        self.btn_save_tpl.setToolTip(
            "화면 배치를 plot 템플릿 엑셀에 되씁니다 (.bak 사본 생성)")
        self.btn_save_tpl.clicked.connect(self._save_template)
        self.btn_ppt = QPushButton("PPT 생성")
        self.btn_ppt.clicked.connect(self._ppt)

        tools = QHBoxLayout()
        self.chk_pick = QCheckBox("클릭·드래그로 점 제외")
        self.chk_pick.setToolTip(
            "점을 클릭하거나 네모로 끌어 감싸면 그 점들이 빠집니다.\n"
            "되돌리기는 Ctrl+Z — 한 번 끈 네모가 통째로 돌아옵니다.\n"
            "끄면 클릭·드래그가 점을 고릅니다(Shift·Ctrl로 더하기) —\n"
            "오른쪽 클릭 메뉴에서 고른 점으로 다른 plot·wafer map을 엽니다.")
        self.chk_pick.toggled.connect(lambda _: self.rebuild())
        tools.addWidget(self.chk_pick)
        self.chk_all = QCheckBox("모든 plot에서 함께 제외")
        self.chk_all.setChecked(True)
        self.chk_all.setToolTip(
            "켜면 같은 측정점이 모든 plot·표·PPT에서 함께 빠집니다.\n"
            "끄면 이 plot에서만 빠집니다.")
        self.chk_all.toggled.connect(self._all_toggled)
        self.state.exclude_all_plots = True
        tools.addWidget(self.chk_all)
        tools.addSpacing(14)
        hint = QLabel("슬롯을 끌어다 놓으면 자리가 바뀝니다 · "
                      "점을 고르고 오른쪽 클릭 → 세부 분석")
        hint.setObjectName("hint")
        tools.addWidget(hint)
        tools.addStretch(1)
        self.lbl_excl = QLabel()          # 액션바 가운데 상태 줄
        self.lbl_excl.setObjectName("hint")
        mid.addLayout(tools)

        self.slide = QFrame()
        self.slide.setObjectName("slide")
        sv = QVBoxLayout(self.slide)
        sv.setContentsMargins(16, 14, 16, 16)
        self.slide_title = QLabel()
        self.slide_title.setObjectName("slideTitle")
        sv.addWidget(self.slide_title)
        self.grid_host = QWidget()
        self.grid = QVBoxLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 0, 0)
        sv.addWidget(self.grid_host, 1)
        mid.addWidget(self.slide, 1)
        mw = QWidget()
        mw.setContentsMargins(0, 0, 0, 0)
        mw.setLayout(mid)
        lay.addWidget(mw, 1)

        self._sections = self._build_sections()

        # [적용]·템플릿·그룹 변경은 전부 dirty만 — [미리보기]를 눌러야 그린다
        # (요청 §6: 바꿀 때마다 슬롯 6개를 다시 그리던 것이 병목이었다)
        for sig in (bus.report_changed, bus.data_changed, bus.groups_changed):
            sig.connect(self.mark_stale)
        bus.exclusion_changed.connect(self._on_exclusion)
        self._stale = True
        self.mark_stale()

    # ── 지연 렌더 (규약은 tabs/common.StaleMixin) ────────────
    def refresh(self) -> None:
        self.rebuild()

    def _on_exclusion(self) -> None:
        """제외/복원은 점만 다시 찍으면 된다 — 슬롯 위젯을 다시 만들지 않는다.

        예전에는 클릭 한 번마다 캔버스 6개를 새로 생성했다(위젯 파괴·재생성 +
        전체 재렌더). 이제 살아 있는 캔버스에 draw_spec만 다시 준다.
        """
        if not self.isVisible():
            self.mark_stale()
            return
        if not self._canvases:
            self.rebuild()
            return
        for idx, canvas in self._canvases.items():
            spec = self._slot_spec(idx)
            if spec is not None:
                canvas.draw_spec(spec)
        self._update_info()

    def _slot_spec(self, idx: int):
        st = self.state
        if st.report is None or not (0 <= self.page_idx < len(st.report.pages)):
            return None
        return st.report.pages[self.page_idx].slots[idx]

    # ── 인스펙터 (패널은 워크스페이스가 하나만 소유한다) ─────
    def action_items(self) -> ActionItems:
        return ActionItems(primary=self.btn_draw, status=self.lbl_excl,
                           extra=[self.btn_save_tpl, self.btn_ppt])

    def inspector_sections(self) -> list[QWidget]:
        return self._sections

    def _build_sections(self) -> list[QWidget]:
        self.slot_card = ChromeSection("선택한 슬롯")
        # X·Y는 리포메터 ALIAS를 자동완성으로 — 빈 슬롯에서도 바로 그릴 수 있게
        self.ed_sx = AutoCompleteEdit(self._x_items)
        self.ed_sy = AutoCompleteEdit(self._alias_items)
        self.ed_stitle = QLineEdit()
        for ed in (self.ed_sx, self.ed_sy, self.ed_stitle):
            ed.editingFinished.connect(self._slot_edited)
        self.slot_card.body.addWidget(row("제목", self.ed_stitle, stretch_at=1))
        # plot 종류 — 탐색 탭과 **같은 목록**(templates의 Type 열과도 같다).
        # 여기서 바꾼 종류는 [템플릿에 저장]으로 엑셀 Type 열에 그대로 되쓰인다.
        self.cmb_type = QComboBox()
        for t in PLOT_TYPES:
            self.cmb_type.addItem(f"종류: {PLOT_TYPE_LABELS[t]}", t)
        self.cmb_type.setToolTip(
            "산점도 — X·Y 모두 item\n"
            "boxplot — X는 나눌 기준(lot+wafer·그룹·온도·fab tracking 컬럼…)\n"
            "W/L Trend — X는 W 또는 L")
        on_combo(self.cmb_type, self._type_changed)
        self.slot_card.body.addWidget(self.cmb_type)
        self.slot_card.body.addWidget(row("X", self.ed_sx, stretch_at=1))
        self.slot_card.body.addWidget(row("Y", self.ed_sy, stretch_at=1))
        self.cmb_point = QComboBox()
        self.cmb_point.addItems(["점: 측정점 그대로", "점: wafer 평균",
                                 "점: wafer 중앙값", "점: wafer Std (σ)"])
        self.cmb_point.setToolTip("이 슬롯의 점을 무엇으로 찍을지 — 템플릿 Mode 열")
        on_combo(self.cmb_point, self._slot_edited)
        self.slot_card.body.addWidget(self.cmb_point)
        # 라벨에 **무엇을** 적용하는지 적는다 — 예전에는 이 화면에 뜻이 다른
        # `[모든 plot에 적용]`이 둘이었다(여기는 점 표시, 그룹 섹션은 스타일).
        self.btn_point_all = GhostButton("점 표시를 전 슬롯에")
        self.btn_point_all.setToolTip(
            "이 점 표시 방식을 모든 페이지의 모든 plot 슬롯에 적용합니다.")
        self.btn_point_all.clicked.connect(self._point_to_all)
        self.slot_card.body.addWidget(self.btn_point_all)
        # 축 스케일 — 탐색 탭과 같은 세 값(auto·log·linear)
        self.cmb_logx = QComboBox()
        self.cmb_logx.addItems(["X축 자동", "X축 log", "X축 선형"])
        on_combo(self.cmb_logx, self._slot_edited)
        self.cmb_log = QComboBox()
        self.cmb_log.addItems(["Y축 자동", "Y축 log", "Y축 선형"])
        on_combo(self.cmb_log, self._slot_edited)
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(self.cmb_logx, 1)
        h.addWidget(self.cmb_log, 1)
        w = QWidget()
        w.setLayout(h)
        self.slot_card.body.addWidget(w)
        # 회귀선 — 탐색 탭과 같은 세 값(PlotSpec.fit·fit_r2·fit_eq, 템플릿 `fit` 열).
        # 어느 그룹에 그을지는 공용 [그룹] 절의 '회귀선' 체크가 정한다.
        self.chk_fit = QCheckBox("회귀선")
        self.chk_fit.setToolTip(
            "이 슬롯에 그룹마다 1차 회귀선을 긋습니다(산점도 전용).\n"
            "로그 축이면 log10 공간에서 맞춰 그림 위에서 직선이 됩니다.\n"
            "그룹별 켜고 끄기는 [그룹] 절의 '회귀선' 체크.")
        self.chk_r2 = QCheckBox("R²")
        self.chk_r2.setToolTip("그림 왼쪽 위에 R²를 적습니다.")
        self.chk_eq = QCheckBox("수식")
        self.chk_eq.setToolTip("그림 왼쪽 위에 회귀식을 적습니다.\n"
                               "로그 축이면 log(y) = a·log(x) + b (상용로그).")
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        for chk in (self.chk_fit, self.chk_r2, self.chk_eq):
            chk.toggled.connect(self._slot_edited)
            h.addWidget(chk)
        h.addStretch(1)
        w = QWidget()
        w.setLayout(h)
        self.slot_card.body.addWidget(w)
        self.cmb_fit_scope = QComboBox()
        for lab in FIT_SCOPE_LABELS:
            self.cmb_fit_scope.addItem(f"회귀선: {lab}")
        self.cmb_fit_scope.setToolTip(
            "범례(그룹)마다 — 그룹마다 한 줄, 그룹 색으로\n"
            "전체 하나 — 범례와 상관없이 보이는 점 전체로 한 줄")
        on_combo(self.cmb_fit_scope, self._slot_edited)
        self.slot_card.body.addWidget(self.cmb_fit_scope)
        self.cmb_fit_method = QComboBox()
        for lab in FIT_METHOD_LABELS:
            self.cmb_fit_method.addItem(f"방식: {lab}")
        self.cmb_fit_method.setToolTip(
            "최소제곱 (1차) — 보통의 직선\n"
            "로버스트 (Huber) — 튀는 점에 끌려가지 않는 직선, R²는 가중 R²\n"
            "2차 — y = a·x² + b·x + c")
        on_combo(self.cmb_fit_method, self._slot_edited)
        self.slot_card.body.addWidget(self.cmb_fit_method)
        self.btn_fit_all = GhostButton("회귀선 설정을 전 슬롯에")
        self.btn_fit_all.setToolTip(
            "이 슬롯의 회귀선 설정(켜기·R²·수식·범위)을 모든 페이지의\n"
            "모든 산점도 슬롯에 똑같이 적용합니다.")
        self.btn_fit_all.clicked.connect(self._fit_to_all)
        self.slot_card.body.addWidget(self.btn_fit_all)
        # 축 범위 — 적은 칸만 고정하고 빈칸은 자동이다(한쪽만 적어도 된다)
        self.ed_range: dict[str, QLineEdit] = {}
        for axis in ("x", "y"):
            lo, hi = QLineEdit(), QLineEdit()
            lo.setPlaceholderText("최소 (자동)")
            hi.setPlaceholderText("최대 (자동)")
            for name, ed in ((f"{axis}min", lo), (f"{axis}max", hi)):
                ed.editingFinished.connect(self._slot_edited)
                self.ed_range[name] = ed
            h = QHBoxLayout()
            h.setContentsMargins(0, 0, 0, 0)
            h.addWidget(QLabel(f"{axis.upper()} 범위"))
            h.addWidget(lo, 1)
            h.addWidget(hi, 1)
            w = QWidget()
            w.setLayout(h)
            self.slot_card.body.addWidget(w)
        # 빈 슬롯에 X·Y만 적어 바로 plot을 만든다(요청 §14)
        self.btn_make = GhostButton("이 슬롯에 plot 만들기")
        self.btn_make.setToolTip(
            "X·Y에 item(리포메터 ALIAS)을 적고 누르면 이 슬롯에 산점도를\n"
            "만듭니다. X에 W 또는 L을 적으면 기하 trend로 그립니다.")
        self.btn_make.clicked.connect(self._make_slot)
        self.slot_card.body.addWidget(self.btn_make)
        b_del = GhostButton("이 슬롯 비우기")
        b_del.clicked.connect(self._clear_slot)
        self.slot_card.body.addWidget(b_del)

        self.info = ChromeSection("생성될 덱")
        self.lbl_info = QLabel()
        # **일반 텍스트 + 직접 줄바꿈.** 리치 텍스트(<br>)는 Qt가 위젯 폭에 맞춰
        # 다시 흘려보내는데, 폭이 고정된 사이드 카드에서는 sizeHint가 실제보다
        # 낮게 잡혀 마지막 줄이 잘렸다.
        self.lbl_info.setTextFormat(Qt.PlainText)
        self.info.body.addWidget(self.lbl_info)
        lab = QLabel("표 슬라이드")
        lab.setObjectName("sectionLabel")
        self.info.body.addWidget(lab)
        self.cmb_tbl = QComboBox()
        self.cmb_tbl.addItems(["넘치게 두기 (9pt 유지)", "여러 장으로 분할"])
        self.cmb_tbl.setCurrentIndex(
            1 if self.state.table_slide_mode == "split" else 0)
        on_combo(self.cmb_tbl, lambda: self._mode_changed(
            self.cmb_tbl.currentIndex()))
        self.info.body.addWidget(self.cmb_tbl)
        # 그룹 스타일 카드는 여기 없다 — 인스펙터 공용 [그룹] 섹션 하나가 갖는다
        # (설계 §1 규칙 2). 예전에는 이 화면 한 장면에 뜻이 다른
        # `[모든 plot에 적용]`이 둘이나 있었다(점 표시 / 그룹 스타일).
        return [self.slot_card, self.info]

    def _alias_items(self) -> list[str]:
        """자동완성 후보 — ALIAS(없으면 DB item) + 붙여 둔 계측 열.

        탐색 탭 Y와 같은 목록(`state.value_columns`)이다. 예전에는 여기만 ALIAS로
        끝나서 inline 계측을 [분석에 활용]해도 리포트 슬롯 축에서는 고를 수 없었다.
        """
        return self.state.value_columns()

    def _x_items(self) -> list[str]:
        """X 자동완성 — 종류에 따라 뜻이 다르다(탐색 탭과 같은 규칙)."""
        from etreport.model import categories as cat
        from etreport.model.specs import CAT_PLOTS
        st = self.state
        typ = self.cmb_type.currentData() or "scatter"
        if typ in CAT_PLOTS:
            return cat.choices(st.data, st.track_columns + st.met_columns)
        if typ == "trend":
            return list(GEOM_COLUMNS)
        return self._alias_items()

    def _type_changed(self) -> None:
        """종류 콤보 — 고른 슬롯이 있으면 그 슬롯에 반영한다.

        빈 슬롯에서 고르는 것도 뜻이 있다: [이 슬롯에 plot 만들기]가 이 값을 쓴다.
        """
        spec = self._current_slot()
        if spec is not None and spec.type != "table":
            spec.type = self.cmb_type.currentData() or "scatter"
            self.bus.report_changed.emit()      # dirty만 — [미리보기]가 그린다
        self._sync_fit_enabled(spec)

    def _point_to_all(self) -> int:
        """점 표시 방식을 모든 페이지·모든 슬롯에 적용. 바뀐 슬롯 수 반환."""
        st = self.state
        if st.report is None:
            return 0
        i = self.cmb_point.currentIndex()
        mode = POINT_MODES[i] if 0 <= i < len(POINT_MODES) else "site"
        n = 0
        for page in st.report.pages:
            for spec in page.slots:
                if spec is not None and spec.type != "table":
                    spec.mode = mode
                    n += 1
        if n:
            self.bus.report_changed.emit()
        return n

    def _make_slot(self) -> bool:
        """빈 슬롯에 X·Y만으로 plot을 만든다(요청 §14).

        탐색 탭의 [＋ 리포트에 추가]와 같은 결과지만, **자리를 고를 수 있다**.
        X가 기하(W·L)면 탐색 탭과 같은 규칙으로 trend가 된다.
        """
        from etreport.model.specs import PlotSpec
        st = self.state
        if st.report is None or self.sel_slot is None:
            QMessageBox.information(self, "plot 만들기", "먼저 슬롯을 고르세요")
            return False
        x, y = self.ed_sx.text().strip(), self.ed_sy.text().strip()
        if not (x and y):
            QMessageBox.information(self, "plot 만들기",
                                    "X와 Y에 item을 적어 주세요")
            return False
        i = self.cmb_point.currentIndex()
        # 종류는 고른 값이 우선. 단 X에 W·L을 적었으면 trend로 넘어가 준다 —
        # 그 손버릇을 살려 두지 않으면 빈 그림이 나온다(탐색 탭과 같은 규칙).
        typ = self.cmb_type.currentData() or "scatter"
        if x in GEOM_COLUMNS:
            typ = "trend"
        spec = PlotSpec(
            title=self.ed_stitle.text().strip() or f"{y} vs {x}",
            x=x, y=y,
            type=typ,
            mode=POINT_MODES[i] if 0 <= i < len(POINT_MODES) else "site",
            logy_mode=("auto", "log", "linear")[self.cmb_log.currentIndex()])
        self._read_axes(spec)
        self._read_fit(spec)
        st.report.pages[self.page_idx].slots[self.sel_slot] = spec
        self.bus.report_changed.emit()
        self.rebuild()
        return True

    def _current_slot(self):
        st = self.state
        if st.report is None or self.sel_slot is None:
            return None
        page = st.report.pages[self.page_idx]
        return page.slots[self.sel_slot]

    def _slot_edited(self) -> None:
        spec = self._current_slot()
        if spec is None:
            return
        spec.title = self.ed_stitle.text()
        spec.x = self.ed_sx.text()
        spec.y = self.ed_sy.text()
        spec.logy_mode = ("auto", "log", "linear")[self.cmb_log.currentIndex()]
        self._read_axes(spec)
        i = self.cmb_point.currentIndex()
        spec.mode = POINT_MODES[i] if 0 <= i < len(POINT_MODES) else "site"
        self._read_fit(spec)
        self.bus.report_changed.emit()

    def _read_fit(self, spec) -> None:
        spec.fit = self.chk_fit.isChecked()
        spec.fit_r2 = self.chk_r2.isChecked()
        spec.fit_eq = self.chk_eq.isChecked()
        spec.fit_scope = FIT_SCOPES[max(0, self.cmb_fit_scope.currentIndex())]
        spec.fit_method = FIT_METHODS[max(0, self.cmb_fit_method.currentIndex())]
        self._sync_fit_enabled(spec)

    def _fit_to_all(self) -> int:
        """고른 슬롯의 회귀선 설정을 모든 산점도 슬롯에. 바뀐 슬롯 수 반환.

        고른 슬롯이 비어 있으면 인스펙터에 지금 보이는 값을 쓴다.
        """
        from etreport.model.specs import PlotSpec, copy_fit
        st = self.state
        if st.report is None:
            return 0
        src = self._current_slot()
        if src is None or src.type == "table":
            src = PlotSpec()
            self._read_fit(src)
        n = 0
        for page in st.report.pages:
            for spec in page.slots:
                if spec is not None and spec.type == "scatter":
                    copy_fit(src, spec)
                    n += 1
        if n:
            self.bus.report_changed.emit()
            toast(self, f"회귀선 설정을 산점도 슬롯 {n}개에 적용했습니다")
        return n

    def _sync_fit_enabled(self, spec) -> None:
        """산점도 슬롯에서만 뜻이 있다(빈 슬롯은 고른 종류로 본다)."""
        typ = spec.type if spec is not None else (
            self.cmb_type.currentData() or "scatter")
        on = typ == "scatter"
        self.chk_fit.setEnabled(on)
        for w in (self.chk_r2, self.chk_eq, self.cmb_fit_scope,
                  self.cmb_fit_method):
            w.setEnabled(on and self.chk_fit.isChecked())
        self.btn_fit_all.setEnabled(self.state.report is not None)

    def _read_axes(self, spec) -> None:
        """X 스케일과 범위 칸을 spec에 옮긴다 — 한 칸이라도 적으면 수동 범위."""
        spec.logx_mode = ("auto", "log", "linear")[self.cmb_logx.currentIndex()]
        for name, ed in self.ed_range.items():
            txt = ed.text().strip()
            try:
                setattr(spec, name, float(txt) if txt else None)
            except ValueError:
                ed.setText("")           # 숫자가 아니면 비운다(자동으로 되돌림)
                setattr(spec, name, None)
        spec.range_mode = ("manual" if any(
            getattr(spec, n) is not None for n in self.ed_range) else "auto")

    def _clear_slot(self) -> None:
        st = self.state
        if st.report is None or self.sel_slot is None:
            return
        st.report.pages[self.page_idx].slots[self.sel_slot] = None
        self.sel_slot = None
        self.bus.report_changed.emit()

    def _select(self, idx: int) -> None:
        self.sel_slot = idx
        for f in self._frames:
            f.set_selected(f.index == idx)
        spec = self._current_slot()
        # 빈 슬롯이어도 입력칸은 열어 둔다 — X·Y를 적고 [이 슬롯에 plot 만들기]
        for ed, val in ((self.ed_stitle, spec.title if spec else ""),
                        (self.ed_sx, spec.x if spec else ""),
                        (self.ed_sy, spec.y if spec else "")):
            ed.setText(val)
            ed.setEnabled(True)
        manual = spec is not None and spec.range_mode == "manual"
        for name, ed in self.ed_range.items():
            v = getattr(spec, name) if manual else None
            ed.setText("" if v is None else f"{v:g}")
        for cmb in (self.cmb_log, self.cmb_logx, self.cmb_point, self.cmb_type):
            cmb.setEnabled(True)
        # 표 전용 슬롯은 종류를 고르는 대상이 아니다(pptgen이 따로 만든다).
        self.cmb_type.setEnabled(spec is None or spec.type != "table")
        self.btn_make.setEnabled(True)
        self.btn_point_all.setEnabled(self.state.report is not None)
        if spec:
            for cmb, idx in (
                    (self.cmb_log,
                     {"auto": 0, "log": 1, "linear": 2}.get(spec.logy_mode, 0)),
                    (self.cmb_logx,
                     {"auto": 0, "log": 1, "linear": 2}.get(spec.logx_mode, 0)),
                    (self.cmb_point,
                     POINT_MODES.index(spec.mode)
                     if spec.mode in POINT_MODES else 0),
                    (self.cmb_type,
                     PLOT_TYPES.index(spec.type)
                     if spec.type in PLOT_TYPES else 0)):
                cmb.blockSignals(True)       # 채우는 동안은 편집으로 보지 않는다
                cmb.setCurrentIndex(idx)
                cmb.blockSignals(False)
        for chk, val in ((self.chk_fit, bool(spec and spec.fit)),
                         (self.chk_r2, bool(spec and spec.fit_r2)),
                         (self.chk_eq, bool(spec and spec.fit_eq))):
            chk.blockSignals(True)
            chk.setChecked(val)
            chk.blockSignals(False)
        self.cmb_fit_scope.blockSignals(True)
        self.cmb_fit_scope.setCurrentIndex(
            FIT_SCOPES.index(spec.fit_scope)
            if spec is not None and spec.fit_scope in FIT_SCOPES else 0)
        self.cmb_fit_scope.blockSignals(False)
        self.cmb_fit_method.blockSignals(True)
        self.cmb_fit_method.setCurrentIndex(
            FIT_METHODS.index(spec.fit_method)
            if spec is not None and spec.fit_method in FIT_METHODS else 0)
        self.cmb_fit_method.blockSignals(False)
        self._sync_fit_enabled(spec)
        self.slot_card.setTitle(
            f"슬롯 {idx + 1}" if spec else f"슬롯 {idx + 1} (비어 있음)")

    # ── 드래그 재배치 ────────────────────────────────────────
    def _swap(self, a: int, b: int) -> None:
        st = self.state
        if st.report is None:
            return
        swap_slots(st.report.pages[self.page_idx].slots, a, b)
        self.sel_slot = b
        self.bus.report_changed.emit()

    # ── 점 제외 ──────────────────────────────────────────────
    def _all_toggled(self, on: bool) -> None:
        self.state.exclude_all_plots = on

    def _pick_point(self, key: str, spec=None) -> None:
        self._pick_points([key], spec)

    def _pick_points(self, keys: list[str], spec=None) -> None:
        """찍은 점을 뺀다 — 켜져 있으면 모든 plot·표·PPT에서, 꺼져 있으면 이 plot만.

        예전에는 체크를 꺼도 전역 제외에 넣고 사유 글자만 바꿨다(요청 §4).
        되살리기는 Ctrl+Z다 — 지운 점은 흔적 없이 사라지므로 다시 찍을 수 없다.
        """
        from etreport.data.loader import sync_exclusion
        st = self.state
        if st.exclude_all_plots or spec is None:
            where = st.excluded
        else:
            where = spec.local_excluded
        new = [k for k in keys if k not in where and k not in st.excluded]
        if not new:
            return
        where.update(new)
        st.undo_stack.append((where, new))
        if where is st.excluded:
            sync_exclusion(st, new, True, "리포트 구성에서 제외")
        self.bus.exclusion_changed.emit()

    # ── 그리기 ───────────────────────────────────────────────
    def _mode_changed(self, i: int) -> None:
        self.state.table_slide_mode = "overflow" if i == 0 else "split"
        self._update_info()

    def _page_changed(self, i: int) -> None:
        if i >= 0:
            self.page_idx = i
            self.sel_slot = None
            self.rebuild()

    def _title_changed(self, t: str) -> None:
        st = self.state
        if st.report and 0 <= self.page_idx < len(st.report.pages):
            st.report.pages[self.page_idx].title = t
            self.slide_title.setText(t)

    def _update_info(self) -> None:
        st = self.state
        n_exp = max(1, len(st.factors))
        n_pg = len(st.report.pages) if st.report else 0
        n_w = sum(len(w) for _, w in st.wafer_columns())
        self.lbl_info.setText(
            f"plot {n_pg}페이지 × 실험 {n_exp}개 → {n_pg * n_exp}페이지\n"
            f"표 {len(st.report.table_names()) if st.report else 0}개 · "
            f"wafer {n_w}장\n"
            f"제외한 점 {len(st.excluded)}개 반영")
        # QLabel의 sizeHint가 QSS로 커진 글자를 몇 px 모자라게 잡아 마지막 줄이
        # 잘린다 — 줄 수만큼 최소 높이를 직접 준다.
        fm = self.lbl_info.fontMetrics()
        self.lbl_info.setMinimumHeight(fm.lineSpacing() * 3 + 6)
        self.lbl_excl.setText(f"제외 {len(st.excluded)}점")

    def rebuild(self) -> None:
        """[미리보기] — 슬롯 6개를 그리는 동안 버튼을 잠그고 대기 커서를 띄운다.

        렌더는 UI 스레드에 둔다 — matplotlib은 폰트 캐시가 스레드 안전하지 않아
        워커에서 그리면 프로세스가 죽는다(탐색 탭과 같은 이유).
        """
        QApplication.setOverrideCursor(Qt.WaitCursor)
        self.btn_draw.setEnabled(False)
        try:
            self._rebuild()
        finally:
            self.btn_draw.setEnabled(True)
            QApplication.restoreOverrideCursor()

    def _rebuild(self) -> None:
        st = self.state
        self.mark_fresh()
        if st.report is None or not st.report.pages:
            from etreport.ui import guidance
            self.pages.set_pages([])
            self.slide_title.setText("")
            self._clear_grid()
            lab = QLabel(guidance.empty_message(st, "report"))
            lab.setObjectName("emptyHint")
            lab.setAlignment(Qt.AlignCenter)
            lab.setWordWrap(True)
            self.grid.addWidget(lab, 1)
            self._update_info()
            return
        self.page_idx = min(self.page_idx, len(st.report.pages) - 1)
        self.pages.set_pages(
            [f"{p.number}. {p.title}  ({sum(1 for s in p.slots if s)}/6)"
             for p in st.report.pages], self.page_idx)

        page = st.report.pages[self.page_idx]
        self.ed_title.setText(page.title)
        self.slide_title.setText(page.title)

        self._clear_grid()
        self._frames = []
        self._canvases = {}
        for r in range(2):
            hw = QWidget()
            hl = QHBoxLayout(hw)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(8)
            for c in range(3):
                idx = r * 3 + c
                spec = page.slots[idx]
                box = SlotFrame(idx, empty=spec is None)
                box.swapped.connect(self._swap)
                box.picked.connect(self._select)
                if spec is None:
                    lab = QLabel("비어 있음")
                    lab.setAlignment(Qt.AlignCenter)
                    lab.setObjectName("hint")
                    box.body.addWidget(lab)
                elif spec.type == "table":
                    cap = QLabel(spec.title)
                    cap.setObjectName("slotTitle")
                    box.body.addWidget(cap)
                    lab = QLabel("[ 표 ]")
                    lab.setAlignment(Qt.AlignCenter)
                    lab.setObjectName("hint")
                    box.body.addWidget(lab, 1)
                else:
                    cap = QLabel(spec.title)
                    cap.setObjectName("slotTitle")
                    box.body.addWidget(cap)
                    cv = PlotCanvas(st, mini=True)
                    cv.bus = self.bus
                    if self.chk_pick.isChecked():
                        cv.on_pick = (lambda k, s=spec:
                                      self._pick_point(k, s))
                        cv.on_box = (lambda ks, s=spec:
                                     self._pick_points(ks, s))
                    cv.draw_spec(spec)
                    self._canvases[idx] = cv
                    box.body.addWidget(cv, 1)
                self._frames.append(box)
                hl.addWidget(box, 1)
            self.grid.addWidget(hw, 1)
        if self.sel_slot is not None:
            self._select(self.sel_slot)
        self._update_info()

    def _clear_grid(self) -> None:
        self._canvases = {}          # 곧 파괴될 캔버스를 붙잡고 있지 않도록
        while self.grid.count():
            it = self.grid.takeAt(0)
            if it.widget():
                detach(it.widget())

    # ── 저장 / 생성 ──────────────────────────────────────────
    def _save_template(self) -> None:
        st = self.state
        if st.templates is None or st.report is None:
            QMessageBox.information(self, "템플릿에 저장",
                                    "plot 템플릿을 먼저 여세요")
            return
        from etreport.export.template_writer import save_to_template, summary
        if QMessageBox.question(
                self, "템플릿에 저장",
                f"현재 화면 배치를 plot 템플릿 엑셀에 씁니다.\n\n"
                f"{summary(st.report)}\n"
                f"다른 Report 행은 그대로 두고, 원본은 .bak으로 백업합니다.\n\n"
                f"계속할까요?") != QMessageBox.Yes:
            return
        try:
            bak = save_to_template(st.templates, st.report)
        except ImportError:
            QMessageBox.warning(self, "템플릿에 저장",
                                "xlwings/Excel이 없는 환경입니다 — 사내 PC에서 실행하세요")
            return
        except Exception as e:                       # noqa: BLE001
            QMessageBox.critical(self, "템플릿 저장 실패", str(e))
            return
        QMessageBox.information(self, "저장됨",
                                f"plot 템플릿에 반영했습니다.\n백업: {bak}")

    def _ppt(self) -> None:
        st = self.state
        if st.report is None or st.data is None:
            QMessageBox.warning(self, "PPT 생성", "데이터와 템플릿이 먼저 필요합니다")
            return
        out, _ = QFileDialog.getSaveFileName(
            self, "PPT 저장", f"{st.report.report}_report.pptx",
            "PowerPoint (*.pptx)")
        if not out:
            return
        from etreport.export.deckbuild import generate
        # 페이지 × 실험 × plot 6개를 전부 렌더하므로 수 분이 걸릴 수 있다 —
        # 슬라이드마다 진행을 받아 확정 막대로 보여준다(도는 막대는 멈춘 것과
        # 구별되지 않는다).
        run_in_background(
            self, "PPT 생성", lambda report: generate(st, out,
                                                     on_progress=report),
            done=lambda path: QMessageBox.information(
                self, "완료", f"저장됨:\n{path}"),
            with_progress=True)
