"""회귀 스크리닝 — 행렬곱 통계 = 쌍마다 맞춘 값 · 그림의 R²와 같다 · 탭 흐름.

결과 줄을 고르면 그 산점도가 '전체 하나' 회귀선으로 그려진다. 그때 그림 위 R²가
표의 R²와 다르면 사용자는 어느 쪽을 믿을지 모른다 — 그래서 맞춤 공간(로그 축)·
점(제외·숨긴 그룹·wafer 집계)이 렌더러와 같아야 한다.
"""
from __future__ import annotations

import os

import numpy as np
import polars as pl
import pytest

from etreport.model import correlation as corr
from etreport.render import regression

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ── 순수 계산 ────────────────────────────────────────────────────
def test_block_stats_match_pairwise_fits_with_nulls():
    rng = np.random.default_rng(1)
    n = 400
    x = rng.normal(5, 2, (n, 4))
    y = np.column_stack([2 * x[:, 0] + rng.normal(0, 1, n),
                         -x[:, 2] + 1e3 + rng.normal(0, 1e-3, n)])
    x[rng.random((n, 4)) < 0.1] = np.nan        # 열마다 다른 NULL
    y[rng.random((n, 2)) < 0.1] = np.nan
    st = corr.block_stats(x, y)
    for a in range(4):
        for b in range(2):
            f = regression.fit_line(x[:, a], y[:, b])
            assert st["n"][a, b] == f.n
            assert st["r2"][a, b] == pytest.approx(f.r2, abs=1e-9)
            assert st["slope"][a, b] == pytest.approx(f.slope, rel=1e-7)
            assert st["intercept"][a, b] == pytest.approx(f.intercept,
                                                          rel=1e-7, abs=1e-9)


def test_constant_or_empty_columns_give_nan_not_noise():
    x = np.column_stack([np.ones(10), np.full(10, np.nan), np.arange(10.0)])
    y = np.arange(10.0)[:, None] * 3
    st = corr.block_stats(x, y)
    assert np.isnan(st["r"][0, 0]) and np.isnan(st["r"][1, 0])
    assert st["r"][2, 0] == pytest.approx(1.0)


def test_log_space_drops_non_positive():
    v = corr.to_fit_space(np.array([100.0, 0.0, -1.0, np.inf, 1e-3]), True)
    assert v[0] == pytest.approx(2) and v[4] == pytest.approx(-3)
    assert np.isnan(v[1:4]).all()


def test_p_values_match_scipy_linregress():
    from scipy import stats
    rng = np.random.default_rng(3)
    x = rng.normal(size=30)
    y = 0.3 * x + rng.normal(size=30)
    lr = stats.linregress(x, y)
    assert corr.p_values(np.array([lr.rvalue]), np.array([30]))[0] == \
        pytest.approx(lr.pvalue)
    assert corr.p_values(np.array([1.0]), np.array([10]))[0] == 0.0


def test_formula_links_are_transitive():
    class R:
        def __init__(self, cat, alias, formula=""):
            self.category, self.alias, self.formula = cat, alias, formula

    class RF:
        def __init__(self, rules):
            self.rules = rules
    anc = corr.formula_ancestors(RF([
        R("REAL", "A"), R("REAL", "B"), R("ADDP", "C", "{A}/{B}"),
        R("ADDP", "D", "Log({C})")]))
    assert anc["D"] == {"A", "B", "C"}
    assert corr.linked("A", "D", anc) and corr.linked("D", "C", anc)
    assert not corr.linked("A", "B", anc)


# ── 상태 위에서(데모) ────────────────────────────────────────────
@pytest.fixture
def demo_state():
    from etreport import demo
    from etreport.model.state import AppState
    st = AppState()
    demo.load_demo(st)
    return st


def _plot_fit(st, f, mode):
    """렌더러가 '전체 하나'로 맞출 점 그대로 — 표의 R²와 같아야 한다."""
    from etreport.data import loader
    from etreport.model.aggregate import agg_expr
    df = loader.with_values(st, corr.plot_frame(st), [f.x, f.y])
    if mode != "site":
        df = df.group_by(["gid", "lot", "wafer"]).agg(
            agg_expr(mode, f.x).alias(f.x), agg_expr(mode, f.y).alias(f.y))
    return regression.fit_line(df[f.x].to_numpy(), df[f.y].to_numpy(),
                               f.logx, f.logy)


@pytest.mark.parametrize("mode", ["site", "avg", "med"])
def test_target_screen_matches_plot_fit(demo_state, mode):
    st = demo_state
    target = "Idsat N SVT"
    res = corr.screen(st, target, mode=mode)
    assert res.rows and all(r.y == target and r.x != target for r in res.rows)
    r2s = [r.r2 for r in res.rows]
    assert r2s == sorted(r2s, reverse=True)
    for f in res.rows[:5]:
        g = _plot_fit(st, f, mode)
        assert f.n == g.n
        assert f.r2 == pytest.approx(g.r2, abs=1e-9)
        assert f.slope == pytest.approx(g.slope, rel=1e-7)


