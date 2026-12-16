"""회귀선 — 그룹마다 1차 최소제곱, **그림이 보이는 공간에서** 맞춘다.

로그 축은 값이 아니라 log10(값)이 눈금 위에 고르게 놓인 공간이다. 원래 값으로
직선을 맞춰 로그 축에 그리면 곡선이 되어 점 무리와 어긋나고, R²도 그림과 다른
것을 말한다. 그래서 축마다 log면 log10을 먼저 걸고(0 이하 값은 그 축에 찍히지
않으므로 맞춤에서도 뺀다), 그 공간에서 `v = a·u + b`를 맞춘 뒤 선을 다시 원래
값으로 돌려 그린다 — log-log면 log10(y) = a·log10(x) + b, 즉 거듭제곱 법칙이다.

화면과 PPT가 같은 렌더러를 타므로 이 모듈도 한 곳이다(`mpl_renderer`가 부른다).
LOG는 이 앱 전체에서 상용로그(밑 10)다 — 리포메터 `LOG`와 같은 뜻.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

#: 선을 그릴 표본 수 — 로그 공간에서 돌려 그리면 원래 공간에서는 곡선일 수
#: 있어(한쪽 축만 log) 점 두 개로는 부족하다.
LINE_SAMPLES = 64


@dataclass
class Fit:
    slope: float
    intercept: float
    r2: float | None        # 맞춘 공간에서의 결정계수. y가 전부 같으면 None
    n: int                  # 맞춤에 쓴 점 수
    logx: bool
    logy: bool
    u_lo: float             # 맞춘 공간의 x 범위(선을 데이터 범위에만 긋는다)
    u_hi: float


def fit_line(xs, ys, logx: bool = False, logy: bool = False) -> Fit | None:
    """(x, y) → Fit. 쓸 수 있는 점이 2개 미만이거나 x가 전부 같으면 None.

    NULL·NaN·inf는 뺀다. 로그 축이면 그 축의 0 이하 값도 뺀다(그려지지도 않는다).
    """
    x = np.asarray(xs, dtype=float)       # None → NaN
    y = np.asarray(ys, dtype=float)
    if x.shape != y.shape or x.size == 0:
        return None
    ok = np.isfinite(x) & np.isfinite(y)
    if logx:
        ok &= x > 0
    if logy:
        ok &= y > 0
    x, y = x[ok], y[ok]
    if x.size < 2:
        return None
    u = np.log10(x) if logx else x
    v = np.log10(y) if logy else y
    um, vm = u.mean(), v.mean()
    sxx = float(((u - um) ** 2).sum())
    if not sxx > 0 or not math.isfinite(sxx):
        return None
    sxy = float(((u - um) * (v - vm)).sum())
    a = sxy / sxx
    b = float(vm - a * um)
    sst = float(((v - vm) ** 2).sum())
    if sst > 0:
        sse = float(((v - (a * u + b)) ** 2).sum())
        r2: float | None = max(0.0, 1.0 - sse / sst)
    else:
        r2 = None
    return Fit(slope=a, intercept=b, r2=r2, n=int(x.size), logx=logx,
               logy=logy, u_lo=float(u.min()), u_hi=float(u.max()))


def line_points(fit: Fit, samples: int = LINE_SAMPLES
                ) -> tuple[np.ndarray, np.ndarray]:
    """맞춘 직선을 **원래 값 공간**의 좌표로 — 축에 그대로 그리면 직선으로 보인다."""
    u = np.linspace(fit.u_lo, fit.u_hi, max(2, samples))
    v = fit.slope * u + fit.intercept
    xs = np.power(10.0, u) if fit.logx else u
    ys = np.power(10.0, v) if fit.logy else v
    return xs, ys


def _num(v: float) -> str:
    """계수 표기 — 자릿수가 크게 다른 ET 값(1e-12 누설·1e3 저항)을 다 읽게 4유효숫자."""
    if v == 0:
        return "0"
    a = abs(v)
    if 1e-3 <= a < 1e5:
        return f"{v:.4g}"
    return f"{v:.3e}"


def equation(fit: Fit) -> str:
    """보이는 공간 그대로의 식 — `log(y) = 1.02·log(x) - 3.1`.

    log-log를 `y = 10^b·x^a`로 바꿔 적을 수도 있지만, 축과 같은 공간의 식이어야
    기울기를 그림에서 바로 읽을 수 있다. log는 상용로그(밑 10).
    """
    xs = "log(x)" if fit.logx else "x"
    ys = "log(y)" if fit.logy else "y"
    b = fit.intercept
    sign = "-" if b < 0 else "+"
    return f"{ys} = {_num(fit.slope)}·{xs} {sign} {_num(abs(b))}"


def r2_text(fit: Fit) -> str:
    return "R² = —" if fit.r2 is None else f"R² = {fit.r2:.3f}"


def label(fit: Fit, show_r2: bool, show_eq: bool, name: str = "") -> str:
    """그림 안에 적을 한 줄 — 이름(그룹이 여럿일 때)·식·R²."""
    parts = []
    if show_eq:
        parts.append(equation(fit))
    if show_r2:
        parts.append(r2_text(fit))
    if not parts:
        return ""
    text = "   ".join(parts)
    return f"{name}: {text}" if name else text
