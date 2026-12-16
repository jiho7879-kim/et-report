"""회귀선 — 보이는 공간 맞춤 · 그룹별 켜고 끄기 · R²/식 표시 · 템플릿 `fit` 열.

로그 축이면 log10 공간에서 맞춰야 선이 그림 위에서 곧고 R²가 그림을 말한다.
"""
from __future__ import annotations

import math

import numpy as np
import polars as pl
import pytest

from etreport.model.specs import GroupStyle, PlotSpec, fit_text, parse_fit
from etreport.render import regression
from etreport.render.mpl_renderer import FIT_ALL_COLOR, FIT_GID, fit_color, render


class _RF:
    def __init__(self) -> None:
        self.by_alias: dict = {}


def _fit_artists(fig):
    ax = fig.axes[0]
    lines = [ln for ln in ax.lines if ln.get_gid() == FIT_GID]
    texts = [t.get_text().replace("R$^2$", "R²") for t in ax.texts
             if t.get_gid() == FIT_GID]
    return lines, texts


# ── 계산 ──────────────────────────────────────────────────────
def test_linear_fit_matches_numpy():
    rng = np.random.default_rng(0)
    x = rng.uniform(0, 10, 200)
    y = 2.5 * x - 1 + rng.normal(0, 0.5, 200)
    f = regression.fit_line(x, y)
    a, b = np.polyfit(x, y, 1)
    assert f.slope == pytest.approx(a) and f.intercept == pytest.approx(b)
    r = np.corrcoef(x, y)[0, 1]
    assert f.r2 == pytest.approx(r * r)


def test_log_log_fits_the_power_law_in_log_space():
    x = np.logspace(-3, 2, 40)
    y = 7.0 * x ** -1.3
    f = regression.fit_line(x, y, logx=True, logy=True)
    assert f.slope == pytest.approx(-1.3)
    assert f.intercept == pytest.approx(math.log10(7.0))
    assert f.r2 == pytest.approx(1.0)
    # 원래 공간에서 맞춘 직선은 이 데이터를 설명하지 못한다 — 다른 답이어야 한다
    assert regression.fit_line(x, y).r2 < 0.9
    # 돌려 그린 선은 점 위에 그대로 놓인다
    px, py = regression.line_points(f)
    assert np.allclose(py, 7.0 * px ** -1.3)
    assert px.min() == pytest.approx(x.min()) and px.max() == pytest.approx(x.max())


def test_semi_log_y():
    x = np.linspace(0, 1, 30)
    y = 10 ** (3 * x - 9)          # 누설처럼 y만 decade로 움직인다
    f = regression.fit_line(x, y, logy=True)
    assert f.slope == pytest.approx(3) and f.intercept == pytest.approx(-9)
    assert regression.equation(f).startswith("log(y) = 3·x - 9")


def test_bad_points_are_skipped_and_degenerate_returns_none():
    f = regression.fit_line([1, 2, None, 3, float("nan"), -1],
                            [10, 100, 5, 1000, 1, 1], logx=True, logy=True)
    a, b = np.polyfit(np.log10([1, 2, 3]), [1, 2, 3], 1)
    assert f.n == 3 and f.slope == pytest.approx(a) \
        and f.intercept == pytest.approx(b)
    assert regression.fit_line([1], [2]) is None
    assert regression.fit_line([2, 2, 2], [1, 2, 3]) is None   # x가 전부 같다
    flat = regression.fit_line([1, 2, 3], [5, 5, 5])
    assert flat.slope == 0 and flat.r2 is None
    assert regression.r2_text(flat) == "R² = —"


def test_label_text():
    f = regression.fit_line([1, 2, 3], [2, 4, 6])
    assert regression.label(f, False, False) == ""
    assert regression.label(f, True, False) == "R² = 1.000"
    assert regression.label(f, True, True, "A") == "A: y = 2·x + 0   R² = 1.000"
    tiny = regression.fit_line([0, 1], [0, 2e-12])
    assert "e-12" in regression.equation(tiny)


