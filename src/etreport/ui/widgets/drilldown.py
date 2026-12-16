"""drill-down — plot에서 고른 점을 더 들여다보는 창 두 가지(2026-12-16 요청).

탐색·리포트 구성 탭의 캔버스에서 점을 고르고(클릭·드래그) 오른쪽 클릭하면
`PlotCanvas.build_menu`가 이 모듈을 부른다.

1. **다른 plot 그리기** — 고른 점만 담은 *부분 상태*를 만들어 탐색 탭을 그대로
   띄운다(`ExploreTab` 재사용). 축·종류·스케일·회귀선을 탐색 탭과 똑같이 바꿔
   그릴 수 있고, 그 창 안에서 다시 고르고 drill-down할 수도 있다. 처음 그림은
   오른쪽 클릭한 plot과 같은 축이다.
2. **wafer map** — 고른 점이 있는 wafer마다 die 격자를 그리고 고른 die를 칠한다
   (`render/wafermap.py`, 좌상단 (1, 1)). item 값으로 칠하기·여러 wafer를 겹친
   합친 map(stack)도 같은 창에서 바꾼다.
3. **원본 데이터** — 고른 점의 lot·wafer·die 좌표·조건·값을 표로, [복사]는 엑셀에
   붙여 넣을 TSV(전 행).
4. **그룹으로 지정** — 고른 점을 새 그룹(기본 이름 'Selected')으로 만든다
   (`state.key_groups`). 그룹이 없던 상태면 나머지 점은 '나머지' 그룹이 되어
   지금처럼 그대로 보인다. 다른 plot·표·PPT가 그룹 색으로 따라간다.
5. **선택 vs 나머지 비교** — 숫자 열마다 고른 점과 나머지의 차이를 효과 크기
   |d| 순으로 줄 세우고(`model/compare.py`), 줄을 고르면 두 묶음의 분포를 그린다
   (`render/compareplot.py`). 불량 점을 고르면 원인 후보 item이 위로 온다.

부분 상태는 원래 상태를 **얕게 복사**하고 바꿀 것만 갈아 끼운다: 키 프레임은
고른 점만, 제외 집합·되돌리기 목록은 사본. 그룹 스타일·리포메터·작업 세트는
원래 것을 함께 읽는다(그룹 색·보이기가 그대로 따라온다). 서브 창은 제외를
하지 않는다 — 원래 화면의 제외가 서브 창에서 조용히 바뀌면 안 되기 때문이다.
"""
from __future__ import annotations

import copy
import logging

import polars as pl
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from etreport.data.loader import KEY_GROUP_REST as REST_KEY
from etreport.model.specs import GroupStyle, PlotSpec
from etreport.model.state import AppState, StateBus

log = logging.getLogger(__name__)

#: 서브 창 인스펙터 폭 — 분석 화면 인스펙터와 같은 계약(가로 스크롤 없음)
PANEL_WIDTH = 272
#: wafer 한 장이 차지할 크기(px) — 많으면 창 안에서 세로로 스크롤한다
WAFER_PX = 260
#: 원본 데이터 표에 보여 줄 최대 행 — [복사]는 전 행을 낸다
MAX_TABLE_ROWS = 5000
#: 그룹으로 지정할 때 기본 이름 · 나머지 점 그룹 · `key_groups`의 '나머지' 표시
SELECTED_NAME = "Selected"
REST_NAME = "나머지"
REST_COLOR = "#A0A4AB"


def wafermap_coord_max() -> int:
    from etreport.render.wafermap import COORD_TEXT_MAX
    return COORD_TEXT_MAX


def root_of(state: AppState) -> AppState:
    """서브 창의 부분 상태면 원래 상태 — 그룹 지정은 원래 상태에 남아야 한다."""
    return getattr(state, "drill_parent", None) or state


