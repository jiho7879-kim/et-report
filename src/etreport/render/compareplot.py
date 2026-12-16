"""선택 vs 나머지 비교 그림 — item 하나의 두 묶음 분포(drill-down, 2026-12-16).

상자(사분위·수염 1.5 IQR) 위에 측정점을 옆으로 흩뿌려 찍는다 — 고른 점은
선택색(캔버스 고리·wafer map과 같은 자홍), 나머지는 회색. 점이 많으면 상자만
보면 이상점 몇 개의 차이가 묻히므로 점을 버리지 않는다(렌더러 규약과 같다).
로그 item이면 y축을 log로(0 이하는 뺀다). pyplot은 쓰지 않는다.
"""
from __future__ import annotations

import numpy as np
from matplotlib.ticker import FuncFormatter

from etreport import fonts

fonts.setup_matplotlib()

SELECTED_COLOR = "#E6007E"     # plot_canvas.SELECT_COLOR와 같은 색
REST_COLOR = "#8A9099"
#: 흩뿌릴 폭(상자 폭 대비)
JITTER = 0.32


def render(fig, sel: np.ndarray, rest: np.ndarray, item: str, log: bool = False,
           title: str = "") -> None:
    from etreport.model.specs import fmt_value
    fig.clear()
    ax = fig.add_subplot(111)
    sel = np.asarray(sel, dtype=float)
    rest = np.asarray(rest, dtype=float)
    if log:
        sel, rest = sel[sel > 0], rest[rest > 0]
    groups = [("고른 점", sel, SELECTED_COLOR), ("나머지", rest, REST_COLOR)]
    rng = np.random.default_rng(0)        # 다시 그려도 점 자리가 같게
    for i, (_name, v, color) in enumerate(groups):
        if v.size == 0:
            continue
        ax.boxplot(v, positions=[i], widths=0.55, showfliers=False,
                   patch_artist=True, zorder=2,
                   boxprops={"facecolor": "none", "edgecolor": color, "lw": 1.6},
                   medianprops={"color": color, "lw": 2},
                   whiskerprops={"color": color}, capprops={"color": color})
        x = i + rng.uniform(-JITTER, JITTER, v.size)
        ax.plot(x, v, linestyle="none", marker="o", ms=3.5, alpha=0.55,
                color=color, markeredgewidth=0, zorder=3)
        mean = (10 ** np.mean(np.log10(v))) if log else float(np.mean(v))
        ax.plot([i - 0.3, i + 0.3], [mean, mean], color="#202124", lw=1,
                ls="--", zorder=4)
    ax.set_xticks([0, 1])
    ax.set_xticklabels([f"{n}\n(n={v.size:,})" for n, v, _ in groups])
    ax.set_xlim(-0.6, 1.6)
    if log:
        ax.set_yscale("log")
    ax.set_ylabel(item, fontsize=9)
    ax.set_title(title or item, fontsize=10)
    ax.tick_params(labelsize=8)
    ax.grid(axis="y", color="#E3E5E8", lw=0.6)
    ax.set_axisbelow(True)
    if not log:
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _p: fmt_value(v)))
    fig.tight_layout()
