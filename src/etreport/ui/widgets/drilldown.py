"""drill-down — plot에서 고른 점을 더 들여다보는 창 두 가지(2026-12-16 요청).

탐색·리포트 구성 탭의 캔버스에서 점을 고르고(클릭·드래그) 오른쪽 클릭하면
`PlotCanvas.build_menu`가 이 모듈을 부른다.

1. **다른 plot 그리기** — 고른 점만 담은 *부분 상태*를 만들어 탐색 탭을 그대로
   띄운다(`ExploreTab` 재사용). 축·종류·스케일·회귀선을 탐색 탭과 똑같이 바꿔
   그릴 수 있고, 그 창 안에서 다시 고르고 drill-down할 수도 있다. 처음 그림은
   오른쪽 클릭한 plot과 같은 축이다.
2. **wafer map** — 고른 점이 있는 wafer마다 die 격자를 그리고 고른 die를 칠한다
   (`render/wafermap.py`, 좌상단 (1, 1)).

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
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from etreport.model.specs import PlotSpec
from etreport.model.state import AppState, StateBus

log = logging.getLogger(__name__)

#: 서브 창 인스펙터 폭 — 분석 화면 인스펙터와 같은 계약(가로 스크롤 없음)
PANEL_WIDTH = 272
#: wafer 한 장이 차지할 크기(px) — 많으면 창 안에서 세로로 스크롤한다
WAFER_PX = 260


def sub_state(state: AppState, keys, spec: PlotSpec | None = None) -> AppState:
    """고른 점만 담은 부분 상태 — 원래 상태는 건드리지 않는다."""
    sub = copy.copy(state)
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


class DrillPlotWindow(QDialog):
    """고른 점으로 탐색 탭처럼 그리는 창 — 탐색 탭 위젯을 그대로 담는다."""

    def __init__(self, state: AppState, keys, spec: PlotSpec | None,
                 parent=None) -> None:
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
    """고른 점이 있는 wafer마다 die 격자 — 고른 die를 칠한다."""

    def __init__(self, state: AppState, keys, parent=None) -> None:
        super().__init__(parent)
        from etreport.data.loader import die_positions
        from etreport.render import wafermap
        self.setWindowFlag(Qt.Window, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle("drill-down — wafer map")
        keys = list(dict.fromkeys(keys))
        pairs: list[tuple] = []
        if state.data is not None:
            pairs = (state.data.filter(pl.col("key").is_in(keys))
                     .select("lot", "wafer").unique().rows())
        try:
            dies = die_positions(state, pairs)
        except Exception as e:
            log.exception("wafer map 좌표 읽기 실패")
            dies = None
            self._error = str(e)
        else:
            self._error = ""
        self.cells = ([] if dies is None
                      else wafermap.wafer_cells(dies, set(keys)))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        head = QLabel(self._headline(state, keys, dies))
        head.setObjectName("hint")
        head.setWordWrap(True)
        lay.addWidget(head)
        self.figure = Figure(dpi=100)
        self.canvas = FigureCanvasQTAgg(self.figure)
        n = len(self.cells)
        cols = max(1, min(wafermap.COLUMNS, n))
        rows = max(1, -(-n // cols))
        self.canvas.setMinimumSize(cols * WAFER_PX, rows * (WAFER_PX + 30))
        self.figure.set_size_inches(cols * WAFER_PX / 100,
                                    rows * (WAFER_PX + 30) / 100)
        wafermap.render(self.figure, self.cells)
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
        bar = QHBoxLayout()
        bar.addStretch(1)
        bar.addWidget(close)
        lay.addLayout(bar)
        self.resize(min(1200, cols * WAFER_PX + 60),
                    min(860, rows * (WAFER_PX + 30) + 110))

    def _headline(self, state: AppState, keys, dies) -> str:
        if self._error:
            return f"die 좌표를 읽지 못했습니다: {self._error}"
        if dies is None or dies.is_empty():
            return ("die 좌표(chip_x_pos·chip_y_pos)를 찾지 못했습니다 — "
                    "DB에 좌표 컬럼이 있어야 wafer map을 그립니다.")
        miss = len(set(keys) - set(dies["key"].to_list()))
        text = (describe(state, keys) + "  ·  좌표: chip_x_pos → 오른쪽, "
                "chip_y_pos → 아래 (좌상단 1,1)")
        if miss:
            text += f"\n좌표를 찾지 못한 점 {miss:,}개는 빠졌습니다."
        return text


def open_plot_window(state: AppState, keys, spec, parent=None) -> DrillPlotWindow:
    win = DrillPlotWindow(state, keys, spec, parent)
    win.show()
    return win


def open_wafer_map(state: AppState, keys, parent=None) -> WaferMapWindow:
    QApplication.setOverrideCursor(Qt.WaitCursor)
    try:
        win = WaferMapWindow(state, keys, parent)
    finally:
        QApplication.restoreOverrideCursor()
    win.show()
    return win
