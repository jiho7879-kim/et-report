"""2026-12-29 수정 세 가지 — 그룹 이름·템플릿 되쓰기·그룹 번호."""
from __future__ import annotations

import polars as pl
import pytest

from etreport.data.loader import merge_split_styles
from etreport.export.template_writer import save_to_template
from etreport.model.split import SplitMatrix
from etreport.model.state import AppState
from etreport.model.templates import build_report, load
from tests.factory import make_reformatter


# ── factor를 바꾸면 그룹 이름도 바뀐다 ─────────────────────────
@pytest.fixture
def st() -> AppState:
    s = AppState()
    s.split = SplitMatrix.from_dataframe(pl.DataFrame({
        "lot": ["L"] * 4, "wafer": ["1", "2", "3", "4"],
        "M1": ["A", "A", "Base", "Base"], "M5": ["Hi", "Base", "Hi", "Base"]}))
    s.factors = ["M1"]
    s.groups = merge_split_styles(s)
    return s


def by_name(s: AppState) -> dict:
    return {g.name: g for g in s.groups}


def test_changing_factor_renames_groups(st):
    by_name(st)["A (2)"].color = "#123456"
    st.factors = ["M5"]
    st.groups = merge_split_styles(st)
    assert set(by_name(st)) == {"Hi (2)", "Base (2)"}
    assert by_name(st)["Hi (2)"].color != "#123456"      # 다른 조건의 색은 안 물려받는다


def test_same_condition_keeps_user_name_and_style(st):
    g = by_name(st)["A (2)"]
    g.name, g.color = "신규 조건", "#123456"
    st.groups = merge_split_styles(st)
    assert by_name(st)["신규 조건"].color == "#123456"


def test_auto_name_recounts_wafers(st):
    st.split.wide = st.split.wide.vstack(pl.DataFrame(
        {"lot": ["L"], "wafer": ["5"], "M1": ["A"], "M5": ["Hi"]}))
    st.groups = merge_split_styles(st)
    assert "A (3)" in by_name(st)


def test_manual_assignment_follows_its_condition(st):
    """x0은 M1=A였다가 M5=Hi가 된다 — 옮겨 둔 wafer가 Hi로 넘어가면 안 된다."""
    key = ("L", "3", None, None, None)
    st.manual_groups[key] = by_name(st)["A (2)"].gid
    st.factors = ["M5"]
    st.groups = merge_split_styles(st)
    assert len({g.gid for g in st.groups}) == len(st.groups) == 3
    assert next(g for g in st.groups if g.gid == st.manual_groups[key]).name == "A (2)"
    # 되돌리면 원래 그룹 하나로 합쳐진다
    st.factors = ["M1"]
    st.groups = merge_split_styles(st)
    assert set(by_name(st)) == {"A (2)", "Base (2)"}
    assert st.manual_groups[key] == by_name(st)["A (2)"].gid


def test_only_one_ref_after_factor_change(st):
    st.manual_groups[("L", "1", None, None, None)] = by_name(st)["Base (2)"].gid
    st.factors = ["M5"]
    st.groups = merge_split_styles(st)
    assert sum(g.ref for g in st.groups) == 1


# ── [템플릿에 저장]이 화면에 없던 행을 지우지 않는다 ────────────
HEAD = "page,x,y,order,title1,title2,Report,Type,x_name,y_name"


def write(tmp_path, *rows):
    (tmp_path / "p.csv").write_text("\n".join([HEAD, *rows]), encoding="utf-8")
    (tmp_path / "t.csv").write_text("item_id,CAT1,Report\nIT0001,DC,R", encoding="utf-8")
    rf = make_reformatter(4, 0)
    return lambda: load(str(tmp_path / "p.csv"), str(tmp_path / "t.csv"), rf)


def test_save_keeps_rows_not_on_screen(tmp_path, appdata):
    rows = ["1,IT0001,NOPE,2,미등록,옛 제목,R,scatter,,",
            "1,IT0001,IT0002,1,정상,,R,scatter,,",
            "1,IT0001,IT0002,3,Report 없음,,,scatter,,",
            ",IT0001,IT0002,4,page 없음,,R,scatter,,",
            "1,IT0001,IT0002,1,다른 리포트,,R2,scatter,,"]
    reload = write(tmp_path, *rows)
    t = reload()
    spec = build_report(t, "R")
    spec.pages[0].title = "새 제목"
    spec.pages[0].slots[0].title = "고침"
    save_to_template(t, spec)
    save_to_template(t, spec)                       # 두 번 눌러도 늘지 않는다
    t2 = reload()
    assert sorted(t2.plot_rows["title1"]) == sorted(
        ["미등록", "고침", "Report 없음", "page 없음", "다른 리포트"])
    again = build_report(t2, "R")
    assert again.pages[0].title == "새 제목"
    assert [s.title for s in again.pages[0].slots if s] == ["고침"]


def test_save_still_drops_removed_plot(tmp_path, appdata):
    reload = write(tmp_path, "1,IT0001,IT0002,1,남김,,R,scatter,,",
                   "1,IT0001,IT0002,2,지움,,R,scatter,,")
    t = reload()
    spec = build_report(t, "R")
    spec.pages[0].slots[1] = None
    save_to_template(t, spec)
    assert reload().plot_rows["title1"].to_list() == ["남김"]


def test_save_keeps_unreadable_page_text(tmp_path, appdata):
    reload = write(tmp_path, "1,IT0001,IT0002,1,정상,,R,scatter,,",
                   "부록,IT0001,IT0002,1,글자,,R,scatter,,")
    t = reload()
    save_to_template(t, build_report(t, "R"))
    t2 = reload()
    assert "부록" in t2.plot_rows["page"].to_list()
    assert [s.title for s in build_report(t2, "R").pages[0].slots if s] == ["정상"]


# ── 그룹 번호 ───────────────────────────────────────────────
def test_group_added_after_delete_gets_its_own_gid(qapp, monkeypatch):
    from PySide6.QtWidgets import QInputDialog

    from etreport.ui.widgets.group_dialog import GroupDialog
    s = AppState()
    d = GroupDialog(s)

    def add(name):
        monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: (name, True))
        d._add_group()

    add("A")
    add("B")
    d.cmb_group.setCurrentIndex(0)
    d._del_group()
    add("C")
    assert [g.name for g in s.groups] == ["B", "C"]
    assert len({g.gid for g in s.groups}) == 2
