"""wafer map — 고른 측정점이 wafer의 어느 die인지 보인다(drill-down, 2026-12-16).

좌표는 DB의 `chip_x_pos`·`chip_y_pos` 그대로이고 **좌상단이 (1, 1)**, x는
오른쪽으로 y는 **아래로** 커진다(사내 좌표계). 그래서 y축을 뒤집어 그린다.

칠하기(2026-12-16 사용자 요청 — 좌표 확인과 구배 확인이 둘 다 필요):
- **좌표 · 고른 die**: 측정된 die는 회색, 고른 die는 선택색. 칸에 `x,y` 글자도 적을 수 있다.
- **pass/fail**: item 값이 하한·상한(한쪽만 적어도 된다) 밖이면 fail.
- **단계(2·3)**: 분위수로 하·(중)·상 — 높낮이 구배를 본다.
- **연속**: viridis 색. 양 끝 2 %는 잘라 이상점 하나가 색을 다 먹지 않게 한다.
die 값 = 그 die 측정점들의 평균(온도·step별 측정점이 여럿일 수 있다). 값 모드에서
고른 die는 선택색 테두리. **기준 범위**: 단계 경계·연속 색 범위를 표시한 wafer
전체로(같은 색 = 같은 값) 또는 wafer마다(wafer 안 상대 높낮이) 정한다. 로그 item은
log10 공간. **합친 map(stack)**은 같은 좌표끼리 겹친다 — 고른 die면 그 wafer 비율,
pass/fail이면 fail인 wafer 비율, 값이면 wafer 평균의 평균.

칸은 `pcolormesh` 한 번으로 그린다 — die 수천 개를 사각형 패치로 만들면 느리다.
renderer와 같은 이유로 pyplot을 쓰지 않는다(Figure를 받아서 그린다).
"""
from __future__ import annotations

import math
import re

import numpy as np
import polars as pl
from matplotlib.colors import ListedColormap, LogNorm, Normalize

from etreport import fonts

# 한글 제목·색 막대 이름이 □로 깨지지 않게(렌더러와 같은 설정)
fonts.setup_matplotlib()

#: 칸 색 — 측정된 die · 고른 die
DIE_COLOR = "#D9DCE1"
SELECTED_COLOR = "#E6007E"     # 캔버스의 선택 고리(plot_canvas.SELECT_COLOR)와 같은 색
GRID_COLOR = "#FFFFFF"
VALUE_CMAP = "viridis"         # 색약 안전·명도 단조
STACK_CMAP = "magma_r"         # 비율 0 = 밝게, 1 = 진하게
COLUMNS = 4                    # 한 줄에 놓을 wafer 수
CLIP_PCT = 2.0                 # 값 색 범위 — 양 끝에서 자를 %


def wafer_cells(dies: pl.DataFrame, selected: set[str],
                values: pl.DataFrame | None = None) -> list[dict]:
    """`die_positions` 결과 → wafer마다 칸 정보.

    돌려주는 것: `[{lot, wafer, xs, ys, grid, vgrid, n_die, n_sel}]` — `grid`는
    행=y, 열=x인 배열(0 = 없음, 1 = die, 2 = 고른 die), `vgrid`는 같은 모양의
    값(없으면 NaN, `values`를 안 주면 None). `values`는 `key, value` 프레임이다.
    wafer 순서는 lot → wafer 이름(숫자 자연 정렬)이다.
    """
    if dies.is_empty():
        return []
    marked = dies.with_columns(pl.col("key").is_in(list(selected)).alias("sel"))
    aggs = [pl.col("sel").any()]
    if values is not None:
        marked = marked.join(
            values.select("key", pl.col("value").cast(pl.Float64)),
            on="key", how="left")
        aggs.append(pl.col("value").mean())
    per = marked.group_by(["lot", "wafer", "chip_x", "chip_y"]).agg(aggs)
    out = []
    for (lot, waf), g in sorted(per.group_by(["lot", "wafer"]),
                                key=lambda t: (str(t[0][0]), _natural(t[0][1]))):
        xs, ys = g["chip_x"].to_numpy(), g["chip_y"].to_numpy()
        x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
        grid = np.zeros((y1 - y0 + 1, x1 - x0 + 1), dtype=np.int8)
        sel = g["sel"].to_numpy()
        grid[ys - y0, xs - x0] = np.where(sel, 2, 1)
        vgrid = None
        if values is not None:
            vgrid = np.full(grid.shape, np.nan)
            vgrid[ys - y0, xs - x0] = g["value"].fill_null(np.nan).to_numpy()
        out.append({"lot": lot, "wafer": waf, "xs": (x0, x1), "ys": (y0, y1),
                    "grid": grid, "vgrid": vgrid,
                    "n_die": len(xs), "n_sel": int(sel.sum())})
    return out