# ── 렌더러 ────────────────────────────────────────────────────
def _data():
    x = np.linspace(1, 10, 20)
    return {
        "a": pl.DataFrame({"key": [f"a{i}" for i in range(20)], "lot": "L1",
                           "wafer": [str(i % 4) for i in range(20)],
                           "X": x, "Y": 2 * x}),
        "b": pl.DataFrame({"key": [f"b{i}" for i in range(20)], "lot": "L1",
                           "wafer": [str(i % 4) for i in range(20)],
                           "X": x, "Y": 10 ** (0.2 * x)}),
    }


def _styles():
    return [GroupStyle("a", "A", color="#E69F00"),
            GroupStyle("b", "B", color="#56B4E9")]


def test_off_by_default_draws_nothing():
    fig = render(PlotSpec(x="X", y="Y"), _data(), _styles(), _RF(), [], (5, 4))
    assert _fit_artists(fig) == ([], [])


def test_one_line_per_group_and_labels():
    spec = PlotSpec(x="X", y="Y", fit=True, fit_r2=True, fit_eq=True)
    fig = render(spec, _data(), _styles(), _RF(), [], (5, 4))
    lines, texts = _fit_artists(fig)
    assert [ln.get_color() for ln in lines] == [fit_color("#E69F00"),
                                                fit_color("#56B4E9")]
    assert texts[0].startswith("A: y = 2·x") and "R² = 1.000" in texts[0]
    # 회귀선은 범례에 들어가지 않는다
    labels = fig.axes[0].get_legend_handles_labels()[1]
    assert labels == ["A", "B"]


def test_group_toggle_and_hidden_group():
    st = _styles()
    st[1].fit = False
    spec = PlotSpec(x="X", y="Y", fit=True, fit_r2=True)
    lines, texts = _fit_artists(render(spec, _data(), st, _RF(), [], (5, 4)))
    assert len(lines) == 1 and texts == ["R² = 1.000"]   # 이름은 하나뿐이면 생략
    st[1].fit, st[0].visible = True, False
    lines, _ = _fit_artists(render(spec, _data(), st, _RF(), [], (5, 4)))
    assert [ln.get_color() for ln in lines] == [fit_color("#56B4E9")]


def test_log_axis_line_is_straight_on_screen():
    """y가 로그면 선이 log 공간에서 직선이고 그 그룹의 R²가 1이다."""
    spec = PlotSpec(x="X", y="Y", logy_mode="log", fit=True, fit_r2=True)
    st = _styles()
    st[0].fit = False
    fig = render(spec, _data(), st, _RF(), [], (5, 4))
    lines, texts = _fit_artists(fig)
    assert fig.axes[0].get_yscale() == "log"
    xs, ys = lines[0].get_xdata(), lines[0].get_ydata()
    assert np.allclose(np.diff(np.log10(ys)) / np.diff(xs), 0.2)
    assert texts == ["R² = 1.000"]


def test_aggregate_mode_fits_wafer_points():
    spec = PlotSpec(x="X", y="Y", mode="avg", fit=True, fit_eq=True)
    st = _styles()[:1]
    lines, texts = _fit_artists(render(spec, {"a": _data()["a"]}, st, _RF(),
                                       [], (5, 4)))
    assert len(lines) == 1 and texts[0].startswith("y = 2·x")


def test_only_scatter_gets_lines():
    spec = PlotSpec(x="lot", y="Y", type="box", fit=True, fit_r2=True)
    fig = render(spec, _data(), _styles(), _RF(), [], (5, 4))
    assert _fit_artists(fig) == ([], [])


# ── 템플릿 `fit` 열 ───────────────────────────────────────────
@pytest.mark.parametrize("text,want", [
    ("", (False, False, False)), (None, (False, False, False)),
    ("off", (False, False, False)), ("line", (True, False, False)),
    ("Y", (True, False, False)), ("R2", (True, True, False)),
    ("line, r2, eq", (True, True, True)), ("EQ", (True, False, True)),
    (1.0, (True, False, False)), (0.0, (False, False, False)),
    (True, (True, False, False)), (False, (False, False, False)),
])
def test_parse_fit(text, want):
    assert parse_fit(text) == want


