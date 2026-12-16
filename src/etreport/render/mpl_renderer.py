"""matplotlib 렌더러 — PlotSpec 하나 → Figure 하나.

화면 캔버스(ui/widgets/plot_canvas.py)와 PPT가 **이 함수 하나**를 공유한다.
축 규칙은 ranges.py, 심볼 매핑은 아래 표가 단일 진실이다.
배경은 흰색 — PPT에 그대로 들어간다.

pyplot은 쓰지 않는다(Figure를 직접 생성) — 전역 매니저에 쌓이지 않게.
"""
from __future__ import annotations

import logging
import math
import re
from statistics import fmean

import matplotlib

matplotlib.use("Agg")
import polars as pl
from matplotlib import patheffects
from matplotlib.figure import Figure
from matplotlib.legend import Legend
from matplotlib.patches import Polygon, Rectangle
from matplotlib.ticker import MaxNLocator
from matplotlib.transforms import offset_copy

from etreport import fonts
from etreport.data.reformatter import Reformatter
from etreport.model.aggregate import group_representatives, wafer_stats
from etreport.model.specs import CAT_PLOTS, GroupStyle, PlotSpec
from etreport.render import regression
from etreport.render.ranges import (
    compute_range,
    manual_range,
    resolve_axes,
    resolve_log,
)
from etreport.ui.theme import TOKENS

log = logging.getLogger(__name__)

# pyqtgraph 심볼 ↔ matplotlib 마커 (한 곳에서만 정의)
MARKER = {
    "o": "o", "s": "s", "t": "^", "d": "D", "+": "+",
    "o-open": "o", "s-open": "s", "t-open": "^", "d-open": "D",
}
SPEC_COLOR = "#d70015"      # 규격 — 빨간 실선
TARGET_COLOR = "#0000FF"    # 타깃 — 파란 X
REF_COLOR = "#8e8e93"       # REF 그룹 라인 — 회색
FONT_MIN_PT = 8            # 8pt 하한 — PPT에서 읽히는 최소 크기
FONT_MAX_PT = 13.0         # 축 이름·제목 상한
FONT_SCALE = 3.0           # figsize(인치)당 글자 크기 — 클수록 크게 나온다


def _font_size(figsize: tuple[float, float], compact: bool) -> float:
    """축 이름·눈금·제목 글자 크기.

    PPT 슬롯(2×3)은 그림이 작아 예전 값(≈9.5pt 상한, 인치당 2.2)으로는 축
    숫자가 안 읽혔다. 상한과 배율을 함께 올린다 — 화면 캔버스도 같은 함수를
    쓰므로 "화면 = PPT"는 그대로다.
    """
    if compact:
        # 화면 슬롯(2×3)은 그림이 손바닥만 해서 크게 하면 축 이름·눈금이 잘린다.
        # PPT는 compact=False로 그리므로 여기 상한은 PPT 글자에 영향이 없다.
        return max(FONT_MIN_PT - 2, min(8.0, figsize[0] * 2.4))
    return max(FONT_MIN_PT, min(FONT_MAX_PT, figsize[0] * FONT_SCALE))

# 한글 축 이름·제목이 □로 깨지지 않도록 OS별 한글 폰트를 잡는다(fonts.py 참조).
fonts.setup_matplotlib()


def lot_markers(data: dict[str, pl.DataFrame]) -> dict[str, str]:
    """lot → matplotlib marker. **data 전체**를 한 번에 보고 정한다(§9.2).

    그룹마다 따로 매기면 같은 lot이 그룹에 따라 다른 모양이 되고, plot마다 따로
    매기면 같은 lot이 페이지마다 달라진다. 정렬한 lot 순서로 한 번만 정해
    화면·PPT·모든 페이지에서 같은 lot이 늘 같은 모양이 되게 한다.

    lot이 marker 종류보다 많으면 순환한다 — 실무는 한 번에 2~3 lot이다.
    """
    lots = sorted({str(v) for df in data.values() if "lot" in df.columns
                   for v in df["lot"].unique().to_list() if v is not None})
    marks = list(dict.fromkeys(MARKER.values()))   # 빈 심볼은 모양이 같다
    return {lot: marks[i % len(marks)] for i, lot in enumerate(lots)}


def _shown(data: dict[str, pl.DataFrame],
           styles: list[GroupStyle]) -> list[pl.DataFrame]:
    """보이기를 끈 그룹을 뺀 프레임들 — 자동 축 범위는 **그려지는 점**으로만 잡는다.

    숨긴 그룹까지 세면 체크를 꺼도 축이 그 그룹 자리를 비워 둔 채로 남는다.
    lot 심볼(`lot_markers`)은 일부러 전체를 본다 — 보이기에 따라 모양이 바뀌면 안 된다.
    """
    hidden = {st.gid for st in styles if not st.visible}
    return [df for gid, df in data.items() if gid not in hidden]


def _lot_parts(df: pl.DataFrame, lot_split: bool, markers: dict[str, str],
               st: GroupStyle) -> list[tuple[pl.DataFrame, str, str]]:
    """(하위 프레임, marker, 범례 라벨) 목록.

    lot 구분이 꺼져 있으면 한 덩이 그대로 — 지금까지의 그림과 완전히 같다.
    켜져 있으면 lot마다 나누고 **그룹의 symbol 대신 lot이 모양을 정한다**.
    프레임을 만드는 쪽(화면·PPT)이 아니라 여기서 나누는 이유는, 만드는 곳이
    두 군데라 거기서 쪼개면 "화면 = PPT"가 깨지기 때문이다.
    """
    base = MARKER.get(st.symbol, "o")
    if not lot_split or "lot" not in df.columns or df.is_empty():
        return [(df, base, st.name)]
    parts = []
    for lot in sorted({str(v) for v in df["lot"].unique().to_list()
                       if v is not None}):
        sub = df.filter(pl.col("lot").cast(pl.Utf8) == lot)
        if not sub.is_empty():
            parts.append((sub, markers.get(lot, base), f"{st.name} ({lot})"))
    return parts or [(df, base, st.name)]


def _is_hollow_symbol(symbol: str) -> bool:
    """선택 가능한 빈 심볼은 내부 코드에만 ``-open``을 붙여 구분한다."""
    return symbol.endswith("-open")


#: 데이터 점 아티스트에 붙이는 표식(`point_xy`가 이것만 센다).
POINT_GID = "etreport.points"

#: 면이 없는 마커 — 테두리를 지우면 아무것도 안 보인다(`+`·`x` 등).
_EDGE_ONLY = frozenset({"+", "x", "1", "2", "3", "4", "|", "_"})


#: 범례 항목이 이보다 많고 전부 wafer 이름이면 **번호 칩 격자**로 접는다.
COMPACT_LEGEND_MIN = 9
#: 칩 격자의 열 수 — 25매 lot이 5×5로 떨어진다.
CHIP_COLUMNS = 5