def stack_cells(cells: list[dict]) -> dict | None:
    """wafer 칸들을 같은 좌표끼리 겹친 한 칸.

    `sgrid` = 그 좌표가 고른 die였던 wafer 비율(그 좌표가 측정된 wafer 기준),
    `vgrid` = wafer 값의 평균(NaN 무시), `count` = 그 좌표가 측정된 wafer 수.
    """
    if not cells:
        return None
    x0 = min(c["xs"][0] for c in cells)
    x1 = max(c["xs"][1] for c in cells)
    y0 = min(c["ys"][0] for c in cells)
    y1 = max(c["ys"][1] for c in cells)
    shape = (y1 - y0 + 1, x1 - x0 + 1)
    count, hits = np.zeros(shape), np.zeros(shape)
    vsum, vn = np.zeros(shape), np.zeros(shape)
    has_v = cells[0]["vgrid"] is not None
    has_f = "fgrid" in cells[0]
    fsum, fn = np.zeros(shape), np.zeros(shape)
    for c in cells:
        oy, ox = c["ys"][0] - y0, c["xs"][0] - x0
        h, w = c["grid"].shape
        win = (slice(oy, oy + h), slice(ox, ox + w))
        count[win] += c["grid"] > 0
        hits[win] += c["grid"] == 2
        if has_v:
            v = c["vgrid"]
            ok = ~np.isnan(v)
            vsum[win] += np.where(ok, v, 0.0)
            vn[win] += ok
        if has_f:
            f = c["fgrid"]
            okf = ~np.isnan(f)
            fsum[win] += np.where(okf, f, 0.0)
            fn[win] += okf
    with np.errstate(invalid="ignore", divide="ignore"):
        sgrid = np.where(count > 0, hits / np.maximum(count, 1), np.nan)
        vgrid = (np.where(vn > 0, vsum / np.maximum(vn, 1), np.nan)
                 if has_v else None)
        fratio = np.where(fn > 0, fsum / np.maximum(fn, 1), np.nan) if has_f else None
    grid = np.where(count > 0, np.where(hits > 0, 2, 1), 0).astype(np.int8)
    return {"fgrid_ratio": fratio, "lot": "", "wafer": f"wafer {len(cells)}장 합침",
            "xs": (x0, x1), "ys": (y0, y1),
            "grid": grid, "vgrid": vgrid, "sgrid": sgrid, "count": count,
            "n_die": int((count > 0).sum()), "n_sel": int((hits > 0).sum())}


def value_norm(cells: list[dict], log: bool = False):
    """모든 칸에 공통인 색 범위 — 양 끝 `CLIP_PCT`%를 자른다. 값이 없으면 None."""
    parts = [c["vgrid"][~np.isnan(c["vgrid"])].ravel()
             for c in cells if c.get("vgrid") is not None]
    vals = np.concatenate(parts) if parts else np.array([])
    if log:
        vals = vals[vals > 0]
    if vals.size == 0:
        return None
    lo, hi = np.percentile(vals, [CLIP_PCT, 100 - CLIP_PCT])
    if lo == hi:
        lo, hi = vals.min(), vals.max()
    if lo == hi:
        lo, hi = (lo * 0.9, lo * 1.1) if lo else (-1.0, 1.0)
        lo, hi = min(lo, hi), max(lo, hi)
    if log:
        return LogNorm(vmin=lo, vmax=hi, clip=True)
    return Normalize(vmin=lo, vmax=hi, clip=True)


#: 칠하기 종류 — 화면 콤보와 같은 순서
COLOR_MODES = ("select", "passfail", "levels", "continuous")
#: pass/fail 색(Okabe-Ito 초록·주홍) — 규격 빨강과 다른 톤
PASS_COLOR = "#009E73"
FAIL_COLOR = "#D55E00"
#: 단계 색 — 낮음(파랑) · 가운데(회색) · 높음(주홍). 2단계는 양 끝만 쓴다
LEVEL_COLORS = {2: ["#0072B2", "#D55E00"], 3: ["#0072B2", "#C9CED6", "#D55E00"]}
LEVEL_NAMES = {2: ["하", "상"], 3: ["하", "중", "상"]}
#: 칸에 좌표 글자를 적는 die 수 상한(한 wafer) — 넘으면 글자가 겹쳐 못 읽는다
COORD_TEXT_MAX = 600


