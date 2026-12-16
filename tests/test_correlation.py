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


def test_tab_exclusion_option_labels(win):
    """사용자 요청(2026-12-16): 옵션 이름은 하는 일을 바로 말한다."""
    tab = win.anal_ws.tab_corr
    assert tab.chk_linked.text() == "계산항목 제외"
    assert tab.chk_linked.isChecked()
    assert tab.chk_siblings.text() == "R² 1인 경우 제외"
    assert not tab.chk_siblings.isChecked()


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


# ── 맞춤 방식·형제 수식·리포트로 보내기(2026-12-16 후속 2) ─────────
def test_huber_resists_outliers_and_quad_matches_polyfit():
    rng = np.random.default_rng(5)
    x = rng.uniform(0, 10, 300)
    y = 2 * x + 1 + rng.normal(0, 0.5, 300)
    y[:15] += 40                                  # 위로 튄 점 5%
    ols = regression.fit_line(x, y)
    hub = regression.fit_line(x, y, method="huber")
    assert abs(hub.intercept - 1) < abs(ols.intercept - 1) / 5
    assert hub.slope == pytest.approx(2, abs=0.05) and hub.r2 > ols.r2
    from sklearn.linear_model import HuberRegressor
    sk = HuberRegressor(epsilon=regression.HUBER_C).fit(x[:, None], y)
    assert hub.slope == pytest.approx(sk.coef_[0], abs=0.02)
    y2 = 0.5 * x ** 2 - 3 * x + 2 + rng.normal(0, 0.3, 300)
    q = regression.fit_line(x, y2, method="quad")
    assert (q.curv, q.slope, q.intercept) == pytest.approx(tuple(np.polyfit(x, y2, 2)))
    px, py = regression.line_points(q)
    assert np.allclose(py, q.curv * px ** 2 + q.slope * px + q.intercept)
    assert "x²" in regression.equation(q)
    assert "(가중)" in regression.r2_text(hub)


def test_quad_block_matches_scalar_with_nulls():
    rng = np.random.default_rng(7)
    x = rng.normal(3, 1, (200, 3))
    y = (x[:, :1] ** 2) + rng.normal(0, 0.2, (200, 1))
    x[rng.random((200, 3)) < 0.1] = np.nan
    q = regression.quad_block(x, y)
    for a in range(3):
        f = regression.fit_line(x[:, a], y[:, 0], method="quad")
        assert q["r2"][a, 0] == pytest.approx(f.r2, abs=1e-9)
        assert q["a2"][a, 0] == pytest.approx(f.curv, rel=1e-7)


@pytest.mark.parametrize("method", ["huber", "quad"])
@pytest.mark.parametrize("target", ["Idsat N SVT", ""])
def test_methods_table_r2_equals_plot_r2(demo_state, method, target):
    st = demo_state
    res = corr.screen(st, target, method=method)
    assert res.method == method and res.rows
    from etreport.data import loader
    for f in res.rows[:3]:
        df = loader.with_values(st, corr.plot_frame(st), [f.x, f.y])
        g = regression.fit_line(df[f.x].to_numpy(), df[f.y].to_numpy(),
                                f.logx, f.logy, method=method)
        assert f.r2 == pytest.approx(g.r2, abs=1e-9)
        assert 0 <= f.p <= 1


def test_quad_p_value_is_f_test():
    from scipy import stats
    r2, n = 0.3, 40
    f = (r2 / 2) / ((1 - r2) / (n - 3))
    assert corr.p_values_quad(np.array([r2]), np.array([n]))[0] == \
        pytest.approx(stats.f.sf(f, 2, n - 3))


def test_sibling_formulas_are_skipped_when_asked(demo_state):
    st = demo_state
    anc = corr.formula_ancestors(st.rf)
    assert corr.siblings("Vt 편차 근사", "Exp 항", anc)
    assert not corr.siblings("Vtlin N SVT", "Exp 항", anc)     # REAL은 형제가 아니다
    off = corr.screen(st, "")
    on = corr.screen(st, "", skip_siblings=True)
    pair = {"Vt 편차 근사", "Exp 항"}
    assert any({r.x, r.y} == pair for r in off.rows)
    assert not any({r.x, r.y} == pair for r in on.rows)
    assert not any(corr.siblings(r.x, r.y, anc) for r in on.rows)


def test_report_pages_six_per_page():
    rows = [_pr(f"X{i}", "Y") for i in range(8)]
    pages = corr.report_pages(rows, "avg", "huber", start=4, title="T")
    assert [p.number for p in pages] == [4, 5]
    assert [p.title for p in pages] == ["T (1/2)", "T (2/2)"]
    s = pages[0].slots[0]
    assert (s.x, s.y, s.mode, s.fit, s.fit_method, s.fit_scope) == \
        ("X0", "Y", "avg", True, "huber", "all")
    assert sum(1 for s in pages[1].slots if s) == 2


def test_fit_method_template_round_trip():
    from etreport.model.specs import PlotSpec, fit_text, parse_fit, parse_fit_method
    for m in ("ols", "huber", "quad"):
        s = PlotSpec(fit=True, fit_r2=True, fit_method=m)
        txt = fit_text(s)
        assert parse_fit_method(txt) == m and parse_fit(txt)[:2] == (True, True)
    assert parse_fit_method("line, 2차") == "quad"
    assert parse_fit_method("로버스트") == "huber"
    assert parse_fit_method(None) == "ols"


def test_tab_method_and_send_to_report(win):
    from etreport.render.mpl_renderer import FIT_GID
    ws = win.anal_ws
    tab = ws.tab_corr
    st = ws.state
    tab.ed_target.setText("Idsat N SVT")
    tab.cmb_method.setCurrentIndex(2)            # 2차
    tab.run()
    assert tab.result.method == "quad"
    assert not tab.table.isColumnHidden(8)
    assert tab.canvas.spec.fit_method == "quad"
    assert [ln for ln in tab.canvas.figure.axes[0].lines if ln.get_gid() == FIT_GID]
    before = len(st.report.pages)
    tab.spn_send.setValue(8)
    tab.add_filter("R²", ">=", "0")
    assert tab.send_to_report() == 2
    new = st.report.pages[before:]
    sent = [s for p in new for s in p.slots if s]
    vis = tab.visible_rows()[:8]
    assert [(s.x, s.y) for s in sent] == [(r.x, r.y) for r in vis]
    assert all(s.fit_method == "quad" for s in sent)
    assert new[0].number == max(p.number for p in st.report.pages[:before]) + 1
    rt = ws.tab_report
    assert getattr(rt, rt.stale_button_attr).property("dirty") == "true"
    # 탐색으로 넘기면 방식도 같이 간다
    tab._open_explore()
    assert ws.state.explore.fit_method == "quad"
    assert ws.tab_explore.cmb_fit_method.currentIndex() == 2
