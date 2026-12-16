"""wafer map — 고른 측정점이 wafer의 어느 die인지 보인다(drill-down, 2026-12-16).

좌표는 DB의 `chip_x_pos`·`chip_y_pos` 그대로이고 **좌상단이 (1, 1)**, x는
오른쪽으로 y는 **아래로** 커진다(사내 좌표계). 그래서 y축을 뒤집어 그린다.

die 하나 = 칸 하나. 그 wafer에서 측정된 die는 회색, 고른 점이 하나라도 있는
die는 선택색으로 칠한다(한 die에 온도·step별 측정점이 여럿이어도 칸은 하나).
칸은 `pcolormesh` 한 번으로 그린다 — die 수천 개를 사각형 패치로 만들면 느리다.
renderer와 같은 이유로 pyplot을 쓰지 않는다(Figure를 받아서 그린다).
"""
from __future__ import annotations

import math

import numpy as np
import polars as pl
from matplotlib.colors import ListedColormap

#: 칸 색 — 측정 안 된 자리(투명) · 측정된 die · 고른 die
DIE_COLOR = "#D9DCE1"
SELECTED_COLOR = "#E6007E"     # 캔버스의 선택 고리(plot_canvas.SELECT_COLOR)와 같은 색
GRID_COLOR = "#FFFFFF"
COLUMNS = 4                    # 한 줄에 놓을 wafer 수


def wafer_cells(dies: pl.DataFrame, selected: set[str]) -> list[dict]:
    """`die_positions` 결과 → wafer마다 칸 정보.

    돌려주는 것: `[{lot, wafer, xs, ys, grid, n_die, n_sel}]` — `grid`는 행=y,
    열=x인 배열(0 = 없음, 1 = die, 2 = 고른 die), `xs`·`ys`는 칸 경계에 쓸
    좌표 범위(최소·최대). wafer 순서는 lot → wafer 이름(숫자 자연 정렬)이다.
    """
    if dies.is_empty():
        return []
    marked = dies.with_columns(
        pl.col("key").is_in(list(selected)).alias("sel"))
    per = (marked.group_by(["lot", "wafer", "chip_x", "chip_y"])
           .agg(pl.col("sel").any()))
    out = []
    for (lot, waf), g in sorted(per.group_by(["lot", "wafer"]),
                                key=lambda t: (str(t[0][0]), _natural(t[0][1]))):
        xs, ys = g["chip_x"].to_numpy(), g["chip_y"].to_numpy()
        x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
        grid = np.zeros((y1 - y0 + 1, x1 - x0 + 1), dtype=np.int8)
        sel = g["sel"].to_numpy()
        grid[ys - y0, xs - x0] = np.where(sel, 2, 1)
        out.append({"lot": lot, "wafer": waf, "xs": (x0, x1), "ys": (y0, y1),
                    "grid": grid, "n_die": len(xs), "n_sel": int(sel.sum())})
    return out


def render(fig, cells: list[dict], columns: int = COLUMNS) -> None:
    """`cells`(=`wafer_cells`)를 `fig`에 wafer마다 한 칸씩 그린다."""
    fig.clear()
    if not cells:
        fig.text(0.5, 0.5, "그릴 die가 없습니다", ha="center", va="center")
        return
    cols = max(1, min(columns, len(cells)))
    rows = math.ceil(len(cells) / cols)
    cmap = ListedColormap([DIE_COLOR, SELECTED_COLOR])
    for i, c in enumerate(cells):
        ax = fig.add_subplot(rows, cols, i + 1)
        (x0, x1), (y0, y1) = c["xs"], c["ys"]
        grid = np.ma.masked_equal(c["grid"], 0)
        xe = np.arange(x0 - 0.5, x1 + 1.0)
        ye = np.arange(y0 - 0.5, y1 + 1.0)
        ax.pcolormesh(xe, ye, grid - 1, cmap=cmap, vmin=0, vmax=1,
                      edgecolors=GRID_COLOR, linewidth=0.4)
        ax.set_xlim(x0 - 0.5, x1 + 0.5)
        ax.set_ylim(y1 + 0.5, y0 - 0.5)       # 위가 작은 y — 좌상단 (1, 1)
        ax.set_aspect("equal")
        ax.xaxis.tick_top()                   # 원점이 위에 있으니 x 눈금도 위에
        ax.tick_params(labelsize=7, length=2)
        ax.set_title(f"{c['lot']} · {c['wafer']}\n"
                     f"고른 die {c['n_sel']} / {c['n_die']}",
                     fontsize=9, pad=14)
        for side in ax.spines.values():
            side.set_visible(False)
    fig.tight_layout()


def _natural(s) -> list:
    import re
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]
