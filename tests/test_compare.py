"""선택 vs 나머지 비교(drill-down, 2026-12-16 요청).

지키는 것:
  - 효과 크기 d·Welch p가 교과서 정의와 같다(블록 계산 = 열 하나씩 계산).
  - 고른 점이 다른 item이 맨 위로 온다(|d| 내림차순).
  - 로그 item은 log 공간에서 재고 평균은 기하평균, 차이는 배수로 적는다.
  - 그림에 안 찍히는 점(제외·숨긴 그룹)은 어느 묶음에도 들지 않는다.
  - 메뉴 항목 · 창(정렬·검색·복사·줄 고르면 그림).
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import math

import numpy as np
import polars as pl
import pytest

from etreport import demo
from etreport.model import compare
from etreport.model.state import AppState


@pytest.fixture
def state(qapp, appdata):
    st = AppState()
    demo.load_demo(st)
    return st


def _item(st) -> str:
    return compare.corr.candidates(st)[0]


# ── 순수 계산 ────────────────────────────────────────────────
def test_block_compare_matches_textbook_d_and_welch():
    from scipy import stats
    rng = np.random.default_rng(1)
    a = rng.normal(1.0, 1.0, 40)
    b = rng.normal(0.0, 2.0, 70)
    block = np.concatenate([a, b])[:, None]
    block = np.hstack([block, block * 3 + 1])
    block[3, 1] = np.nan                       # 열마다 값 없는 행이 달라도
    sel = np.zeros(len(block), bool)
    sel[:40] = True
    st = compare.block_compare(block, sel)
    sp = math.sqrt(((40 - 1) * a.var(ddof=1) + (70 - 1) * b.var(ddof=1)) / 108)
    assert st["d"][0] == pytest.approx((a.mean() - b.mean()) / sp)
    a1 = np.delete(a, 3) * 3 + 1               # 값 없는 행은 그 열에서만 빠진다
    sp1 = math.sqrt(((39 - 1) * a1.var(ddof=1) + 69 * (b * 3).var(ddof=1)) / 107)
    assert st["d"][1] == pytest.approx((a1.mean() - (b * 3 + 1).mean()) / sp1)
    assert st["ns"][1] == 39
    want = stats.ttest_ind(a, b, equal_var=False).pvalue
    assert st["p"][0] == pytest.approx(want, rel=1e-6)


def test_constant_columns_do_not_produce_nan_rank():
    block = np.array([[1.0, 2.0], [1.0, 2.0], [1.0, 3.0], [1.0, 3.0]])
    sel = np.array([True, True, False, False])
    st = compare.block_compare(block, sel)
    assert st["d"][0] == 0.0 and st["p"][0] == 1.0     # 두 묶음 모두 같은 값
    assert st["d"][1] == -np.inf and st["p"][1] == 0.0  # 산포 0, 평균만 다름 = 완전 분리


# ── 상태 위에서 ──────────────────────────────────────────────
def test_shifted_item_ranks_first(state):
    st = state
    item = _item(st)
    keys = compare.corr.plot_frame(st)["key"].to_list()
    chosen = keys[: len(keys) // 5]
    # 고른 점의 값만 크게 옮긴다 — 그 item이 맨 위여야 한다
    shift = pl.when(pl.col("key").is_in(chosen)).then(pl.col(item) * 0 + 1e6) \
        .otherwise(pl.col(item))
    st.data = st.data.with_columns(shift.alias(item))
    res = compare.compare(st, chosen, cols=[item, *compare.corr.candidates(st)[1:6]])
    assert res.rows and res.rows[0].item == item
    assert res.rows[0].d > 0
    assert res.n_sel == len(chosen)
    assert res.n_sel + res.n_rest == compare.corr.plot_frame(st).height


def test_hidden_points_are_in_neither_group(state):
    st = state
    keys = compare.corr.plot_frame(st)["key"].to_list()
    chosen = keys[:30]
    before = compare.compare(st, chosen, cols=[_item(st)])
    st.excluded |= set(keys[:10]) | set(keys[-10:])
    after = compare.compare(st, chosen, cols=[_item(st)])
    assert after.n_sel == before.n_sel - 10
    assert after.n_rest == before.n_rest - 10


def test_log_item_uses_geometric_mean_and_ratio(state):
    st = state
    keys = st.data["key"].to_list()
    chosen = keys[:40]
    st.data = st.data.with_columns(
        pl.when(pl.col("key").is_in(chosen)).then(1e-6).otherwise(1e-9)
        .alias("Ioff_test"))
    st.log_patterns = ["Ioff*"]
    res = compare.compare(st, chosen, cols=["Ioff_test"])
    row = res.rows[0]
    assert row.log
    assert row.mean_sel == pytest.approx(1e-6)
    assert row.mean_rest == pytest.approx(1e-9)
    assert row.diff_text == "×1e+03"


def test_too_few_points_says_so(state):
    res = compare.compare(state, state.data["key"].head(2).to_list())
    assert not res.rows and res.notes


# ── 화면 ─────────────────────────────────────────────────────
def test_menu_has_compare_item(state):
    from etreport.ui.widgets.plot_canvas import PlotCanvas
    cv = PlotCanvas(state)
    cv.resize(640, 480)
    cv.draw_spec(state.explore)
    acts = {a.text(): a.isEnabled() for a in cv.build_menu(None).actions()}
    assert acts["선택 vs 나머지 비교…"] is False
    cv.set_selection(state.data["key"].head(20).to_list())
    acts = {a.text(): a.isEnabled() for a in cv.build_menu(None).actions()}
    assert acts["선택 vs 나머지 비교…"] is True


def test_compare_window_sorts_filters_copies_and_draws(state):
    from PySide6.QtWidgets import QApplication

    from etreport.ui.widgets.drilldown import CompareWindow
    st = state
    keys = st.data["key"].head(len(st.data) // 4).to_list()
    win = CompareWindow(st, keys, spec=st.explore)
    n = len(win.result.rows)
    assert n > 1 and win.table.rowCount() == n
    # 처음 고른 줄은 오른쪽 클릭한 plot의 축 item(있으면) — 그림이 그려졌다
    assert win.current_item()
    assert win.figure.axes and win.figure.axes[0].get_ylabel() == win.current_item()
    # |d| 열로 정렬해도 화면 순서대로 복사한다
    win.table.sortItems(1)
    vis = win.visible_rows()
    assert [abs(r.d) for r in vis] == sorted(abs(r.d) for r in vis)
    win.copy()
    lines = QApplication.clipboard().text().splitlines()
    assert len(lines) == n + 1 and lines[1].split("\t")[1] == vis[0].item
    # 검색은 와일드카드
    target = win.result.rows[0].item
    win.ed_search.setText(target)
    assert all(target.casefold() in r.item.casefold() for r in win.visible_rows())
    win.table.selectRow(0)
    assert win.figure.axes[0].get_ylabel() == win.current_item()
    win.close()