def classify_passfail(v: np.ndarray, lo: float | None, hi: float | None) -> np.ndarray:
    """0 = pass, 1 = fail, NaN = 값 없음. 한쪽 기준만 있어도 된다(구간 = 둘 다)."""
    out = np.where(np.isnan(v), np.nan, 0.0)
    with np.errstate(invalid="ignore"):
        if lo is not None:
            out = np.where(~np.isnan(v) & (v < lo), 1.0, out)
        if hi is not None:
            out = np.where(~np.isnan(v) & (v > hi), 1.0, out)
    return out


def level_edges(vals: np.ndarray, n: int, log: bool = False) -> list[float]:
    """n단계로 나눌 경계 — 분위수(2단계 = 중앙값, 3단계 = 33·67 %). 값이 모자라면 []."""
    vals = vals[~np.isnan(vals)]
    if log:
        vals = vals[vals > 0]
    if vals.size < n:
        return []
    qs = np.linspace(0, 100, n + 1)[1:-1]
    return [float(e) for e in np.percentile(vals, qs)]


def classify_levels(v: np.ndarray, edges: list[float]) -> np.ndarray:
    """경계로 단계 번호(0…) — NaN은 그대로."""
    if not edges:
        return np.full(v.shape, np.nan)
    out = np.digitize(np.nan_to_num(v, nan=0.0), edges, right=True).astype(float)
    return np.where(np.isnan(v), np.nan, out)


def _fit01(v: np.ndarray, log: bool) -> tuple[np.ndarray, tuple[float, float]] | None:
    """wafer 안에서 0~1로 — 양 끝 `CLIP_PCT`% 자름(로그면 log10 공간)."""
    w = np.log10(np.where(v > 0, v, np.nan)) if log else v
    ok = w[~np.isnan(w)]
    if ok.size == 0:
        return None
    lo, hi = np.percentile(ok, [CLIP_PCT, 100 - CLIP_PCT])
    if hi <= lo:
        lo, hi = float(ok.min()), float(ok.max())
    span = (hi - lo) or 1.0
    back = (10 ** lo, 10 ** hi) if log else (lo, hi)
    return np.clip((w - lo) / span, 0, 1), back