def sub_state(state: AppState, keys, spec: PlotSpec | None = None) -> AppState:
    """고른 점만 담은 부분 상태 — 원래 상태는 건드리지 않는다."""
    sub = copy.copy(state)
    sub.drill_parent = root_of(state)
    keep = list(dict.fromkeys(keys))
    if state.data is not None:
        sub.data = state.data.filter(pl.col("key").is_in(keep))
    # 고른 점 안의 것만 — 바깥 제외까지 들고 있으면 포인트 수가 음수가 된다
    inside = set(keep)
    sub.excluded = set(state.excluded) & inside
    sub.filtered = {k: v for k, v in state.filtered.items() if k in inside}
    sub.undo_stack = []
    sub._active_cache = None
    sub._hidden_cache = None
    sub.explore = copy.deepcopy(spec) if spec is not None else \
        copy.deepcopy(state.explore)
    sub.explore.local_excluded = set()
    if sub.explore.type == "table":
        sub.explore.type = "scatter"
    return sub


def describe(state: AppState, keys) -> str:
    """창 머리의 한 줄 — 몇 점이 몇 wafer에서 왔는지."""
    if state.data is None:
        return f"고른 점 {len(keys):,}개"
    rows = state.data.filter(pl.col("key").is_in(list(keys)))
    n_w = rows.select("lot", "wafer").unique().height
    lots = sorted({str(v) for v in rows["lot"].unique().to_list()})
    shown = ", ".join(lots[:4]) + (f" 외 {len(lots) - 4}개" if len(lots) > 4 else "")
    return f"고른 점 {rows.height:,}개 · wafer {n_w}장 · lot {shown}"


def next_group_name(state: AppState, base: str = SELECTED_NAME) -> str:
    """겹치지 않는 그룹 이름 — Selected, Selected 2, …"""
    names = {g.name for g in root_of(state).groups}
    if base not in names:
        return base
    n = 2
    while f"{base} {n}" in names:
        n += 1
    return f"{base} {n}"


def assign_group(state: AppState, keys, name: str = "") -> GroupStyle | None:
    """고른 점을 새 그룹으로 — 목록 **맨 위**(= 맨 앞에 그림)에 넣는다.

    배정은 `key_groups`(key → gid)에 남아 [적용]으로 다시 읽어도 붙는다
    (`loader.apply_key_groups`, wafer 배정보다 뒤). 그룹이 하나도 없던 상태에서
    그룹을 만들면 렌더러가 그룹에 속한 점만 그리므로, 아직 그룹이 없는 점은
    '나머지' 그룹(`REST_KEY`)으로 묶어 예전처럼 계속 보이게 한다.
    """
    from etreport.data.loader import apply_key_groups
    from etreport.model.split import PALETTE_OKABE, SYMBOLS
    root = root_of(state)
    keys = [k for k in dict.fromkeys(keys or []) if k != REST_KEY]
    if not keys or root.data is None:
        return None
    used = {g.gid for g in root.groups}
    n = 1
    while f"sel{n}" in used:
        n += 1
    style = GroupStyle(gid=f"sel{n}", name=name.strip() or next_group_name(root),
                       color=PALETTE_OKABE[(len(root.groups) + 5) % len(PALETTE_OKABE)],
                       symbol=SYMBOLS[n % len(SYMBOLS)], size=7)
    new = dict.fromkeys(keys, style.gid)
    unassigned = ("gid" in root.data.columns
                  and (root.data["gid"].fill_null("") == "").any())
    if unassigned and REST_KEY not in root.key_groups:
        rest = GroupStyle(gid="sel_rest", name=REST_NAME, color=REST_COLOR,
                          symbol="o", size=5)
        root.groups.append(rest)
        new[REST_KEY] = rest.gid
    root.groups.insert(0, style)
    root.key_groups.update(new)
    root.data = apply_key_groups(root.data, new)
    if state is not root and state.data is not None:
        state.data = apply_key_groups(state.data, new)
    return style


def item_names(spec: PlotSpec | None) -> list[str]:
    """plot이 쓰는 item — 표·wafer map의 기본 열."""
    if spec is None:
        return []
    from etreport.model.specs import CAT_PLOTS, GEOM_COLUMNS
    if spec.type in CAT_PLOTS or spec.type == "trend":
        names = [n.strip() for n in spec.y.split(",")]
    else:
        names = [n for pair in spec.pairs() for n in pair]
    return [n for n in dict.fromkeys(names) if n and n not in GEOM_COLUMNS]


