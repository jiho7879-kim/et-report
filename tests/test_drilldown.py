"""점 고르기와 drill-down(2026-12-16 요청).

지키는 것:
  - 클릭 제외가 꺼져 있으면 클릭·드래그가 점을 **고른다** — 제외는 그대로다.
  - 고른 점은 고리로 덧그리고 축 범위는 움직이지 않는다.
  - 클릭 제외가 켜져 있으면 예전 그대로 제외한다(고르기와 섞이지 않는다).
  - 오른쪽 클릭 메뉴 — 고른 점이 있을 때만 drill-down 항목이 켜진다.
  - 서브 창은 고른 점만 그리고 원래 상태를 건드리지 않는다.
  - wafer map 좌표는 DB의 chip_x_pos·chip_y_pos, key가 die와 맞고 좌상단이 (1, 1).
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace

import duckdb
import numpy as np
import polars as pl
import pytest

from etreport import demo, demo_bundle, demo_data
from etreport.data import loader
from etreport.model.state import AppState, StateBus


@pytest.fixture
def state(qapp, appdata):
    st = AppState()
    demo.load_demo(st)
    return st


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    return demo_bundle.build(tmp_path_factory.mktemp("drill"))


@pytest.fixture
def db_state(bundle, appdata, qapp):
    st = AppState()
    st.rf = demo_data.reformatter()
    loader.load_state(st, str(bundle.db))
    yield st
    loader.close_store(st)


def _canvas(state, spec=None):
    from etreport.ui.widgets.plot_canvas import PlotCanvas
    cv = PlotCanvas(state)
    cv.resize(640, 480)
    cv.draw_spec(spec or state.explore)
    cv.draw()
    return cv


def _ev(x, y, button=1, key=None):
    return SimpleNamespace(x=x, y=y, button=button, key=key)


def _pixels(cv):
    """그려진 산점도 점들의 (픽셀 좌표, key) — 고르기 좌표를 모은 뒤."""
    cv._collect_points(cv.spec, force=True)
    ax = cv.figure.axes[0]
    out = []
    for xs, ys, keys in cv._series:
        pix = ax.transData.transform(np.column_stack([xs, ys]))
        out += list(zip(pix.tolist(), keys, strict=True))
    return out


def _isolated(points):
    """주변 15px 안에 다른 점이 없는 점 하나 — 클릭이 그 점에만 걸리게."""
    arr = np.array([p for p, _k in points])
    best, gap = None, 0.0
    for i, (p, k) in enumerate(points):
        d = np.hypot(*(arr - p).T)
        d[i] = 1e9
        if d.min() > gap:
            best, gap = (p, k), d.min()
    if best is None or gap <= 15:
        pytest.skip("떨어진 점이 없다")
    return best


# ── 고르기 ───────────────────────────────────────────────────
def test_click_selects_a_point_without_excluding(state):
    cv = _canvas(state)
    assert cv.on_pick is None
    before = set(state.excluded)
    (px, py), key = _isolated(_pixels(cv))
    cv._on_press(_ev(px, py))
    cv._on_release(_ev(px, py))
    assert cv.selected == {key}
    assert state.excluded == before, "고르기가 점을 제외했다"


def test_drag_selects_box_and_shift_adds(state):
    cv = _canvas(state)
    pts = _pixels(cv)
    ax = cv.figure.axes[0]
    (x0, y0), (x1, y1) = ax.bbox.get_points()
    mx = (x0 + x1) / 2
    cv._on_press(_ev(x0 + 1, y0 + 1))
    cv._on_release(_ev(mx, y1 - 1))
    left = {k for (px, _py), k in pts if px <= mx}
    assert cv.selected and cv.selected <= left
    first = set(cv.selected)
    cv._on_press(_ev(mx, y0 + 1))
    cv._on_release(_ev(x1 - 1, y1 - 1, key="shift"))
    assert first < cv.selected, "Shift로 더했는데 앞의 선택이 사라졌다"
    # 빈 자리 클릭(수식키 없이)은 선택을 푼다
    cv._on_press(_ev(1, 1))
    cv._on_release(_ev(1, 1))
    assert cv.selected == set()


def test_selection_ring_keeps_axis_limits(state):
    from etreport.ui.widgets.plot_canvas import SELECT_GID
    cv = _canvas(state)
    ax = cv.figure.axes[0]
    lims = ax.get_xlim(), ax.get_ylim()
    keys = [k for _p, k in _pixels(cv)][:30]
    cv.set_selection(keys)
    rings = [a for a in ax.get_lines() if a.get_gid() == SELECT_GID]
    assert rings and sum(len(r.get_xdata()) for r in rings) == len(set(keys))
    assert (ax.get_xlim(), ax.get_ylim()) == lims
    # 다시 그려도 선택이 남는다
    cv.draw_spec(cv.spec)
    ax = cv.figure.axes[0]
    assert [a for a in ax.get_lines() if a.get_gid() == SELECT_GID]
    cv.clear_selection()
    assert not [a for a in ax.get_lines() if a.get_gid() == SELECT_GID]


def test_pick_mode_still_excludes_and_does_not_select(state):
    cv = _canvas(state)
    got = []
    cv.on_pick = got.append
    cv.draw_spec(cv.spec)
    (px, py), key = _isolated(_pixels(cv))
    cv._on_press(_ev(px, py))
    cv._on_release(_ev(px, py))
    assert got == [key]
    assert cv.selected == set()


def test_wafer_mode_point_selects_its_measurements(state):
    spec = state.explore
    spec.mode = "avg"
    cv = _canvas(state, spec)
    (px, py), _k = _pixels(cv)[0]
    keys = cv._nearest(px, py)[0]          # 그 자리에서 실제로 잡히는 집계 점
    assert isinstance(keys, list) and len(keys) > 1
    cv._on_press(_ev(px, py))
    cv._on_release(_ev(px, py))
    assert cv.selected == set(keys)


# ── 오른쪽 클릭 메뉴 ─────────────────────────────────────────
def _actions(menu):
    return {a.text(): a.isEnabled() for a in menu.actions() if a.text()}


def test_menu_items_follow_selection(state):
    cv = _canvas(state)
    acts = _actions(cv.build_menu(None))
    assert acts["고른 점으로 다른 plot 그리기…"] is False
    assert acts["wafer map 보기…"] is False
    cv.set_selection([k for _p, k in _pixels(cv)][:5])
    acts = _actions(cv.build_menu(None))
    assert acts["고른 점으로 다른 plot 그리기…"] is True
    assert acts["wafer map 보기…"] is True
    assert acts["선택 해제"] is True
    assert any(t.startswith("고른 점 5") for t in acts)


def test_right_click_without_selection_uses_point_under_cursor(state):
    cv = _canvas(state)
    (px, py), key = _isolated(_pixels(cv))
    assert cv.drill_keys((px, py)) == [key]
    assert cv.selected == {key}


def test_right_click_opens_menu_in_exclude_mode_too(state, monkeypatch):
    """제외 모드에서도 오른쪽 버튼은 제외하지 않고 메뉴로 간다."""
    from etreport.ui.widgets import plot_canvas
    cv = _canvas(state)
    got = []
    cv.on_pick = got.append
    shown = []
    monkeypatch.setattr(plot_canvas.QTimer, "singleShot",
                        staticmethod(lambda _ms, fn: shown.append(fn)))
    cv._on_press(_ev(100, 100, button=3))
    cv._on_release(_ev(100, 100, button=3))
    assert shown and got == []


# ── 서브 창: 고른 점으로 다른 plot ───────────────────────────
def test_sub_state_has_only_selected_rows_and_leaves_original(state):
    from etreport.ui.widgets.drilldown import sub_state
    keys = state.data["key"].head(40).to_list()
    n0, ex0 = state.data.height, set(state.excluded)
    sub = sub_state(state, keys, state.explore)
    assert set(sub.data["key"]) == set(keys)
    sub.excluded.add("zzz")
    sub.explore.x = "다른축"
    assert state.data.height == n0 and state.excluded == ex0
    assert state.explore.x != "다른축"
    assert sub.groups is state.groups        # 그룹 스타일은 함께 본다


def test_drill_plot_window_draws_only_selected(state):
    from etreport.render.mpl_renderer import POINT_GID
    from etreport.ui.widgets.drilldown import DrillPlotWindow
    keys = state.active()["key"].head(60).to_list()
    win = DrillPlotWindow(state, keys, state.explore)
    win.show()
    win.tab.redraw()
    cv = win.tab.canvas
    assert cv.on_pick is None, "서브 창에서 제외가 켜져 있다"
    n = sum(len(a.get_xdata()) for a in cv.figure.axes[0].get_lines()
            if a.get_gid() == POINT_GID)
    assert 0 < n <= 60
    # 축을 바꿔 다시 그릴 수 있다 — 탐색 탭과 같은 위젯
    other = next(c for c in state.aliases() if c not in state.explore.pairs()[0])
    win.tab.ed_y.setText(other)
    win.tab._axes_changed()
    win.tab.redraw()
    assert win.state.explore.y == other and state.explore.y != other
    win.close()


def test_explore_select_mode_detaches_exclusion(state):
    from etreport.ui.tabs.explore import MODE_SELECT, ExploreTab
    tab = ExploreTab(state, StateBus())
    tab.mode.setCurrentIndex(MODE_SELECT)
    tab._mode_changed()
    assert tab.canvas.on_pick is None and tab.canvas.on_box is None
    tab.mode.setCurrentIndex(0)
    tab._mode_changed()
    assert tab.canvas.on_pick is not None


def test_report_slots_select_when_exclusion_is_off(state):
    from etreport.ui.tabs.report import ReportTab
    tab = ReportTab(state, StateBus())
    tab.resize(1000, 700)
    tab.show()
    assert not tab.chk_pick.isChecked()
    tab.rebuild()
    assert tab._canvases
    for cv in tab._canvases.values():
        assert cv.on_pick is None and cv.selectable and cv.drilldown
    tab.deleteLater()


# ── wafer map ────────────────────────────────────────────────
def test_die_positions_match_keys_in_db(db_state, bundle):
    st = db_state
    pick = st.data.filter(pl.col("wafer") == st.data["wafer"][0]).head(8)
    lot, waf = pick["lot"][0], pick["wafer"][0]
    dies = loader.die_positions(st, [(lot, waf)])
    assert not dies.is_empty()
    assert set(pick["key"]) <= set(dies["key"]), "고른 key가 die 좌표에 없다"
    # DB의 원본 좌표와 같다
    with duckdb.connect(str(bundle.db), read_only=True) as con:
        raw = con.execute(
            "SELECT DISTINCT chip_x_pos, chip_y_pos FROM et_data "
            "WHERE root_lot_id = ? AND CAST(wafer_id AS VARCHAR) = ?",
            [str(lot), str(waf)]).fetchall()
    assert set(dies.select("chip_x", "chip_y").unique().rows()) == set(raw)


def test_die_positions_long_db_uses_same_keys(tmp_path, appdata, qapp):
    db = tmp_path / "long.duckdb"
    rows = [("L1", 1, x, y, it, float(x * y))
            for x in (1, 2, 3) for y in (1, 2) for it in ("A", "B")]
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE et_data (root_lot_id VARCHAR, wafer_id INT, "
                    "chip_x_pos INT, chip_y_pos INT, item_id VARCHAR, "
                    "et_value DOUBLE)")
        con.executemany("INSERT INTO et_data VALUES (?,?,?,?,?,?)", rows)
    st = AppState()
    loader.load_state(st, str(db))
    try:
        dies = loader.die_positions(st, [("L1", st.data["wafer"][0])])
        assert set(dies["key"]) == set(st.data["key"])
        assert dies.height == 6
    finally:
        loader.close_store(st)


def test_wafer_cells_mark_selected_dies(db_state):
    from etreport.render import wafermap
    st = db_state
    lot, waf = st.data["lot"][0], st.data["wafer"][0]
    dies = loader.die_positions(st, [(lot, waf)])
    sel = set(dies["key"].head(3))
    cells = wafermap.wafer_cells(dies, sel)
    assert len(cells) == 1
    c = cells[0]
    n_sel_dies = dies.filter(pl.col("key").is_in(list(sel))).select(
        "chip_x", "chip_y").unique().height
    assert c["n_sel"] == n_sel_dies == int((c["grid"] == 2).sum())
    assert c["n_die"] == dies.select("chip_x", "chip_y").unique().height


def test_wafer_map_origin_is_top_left():
    from matplotlib.figure import Figure

    from etreport.render import wafermap
    dies = pl.DataFrame({"key": ["a", "b", "c"], "lot": ["L"] * 3,
                         "wafer": ["1"] * 3, "chip_x": [1, 3, 2],
                         "chip_y": [1, 1, 4]})
    cells = wafermap.wafer_cells(dies, {"b"})
    g = cells[0]["grid"]
    assert g.shape == (4, 3)               # y 1..4 × x 1..3
    assert g[0, 0] == 1 and g[0, 2] == 2 and g[3, 1] == 1
    fig = Figure()
    wafermap.render(fig, cells)
    ax = fig.axes[0]
    lo, hi = ax.get_ylim()
    assert lo > hi, "y축이 위로 커진다 — 좌상단이 (1, 1)이어야 한다"
    assert ax.get_xlim()[0] < ax.get_xlim()[1]


def test_wafer_map_window_on_db(db_state):
    from etreport.ui.widgets.drilldown import WaferMapWindow
    st = db_state
    keys = st.data["key"].head(5).to_list()
    win = WaferMapWindow(st, keys)
    assert win.cells and sum(c["n_sel"] for c in win.cells) >= 1
    assert len(win.figure.axes) == len(win.cells)
    win.close()


def test_wafer_map_without_coordinates_says_so(state):
    """in-memory 데모처럼 좌표가 없으면 빈 그림과 이유를 보인다(죽지 않는다)."""
    from etreport.ui.widgets.drilldown import WaferMapWindow
    win = WaferMapWindow(state, state.data["key"].head(3).to_list())
    assert win.cells == []
    win.close()


# ── 원본 데이터 · 복사 ───────────────────────────────────────
def test_raw_rows_have_die_coords_conditions_and_values(db_state):
    from etreport.ui.widgets.drilldown import raw_rows, to_tsv
    st = db_state
    keys = st.data["key"].head(6).to_list()
    item = st.aliases()[0]
    df = raw_rows(st, keys, [item])
    assert df.height == 6
    for col in ("lot", "wafer", "chip_x_pos", "chip_y_pos", "step", "temp", "site",
                "그룹", item):
        assert col in df.columns
    assert df["chip_x_pos"].null_count() == 0
    want = loader.frame(st, [item]).filter(pl.col("key").is_in(keys))[item]
    assert sorted(df[item].drop_nulls().to_list()) == sorted(
        want.drop_nulls().to_list())
    tsv = to_tsv(df).splitlines()
    assert tsv[0].split("\t") == df.columns and len(tsv) == 7


def test_raw_data_window_copies_all_rows(db_state, qapp):
    from PySide6.QtWidgets import QApplication

    from etreport.ui.widgets.drilldown import RawDataWindow
    st = db_state
    keys = st.data["key"].head(12).to_list()
    win = RawDataWindow(st, keys, st.explore)
    assert win.table.rowCount() == 12
    win.copy()
    assert QApplication.clipboard().text().count("\n") == 12
    win.ed_items.setText(", ".join(st.aliases()[:3]))
    win.refill()
    assert all(a in win.frame.columns for a in st.aliases()[:3])
    win.close()


# ── 그룹으로 지정 ────────────────────────────────────────────
def test_assign_group_keeps_unassigned_points_visible(state):
    from etreport.ui.widgets.drilldown import REST_NAME, assign_group
    state.groups = []
    state.data = state.data.with_columns(pl.lit("").alias("gid"))
    keys = state.data["key"].head(10).to_list()
    g = assign_group(state, keys, "Selected")
    assert state.groups[0] is g and g.name == "Selected"
    assert any(x.name == REST_NAME for x in state.groups)
    sel = state.data.filter(pl.col("key").is_in(keys))
    assert set(sel["gid"]) == {g.gid}
    assert (state.data["gid"] == "").sum() == 0, "그룹 없는 점이 그림에서 사라진다"


def test_assigned_group_survives_reload(db_state, bundle):
    from etreport.ui.widgets.drilldown import assign_group
    st = db_state
    keys = st.data["key"].head(5).to_list()
    g = assign_group(st, keys, "Sel")
    loader.load_state(st, str(bundle.db))          # [적용]으로 다시 읽기
    assert set(st.data.filter(pl.col("key").is_in(keys))["gid"]) == {g.gid}
    assert g.gid in {x.gid for x in st.groups}


def test_assign_from_sub_window_goes_to_original_state(state):
    from etreport.ui.widgets.drilldown import assign_group, sub_state
    keys = state.data["key"].head(8).to_list()
    sub = sub_state(state, keys)
    g = assign_group(sub, keys[:3], "")
    assert g.name.startswith("Selected")
    assert set(state.data.filter(pl.col("key").is_in(keys[:3]))["gid"]) == {g.gid}
    assert set(sub.data.filter(pl.col("key").is_in(keys[:3]))["gid"]) == {g.gid}


def test_menu_assign_group_emits_groups_changed(state):
    cv = _canvas(state)
    bus = StateBus()
    cv.bus = bus
    got = []
    bus.groups_changed.connect(lambda: got.append(1))
    keys = [k for _p, k in _pixels(cv)][:4]
    cv._assign_group(keys, name="Pick")
    assert got and state.groups[0].name == "Pick"
    acts = _actions(cv.build_menu(None))
    assert "원본 데이터 보기 · 복사…" in acts and "고른 점을 그룹으로 지정…" in acts


# ── wafer map 확장 ───────────────────────────────────────────
def test_wafer_cells_carry_die_mean_values():
    from etreport.render import wafermap
    dies = pl.DataFrame({"key": ["a", "b", "c"], "lot": ["L"] * 3,
                         "wafer": ["1"] * 3, "chip_x": [1, 1, 2],
                         "chip_y": [1, 1, 1]})
    vals = pl.DataFrame({"key": ["a", "b", "c"], "value": [1.0, 3.0, 5.0]})
    c = wafermap.wafer_cells(dies, {"c"}, vals)[0]
    assert c["vgrid"][0, 0] == 2.0 and c["vgrid"][0, 1] == 5.0


def test_stack_map_counts_selected_ratio():
    from etreport.render import wafermap
    dies = pl.DataFrame({"key": ["a", "b", "c", "d"], "lot": ["L"] * 4,
                         "wafer": ["1", "1", "2", "2"], "chip_x": [1, 2, 1, 2],
                         "chip_y": [1, 1, 1, 1]})
    cells = wafermap.wafer_cells(dies, {"a", "c", "d"})
    one = wafermap.stack_cells(cells)
    assert one["sgrid"][0, 0] == 1.0 and one["sgrid"][0, 1] == 0.5
    assert one["count"][0, 0] == 2


def test_wafer_map_window_modes(db_state):
    from etreport.render import wafermap
    from etreport.ui.widgets.drilldown import WaferMapWindow
    st = db_state
    keys = st.data["key"].head(30).to_list()
    item = st.aliases()[0]
    win = WaferMapWindow(st, keys, spec=st.explore)
    n = len(win.cells)
    win.ed_item.setText(item)
    win._item_changed()
    rule = st.rf.by_alias[item]
    assert win.bounds() == (rule.speclow, rule.spechigh), "기준은 리포메터 SPEC으로 채운다"
    for i, mode in enumerate(wafermap.COLOR_MODES[1:], start=1):
        win.cmb_color.setCurrentIndex(i)
        win.redraw()
        assert win.color_mode() == mode
        assert win.cells[0]["vgrid"] is not None
        assert len(win.figure.axes) == n + 1, f"{mode}: 공통 색 막대가 하나 붙는다"
    win.cmb_view.setCurrentIndex(1)
    win.redraw()
    assert len(win.figure.axes) == 2          # 합친 map 하나 + 색 막대
    win.cmb_color.setCurrentIndex(0)
    win.redraw()
    assert len(win.figure.axes) == 2          # 고른 die 비율 + 색 막대
    win.close()


def test_passfail_uses_one_sided_or_range_criteria():
    from etreport.render import wafermap
    v = np.array([[1.0, 5.0, np.nan, 9.0]])
    assert wafermap.classify_passfail(v, 2, None)[0, :2].tolist() == [1, 0]
    got = wafermap.classify_passfail(v, 2, 8)
    assert got[0, 0] == 1 and got[0, 1] == 0 and np.isnan(got[0, 2]) and got[0, 3] == 1


def test_levels_basis_all_vs_wafer():
    """wafer마다면 두 wafer가 각자 하·상을 갖고, 전체면 낮은 wafer가 통째로 '하'."""
    from matplotlib.figure import Figure

    from etreport.render import wafermap
    dies = pl.DataFrame({"key": list("abcd"), "lot": ["L"] * 4,
                         "wafer": ["1", "1", "2", "2"], "chip_x": [1, 2, 1, 2],
                         "chip_y": [1, 1, 1, 1]})
    vals = pl.DataFrame({"key": list("abcd"), "value": [1.0, 2.0, 10.0, 11.0]})
    cells = wafermap.wafer_cells(dies, set(), vals)
    e_all = wafermap.level_edges(np.concatenate([c["vgrid"].ravel() for c in cells]), 2)
    assert wafermap.classify_levels(cells[0]["vgrid"], e_all).tolist() == [[0, 0]]
    e_w = wafermap.level_edges(cells[0]["vgrid"].ravel(), 2)
    assert wafermap.classify_levels(cells[0]["vgrid"], e_w).tolist() == [[0, 1]]
    for basis in ("all", "wafer"):
        fig = Figure()
        wafermap.render(fig, cells, color="levels", levels=2, basis=basis, item="A")
        assert len(fig.axes) == 3


def test_stacked_passfail_is_fail_ratio():
    from etreport.render import wafermap
    dies = pl.DataFrame({"key": list("abcd"), "lot": ["L"] * 4,
                         "wafer": ["1", "1", "2", "2"], "chip_x": [1, 2, 1, 2],
                         "chip_y": [1, 1, 1, 1]})
    vals = pl.DataFrame({"key": list("abcd"), "value": [9.0, 1.0, 9.0, 9.0]})
    cells = wafermap.wafer_cells(dies, set(), vals)
    for c in cells:
        c["fgrid"] = wafermap.classify_passfail(c["vgrid"], None, 5)
    one = wafermap.stack_cells(cells)
    assert one["fgrid_ratio"].tolist() == [[1.0, 0.5]]


def test_coordinate_text_on_dies():
    from matplotlib.figure import Figure

    from etreport.render import wafermap
    dies = pl.DataFrame({"key": ["a", "b"], "lot": ["L"] * 2, "wafer": ["1"] * 2,
                         "chip_x": [1, 3], "chip_y": [2, 2]})
    fig = Figure()
    wafermap.render(fig, wafermap.wafer_cells(dies, {"a"}), show_coords=True)
    texts = {t.get_text() for t in fig.axes[0].texts}
    assert {"1,2", "3,2"} <= texts


# ── 점 위 툴팁 ───────────────────────────────────────────────
def test_hover_shows_die_xy_not_site(db_state, bundle):
    from etreport.ui.widgets.plot_canvas import PlotCanvas
    st = db_state
    cv = PlotCanvas(st)
    cv.spec = st.explore
    key = st.data["key"][0]
    text = cv.hover_text(key, 1.0, 2.0)
    assert "site" not in text
    dies = loader.die_positions(st, [(st.data["lot"][0], st.data["wafer"][0])])
    x, y = dies.filter(pl.col("key") == key).row(0, named=True)["chip_x"], \
        dies.filter(pl.col("key") == key).row(0, named=True)["chip_y"]
    assert f"x, y  {x}, {y}" in text