def test_fit_text_round_trip():
    for fit, r2, eq in [(False, False, False), (True, False, False),
                        (True, True, False), (True, True, True)]:
        s = PlotSpec(fit=fit, fit_r2=r2, fit_eq=eq)
        assert parse_fit(fit_text(s)) == (fit, r2, eq)


def test_template_reads_and_writes_fit_column():
    from etreport.demo_data import plot_frame, reformatter, table_frame
    from etreport.export.template_writer import merged_frame
    from etreport.model.templates import build_report, from_frames

    rf = reformatter()
    plot = plot_frame().rename({"fit": "FIT"})      # 대문자로 적어도 읽는다
    t = from_frames(plot, table_frame(), rf)
    spec = build_report(t, "M2_ET")
    s1, s2 = spec.pages[0].slots[0], spec.pages[0].slots[2]
    assert (s1.fit, s1.fit_r2, s1.fit_eq) == (True, True, True)
    assert not s2.fit
    # 예전 템플릿(열 없음)에 저장해도 켠 슬롯이 있으면 열이 붙는다
    old = t.plot_rows.drop("fit")
    out = merged_frame(old, spec)
    assert "fit" in out.columns
    assert "line,r2,eq" in out["fit"].to_list()
    # 아무 슬롯도 안 켰으면 예전 열 구성 그대로
    for p in spec.pages:
        for s in p.slots:
            if s is not None:
                s.fit = False
    assert merged_frame(old, spec).columns == [c for c in old.columns
                                               if c != "_row"]


# ── 화면 ──────────────────────────────────────────────────────
def test_explore_fit_card_drives_the_spec(qapp):
    from etreport.model.state import AppState, StateBus
    from etreport.ui.tabs.explore import ExploreTab

    tab = ExploreTab(AppState(), StateBus())
    tab.chk_fit.setChecked(True)
    tab.chk_r2.setChecked(True)
    ex = tab.state.explore
    assert (ex.fit, ex.fit_r2, ex.fit_eq) == (True, True, False)
    assert tab.chk_eq.isEnabled()
    tab.chk_fit.setChecked(False)
    assert not tab.chk_r2.isEnabled()          # 선이 꺼지면 R²·식도 잠근다
    ex.type = "box"
    tab._sync_hint()
    assert not tab.chk_fit.isEnabled()         # 산점도 전용
    tab.deleteLater()


def test_group_section_fit_toggle(qapp):
    from etreport.model.state import AppState, StateBus
    from etreport.ui.widgets.group_section import GroupSection

    st = AppState()
    st.groups = _styles()
    sec = GroupSection(st, StateBus())
    sec.select(1)
    assert sec.chk_fit.isChecked()
    sec.chk_fit.setChecked(False)
    assert st.groups[1].fit is False and st.groups[0].fit is True
    sec.select(0)
    assert sec.chk_fit.isChecked()
    sec.deleteLater()


def test_demo_report_slot_draws_fit_and_inspector_follows(qapp, appdata,
                                                          no_modal_dialogs):
    """데모 리포트 page1의 두 슬롯은 템플릿 `fit` 열로 회귀선이 켜져 있다 —
    미리보기 캔버스에 선과 R²·식이 그려지고, 슬롯 인스펙터가 그 값을 보인다."""
    from etreport import demo
    from etreport.config.catalog import Catalog
    from etreport.config.settings import Settings
    from etreport.model.state import AppState
    from etreport.ui.mainwindow import MainWindow

    state = AppState()
    demo.load_demo(state)
    w = MainWindow(Settings.defaults(), Catalog(), state)
    try:
        tab = w.anal_ws.tab_report
        tab.rebuild()
        page = state.report.pages[tab.page_idx]
        s0 = page.slots[0]
        assert (s0.fit, s0.fit_r2, s0.fit_eq) == (True, True, True)
        canvas = tab._canvases[0]
        lines, texts = _fit_artists(canvas.figure)
        assert lines and texts and "R² =" in texts[0]
        # y가 자동 로그축인 슬롯 — 식이 log 공간으로 적힌다
        lines2, texts2 = _fit_artists(tab._canvases[1].figure)
        assert lines2 and texts2[0].split(": ")[-1].startswith("log(y)")
        tab._select(0)
        assert tab.chk_fit.isChecked() and tab.chk_eq.isChecked()
        tab.chk_eq.setChecked(False)
        assert s0.fit_eq is False
        tab._select(2)
        assert not tab.chk_fit.isChecked()
    finally:
        w.close()