#: `W01` · `01` · `1` · `PA1·W01` → (lot 머리글, 번호). 자동 그룹핑 wafer별 이름 규칙
#: (`group_dialog.auto_group`: 단일 lot은 wafer, 멀티 lot은 `lot·wafer`)을 따른다.
_WAFER_NAME = re.compile(r"^(?:(?P<lot>.+?)\s*·\s*)?[Ww]?0*(?P<no>\d{1,3})$")


def chip_labels(labels: list[str]) -> list[tuple[str, str]] | None:
    """범례 글자 → [(lot 머리글, 두 자리 번호)]. 하나라도 wafer 이름이 아니면 None.

    None이면 예전 legend 그대로다 — 이름을 번호로 줄일 수 없는 그룹(실험 조건
    `A/B (12)` 등)까지 칩으로 바꾸면 무엇의 점인지 잃는다.
    """
    out = []
    for lab in labels:
        m = _WAFER_NAME.match(lab.strip())
        if m is None:
            return None
        out.append(((m.group("lot") or "").strip(), f"{int(m.group('no')):02d}"))
    return out


def _row_major(items: list, ncol: int) -> list:
    """matplotlib legend는 **열부터** 채운다 — 01 02 03…이 가로로 읽히게 순서를 바꾼다.

    n개를 ncol열에 나누면 앞쪽 (n % ncol)열이 한 칸 더 길다. 행 우선으로 늘어놓았을
    때의 열 길이도 똑같아서, 열마다 r·ncol + c 번째를 모으면 그대로 맞는다.
    """
    rows = -(-len(items) // ncol)
    return [items[r * ncol + c] for c in range(ncol) for r in range(rows)
            if r * ncol + c < len(items)]


def _style_frame(leg) -> None:
    leg.get_frame().set_edgecolor("#d2d2d7")
    leg.get_frame().set_linewidth(0.6)


def place_legend(ax, fs: float, markerscale: float = 1.0) -> None:
    """plot 오른쪽 legend. 그룹이 많고 전부 wafer면 lot마다 번호 칩 격자.

    wafer 25매를 한 줄에 하나씩 세우면 legend가 그림보다 길어지고, tight_layout이
    그 높이에 맞추느라 plot이 쪼그라들었다(2026-12-16 요청). 칩 격자는 lot 머리글
    아래 번호만 5열로 놓아 높이가 1/5이고, 색·심볼과 wafer가 1:1로 남는다.
    """
    handles, labels = ax.get_legend_handles_labels()
    chips = chip_labels(labels) if len(labels) >= COMPACT_LEGEND_MIN else None
    if chips is None:
        leg = ax.legend(fontsize=fs - 0.5, frameon=True, framealpha=0.95,
                        loc="upper left", bbox_to_anchor=(1.015, 1.0),
                        borderaxespad=0, markerscale=markerscale)
        _style_frame(leg)
        return
    blocks: dict[str, list[tuple]] = {}
    for h, (lot, no) in zip(handles, chips):
        blocks.setdefault(lot, []).append((h, no))
    size = max(FONT_MIN_PT - 1, fs - 1.5)
    renderer = ax.figure._get_renderer()     # 캔버스가 없는 PPT용 Figure에서도 된다
    dpi = ax.figure.dpi
    down = 0.0                           # 위에서부터 쌓은 높이(pt) — 축 크기와 무관
    for lot, items in blocks.items():
        items = _row_major(items, CHIP_COLUMNS)
        # 축 오른쪽 위 기준으로 **포인트 단위**만큼 내려 둔다. 축 비율로 적으면
        # 뒤이은 tight_layout이 축 높이를 바꾸는 순간 블록이 겹치거나 벌어진다.
        anchor = offset_copy(ax.transAxes, fig=ax.figure, y=-down,
                             units="points")
        leg = Legend(ax, [h for h, _ in items], [no for _, no in items],
                     ncols=min(CHIP_COLUMNS, len(items)), fontsize=size,
                     title=lot or None, title_fontsize=size, frameon=True,
                     framealpha=0.95, loc="upper left",
                     bbox_to_anchor=(1.015, 1.0), bbox_transform=anchor,
                     borderaxespad=0, markerscale=markerscale * 0.8,
                     handlelength=0.8, handletextpad=0.25, columnspacing=0.55,
                     labelspacing=0.3, borderpad=0.35)
        leg.get_title().set_fontweight("bold")
        _style_frame(leg)
        ax.add_artist(leg)
        # add_artist가 축 클립을 걸면 tight_layout이 이 legend를 '축 안'으로 보고
        # 자리를 비워 두지 않는다(오른쪽 열이 잘렸다). 클립을 풀어 레이아웃에 넣는다.
        leg.set_clip_on(False)
        down += leg.get_window_extent(renderer).height * 72.0 / dpi + 6


def keep_legends_inside(fig, ax, pad_px: float = 4.0) -> None:
    """tight_layout 뒤에도 legend가 그림 오른쪽 밖으로 나가면 축 자리를 다시 잡는다.

    축이 정사각형(`set_box_aspect`)이라 tight_layout이 잡은 칸과 실제 축 자리가
    다르고, legend는 실제 축 오른쪽에 붙는다 — 칩 격자처럼 넓은 legend는 마지막
    열이 잘렸다. 실제 자리로 재서 [왼쪽 축 이름 | 정사각형 축 | legend]가 그림 폭에
    들어가게 축을 놓는다(축 이름이 잘리지 않게 왼쪽 몫을 먼저 뺀다).
    """
    from matplotlib.legend import Legend as _Legend
    legs = [a for a in ax.get_children() if isinstance(a, _Legend)]
    if not legs:
        return
    r = fig._get_renderer()
    ax.apply_aspect()
    box = ax.bbox
    over = max(lg.get_window_extent(r).x1 for lg in legs) - fig.bbox.x1 + pad_px
    if over <= 0.5:
        return
    tight = ax.get_tightbbox(r, bbox_extra_artists=[])
    left_need = max(0.0, box.x0 - tight.x0)
    leg_w = max(lg.get_window_extent(r).x1 for lg in legs) - box.x1
    fw, fh = fig.bbox.width, fig.bbox.height
    side = min(box.width, fw - left_need - leg_w - 2 * pad_px)
    if side <= box.width * 0.3:
        return                                   # 너무 좁다 — 잘리는 편이 낫다
    x0 = pad_px + left_need
    y0 = box.y0 + (box.height - side) / 2
    ax.set_position([x0 / fw, y0 / fh, side / fw, side / fh])


def front_order(styles: list[GroupStyle]) -> dict[str, float]:
    """그룹 목록 **맨 위가 맨 앞**에 그려지도록 gid → zorder 가산값(0~1).

    순서를 그리는 순서로 바꾸지 않고 zorder로 주는 이유: 범례는 그린 순서를
    따르므로, 거꾸로 그리면 범례까지 뒤집힌다. 값은 1 미만이라 점·선이 규격선·
    타깃 표시와 이루는 층은 그대로다.
    """
    n = len(styles)
    return {st.gid: (n - i) / (n + 1) for i, st in enumerate(styles)}


def points(ax, xs, ys, *, color: str, size: float, marker: str,
           label: str | None = None, zorder: float = 3, alpha: float = 0.9,
           hollow: bool = False):
    """점 찍기 — **그룹 안에서 색·크기가 균일하므로 `Line2D`로 그린다**.

    `ax.scatter`(PathCollection)는 점마다 색·크기가 다를 수 있는 자료구조라
    그만큼 무겁다. 여기서는 그룹 하나가 한 색·한 크기라 `plot(linestyle="none")`
    이 같은 그림을 훨씬 싸게 그린다 — 리포트 미리보기는 이 경로가 슬롯 6개에
    동시에 걸린다. **점은 하나도 버리지 않는다**: 샘플링·decimation은 쓰지
    않는다(이상점을 찾는 화면에서 점을 지우면 그림이 거짓말을 한다).

    크기 환산에 주의: scatter의 `s`는 **면적**(pt²), plot의 `markersize`는
    **지름**(pt)이라 `markersize = sqrt(s)`다. 지금까지 `s=size**2`였으므로
    `markersize = size`가 예전과 같은 그림이다(설계 §8 리스크).
    """
    kw = {"linestyle": "none", "marker": marker, "markersize": size,
          "alpha": alpha, "zorder": zorder}
    if hollow:
        kw["markerfacecolor"] = "none"
        kw["markeredgecolor"] = color
        kw["markeredgewidth"] = 0.9
    else:
        kw["color"] = color
        if marker not in _EDGE_ONLY:
            kw["markeredgewidth"] = 0
    if label:
        kw["label"] = label
    art = ax.plot(xs, ys, **kw)[0]
    # 데이터 점이라고 표시해 둔다 — 타깃(×)·규격선처럼 `linestyle="none"`인
    # 주석 아티스트와 섞이면 세는 쪽이 그것들까지 점으로 센다.
    art.set_gid(POINT_GID)
    return art


def point_xy(ax) -> list[tuple[float, float]]:
    """축에 찍힌 점 좌표 — `Line2D`와 `PathCollection` 양쪽에서 모은다.

    점을 무엇으로 그렸는지는 성능 문제이지 계약이 아니다. 세는 쪽(테스트·진단)이
    두 자료구조를 각각 알 필요가 없도록 여기서 한 번에 돌려준다.
    """
    out: list[tuple[float, float]] = []
    for line in ax.lines:
        if line.get_gid() == POINT_GID:
            out += [(float(x), float(y))
                    for x, y in zip(line.get_xdata(), line.get_ydata())]
    for coll in ax.collections:
        out += [(float(x), float(y)) for x, y in coll.get_offsets()]
    return out


def _unpaired(data: dict[str, pl.DataFrame],
              pairs: list[tuple[str, str]]) -> bool:
    """x·y가 각각은 있는데 **같은 행에는 없는** 상태인가(§7).

    산점도는 한 행에 x와 y가 함께 있어야 점이 된다. step_seq가 갈려 기록된
    두 item은 읽을 때 합쳐지지만(§10.1), step_id·온도·site 수까지 다르면
    합칠 수 없어 점이 0개가 된다 — 축도 규격 창도 그려지니 화면만 봐서는
    "데이터가 없다"와 구별되지 않는다. 쌍 하나라도 그려지면 참견하지 않는다.
    """
    lonely = False
    for ax_x, ax_y in pairs:
        has_x = has_y = False
        for df in data.values():
            if ax_x not in df.columns or ax_y not in df.columns:
                continue
            x, y = pl.col(ax_x).is_not_null(), pl.col(ax_y).is_not_null()
            # x·y가 같은 item일 수 있다 — 별칭을 안 주면 DuplicateError(§10.10)
            hx, hy, hb = df.select(hx=x.any(), hy=y.any(),
                                   hb=(x & y).any()).row(0)
            if hb:
                return False
            has_x, has_y = has_x or hx, has_y or hy
        lonely = lonely or (has_x and has_y)
    return lonely


def render(spec: PlotSpec,
           data: dict[str, pl.DataFrame],      # gid → (x, y, alias별 값 wide)
           styles: list[GroupStyle],
           rf: Reformatter,
           log_patterns: list[str],
           figsize: tuple[float, float],
           excluded: pl.DataFrame | None = None,
           compact: bool = False,
           fig: Figure | None = None,
           lot_split: bool = False,
           legend: bool = True) -> Figure:
    """compact=True면 슬롯/미니용 — 라벨을 줄이고 여백을 좁힌다.

    fig를 주면 그 Figure에 그린다(화면 캔버스용). 안 주면 새로 만든다(PPT용).

    새로 만들 때 pyplot을 쓰지 않는다 — pyplot은 만든 Figure를
    전역 매니저에 등록해 두기 때문에, 명시적으로 닫지 않으면 덱 하나를 만들 때
    생긴 수백 개의 Figure가 프로세스가 끝날 때까지 메모리에 남는다.

    `lot_split=True`면 lot마다 심볼을 달리하고 범례에 lot을 병기한다 — 여러 lot을
    한 그림에 놓고 볼 때 어느 점이 어느 lot인지 구별하기 위해서다.
    """
    if spec.type == "trend":
        return _render_trend(spec, data, styles, rf, log_patterns, figsize,
                             excluded=excluded, compact=compact, fig=fig,
                             lot_split=lot_split, legend=legend)
    if spec.type in CAT_PLOTS:
        return _render_box(spec, data, styles, rf, log_patterns, figsize,
                           excluded=excluded, compact=compact, fig=fig,
                           legend=legend)
    if fig is None:
        fig = Figure(figsize=figsize, dpi=140 if compact else 180)
        ax = fig.add_subplot(111)
    else:
        fig.clear()
        ax = fig.add_subplot(111)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    pairs = spec.pairs()
    # 데이터 min/max 수집 (축 규칙 입력)
    dr: dict[str, tuple[float, float]] = {}
    for df in _shown(data, styles):
        for a in {p for pr in pairs for p in pr}:
            if a in df.columns and df[a].drop_nulls().len():
                lo, hi = float(df[a].min()), float(df[a].max())
                cur = dr.get(a)
                dr[a] = (min(lo, cur[0]) if cur else lo,
                         max(hi, cur[1]) if cur else hi)

    # corner 규격을 고른 plot은 그 값도 자동 축에 들어가야 빨간 창이 잘리지
    # 않는다. 빈 spec은 기존 SPECLOW/SPECHIGH 계산을 그대로 쓴다.
    corner_kind = spec.spec.strip().lower()
    if corner_kind in ("global", "functional"):
        for alias in {a for pair in pairs for a in pair}:
            rule = rf.by_alias.get(alias)
            vals = rule.corner_values(corner_kind) if rule else []
            if vals:
                lo, hi = min(vals), max(vals)
                old = dr.get(alias)
                dr[alias] = (min(lo, old[0]) if old else lo,
                             max(hi, old[1]) if old else hi)

    (xlo, xhi, lgx), (ylo, yhi, lgy) = resolve_axes(spec, rf, log_patterns, dr)

    # 포인트 — 모든 xy쌍이 그룹 스타일을 공유(확정 사양)
    excluded_keys = (set(excluded["key"]) if excluded is not None
                     and not excluded.is_empty() else set())
    markers = lot_markers(data) if lot_split else {}
    front = front_order(styles)
    # 회귀선 입력 — (그룹, xy쌍)마다 **그린 점 그대로**(lot으로 나눠 그려도 그룹
    # 하나에 선 하나). 집계 모드면 집계 점으로 맞춘다.
    fit_in: list[tuple[GroupStyle, tuple[str, str], list, list]] = []
    fit_all = spec.fit and spec.fit_scope == "all"
    for st in styles:
        if not st.visible or st.gid not in data:
            continue
        df = data[st.gid]
        # '전체 하나'면 그룹별 체크와 상관없이 보이는 점을 모두 쓴다
        want_fit = spec.fit and (st.fit or fit_all)
        agg_xy: dict[tuple[str, str], tuple[list, list]] = {}
        # lot 구분이 켜지면 그룹 symbol이 통째로 무시된다 — 채우기도 따라간다.
        hollow = _is_hollow_symbol(st.symbol) and not lot_split
        for sub, mark, label in _lot_parts(df, lot_split, markers, st):
            if spec.mode != "site":
                got = _scatter_aggregate(ax, sub, pairs, st, spec.mode,
                                         excluded_keys, marker=mark,
                                         label=label, hollow=hollow,
                                         zorder=3 + front[st.gid])
                for pr, (xs, ys) in got.items():
                    acc = agg_xy.setdefault(pr, ([], []))
                    acc[0].extend(xs)
                    acc[1].extend(ys)
                continue
            for ax_x, ax_y in pairs:
                if ax_x not in sub.columns or ax_y not in sub.columns:
                    continue
                points(ax, sub[ax_x], sub[ax_y], color=st.color,
                       size=st.size, marker=mark,
                       label=label if (ax_x, ax_y) == pairs[0] else None,
                       hollow=hollow, zorder=3 + front[st.gid])
        if not want_fit:
            continue
        if spec.mode != "site":
            fit_in += [(st, pr, xs, ys) for pr, (xs, ys) in agg_xy.items()]
        else:
            fit_in += [(st, (ax_x, ax_y), df[ax_x].cast(pl.Float64).to_numpy(),
                        df[ax_y].cast(pl.Float64).to_numpy())
                       for ax_x, ax_y in pairs
                       if ax_x in df.columns and ax_y in df.columns]
    if fit_in and fit_all:
        fit_in = _pool_fit_inputs(fit_in, pairs)
    if fit_in:
        _draw_fits(ax, fit_in, spec, lgx, lgy, front,
                   fs=_font_size(figsize, compact))

    if spec.mode == "site" and _unpaired(data, pairs):
        ax.text(0.5, 0.5, "x·y가 같은 측정점에 없습니다\n"
                "(step_seq 말고 step·온도·site 수까지 달라 합쳐지지 않음)\n"
                "집계를 [wafer 중앙값]으로 바꾸면 그려집니다",
                transform=ax.transAxes, ha="center", va="center",
                linespacing=1.6, fontsize=7 if compact else 9, color="#8e8e93")

    # 제외된 포인트 — `excluded`를 준 때만 회색 빈 심볼로 그린다. 화면은
    # [클릭 → 복원] 모드에서만 넘긴다(찍을 자리가 보여야 하므로). 평소에는 흔적
    # 없이 사라진다 — PPT도 넘기지 않으므로 "화면 = PPT"다.
    if excluded is not None and not excluded.is_empty():
        for ax_x, ax_y in pairs:
            if ax_x in excluded.columns and ax_y in excluded.columns:
                points(ax, excluded[ax_x], excluded[ax_y], color="#c7c7cc",
                       size=26 ** 0.5, marker="o", zorder=2.5, alpha=1.0,
                       hollow=True)

    # 규격 — 십자로 삐져나온 선 대신 **규격 창(박스)**을 빨간 실선으로.
    # 한쪽 규격이 없으면 그 변은 축 끝까지 열어 둔다(합집합, 확정 사양).
    # xy쌍이 여럿이면 **쌍마다 한 개씩** 그린다 — 쌍끼리 규격이 다른데 하나로
    # 합치면 어느 쪽에도 맞지 않는 창이 나온다. 색은 쌍을 구분하지 않고 그대로
    # 규격 빨강 하나다(사용자 요청).
    def _bounds(alias: str) -> tuple[float | None, float | None]:
        rule = rf.by_alias.get(alias)
        if rule is None:
            return (None, None)
        return (rule.speclow, rule.spechigh)

    seen_box: set[tuple] = set()
    for ax_x, ax_y in pairs:
        if corner_kind in ("global", "functional"):
            xr, yr = rf.by_alias.get(ax_x), rf.by_alias.get(ax_y)
            xcorners = dict(xr.corner_points(corner_kind)) if xr else {}
            ycorners = dict(yr.corner_points(corner_kind)) if yr else {}
            # 각 corner 이름을 반드시 맞춰 짝지은 뒤 외곽을 정렬한다. X/Y를
            # 따로 min/max하면 실제 사양의 마름모·사다리꼴이 직사각형으로
            # 바뀌어 허용 영역을 거짓으로 넓히게 된다.
            points_at_corner = [(xcorners[name], ycorners[name])
                                for name in xcorners if name in ycorners]
            box = tuple(sorted(points_at_corner))
            if len(points_at_corner) >= 3 and box not in seen_box:
                seen_box.add(box)
                _spec_polygon(ax, points_at_corner, lgx, lgy)
            continue
        x_lo, x_hi = _bounds(ax_x)
        y_lo, y_hi = _bounds(ax_y)
        box = (x_lo, x_hi, y_lo, y_hi)
        if box in seen_box:
            continue
        seen_box.add(box)
        _spec_box(ax, x_lo, x_hi, y_lo, y_hi)

    # 타깃 — 파란 X. 양축 모두 있으면 교점 하나, 한쪽만 있으면 그 축의 선.
    # 규격과 마찬가지로 쌍마다 하나씩(같은 위치면 한 번만).
    def _target(alias: str) -> float | None:
        rule = rf.by_alias.get(alias)
        return rule.target if rule is not None else None

    seen_tgt: set[tuple] = set()
    for ax_x, ax_y in pairs:
        tx, ty = _target(ax_x), _target(ax_y)
        if (tx, ty) in seen_tgt or (tx is None and ty is None):
            continue
        seen_tgt.add((tx, ty))
        if tx is not None and ty is not None:
            ax.plot([tx], [ty], marker="x", color=TARGET_COLOR, markersize=11,
                    markeredgewidth=2.0, zorder=6, linestyle="none",
                    label="_target")
        elif tx is not None:
            ax.axvline(tx, color=TARGET_COLOR, lw=1.1, zorder=2.2)
        else:
            ax.axhline(ty, color=TARGET_COLOR, lw=1.1, zorder=2.2)

    if lgx:
        ax.set_xscale("log")
    if lgy:
        ax.set_yscale("log")
    ax.set_xlim(xlo, xhi)
    ax.set_ylim(ylo, yhi)
    ax.set_box_aspect(1)          # plot 영역은 항상 정사각형
    _flush_spec_box(ax)

    def _axis_name(name: str, aliases: list[str]) -> str:
        if name:
            return name
        u = next((rf.by_alias[a].unit for a in aliases
                  if a in rf.by_alias and rf.by_alias[a].unit), "")
        return ", ".join(aliases) + (f" [{u}]" if u else "")

    fs = _font_size(figsize, compact)
    ax.set_xlabel(_axis_name(spec.x_name, [p[0] for p in pairs]), fontsize=fs)
    ax.set_ylabel(_axis_name(spec.y_name, [p[1] for p in pairs]), fontsize=fs)
    if not compact:
        ax.set_title(spec.title, fontsize=fs + 1, fontweight="bold", loc="left")
    ax.tick_params(labelsize=max(FONT_MIN_PT, fs - 0.8),
                   pad=1 if compact else 3, length=2 if compact else 3)
    if compact:
        ax.xaxis.set_major_locator(MaxNLocator(3))
        ax.yaxis.set_major_locator(MaxNLocator(3))
    ax.grid(True, color="#ececee", lw=0.6, zorder=0)
    for sp in ax.spines.values():
        sp.set_color("#d2d2d7")
    if legend and not compact and ax.get_legend_handles_labels()[0]:
        place_legend(ax, fs, markerscale=0.85)
    fig.tight_layout(pad=0.8 if compact else 0.9)
    keep_legends_inside(fig, ax)
    return fig


def _scatter_aggregate(ax, df: pl.DataFrame, pairs, st: GroupStyle,
                       agg: str, excluded_keys: set[str],
                       marker: str | None = None,
                       label: str | None = None,
                       hollow: bool = False, zorder: float = 3) -> None:
    """mode=avg/med/std scatter — (lot,wafer) 집계 점 하나씩.

    marker·label을 주면 그것을 쓴다(lot 구분). 안 주면 그룹 스타일 그대로다.
    """
    aliases = [a for pr in pairs for a in pr]
    mark = marker or MARKER.get(st.symbol, "o")
    name = st.name if label is None else label
    ws = wafer_stats(df, excluded_keys, aliases, agg)
    out: dict[tuple[str, str], tuple[list, list]] = {}
    for ax_x, ax_y in pairs:
        xs, ys = [], []
        for vals in ws.values.values():
            x, y = vals.get(ax_x), vals.get(ax_y)
            if x is not None and y is not None:
                xs.append(x)
                ys.append(y)
        if not xs:
            continue
        out[(ax_x, ax_y)] = (xs, ys)
        points(ax, xs, ys, color=st.color, size=st.size, marker=mark,
               label=name if (ax_x, ax_y) == pairs[0] else None,
               hollow=hollow, zorder=zorder)
    return out


#: 회귀선 아티스트 표식 — 테스트·진단이 데이터 점·규격선과 구별해 센다.
FIT_GID = "etreport.fit"


def fit_color(color: str, keep: float = 0.6) -> str:
    """회귀선 색 — 그룹 색의 **어두운 톤**(명도 × keep).

    점과 똑같은 색이면 점 무리 속에 선이 묻힌다(2026-12-16 요청). 색조는 그대로라
    어느 그룹의 선인지는 읽히고, 흰 halo와 함께 점 위로 떠 보인다.
    """
    import colorsys

    from matplotlib.colors import to_hex, to_rgb
    try:
        h, light, sat = colorsys.rgb_to_hls(*to_rgb(color))
    except ValueError:
        return color
    return to_hex(colorsys.hls_to_rgb(h, light * keep, sat))


#: '전체 하나' 회귀선의 색 — 어느 그룹 색도 아니어야 그룹 선으로 오해하지 않는다.
FIT_ALL_COLOR = "#1d1d1f"


def _pool_fit_inputs(fit_in, pairs):
    """그룹별 입력을 xy쌍마다 한 덩이로 — 범례와 상관없는 회귀선 하나.

    쌍이 여럿이면 쌍마다 하나씩이고 이름을 `y vs x`로 단다(무엇의 선인지).
    """
    import numpy as np
    pooled: dict[tuple[str, str], tuple[list, list]] = {}
    for _st, pr, xs, ys in fit_in:
        acc = pooled.setdefault(pr, ([], []))
        acc[0].append(np.asarray(xs, dtype=float))
        acc[1].append(np.asarray(ys, dtype=float))
    many = len(pooled) > 1
    out = []
    for pr in [p for p in pairs if p in pooled]:
        xs, ys = pooled[pr]
        name = f"{pr[1]} vs {pr[0]}" if many else "전체"
        out.append((GroupStyle("__fit_all__", name, color=FIT_ALL_COLOR), pr,
                    np.concatenate(xs), np.concatenate(ys)))
    return out


def _draw_fits(ax, fit_in, spec: PlotSpec, lgx: bool, lgy: bool,
               front: dict[str, float], fs: float) -> None:
    """그룹마다 회귀선 + (고르면) 식·R²를 축 왼쪽 위에 그룹 색으로 쌓는다.

    맞춤은 `regression.fit_line`이 **축이 보이는 공간**(log면 log10)에서 한다 —
    그래서 로그 축에서도 선이 점 무리 위에 곧게 놓인다. 선은 데이터 x 범위에만
    긋는다(밖으로 늘리면 외삽을 그림이 말하는 셈이 된다).
    """
    names = {st.name for st, _p, _x, _y in fit_in}
    many = len(names) > 1 or len(spec.pairs()) > 1
    lines: list[tuple[str, str]] = []
    for st, _pair, xs, ys in fit_in:
        f = regression.fit_line(xs, ys, logx=lgx, logy=lgy,
                                method=getattr(spec, "fit_method", "ols"))
        if f is None:
            continue
        px, py = regression.line_points(f)
        art = ax.plot(px, py, color=fit_color(st.color), lw=2.0,
                      linestyle="-", solid_capstyle="round",
                      zorder=4.5 + front.get(st.gid, 0), label="_fit")[0]
        # 흰 테두리(halo) — 같은 색 점 무리 위에서도 선이 떠 보인다
        art.set_path_effects([patheffects.Stroke(linewidth=4.2,
                                                 foreground="white",
                                                 alpha=0.9),
                              patheffects.Normal()])
        art.set_gid(FIT_GID)
        txt = regression.label(f, spec.fit_r2, spec.fit_eq,
                               st.name if many else "")
        if txt:
            # 위 첨자 ²는 한글 폰트마다 크기가 제각각이라(작게 찍혀 R'로 읽힌다)
            # mathtext로 바꿔 그린다. 화면 글자(Qt)는 ² 그대로 둔다.
            lines.append((txt.replace("R²", "R$^2$"), fit_color(st.color)))
    size = max(FONT_MIN_PT - 2, fs - 1.5)
    for i, (txt, color) in enumerate(lines):
        t = ax.annotate(txt, xy=(0.02, 0.98), xycoords="axes fraction",
                        xytext=(0, -i * (size + 3)), textcoords="offset points",
                        ha="left", va="top", fontsize=size, color=color,
                        zorder=7, annotation_clip=False)
        t.set_bbox({"facecolor": "white", "alpha": 0.75, "edgecolor": "none",
                    "pad": 0.6})
        t.set_gid(FIT_GID)


def _render_trend(spec: PlotSpec,
                  data: dict[str, pl.DataFrame],
                  styles: list[GroupStyle],
                  rf: Reformatter,
                  log_patterns: list[str],
                  figsize: tuple[float, float],
                  excluded: pl.DataFrame | None = None,
                  compact: bool = False,
                  fig: Figure | None = None,
                  lot_split: bool = False,
                  legend: bool = True) -> Figure:
    """기하(W/L) trend — x=규격 기하값, y=item 값, 대표값 라인 + 점 스트립.

    scatter와 달리 X축이 데이터 컬럼이 아니라 리포메터의 기하값(W/L)이므로
    축 계산을 직접 한다. pyplot은 쓰지 않는다(scatter와 동일).
    """
    if fig is None:
        fig = Figure(figsize=figsize, dpi=140 if compact else 180)
        ax = fig.add_subplot(111)
    else:
        fig.clear()
        ax = fig.add_subplot(111)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    geom = spec.x.strip()
    items = [y for _, y in spec.pairs()]
    excluded_keys = (set(excluded["key"]) if excluded is not None
                     and not excluded.is_empty() else set())

    xpos: dict[str, float] = {}
    for it in items:
        rule = rf.by_alias.get(it)
        xv = (rule.w if geom == "W" else rule.l) if rule is not None else None
        if xv is None:
            log.warning("trend %s: %s의 %s 값이 없어 제외합니다", geom, it, geom)
            continue
        xpos[it] = float(xv)
    plotted = [it for it in items if it in xpos]

    xvals = [xpos[it] for it in plotted]
    xlo, xhi = compute_range([geom], min(xvals) if xvals else None,
                             max(xvals) if xvals else None, rf, False)
    y_min = y_max = None
    for it in plotted:
        for df in _shown(data, styles):
            col = df[it].drop_nulls() if it in df.columns else None
            if col is None or col.is_empty():
                continue
            lo, hi = float(col.min()), float(col.max())
            y_min = lo if y_min is None else min(y_min, lo)
            y_max = hi if y_max is None else max(y_max, hi)
    lgy = resolve_log(spec.logy_mode, plotted, log_patterns)
    ylo, yhi = manual_range(spec, "y",
                            *compute_range(plotted, y_min, y_max, rf, lgy))
    xlo, xhi = manual_range(spec, "x", xlo, xhi)

    markers = lot_markers(data) if lot_split else {}
    front = front_order(styles)
    # 점 스트립은 lot으로 나누지 않는다 — 작은 점이라 모양을 구분하지 않고,
    # wafer 집계는 어차피 (lot, wafer)별이라 나눠도 같은 점이 나온다.
    for st in styles:
        if not st.visible or st.gid not in data:
            continue
        df = data[st.gid]
        # wafer 집계는 **item마다가 아니라 그룹마다 한 번**이다 — wafer_stats는
        # alias 여러 개를 group_by 한 번으로 함께 계산한다. item마다 부르면
        # 그 group_by가 item 수만큼 반복된다(alias 25개 기준 실측 19배).
        ws = (None if spec.mode == "site"
              else wafer_stats(df, excluded_keys, plotted, spec.mode))
        for it in plotted:
            if ws is None:
                if it not in df.columns:
                    continue
                ys = df[it].drop_nulls().to_list()
            else:
                ys = [v for vals in ws.values.values()
                      if (v := vals.get(it)) is not None]
            if not ys:
                continue
            hollow = _is_hollow_symbol(st.symbol)
            ax.scatter([xpos[it]] * len(ys), ys, s=(st.size * 0.5) ** 2,
                       facecolors="none" if hollow else st.color,
                       edgecolors=st.color if hollow else "none",
                       alpha=0.45, linewidths=0.8 if hollow else 0,
                       zorder=2 + front[st.gid])

    line_agg = "med" if spec.mode == "site" else spec.mode
    for st in styles:
        if not st.visible or st.gid not in data:
            continue
        # lot 구분이 켜져 있으면 lot마다 선을 따로 긋는다 — 한 선으로 합치면
        # lot 사이의 차이가 대표값 하나에 섞여 보이지 않는다.
        for sub, mark, label in _lot_parts(data[st.gid], lot_split,
                                           markers, st):
            reps = group_representatives(sub, excluded_keys, plotted, line_agg)
            pts = sorted((xpos[it], reps[it]) for it in plotted
                         if reps.get(it) is not None)
            if not pts:
                continue
            xs, ys = zip(*pts)
            # REF도 그룹 색을 쓴다 — REF 그룹은 만들 때 이미 회색이다. 여기서
            # 회색으로 덮으면 REF 색만 "바꿨는데 안 바뀐다"가 된다.
            line_kw = {"color": st.color, "marker": mark,
                       "markersize": st.size * 0.6, "linewidth": 1.2,
                       "zorder": 4 + front[st.gid], "label": label}
            if _is_hollow_symbol(st.symbol) and not lot_split:
                line_kw.update(markerfacecolor="none", markeredgecolor=st.color)
            ax.plot(xs, ys, **line_kw)

    # X축(WIDTH·LENGTH) 위치에 세로 점선은 그리지 않는다 — 규격은 y값의 한계라
    # x 위치에 그으면 의미 없는 격자만 늘어난다(사용자 요청).
    for it in plotted:
        rule = rf.by_alias.get(it)
        if rule is None:
            continue
        if rule.target is not None:
            ax.plot([xpos[it]], [rule.target], marker="x",
                    color=TARGET_COLOR, markersize=11,
                    markeredgewidth=2.0, zorder=6, linestyle="none")

    if lgy:
        ax.set_yscale("log")
    ax.set_xlim(xlo, xhi)
    ax.set_ylim(ylo, yhi)
    ax.set_box_aspect(1)
    _flush_spec_box(ax)

    def _axis_name(name: str, aliases: list[str]) -> str:
        if name:
            return name
        u = next((rf.by_alias[a].unit for a in aliases
                  if a in rf.by_alias and rf.by_alias[a].unit), "")
        return ", ".join(aliases) + (f" [{u}]" if u else "")

    fs = _font_size(figsize, compact)
    ax.set_xlabel(geom, fontsize=fs)
    ax.set_ylabel(_axis_name(spec.y_name, plotted), fontsize=fs)
    if not compact:
        ax.set_title(spec.title, fontsize=fs + 1, fontweight="bold", loc="left")
    ax.tick_params(labelsize=max(FONT_MIN_PT, fs - 0.8),
                   pad=1 if compact else 3, length=2 if compact else 3)
    if compact:
        ax.xaxis.set_major_locator(MaxNLocator(3))
        ax.yaxis.set_major_locator(MaxNLocator(3))
    ax.grid(True, color="#ececee", lw=0.6, zorder=0)
    for sp in ax.spines.values():
        sp.set_color("#d2d2d7")
    if legend and not compact and ax.get_legend_handles_labels()[0]:
        place_legend(ax, fs, markerscale=0.85)
    fig.tight_layout(pad=0.8 if compact else 0.9)
    keep_legends_inside(fig, ax)
    return fig


#: boxplot 수염 길이 — 표준 Tukey 1.5×IQR. 이상치 **필터**(config의 배수)와는
#: 다른 값이다: 그림은 늘 같은 눈으로 읽혀야 하고, 필터는 무엇을 버릴지의 문제다.
BOX_WHIS = 1.5
BOX_MAX_LABELS = 24        # 이보다 많으면 축 이름을 기울여 적는다


def _render_box(spec: PlotSpec,
                data: dict[str, pl.DataFrame],
                styles: list[GroupStyle],
                rf: Reformatter,
                log_patterns: list[str],
                figsize: tuple[float, float],
                excluded: pl.DataFrame | None = None,
                compact: bool = False,
                fig: Figure | None = None,
                legend: bool = True) -> Figure:
    """boxplot · bar chart — x는 **범주**, y는 item 값.

    둘은 **입력 규칙도 축도 같고 그리는 모양만 다르다**(상자 ↔ 평균 막대). 그래서
    범주 정렬·자리 나누기·y축·규격선·범례를 한 벌로 두고 `spec.type`에서만
    갈린다 — 따로 쓰면 "boxplot은 눈금에 맞는데 bar는 비켜 있다" 식으로 어긋난다.

    산점도와 다른 점은 x가 데이터 컬럼(숫자)이 아니라 나눌 기준이라는 것뿐이다.
    무엇으로 나눌 수 있는지와 값을 만드는 법은 `model/categories.py`가 갖는다 —
    화면·PPT가 같은 함수를 쓰므로 "화면 = PPT"가 그대로 유지된다.

    그룹이 여럿이면 한 범주 자리에 상자를 **나란히** 놓고 그룹 색을 칠한다.
    겹쳐 그리면 어느 상자가 어느 그룹인지 알 수 없다.

    y축 범위·로그 판정은 산점도와 같은 규칙(`render/ranges.py`)이다. x축은
    범주라 규격이 의미가 없고, 대신 y의 규격선·타깃을 가로선으로 긋는다.
    """
    from etreport.model import categories as cat

    if fig is None:
        fig = Figure(figsize=figsize, dpi=140 if compact else 180)
    else:
        fig.clear()
    ax = fig.add_subplot(111)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    xname = spec.x.strip()
    items = [t.strip() for t in spec.y.split(",") if t.strip()]
    excluded_keys = (set(excluded["key"]) if excluded is not None
                     and not excluded.is_empty() else set())
    labels = cat.group_labels(styles)

    # ── 상자 하나하나의 값 모으기 ────────────────────────────
    # (그룹, 범주) → 값들. 범주 순서는 전체를 모아 한 번에 정한다 — 그룹마다
    # 따로 정하면 같은 범주가 그룹에 따라 다른 자리에 놓인다.
    series: dict[str, dict[str, list[float]]] = {}
    seen: list[str] = []
    for st in styles:
        if not st.visible or st.gid not in data:
            continue
        df = data[st.gid]
        if df.is_empty():
            continue
        vals = _box_values(df, xname, items, spec.mode, excluded_keys, labels)
        series[st.gid] = vals
        seen += list(vals)
    cats = cat.order(seen)
    if not cats:
        ax.text(0.5, 0.5, "그릴 값이 없습니다", ha="center", va="center",
                transform=ax.transAxes, fontsize=_font_size(figsize, compact),
                color="#8e8e93")
        ax.set_xticks([])
        ax.set_yticks([])
        fig.tight_layout(pad=0.8 if compact else 0.9)
        return fig

    drawn = [st for st in styles if st.gid in series]
    # 자리와 폭은 **범주마다 그 자리에 실제로 값이 있는 그룹끼리만** 나눈다.
    # 전체 그룹 수로 나누면 그룹과 범주가 1:1인 경우(x축을 그룹으로 놓았을 때)에
    # 상자가 눈금에서 비켜 그려지고, 막대가 그룹 수만큼 가늘어진다.
    here = {c: [st.gid for st in drawn if series[st.gid].get(c)] for c in cats}
    for st in drawn:
        pos, vals, widths = [], [], []
        for j, c in enumerate(cats):
            v = series[st.gid].get(c) or []
            if not v:
                continue
            mates = here[c]
            k, m = mates.index(st.gid), len(mates)
            width = 0.8 / m
            pos.append(j + (k - (m - 1) / 2) * width)
            widths.append(width * 0.9)
            vals.append(v)
        if not vals:
            continue
        color = st.color          # REF도 그룹 색 — 만들 때 이미 회색이다
        if spec.type == "bar":
            # 막대는 **평균** 하나 — 범위(오차막대) 없이 평범한 막대그래프다.
            ax.bar(pos, [fmean(v) for v in vals], width=widths,
                   color=color, alpha=0.85, edgecolor=color, linewidth=0.8,
                   zorder=2)
            ax.plot([], [], color=color, linewidth=6, alpha=0.85, label=st.name)
            continue
        bp = ax.boxplot(vals, positions=pos, widths=widths,
                        whis=BOX_WHIS, patch_artist=True, manage_ticks=False,
                        flierprops={"marker": ".", "markersize": 3,
                                    "markerfacecolor": color,
                                    "markeredgecolor": "none", "alpha": 0.6},
                        medianprops={"color": TOKENS["TEXT"], "linewidth": 1.1},
                        whiskerprops={"color": color, "linewidth": 0.9},
                        capprops={"color": color, "linewidth": 0.9})
        for patch in bp["boxes"]:
            patch.set_facecolor(color)
            patch.set_alpha(0.35)
            patch.set_edgecolor(color)
            patch.set_linewidth(1.0)
        # 범례는 상자가 아니라 대리 선으로 — boxplot은 라벨을 받지 않는다
        ax.plot([], [], color=color, linewidth=6, alpha=0.55, label=st.name)

    # ── 축 ───────────────────────────────────────────────────
    lgy = resolve_log(spec.logy_mode, items, log_patterns)
    ys = [v for by in series.values() for vs in by.values() for v in vs]
    ylo, yhi = manual_range(spec, "y", *compute_range(
        items, min(ys) if ys else None, max(ys) if ys else None, rf, lgy))
    if lgy:
        ax.set_yscale("log")
    ax.set_ylim(ylo, yhi)
    ax.set_xlim(-0.6, len(cats) - 0.4)
    ax.set_xticks(range(len(cats)))
    rot = 45 if (len(cats) > 6 or max(len(c) for c in cats) > 6) else 0
    ax.set_xticklabels(cats, rotation=rot,
                       ha="right" if rot else "center")
    # 다 적으면 서로 겹쳐 **아무것도** 안 읽힌다 — 몇 개 걸러 적는다.
    # 상자는 전부 그대로 그린다(값을 감추는 게 아니라 이름만 솎는다).
    limit = BOX_MAX_LABELS // 2 if compact else BOX_MAX_LABELS
    if len(cats) > limit:
        stride = -(-len(cats) // limit)          # 올림 나눗셈
        for k, lab in enumerate(ax.get_xticklabels()):
            lab.set_visible(k % stride == 0)

    # 규격·타깃은 y축 가로선으로. x가 범주라 규격 '창'은 그릴 수 없다.
    for item in items:
        rule = rf.by_alias.get(item)
        if rule is None:
            continue
        for bound in (rule.speclow, rule.spechigh):
            if bound is not None:
                ax.axhline(bound, color=SPEC_COLOR, lw=1.2, zorder=2.2)
        if rule.target is not None:
            ax.axhline(rule.target, color=TARGET_COLOR, lw=1.1, zorder=2.2)

    fs = _font_size(figsize, compact)
    ax.set_xlabel(spec.x_name or xname, fontsize=fs)
    u = next((rf.by_alias[a].unit for a in items
              if a in rf.by_alias and rf.by_alias[a].unit), "")
    ax.set_ylabel(spec.y_name or ", ".join(items) + (f" [{u}]" if u else ""),
                  fontsize=fs)
    if not compact:
        ax.set_title(spec.title, fontsize=fs + 1, fontweight="bold", loc="left")
    ax.tick_params(labelsize=max(FONT_MIN_PT, fs - 0.8),
                   pad=1 if compact else 3, length=2 if compact else 3)
    ax.grid(True, axis="y", color="#ececee", lw=0.6, zorder=0)
    for sp in ax.spines.values():
        sp.set_color("#d2d2d7")
    if legend and not compact and ax.get_legend_handles_labels()[0]:
        place_legend(ax, fs, markerscale=1.0)
    fig.tight_layout(pad=0.8 if compact else 0.9)
    keep_legends_inside(fig, ax)
    return fig


def _box_values(df: pl.DataFrame, xname: str, items: list[str], mode: str,
                excluded_keys: set[str], labels: dict[str, str]
                ) -> dict[str, list[float]]:
    """한 그룹의 프레임 → {범주: 값들}.

    `mode`가 site면 측정점 값을 그대로, 그 밖이면 (lot, wafer) 집계값 하나씩
    쓴다 — 산점도의 점 표시 방식과 같은 뜻이어야 한다. 집계일 때 범주는 그
    wafer의 **첫 값**으로 정한다(한 wafer가 두 범주에 걸치는 일은 없다:
    tracking 컬럼도 lot·wafer 단위로 붙는다).
    """
    from etreport.model import categories as cat

    cols = [c for c in items if c in df.columns]
    if not cols:
        return {}
    if excluded_keys and "key" in df.columns:
        df = df.filter(~pl.col("key").is_in(list(excluded_keys)))
    if df.is_empty():
        return {}
    keys = cat.series(df, xname, labels)
    work = df.with_columns(keys.alias("_cat"))

    if mode == "site":
        out: dict[str, list[float]] = {}
        for c in cols:
            sub = work.select(["_cat", c]).drop_nulls()
            for k, v in zip(sub["_cat"].to_list(), sub[c].to_list()):
                out.setdefault(str(k), []).append(float(v))
        return out

    agg = {"avg": pl.mean, "med": pl.median}.get(mode)
    expr = ([pl.col(c).mean().alias(c) for c in cols] if agg is pl.mean else
            [pl.col(c).median().alias(c) for c in cols] if agg is pl.median else
            [pl.col(c).std(ddof=1).alias(c) for c in cols])
    per_wafer = (work.group_by(["lot", "wafer"], maintain_order=True)
                 .agg(pl.col("_cat").first().alias("_cat"), *expr))
    out = {}
    for c in cols:
        sub = per_wafer.select(["_cat", c]).drop_nulls()
        for k, v in zip(sub["_cat"].to_list(), sub[c].to_list()):
            out.setdefault(str(k), []).append(float(v))
    return out


def _spec_box(ax, x_lo, x_hi, y_lo, y_hi) -> None:
    """축 범위가 확정된 뒤 그리도록 정보만 얹어 둔다(xy쌍마다 하나씩 쌓인다)."""
    ax._spec_bounds = [*getattr(ax, "_spec_bounds", []),
                       (x_lo, x_hi, y_lo, y_hi)]


def _spec_polygon(ax, points_at_corner: list[tuple[float, float]],
                  logx: bool = False, logy: bool = False) -> None:
    """corner 쌍으로 만든 사각 규격 창. 입력 순서와 무관하게 외곽을 잇는다.

    꼭짓점 순서는 **화면에 보이는 좌표**에서 정한다 — 로그 축이면 로그 공간,
    그리고 축마다 0~1로 맞춘 뒤 중심 둘레의 각도로 돈다. 원래 값 그대로 재면
    Idsat(수백)–Ioff(1e-9)처럼 자릿수가 다른 쌍에서 각도가 전부 0·π로 뭉개져
    변이 서로 엇갈린(나비넥타이) 사각형이 된다.
    """
    # 같은 점이 중복되면 angle 정렬 뒤 선이 되돌아가 경계가 굵어 보인다.
    points_at_corner = list(dict.fromkeys(points_at_corner))
    if len(points_at_corner) < 3:
        return

    def shown(vals: list[float], is_log: bool) -> list[float]:
        if is_log and min(vals) > 0:
            vals = [math.log10(v) for v in vals]
        lo, span = min(vals), (max(vals) - min(vals)) or 1.0
        return [(v - lo) / span for v in vals]

    sx = shown([x for x, _y in points_at_corner], logx)
    sy = shown([y for _x, y in points_at_corner], logy)
    cx, cy = fmean(sx), fmean(sy)
    ordered = [points_at_corner[i] for i in sorted(
        range(len(sx)), key=lambda i: math.atan2(sy[i] - cy, sx[i] - cx))]
    ax._spec_polygons = [*getattr(ax, "_spec_polygons", []), ordered]


def _flush_spec_box(ax) -> None:
    for b in getattr(ax, "_spec_bounds", []):
        if all(v is None for v in b):
            continue
        x_lo, x_hi, y_lo, y_hi = b
        ax0, ax1 = ax.get_xlim()
        ay0, ay1 = ax.get_ylim()
        left = x_lo if x_lo is not None else ax0
        right = x_hi if x_hi is not None else ax1
        bottom = y_lo if y_lo is not None else ay0
        top = y_hi if y_hi is not None else ay1
        ax.add_patch(Rectangle(
            (left, bottom), right - left, top - bottom,
            fill=False, edgecolor=SPEC_COLOR, linewidth=1.2,
            linestyle="-", zorder=2.2, clip_on=True))
    for points_at_corner in getattr(ax, "_spec_polygons", []):
        ax.add_patch(Polygon(
            points_at_corner, closed=True, fill=False, edgecolor=SPEC_COLOR,
            linewidth=1.2, linestyle="-", zorder=2.2, clip_on=True))
