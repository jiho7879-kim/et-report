"""wafer legend 번호 칩 격자 — 그룹이 많고 전부 wafer 이름이면 lot마다 5열 칩.

wafer 25매를 한 줄에 하나씩 세우면 legend가 그림보다 길어져 plot이 쪼그라들었다.
"""
from __future__ import annotations

import numpy as np
import polars as pl

from etreport.model.specs import GroupStyle, PlotSpec
from etreport.render.mpl_renderer import render


class _RF:
    def __init__(self) -> None:
        self.by_alias: dict = {}


# ── wafer legend 번호 칩 격자(2026-12-16 요청) ─────────────────────
def _wafer_groups(lots, n=25):
    data, styles = {}, []
    for lot in lots:
        for w in range(1, n + 1):
            gid = f"{lot}{w}"
            name = f"{lot}·W{w:02d}" if len(lots) > 1 else f"W{w:02d}"
            x = np.linspace(1, 2, 5) + w
            data[gid] = pl.DataFrame({"key": [f"{gid}k{i}" for i in range(5)],
                                      "lot": lot, "wafer": str(w), "X": x,
                                      "Y": x * 2})
            styles.append(GroupStyle(gid, name))
    return data, styles


def _legends(fig):
    from matplotlib.legend import Legend
    return [a for a in fig.axes[0].get_children() if isinstance(a, Legend)]


def test_chip_labels_rules():
    from etreport.render.mpl_renderer import chip_labels
    assert chip_labels(["W01", "w2", "03", "PA1·W25"]) == [
        ("", "01"), ("", "02"), ("", "03"), ("PA1", "25")]
    assert chip_labels(["W01", "A/B (12)"]) is None


def test_row_major_order_reads_across():
    from etreport.render.mpl_renderer import _row_major
    items = list(range(1, 24))                       # 23개 → 5,5,5,4,4
    cols = _row_major(items, 5)
    assert cols[:5] == [1, 6, 11, 16, 21]           # 첫 열이 01 06 11 16 21


def test_many_wafers_fold_into_chip_grid_per_lot():
    d, st = _wafer_groups(["PA1", "PB2"])
    fig = render(PlotSpec(x="X", y="Y"), d, st, _RF(), [], (9, 6))
    legs = _legends(fig)
    assert [lg.get_title().get_text() for lg in legs] == ["PA1", "PB2"]
    first = [t.get_text() for t in legs[0].get_texts()]
    assert sorted(first) == [f"{i:02d}" for i in range(1, 26)]
    assert legs[0]._ncols == 5
    # 블록은 겹치지 않고, 그림 안에 다 들어온다(오른쪽 열이 잘리지 않는다)
    fig.draw_without_rendering()
    r = fig._get_renderer()
    b0, b1 = (lg.get_window_extent(r) for lg in legs)
    assert b1.y1 <= b0.y0 + 0.5
    assert max(b0.x1, b1.x1) <= fig.bbox.x1 + 0.5


def test_plot_keeps_its_size_with_25_wafers():
    """칩 격자면 legend 높이가 축을 밀어내지 않는다 — 그룹 3개일 때와 비슷한 크기."""
    d, st = _wafer_groups(["PA1"])
    big = render(PlotSpec(x="X", y="Y"), d, st, _RF(), [], (9, 6))
    d3, st3 = _wafer_groups(["PA1"], n=3)
    small = render(PlotSpec(x="X", y="Y"), d3, st3, _RF(), [], (9, 6))
    h = big.axes[0].get_position().height
    assert h >= small.axes[0].get_position().height * 0.9


def test_few_groups_or_non_wafer_names_keep_the_old_legend():
    d, st = _wafer_groups(["PA1"], n=5)
    fig = render(PlotSpec(x="X", y="Y"), d, st, _RF(), [], (9, 6))
    assert fig.axes[0].get_legend() is not None and len(_legends(fig)) == 1
    d, st = _wafer_groups(["PA1"])
    st[0].name = "Split_A (14)"
    fig = render(PlotSpec(x="X", y="Y"), d, st, _RF(), [], (9, 6))
    assert fig.axes[0].get_legend() is not None