def raw_rows(state: AppState, keys, items: list[str]) -> pl.DataFrame:
    """고른 점의 원본 표 — lot·wafer·die 좌표·조건·그룹 이름 + item 값.

    die 좌표는 `loader.die_positions`(없으면 빈 칸), 값은 `loader.with_values`
    (DB에만 있는 item은 `ensure_items`가 그 열만 더 읽는다).
    """
    from etreport.data.loader import die_positions, ensure_items, with_values
    if state.data is None:
        return pl.DataFrame()
    keys = list(dict.fromkeys(keys))
    items = [n for n in dict.fromkeys(items) if n]
    ensure_items(state, items)
    rows = with_values(state, state.data.filter(pl.col("key").is_in(keys)), items)
    try:
        dies = die_positions(state, rows.select("lot", "wafer").unique().rows())
    except Exception:
        log.exception("원본 표 die 좌표 읽기 실패")
        dies = pl.DataFrame()
    if not dies.is_empty():
        rows = rows.join(dies.select("key", "chip_x", "chip_y"), on="key", how="left")
    else:
        rows = rows.with_columns(pl.lit(None, pl.Int64).alias("chip_x"),
                                 pl.lit(None, pl.Int64).alias("chip_y"))
    names = {g.gid: g.name for g in root_of(state).groups}
    rows = rows.with_columns(
        pl.col("gid").fill_null("").replace_strict(names, default="",
                                                   return_dtype=pl.Utf8)
        .alias("그룹"))
    rows = rows.rename({"chip_x": "chip_x_pos", "chip_y": "chip_y_pos"})
    cols = ["lot", "wafer", "chip_x_pos", "chip_y_pos", "step", "temp", "site", "그룹",
            *[n for n in items if n in rows.columns]]
    return rows.select([c for c in cols if c in rows.columns]).sort(
        [c for c in ("lot", "wafer", "chip_y_pos", "chip_x_pos") if c in rows.columns])


def to_tsv(df: pl.DataFrame) -> str:
    """엑셀에 붙여 넣을 탭 구분 글자 — 값은 원래 자릿수 그대로."""
    def cell(v) -> str:
        return "" if v is None else str(v)
    lines = ["\t".join(df.columns)]
    lines += ["\t".join(cell(v) for v in r) for r in df.iter_rows()]
    return "\n".join(lines)