def test_log_items_are_fitted_in_log_space(demo_state):
    st = demo_state
    logs = [c for c in corr.candidates(st)
            if corr.resolve_log("auto", [c], st.log_patterns)]
    assert logs, "데모에 로그 패턴 item이 있어야 한다"
    res = corr.screen(st, logs[0])
    f = res.rows[0]
    assert f.logy
    assert f.r2 == pytest.approx(_plot_fit(st, f, "site").r2, abs=1e-9)


def test_hidden_points_and_groups_are_left_out(demo_state):
    st = demo_state
    before = corr.screen(st, "Idsat N SVT", skip_linked=False)
    n0 = {(r.x, r.y): r.n for r in before.rows}
    g = st.groups[0]
    g.visible = False
    hidden_rows = st.active().filter(pl.col("gid") == g.gid).height
    after = corr.screen(st, "Idsat N SVT", skip_linked=False)
    assert hidden_rows > 0
    assert all(r.n < n0[(r.x, r.y)] for r in after.rows)


def test_formula_linked_pairs_are_skipped(demo_state):
    st = demo_state
    anc = corr.formula_ancestors(st.rf)
    target = next(a for a, deps in anc.items() if deps)
    on = corr.screen(st, target)
    off = corr.screen(st, target, skip_linked=False)
    assert not any(corr.linked(r.x, r.y, anc) for r in on.rows)
    assert any(corr.linked(r.x, r.y, anc) for r in off.rows)
    assert any("수식" in n for n in on.notes)


def test_all_pairs_counts_each_pair_once(demo_state, monkeypatch):
    st = demo_state
    cols = corr.candidates(st)[:7]
    monkeypatch.setattr(corr, "BLOCK_BYTES", 8 * st.data.height * 3)  # 블록 3열
    res = corr.screen(st, "", cols=cols, skip_linked=False, min_n=2)
    keys = [frozenset((r.x, r.y)) for r in res.rows]
    assert len(keys) == len(set(keys))
    one = corr.screen(st, cols[0], cols=cols, skip_linked=False, min_n=2)
    want = {frozenset((r.x, r.y)): r.r2 for r in one.rows}
    got = {frozenset((r.x, r.y)): r.r2 for r in res.rows}
    for k, v in want.items():
        assert got[k] == pytest.approx(v, abs=1e-9)


def test_tsv_has_header_and_rows(demo_state):
    res = corr.screen(demo_state, "Idsat N SVT")
    lines = corr.to_tsv(res).splitlines()
    assert lines[0].startswith("순위\tY\tX\tR²")
    assert len(lines) == len(res.rows) + 1


# ── 탭 ───────────────────────────────────────────────────────────
@pytest.fixture
def win(qapp, appdata, no_modal_dialogs, monkeypatch):
    from etreport import demo
    from etreport.config.catalog import Catalog
    from etreport.config.settings import Settings
    from etreport.model.state import AppState
    from etreport.ui.mainwindow import MainWindow
    from etreport.ui.widgets import worker

    def sync_run(parent, title, fn, done=None, needs_com=False,
                 with_progress=False, always=None):
        out = fn(lambda *a: None) if with_progress else fn()
        if always:
            always()
        if done:
            done(out)
    monkeypatch.setattr(worker, "run_in_background", sync_run)
    state = AppState()
    demo.load_demo(state)
    w = MainWindow(Settings.defaults(), Catalog(), state)
    yield w
    w.close()


def test_tab_runs_and_row_click_draws_scatter_with_fit(win):
    from etreport.render.mpl_renderer import FIT_GID
    ws = win.anal_ws
    tab = ws.tab_corr
    tab.ed_target.setText("Idsat N SVT")
    tab.run()
    assert tab.result and tab.table.rowCount() == len(tab.result.rows)
    assert tab.btn_run.property("dirty") == "false"
    first = tab.current()
    assert first is tab.result.rows[0]
    ax = tab.canvas.figure.axes[0]
    assert [ln for ln in ax.lines if ln.get_gid() == FIT_GID], "회귀선이 없다"
    assert tab.canvas.spec.x == first.x and tab.canvas.spec.y == first.y
    # 다른 줄을 고르면 그 쌍이 그려진다
    tab.table.selectRow(2)
    assert tab.canvas.spec.x == tab.current().x
    # 제외가 바뀌면 dirty만
    ws.bus.exclusion_changed.emit()
    assert tab.btn_run.property("dirty") == "true"