def render(fig, cells: list[dict], color: str = "select", stacked: bool = False,
           item: str = "", log: bool = False, columns: int = COLUMNS,
           lo: float | None = None, hi: float | None = None, levels: int = 3,
           basis: str = "all", show_coords: bool = False) -> None:
    """칸들을 `fig`에 그린다.

    `color`: `select`(좌표·고른 die) | `passfail`(lo·hi 기준) | `levels`(분위수
    `levels`단계) | `continuous`(연속 색). `basis`: `all`이면 단계 경계·색 범위를
    **표시한 wafer 전체**로, `wafer`면 **wafer마다** 따로 정한다(pass/fail은 기준이
    고정이라 상관없다). 값 모드에서 고른 die는 선택색 테두리로 덧그린다.
    """
    fig.clear()
    value_mode = color in ("passfail", "levels", "continuous")
    if value_mode and cells and cells[0].get("vgrid") is None:
        value_mode, color = False, "select"
    if stacked:
        if color == "passfail":
            # wafer마다 판정한 뒤 겹친다 — 칸 값 = 그 좌표가 fail인 wafer 비율
            for c in cells:
                c["fgrid"] = classify_passfail(c["vgrid"], lo, hi)
        one = stack_cells(cells)
        cells = [one] if one is not None else []
    if not cells:
        fig.text(0.5, 0.5, "그릴 die가 없습니다", ha="center", va="center")
        return
    if value_mode and not any(np.isfinite(c["vgrid"]).any() for c in cells):
        fig.text(0.5, 0.5, f"{item} 값이 없습니다", ha="center", va="center")
        return
    if color == "passfail" and lo is None and hi is None:
        fig.text(0.5, 0.5, "pass/fail 기준(하한·상한)을 하나 이상 적으세요",
                 ha="center", va="center")
        return

    per_wafer = basis == "wafer" and not stacked
    all_vals = (np.concatenate([c["vgrid"].ravel() for c in cells])
                if value_mode else np.array([]))
    edges_all = (level_edges(all_vals, levels, log)
                 if color == "levels" and not per_wafer else [])
    norm_all = (value_norm(cells, log) if color == "continuous" and not per_wafer
                else None)

    cols = max(1, min(columns, len(cells)))
    rows = math.ceil(len(cells) / cols)
    mesh, axes, bar_kind = None, [], None
    for i, c in enumerate(cells):
        ax = fig.add_subplot(rows, cols, i + 1)
        axes.append(ax)
        (x0, x1), (y0, y1) = c["xs"], c["ys"]
        xe = np.arange(x0 - 0.5, x1 + 1.0)
        ye = np.arange(y0 - 0.5, y1 + 1.0)
        mesh_kw = {"edgecolors": GRID_COLOR, "linewidth": 0.4}
        note = ""
        if color == "select" and stacked:
            mesh = ax.pcolormesh(xe, ye, np.ma.masked_invalid(c["sgrid"]),
                                 cmap=STACK_CMAP, vmin=0, vmax=1, **mesh_kw)
            bar_kind = "ratio"
        elif color == "select":
            cmap = ListedColormap([DIE_COLOR, SELECTED_COLOR])
            ax.pcolormesh(xe, ye, np.ma.masked_equal(c["grid"], 0) - 1, cmap=cmap,
                          vmin=0, vmax=1, **mesh_kw)
        elif color == "passfail" and stacked:
            mesh = ax.pcolormesh(xe, ye, np.ma.masked_invalid(c["fgrid_ratio"]),
                                 cmap=STACK_CMAP, vmin=0, vmax=1, **mesh_kw)
            bar_kind = "fail_ratio"
        elif color == "passfail":
            cls = classify_passfail(c["vgrid"], lo, hi)
            _die_background(ax, c, xe, ye)
            mesh = ax.pcolormesh(xe, ye, np.ma.masked_invalid(cls),
                                 cmap=ListedColormap([PASS_COLOR, FAIL_COLOR]),
                                 vmin=-0.5, vmax=1.5, **mesh_kw)
            n_fail = int(np.nansum(cls))
            n_val = int(np.isfinite(cls).sum())
            note = f"fail {n_fail} / {n_val}"
            bar_kind = "passfail"
        elif color == "levels":
            edges = (level_edges(c["vgrid"].ravel(), levels, log) if per_wafer
                     else edges_all)
            cls = classify_levels(c["vgrid"], edges)
            _die_background(ax, c, xe, ye)
            mesh = ax.pcolormesh(xe, ye, np.ma.masked_invalid(cls),
                                 cmap=ListedColormap(LEVEL_COLORS[levels]),
                                 vmin=-0.5, vmax=levels - 0.5, **mesh_kw)
            if per_wafer and edges:
                note = "경계 " + " · ".join(_fmt(e) for e in edges)
            bar_kind = "levels"
        else:                                       # continuous
            _die_background(ax, c, xe, ye)
            if per_wafer:
                fit = _fit01(c["vgrid"], log)
                if fit is not None:
                    v01, (a, b) = fit
                    mesh = ax.pcolormesh(xe, ye, np.ma.masked_invalid(v01),
                                         cmap=VALUE_CMAP, vmin=0, vmax=1, **mesh_kw)
                    note = f"범위 {_fmt(a)} ~ {_fmt(b)}"
                bar_kind = "wafer01"
            elif norm_all is not None:
                mesh = ax.pcolormesh(xe, ye, np.ma.masked_invalid(c["vgrid"]),
                                     cmap=VALUE_CMAP, norm=norm_all, **mesh_kw)
                bar_kind = "value"
        if value_mode:
            _outline_selected(ax, c["grid"], x0, y0)
        if show_coords:
            _coord_text(ax, c["grid"], x0, y0)
        ax.set_xlim(x0 - 0.5, x1 + 0.5)
        ax.set_ylim(y1 + 0.5, y0 - 0.5)       # 위가 작은 y — 좌상단 (1, 1)
        ax.set_aspect("equal")
        ax.xaxis.tick_top()                   # 원점이 위에 있으니 x 눈금도 위에
        ax.tick_params(labelsize=7, length=2)
        head = f"{c['lot']} · {c['wafer']}" if c["lot"] else c["wafer"]
        sub = f"고른 die {c['n_sel']} / {c['n_die']}"
        ax.set_title(f"{head}\n{sub}" + (f"\n{note}" if note else ""),
                     fontsize=8.5, pad=14)
        for side in ax.spines.values():
            side.set_visible(False)
    has_bar = mesh is not None and bar_kind is not None
    cax = None
    if has_bar and rows > 1:
        # wafer가 여러 줄이면 창에서 세로로 스크롤한다 — 색 막대는 맨 위에
        # 가로로 따로 자리를 비워 둬야 열자마자 보이고 제목과 겹치지 않는다.
        hpx = fig.get_figheight() * fig.dpi
        band = min(0.3, 78 / hpx)
        fig.tight_layout(rect=(0, 0, 1, 1 - band))
        cax = fig.add_axes((0.3, 1 - band + 30 / hpx, 0.4, 12 / hpx))
    else:
        fig.tight_layout()
    if has_bar:
        _colorbar(fig, mesh, axes, bar_kind, item=item, lo=lo, hi=hi,
                  levels=levels, edges=edges_all, cax=cax)