class RawDataWindow(QDialog):
    """고른 점의 원본 데이터 — 표로 보고 [복사]로 엑셀에 붙여 넣는다."""

    def __init__(self, state: AppState, keys, spec: PlotSpec | None,
                 parent=None) -> None:
        super().__init__(parent)
        from etreport.ui.widgets.autocomplete import AutoCompleteEdit
        self.setWindowFlag(Qt.Window, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle("drill-down — 원본 데이터")
        self.state, self.keys = state, list(dict.fromkeys(keys))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        head = QLabel(describe(state, self.keys))
        head.setObjectName("hint")
        lay.addWidget(head)
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.addWidget(QLabel("값 열"))
        self.ed_items = AutoCompleteEdit(state.value_columns)
        self.ed_items.setText(", ".join(item_names(spec)))
        self.ed_items.setToolTip("표에 넣을 item — 쉼표로 여러 개")
        self.ed_items.editingFinished.connect(self.refill)
        bar.addWidget(self.ed_items, 1)
        self.btn_copy = QPushButton("복사 (엑셀)")
        self.btn_copy.setToolTip("전 행을 탭 구분으로 클립보드에 — 엑셀에 붙여 넣기")
        self.btn_copy.clicked.connect(self.copy)
        bar.addWidget(self.btn_copy)
        lay.addLayout(bar)
        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        lay.addWidget(self.table, 1)
        self.lbl = QLabel()
        self.lbl.setObjectName("hint")
        lay.addWidget(self.lbl)
        self.frame = pl.DataFrame()
        self.refill()
        self.resize(1000, 620)

    def items(self) -> list[str]:
        return [n.strip() for n in self.ed_items.text().split(",") if n.strip()]

    def refill(self) -> None:
        from etreport.model.specs import fmt_value
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.frame = raw_rows(self.state, self.keys, self.items())
        finally:
            QApplication.restoreOverrideCursor()
        df = self.frame
        shown = df.head(MAX_TABLE_ROWS)
        self.table.clear()
        self.table.setColumnCount(len(df.columns))
        self.table.setHorizontalHeaderLabels(df.columns)
        self.table.setRowCount(shown.height)
        floats = {c for c, t in df.schema.items() if t in (pl.Float32, pl.Float64)}
        for r, row in enumerate(shown.iter_rows()):
            for c, (name, v) in enumerate(zip(df.columns, row, strict=True)):
                text = ("" if v is None else fmt_value(v) if name in floats
                        else str(v))
                self.table.setItem(r, c, QTableWidgetItem(text))
        self.table.resizeColumnsToContents()
        more = (f" — 표에는 앞 {MAX_TABLE_ROWS:,}행만, [복사]는 전 행"
                if df.height > MAX_TABLE_ROWS else "")
        self.lbl.setText(f"{df.height:,}행{more}")

    def copy(self) -> None:
        from etreport.ui.widgets.toast import toast
        QApplication.clipboard().setText(to_tsv(self.frame))
        toast(self, f"{self.frame.height:,}행을 복사했습니다 — 엑셀에 붙여 넣으세요")


class DrillPlotWindow(QDialog):
    """고른 점으로 탐색 탭처럼 그리는 창 — 탐색 탭 위젯을 그대로 담는다."""

    def __init__(self, state: AppState, keys, spec: PlotSpec | None,
                 parent=None, bus: StateBus | None = None) -> None:
        super().__init__(parent)
        from etreport.ui.tabs.explore import MODE_SELECT, ExploreTab
        self.setWindowFlag(Qt.Window, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle("drill-down — 고른 점으로 그리기")
        self.state = sub_state(state, keys, spec)
        self.bus = StateBus()
        self.tab = ExploreTab(self.state, self.bus)
        # 서브 창은 고르기만 한다(제외는 원래 화면에서) — 콤보를 숨긴다
        self.tab.mode.setCurrentIndex(MODE_SELECT)
        self.tab._mode_changed()
        self.tab.mode.hide()
        self.tab.btn_add.hide()
        self.tab.canvas.bus = self.bus
        if bus is not None:           # 이 창에서 지정한 그룹은 원래 화면에도 알린다
            self.bus.groups_changed.connect(bus.groups_changed.emit)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        head = QLabel(describe(state, keys))
        head.setObjectName("hint")
        lay.addWidget(head)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.addWidget(self.tab, 1)
        scroll = QScrollArea()
        scroll.setObjectName("inspectorScroll")
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFixedWidth(PANEL_WIDTH)
        panel = QFrame()
        panel.setObjectName("inspector")
        pv = QVBoxLayout(panel)
        pv.setContentsMargins(10, 8, 10, 8)
        for sec in self.tab.inspector_sections():
            pv.addWidget(sec)
        pv.addStretch(1)
        scroll.setWidget(panel)
        body.addWidget(scroll)
        lay.addLayout(body, 1)
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        items = self.tab.action_items()
        bar.addWidget(items.primary)
        bar.addWidget(items.status, 1)
        lay.addLayout(bar)
        self.resize(1100, 700)


class WaferMapWindow(QDialog):
    """고른 점이 있는 wafer마다 die 격자 — 고른 die·item 값·합친 map."""

    COLORS = ("좌표 · 고른 die", "pass/fail", "단계 (자동)", "연속")
    VIEWS = ("wafer별", "합친 map (stack)")
    BASES = ("표시한 wafer 전체", "wafer마다")

    def __init__(self, state: AppState, keys, parent=None,
                 spec: PlotSpec | None = None) -> None:
        super().__init__(parent)
        from etreport.data.loader import die_positions
        from etreport.ui.widgets.autocomplete import AutoCompleteEdit
        self.setWindowFlag(Qt.Window, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle("drill-down — wafer map")
        self.state = state
        self.keys = list(dict.fromkeys(keys))
        pairs: list[tuple] = []
        if state.data is not None:
            pairs = (state.data.filter(pl.col("key").is_in(self.keys))
                     .select("lot", "wafer").unique().rows())
        self._error = ""
        try:
            self.dies = die_positions(state, pairs)
        except Exception as e:
            log.exception("wafer map 좌표 읽기 실패")
            self.dies = pl.DataFrame()
            self._error = str(e)
        self.cells: list[dict] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        head = QLabel(self._headline())
        head.setObjectName("hint")
        head.setWordWrap(True)
        lay.addWidget(head)
        from PySide6.QtWidgets import QCheckBox, QLineEdit

        from etreport.ui.tabs.common import on_combo
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.addWidget(QLabel("칠하기"))
        self.cmb_color = QComboBox()
        self.cmb_color.addItems(self.COLORS)
        self.cmb_color.setToolTip(
            "좌표 · 고른 die — die 자리와 고른 die만\n"
            "pass/fail — 하한·상한 밖이면 fail(한쪽만 적어도 된다)\n"
            "단계 — 분위수로 2단계(중앙값) 또는 3단계(하·중·상)\n"
            "연속 — 값 그대로 색 띠")
        bar.addWidget(self.cmb_color)
        self.ed_item = AutoCompleteEdit(state.value_columns, comma=False)
        names = item_names(spec)
        self.ed_item.setText(names[-1] if names else "")
        self.ed_item.setPlaceholderText("item")
        self.ed_item.setToolTip("die 색으로 칠할 item — die에 측정점이 여럿이면 평균")
        bar.addWidget(self.ed_item, 1)
        self.lbl_lo, self.ed_lo = QLabel("하한"), QLineEdit()
        self.lbl_hi, self.ed_hi = QLabel("상한"), QLineEdit()
        for lab, ed in ((self.lbl_lo, self.ed_lo), (self.lbl_hi, self.ed_hi)):
            ed.setFixedWidth(90)
            ed.setPlaceholderText("비우면 없음")
            ed.editingFinished.connect(self.redraw)
            bar.addWidget(lab)
            bar.addWidget(ed)
        self.cmb_levels = QComboBox()
        self.cmb_levels.addItems(["2단계", "3단계"])
        self.cmb_levels.setCurrentIndex(1)
        bar.addWidget(self.cmb_levels)
        lay.addLayout(bar)

        bar2 = QHBoxLayout()
        bar2.setContentsMargins(0, 0, 0, 0)
        bar2.addWidget(QLabel("기준 범위"))
        self.cmb_basis = QComboBox()
        self.cmb_basis.addItems(self.BASES)
        self.cmb_basis.setToolTip(
            "표시한 wafer 전체 — 모든 wafer가 같은 경계·색 범위(같은 색 = 같은 값)\n"
            "wafer마다 — wafer 안에서 경계·색 범위를 따로(wafer 안 높낮이)")
        bar2.addWidget(self.cmb_basis)
        bar2.addSpacing(12)
        bar2.addWidget(QLabel("보기"))
        self.cmb_view = QComboBox()
        self.cmb_view.addItems(self.VIEWS)
        self.cmb_view.setToolTip("합친 map — 같은 좌표끼리 겹친다\n"
                                 "고른 die면 그 wafer 비율, pass/fail이면 fail 비율,\n"
                                 "값이면 wafer 평균의 평균")
        bar2.addWidget(self.cmb_view)
        bar2.addSpacing(12)
        self.chk_coords = QCheckBox("칸에 좌표 (x,y)")
        self.chk_coords.setToolTip(f"die마다 chip_x_pos,chip_y_pos를 적습니다 "
                                   f"(wafer당 die {wafermap_coord_max()}개 이하일 때)")
        self.chk_coords.toggled.connect(self.redraw)
        bar2.addWidget(self.chk_coords)
        bar2.addStretch(1)
        lay.addLayout(bar2)
        for cmb in (self.cmb_color, self.cmb_levels, self.cmb_basis, self.cmb_view):
            on_combo(cmb, self.redraw)
        self.ed_item.editingFinished.connect(self._item_changed)
        self._spec_item = ""
        self._fill_spec()

        self.figure = Figure(dpi=100)
        self.canvas = FigureCanvasQTAgg(self.figure)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        host = QWidget()
        hv = QVBoxLayout(host)
        hv.setContentsMargins(0, 0, 0, 0)
        hv.addWidget(self.canvas)
        scroll.setWidget(host)
        lay.addWidget(scroll, 1)
        close = QPushButton("닫기")
        close.clicked.connect(self.close)
        foot = QHBoxLayout()
        foot.addStretch(1)
        foot.addWidget(close)
        lay.addLayout(foot)
        self.redraw()
        cols, rows = self._grid_size()
        self.resize(min(1240, cols * WAFER_PX + 140),
                    min(880, rows * (WAFER_PX + 30) + 150))

    # ── 상태 ─────────────────────────────────────────────────
    def color_mode(self) -> str:
        from etreport.render import wafermap
        return wafermap.COLOR_MODES[max(0, self.cmb_color.currentIndex())]

    def bounds(self) -> tuple[float | None, float | None]:
        def num(ed):
            try:
                return float(ed.text().strip())
            except ValueError:
                return None
        return num(self.ed_lo), num(self.ed_hi)

    def _fill_spec(self) -> None:
        """item이 바뀌면 하한·상한을 리포메터 SPECLOW·SPECHIGH로 채운다."""
        name = self.item()
        if name == self._spec_item:
            return
        self._spec_item = name
        rule = self.state.rf.by_alias.get(name) if self.state.rf else None
        for ed, v in ((self.ed_lo, getattr(rule, "speclow", None)),
                      (self.ed_hi, getattr(rule, "spechigh", None))):
            ed.setText("" if v is None else f"{v:g}")

    def _item_changed(self) -> None:
        self._fill_spec()
        self.redraw()

    def _sync_controls(self) -> None:
        mode = self.color_mode()
        value = mode != "select"
        self.ed_item.setEnabled(value)
        for w in (self.lbl_lo, self.ed_lo, self.lbl_hi, self.ed_hi):
            w.setVisible(mode == "passfail")
        self.cmb_levels.setVisible(mode == "levels")
        self.cmb_basis.setEnabled(mode in ("levels", "continuous") and not self.stacked())

    def stacked(self) -> bool:
        return self.cmb_view.currentIndex() == 1

    def item(self) -> str:
        return self.ed_item.text().strip()

    def _grid_size(self) -> tuple[int, int]:
        from etreport.render import wafermap
        n = 1 if self.stacked() else max(1, len(self.cells))
        cols = max(1, min(wafermap.COLUMNS, n))
        return cols, -(-n // cols)

    def _values(self) -> pl.DataFrame | None:
        """die에 칠할 값 — 그 wafer들의 **보이는** 측정점(제외·이상치는 뺀다)."""
        from etreport.data.loader import ensure_items, with_values
        st, name = self.state, self.item()
        if not name or st.data is None or self.dies.is_empty():
            return None
        ensure_items(st, [name])
        rows = st.data.filter(pl.col("key").is_in(self.dies["key"].to_list()))
        hide = st.hidden()
        if hide:
            rows = rows.filter(~pl.col("key").is_in(list(hide)))
        rows = with_values(st, rows, [name])
        if name not in rows.columns:
            return None
        return rows.select("key", pl.col(name).cast(pl.Float64, strict=False)
                           .alias("value"))

    def redraw(self) -> None:
        from etreport.render import ranges, wafermap
        self._sync_controls()
        mode = self.color_mode()
        values = self._values() if mode != "select" else None
        self.cells = ([] if self.dies.is_empty()
                      else wafermap.wafer_cells(self.dies, set(self.keys), values))
        cols, rows = self._grid_size()
        w, h = cols * WAFER_PX + 110, rows * (WAFER_PX + 40)
        self.canvas.setMinimumSize(w, h)
        self.figure.set_size_inches(w / 100, h / 100)
        log_scale = ranges.resolve_log("auto", [self.item()], self.state.log_patterns)
        lo, hi = self.bounds()
        wafermap.render(self.figure, self.cells,
                        color=mode if values is not None else "select",
                        stacked=self.stacked(), item=self.item(), log=log_scale,
                        lo=lo, hi=hi, levels=2 + self.cmb_levels.currentIndex(),
                        basis="wafer" if self.cmb_basis.currentIndex() == 1 else "all",
                        show_coords=self.chk_coords.isChecked())
        self.canvas.draw_idle()

    def _headline(self) -> str:
        if self._error:
            return f"die 좌표를 읽지 못했습니다: {self._error}"
        if self.dies.is_empty():
            return ("die 좌표(chip_x_pos·chip_y_pos)를 찾지 못했습니다 — "
                    "DB에 좌표 컬럼이 있어야 wafer map을 그립니다.")
        miss = len(set(self.keys) - set(self.dies["key"].to_list()))
        text = (describe(self.state, self.keys) + "  ·  좌표: chip_x_pos → 오른쪽, "
                "chip_y_pos → 아래 (좌상단 1,1)")
        if miss:
            text += f"\n좌표를 찾지 못한 점 {miss:,}개는 빠졌습니다."
        return text


class _NumItem(QTableWidgetItem):
    """글자는 보기 좋게, 정렬은 숫자로(NaN은 맨 뒤)."""

    def __init__(self, text: str, value: float) -> None:
        super().__init__(text)
        self.value = value if value == value else float("inf")
        self.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)

    def __lt__(self, other) -> bool:
        if isinstance(other, _NumItem):
            return self.value < other.value
        return super().__lt__(other)


class CompareWindow(QDialog):
    """선택 vs 나머지 — item마다 차이를 |효과 크기| 순으로, 줄을 고르면 분포 그림."""

    HEADERS = ("item", "|d|", "d", "p", "선택 평균", "나머지 평균", "차이",
               "n 선택", "n 나머지")

    def __init__(self, state: AppState, keys, parent=None,
                 spec: PlotSpec | None = None) -> None:
        super().__init__(parent)
        from PySide6.QtWidgets import QLineEdit, QSplitter

        from etreport.model import compare
        from etreport.model.correlation import plot_frame
        self.setWindowFlag(Qt.Window, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle("drill-down — 선택 vs 나머지 비교")
        self.state, self.keys = state, list(dict.fromkeys(keys))
        self.base = plot_frame(state)
        self.result = compare.compare(state, self.keys, base=self.base)
        self.shown: list[compare.CompareRow] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        r = self.result
        head = QLabel(f"고른 점 {r.n_sel:,}개 vs 나머지 {r.n_rest:,}개 — "
                      f"숫자 열 {r.columns:,}개 중 {len(r.rows):,}개 비교 · "
                      "효과 크기 |d|가 큰 순서(로그 item은 log 공간)")
        head.setObjectName("hint")
        head.setWordWrap(True)
        lay.addWidget(head)
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.addWidget(QLabel("item 찾기"))
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("* · ? 와일드카드 — 예: VTH*")
        self.ed_search.textChanged.connect(self.refill)
        bar.addWidget(self.ed_search, 1)
        self.btn_copy = QPushButton("결과 복사")
        self.btn_copy.setToolTip("보이는 줄을 화면 순서대로 탭 구분으로 — 엑셀에 붙여 넣기")
        self.btn_copy.clicked.connect(self.copy)
        bar.addWidget(self.btn_copy)
        lay.addLayout(bar)

        split = QSplitter(Qt.Horizontal)
        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setColumnCount(len(self.HEADERS))
        self.table.setHorizontalHeaderLabels(self.HEADERS)
        self.table.horizontalHeaderItem(1).setToolTip(
            "효과 크기 — 두 묶음 평균 차이 ÷ 합동 표준편차(Cohen's d). "
            "0.8 이상이면 큰 차이로 본다")
        self.table.horizontalHeaderItem(3).setToolTip("Welch t 검정 양측 p")
        self.table.verticalHeader().setVisible(False)
        self.table.itemSelectionChanged.connect(self._row_changed)
        split.addWidget(self.table)
        self.figure = Figure(figsize=(4.6, 4.2), dpi=100)
        self.canvas = FigureCanvasQTAgg(self.figure)
        split.addWidget(self.canvas)
        split.setSizes([620, 500])
        lay.addWidget(split, 1)
        self.lbl = QLabel(" · ".join(r.notes))
        self.lbl.setObjectName("hint")
        self.lbl.setWordWrap(True)
        lay.addWidget(self.lbl)
        self.refill()
        start = next((i for i, row in enumerate(self.shown)
                      if row.item in item_names(spec)), 0)
        if self.shown:
            self.table.selectRow(start)
        self.resize(1150, 640)

    def refill(self) -> None:
        from etreport.model.correlation import fmt_p, wildcard_match
        from etreport.model.specs import fmt_value
        text = self.ed_search.text()
        self.shown = [r for r in self.result.rows if wildcard_match(text, r.item)]
        self.table.setSortingEnabled(False)
        self.table.clearContents()
        self.table.setRowCount(len(self.shown))
        for i, r in enumerate(self.shown):
            name = QTableWidgetItem(r.item + ("  (log)" if r.log else ""))
            name.setData(Qt.UserRole, r.item)
            cells = [name,
                     _NumItem(f"{abs(r.d):.2f}", abs(r.d)),
                     _NumItem(f"{r.d:+.2f}", r.d),
                     _NumItem(fmt_p(r.p), r.p),
                     _NumItem(fmt_value(r.mean_sel), r.mean_sel),
                     _NumItem(fmt_value(r.mean_rest), r.mean_rest),
                     _NumItem(r.diff_text, (r.mean_sel / r.mean_rest
                                            if r.log and r.mean_rest
                                            else r.mean_sel - r.mean_rest)),
                     _NumItem(f"{r.n_sel:,}", r.n_sel),
                     _NumItem(f"{r.n_rest:,}", r.n_rest)]
            for c, cell in enumerate(cells):
                self.table.setItem(i, c, cell)
        self.table.setSortingEnabled(True)
        self.table.resizeColumnsToContents()

    def visible_rows(self):
        """화면 순서(정렬·검색 반영)의 결과 줄."""
        by = {r.item: r for r in self.shown}
        out = []
        for i in range(self.table.rowCount()):
            cell = self.table.item(i, 0)
            if cell is not None and cell.data(Qt.UserRole) in by:
                out.append(by[cell.data(Qt.UserRole)])
        return out

    def current_item(self) -> str:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return ""
        cell = self.table.item(rows[0].row(), 0)
        return cell.data(Qt.UserRole) if cell is not None else ""

    def _row_changed(self) -> None:
        item = self.current_item()
        if item:
            self.draw(item)

    def draw(self, item: str) -> None:
        from etreport.model import compare
        from etreport.model.correlation import fmt_p
        from etreport.render import compareplot
        row = next((r for r in self.result.rows if r.item == item), None)
        if row is None:
            return
        sel, rest = compare.values_of(self.state, self.keys, item, self.base)
        title = f"{item} — d = {row.d:+.2f}, p = {fmt_p(row.p)}"
        compareplot.render(self.figure, sel, rest, item, log=row.log, title=title)
        self.canvas.draw_idle()

    def copy(self) -> None:
        from etreport.model import compare
        from etreport.ui.widgets.toast import toast
        rows = self.visible_rows()
        QApplication.clipboard().setText(compare.to_tsv(self.result, rows))
        toast(self, f"{len(rows):,}줄을 복사했습니다 — 엑셀에 붙여 넣으세요")


def open_plot_window(state: AppState, keys, spec, parent=None,
                     bus: StateBus | None = None) -> DrillPlotWindow:
    win = DrillPlotWindow(state, keys, spec, parent, bus=bus)
    win.show()
    return win


def open_wafer_map(state: AppState, keys, parent=None,
                   spec: PlotSpec | None = None) -> WaferMapWindow:
    QApplication.setOverrideCursor(Qt.WaitCursor)
    try:
        win = WaferMapWindow(state, keys, parent, spec=spec)
    finally:
        QApplication.restoreOverrideCursor()
    win.show()
    return win


def open_raw_data(state: AppState, keys, spec, parent=None) -> RawDataWindow:
    win = RawDataWindow(state, keys, spec, parent)
    win.show()
    return win


def open_compare(state: AppState, keys, parent=None,
                 spec: PlotSpec | None = None) -> CompareWindow:
    QApplication.setOverrideCursor(Qt.WaitCursor)
    try:
        win = CompareWindow(state, keys, parent, spec=spec)
    finally:
        QApplication.restoreOverrideCursor()
    win.show()
    return win