# ── 후속 요청(2026-12-16): 전체 하나 · 전 슬롯 적용 · 시인성 ────────
def test_fit_color_is_a_darker_shade_of_the_group_colour():
    import colorsys

    from matplotlib.colors import to_rgb
    h0, l0, _ = colorsys.rgb_to_hls(*to_rgb("#E69F00"))
    h1, l1, _ = colorsys.rgb_to_hls(*to_rgb(fit_color("#E69F00")))
    assert h1 == pytest.approx(h0, abs=0.01) and l1 < l0 * 0.7


def test_fit_line_has_white_halo():
    spec = PlotSpec(x="X", y="Y", fit=True)
    lines, _ = _fit_artists(render(spec, _data(), _styles(), _RF(), [], (5, 4)))
    eff = lines[0].get_path_effects()
    assert eff and eff[0]._gc.get("foreground") == "white"


def test_scope_all_draws_one_line_over_every_visible_group():
    st = _styles()
    st[0].fit = st[1].fit = False          # 범례 체크와 상관없다
    spec = PlotSpec(x="X", y="Y", fit=True, fit_r2=True, fit_scope="all")
    fig = render(spec, _data(), st, _RF(), [], (5, 4))
    lines, texts = _fit_artists(fig)
    assert len(lines) == 1 and lines[0].get_color() == fit_color(FIT_ALL_COLOR)
    d = _data()
    want = regression.fit_line(np.r_[d["a"]["X"], d["b"]["X"]],
                               np.r_[d["a"]["Y"], d["b"]["Y"]])
    assert texts == [regression.r2_text(want)]
    st[1].visible = False                  # 숨긴 그룹은 빠진다
    _l, texts = _fit_artists(render(spec, _data(), st, _RF(), [], (5, 4)))
    assert texts == ["R² = 1.000"]


def test_scope_round_trip_in_template_text():
    from etreport.model.specs import parse_fit_scope
    s = PlotSpec(fit=True, fit_r2=True, fit_scope="all")
    assert fit_text(s) == "line,all,r2"
    assert parse_fit_scope(fit_text(s)) == "all"
    assert parse_fit(fit_text(s)) == (True, True, False)
    assert parse_fit_scope("line,r2") == "group"
    assert parse_fit_scope(None) == "group"


def test_report_fit_to_all_copies_settings(qapp, appdata, no_modal_dialogs):
    from etreport import demo
    from etreport.config.catalog import Catalog
    from etreport.config.settings import Settings
    from etreport.model.state import AppState
    from etreport.ui.mainwindow import MainWindow

    state = AppState()
    demo.load_demo(state)
    w = MainWindow(Settings.defaults(), Catalog(), state)
    try:
        tab = w.anal_ws.tab_report
        tab.rebuild()
        tab._select(0)
        tab.cmb_fit_scope.setCurrentIndex(1)
        tab._slot_edited()
        assert state.report.pages[0].slots[0].fit_scope == "all"
        n = tab._fit_to_all()
        scatters = [s for p in state.report.pages for s in p.slots
                    if s is not None and s.type == "scatter"]
        assert n == len(scatters) > 2
        assert all((s.fit, s.fit_r2, s.fit_eq, s.fit_scope)
                   == (True, True, True, "all") for s in scatters)
        others = [s for p in state.report.pages for s in p.slots
                  if s is not None and s.type != "scatter"]
        assert not any(s.fit for s in others)
    finally:
        w.close()