def _die_background(ax, c: dict, xe, ye) -> None:
    """값이 없는 die도 자리는 보이게 — 회색 바탕을 먼저 깐다."""
    ax.pcolormesh(xe, ye, np.ma.masked_equal(c["grid"], 0) * 0,
                  cmap=ListedColormap([DIE_COLOR]), vmin=0, vmax=1,
                  edgecolors=GRID_COLOR, linewidth=0.4)


def _colorbar(fig, mesh, axes, kind: str, *, item: str, lo, hi, levels: int,
              edges: list[float], cax=None) -> None:
    if cax is not None:                    # 여러 줄 — 맨 위 가로 막대
        bar = fig.colorbar(mesh, cax=cax, orientation="horizontal")
        cax.xaxis.set_label_position("top")
    else:
        bar = fig.colorbar(mesh, ax=axes, shrink=0.85, pad=0.02)
    bar.ax.tick_params(labelsize=7)
    if kind == "passfail":
        bar.set_ticks([0, 1])
        crit = " ~ ".join(["" if lo is None else _fmt(lo), "" if hi is None else _fmt(hi)])
        bar.set_ticklabels(["pass", "fail"])
        bar.set_label(f"{item}  기준 [{crit}]", fontsize=8)
    elif kind == "levels":
        bar.set_ticks(list(range(levels)))
        names = LEVEL_NAMES[levels]
        if edges:                      # 전체 기준이면 경계 값까지 적는다
            bounds = [None, *edges, None]
            labels = []
            for i, nm in enumerate(names):
                a, b = bounds[i], bounds[i + 1]
                rng = (f"≤ {_fmt(b)}" if a is None else
                       f"> {_fmt(a)}" if b is None else f"{_fmt(a)}~{_fmt(b)}")
                labels.append(f"{nm}  {rng}")
        else:
            labels = names
        bar.set_ticklabels(labels)
        bar.set_label(f"{item} {levels}단계"
                      + ("" if edges else " (wafer마다 분위수)"), fontsize=8)
    elif kind == "wafer01":
        bar.set_ticks([0, 1])
        bar.set_ticklabels(["wafer 안 낮음", "높음"])
        bar.set_label(f"{item} (wafer마다 색 범위)", fontsize=8)
    elif kind == "value":
        bar.set_label(f"{item} (die 평균)", fontsize=8)
    elif kind == "fail_ratio":
        bar.set_label("fail인 wafer 비율", fontsize=8)
    else:
        bar.set_label("고른 die였던 wafer 비율", fontsize=8)


def _coord_text(ax, grid, x0: int, y0: int) -> None:
    """die마다 `x,y` 글자 — 좌표 확인용. die가 많으면 겹치므로 적지 않는다."""
    ys, xs = np.nonzero(grid > 0)
    if xs.size == 0 or xs.size > COORD_TEXT_MAX:
        return
    from matplotlib import patheffects
    size = 6 if xs.size <= 150 else 4.5
    halo = [patheffects.withStroke(linewidth=1.6, foreground="white")]
    for x, y in zip(xs, ys, strict=True):
        ax.text(x + x0, y + y0, f"{x + x0},{y + y0}", ha="center", va="center",
                fontsize=size, color="#1d1d1f", zorder=6, path_effects=halo)


def _fmt(v: float) -> str:
    from etreport.model.specs import fmt_value
    return fmt_value(v)


def _outline_selected(ax, grid, x0: int, y0: int) -> None:
    """값 map 위에 고른 die를 선택색 테두리로 — 값 색을 가리지 않는다."""
    from matplotlib.collections import PatchCollection
    from matplotlib.patches import Rectangle
    ys, xs = np.nonzero(grid == 2)
    if xs.size == 0:
        return
    boxes = [Rectangle((x + x0 - 0.5, y + y0 - 0.5), 1, 1)
             for x, y in zip(xs, ys, strict=True)]
    ax.add_collection(PatchCollection(boxes, facecolor="none",
                                      edgecolor=SELECTED_COLOR, linewidth=1.4,
                                      zorder=5))


def _natural(s) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]