def test_tab_filter_and_open_in_explore(win):
    ws = win.anal_ws
    tab = ws.tab_corr
    tab.run()                                  # 대상 없음 = 모든 쌍
    assert tab.result.target == "" and tab.result.rows
    tab.ed_filter.setText("Vtlin")
    shown = [r for r in range(tab.table.rowCount())
             if not tab.table.isRowHidden(r)]
    assert shown and len(shown) < tab.table.rowCount()
    tab.table.selectRow(shown[0])
    f = tab.current()
    tab._open_explore()
    assert ws.tabs.currentWidget() is ws.tab_explore
    ex = ws.state.explore
    assert (ex.x, ex.y, ex.fit, ex.fit_scope) == (f.x, f.y, True, "all")
    assert ws.tab_explore.ed_x.text() == f.x and ws.tab_explore.chk_fit.isChecked()


# ── 거르기(2026-12-16 후속) ──────────────────────────────────────
def _pr(x, y, r2=0.5, n=10, p=0.01):
    return corr.PairResult(x, y, n, 1.0, 0.0, r2 ** 0.5, r2, p, False, False)


def test_search_wildcard_matches_either_axis():
    r = _pr("AA_Vt_S1", "Idsat")
    assert corr.keep_row(r, "AA*S*")
    assert corr.keep_row(r, "aa*s1")            # 대소문자 무시
    assert corr.keep_row(r, "idsat")            # Y 쪽도 본다
    assert corr.keep_row(r, "AA?Vt")            # ? = 한 글자
    assert not corr.keep_row(r, "AA*Z*")
    assert corr.keep_row(r, "")


@pytest.mark.parametrize("col,op,val,want", [
    ("X", "포함", "Vt", True), ("X", "미포함", "Vt", False),
    ("X", "같음", "aa_vt_s1", True), ("X", "같음", "AA", False),
    ("X", "같음", "AA*", True), ("X", "다름", "AA*", False),
    ("X", "시작", "AA", True), ("X", "끝", "S1", True), ("X", "끝", "S2", False),
    ("R²", ">=", "0.5", True), ("R²", ">", "0.5", False), ("R²", "<", "0.6", True),
    ("n", "=", "10", True), ("n", "≠", "10", False), ("p", "<=", "1e-2", True),
    ("|r|", ">=", "0.7", True),
])
def test_column_filters(col, op, val, want):
    f = corr.RowFilter(col, op, val)
    assert f.valid()
    assert f.test(_pr("AA_Vt_S1", "Idsat")) is want


def test_invalid_filters_are_ignored():
    assert not corr.RowFilter("R²", ">=", "abc").valid()
    assert not corr.RowFilter("X", ">=", "1").valid()        # 글자 열에 부등호
    r = _pr("A", "B")
    assert corr.keep_row(r, "", [corr.RowFilter("R²", ">=", "abc")])


def test_tab_column_filters_wildcard_and_copy(win, qapp):
    tab = win.anal_ws.tab_corr
    tab.run()                                   # 모든 쌍
    total = tab.table.rowCount()
    tab.ed_filter.setText("Vt*N*")
    vis = tab.visible_rows()
    assert vis and len(vis) < total
    assert tab.current() in vis                  # 걸러진 줄의 그림이 남지 않는다
    assert (tab.canvas.spec.x, tab.canvas.spec.y) == (tab.current().x, tab.current().y)
    assert all(corr.wildcard_match("Vt*N*", r.x) or corr.wildcard_match("Vt*N*", r.y)
               for r in vis)
    assert tab.add_filter("R²", ">=", "0.3")
    assert not tab.add_filter("R²", ">=", "0.3")   # 같은 필터 두 번은 안 붙는다
    vis2 = tab.visible_rows()
    assert vis2 and all(r.r2 >= 0.3 for r in vis2) and len(vis2) <= len(vis)
    assert "/" in tab.lbl_shown.text()
    tab._copy()
    lines = qapp.clipboard().text().splitlines()
    assert len(lines) == len(vis2) + 1
    tab.clear_filters()
    tab.ed_filter.clear()
    assert len(tab.visible_rows()) == total


def test_tab_fit_per_group_and_keeps_selection_on_rerun(win):
    from etreport.render.mpl_renderer import FIT_GID
    tab = win.anal_ws.tab_corr
    tab.ed_target.setText("Idsat N SVT")
    tab.run()
    tab.table.selectRow(2)
    picked = tab.current()
    tab.cmb_fit.setCurrentIndex(1)
    tab._redraw_current()
    lines = [ln for ln in tab.canvas.figure.axes[0].lines if ln.get_gid() == FIT_GID]
    shown_groups = [g for g in win.anal_ws.state.groups if g.visible and g.fit]
    assert tab.canvas.spec.fit_scope == "group"
    assert len(lines) >= len(shown_groups) > 1
    tab.run()                                   # 다시 계산해도 보던 쌍
    assert (tab.current().x, tab.current().y) == (picked.x, picked.y)
