"""회귀선 — 그룹마다 1차 최소제곱, **그림이 보이는 공간에서** 맞춘다.

로그 축은 값이 아니라 log10(값)이 눈금 위에 고르게 놓인 공간이다. 원래 값으로
직선을 맞춰 로그 축에 그리면 곡선이 되어 점 무리와 어긋나고, R²도 그림과 다른
것을 말한다. 그래서 축마다 log면 log10을 먼저 걸고(0 이하 값은 그 축에 찍히지
않으므로 맞춤에서도 뺀다), 그 공간에서 `v = a·u + b`를 맞춘 뒤 선을 다시 원래
값으로 돌려 그린다 — log-log면 log10(y) = a·log10(x) + b, 즉 거듭제곱 법칙이다.

화면과 PPT가 같은 렌더러를 타므로 이 모듈도 한 곳이다(`mpl_renderer`가 부른다).
LOG는 이 앱 전체에서 상용로그(밑 10)다 — 리포메터 `LOG`와 같은 뜻.

**맞춤 방식**(`specs.FIT_METHODS`, 2026-12-16): `ols`(최소제곱 1차, 기본) ·
`huber`(이상치에 강한 1차 — Huber IRLS, c=1.345, 척도는 잔차 MAD) · `quad`(2차
최소제곱). 회귀 스크리닝(`model/correlation.py`)도 **같은 함수**(`huber_block`·
`quad_block`)로 계산한다 — 표의 R²와 그림의 R²가 한 코드에서 나온다.
huber의 R²는 마지막 가중치로 잰 **가중 R²**다(이상치가 R²를 끌어내리지 않게).
"""
from __future__ import annotations

import math
import warnings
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
    method: str = "ols"     # ols | huber | quad
    curv: float = 0.0       # quad: v = curv·u² + slope·u + intercept


#: Huber 조율 상수 — 정규 오차에서 최소제곱 효율 95%(관례값)
HUBER_C = 1.345
HUBER_ITER = 50


def _centered(a: np.ndarray, m: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """열마다 마스크 평균을 빼 둔다(값이 없는 열은 0) — 제곱합의 자릿수 보존."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        c = np.nanmean(np.where(m, a, np.nan), axis=0)
    c = np.where(np.isfinite(c), c, 0.0)
    return np.where(m, a - c, 0.0), c


def quad_block(xb: np.ndarray, yb: np.ndarray) -> dict[str, np.ndarray]:
    """2차 최소제곱 `y = a2·x² + a1·x + a0`을 (kx × ky) 모든 쌍에 한 번에.

    입력은 맞춤 공간, NaN = 값 없음, 쌍마다 둘 다 있는 행만(pairwise complete).
    x는 열마다 표준화해(z) 거듭제곱 합의 자릿수를 지키고, 정규방정식 3×3을
    쌍마다 푼 뒤 원래 x의 계수로 되돌린다. 반환: n·a2·a1·a0·r2(못 풀면 NaN).
    """
    mx, my = np.isfinite(xb), np.isfinite(yb)
    x0, cx = _centered(xb, mx)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        sd = np.sqrt(np.nanmean(np.where(mx, x0 * x0, np.nan), axis=0))
    sd = np.where(np.isfinite(sd) & (sd > 0), sd, 1.0)
    z = x0 / sd
    y0, cy = _centered(yb, my)
    fx, fy = mx.astype(float), my.astype(float)
    z2 = z * z
    S = [fx.T @ fy, z.T @ fy, z2.T @ fy, (z2 * z).T @ fy, (z2 * z2).T @ fy]
    T = [fx.T @ y0, z.T @ y0, z2.T @ y0]
    Q = fx.T @ (y0 * y0)
    A = np.stack([np.stack([S[0], S[1], S[2]], -1),
                  np.stack([S[1], S[2], S[3]], -1),
                  np.stack([S[2], S[3], S[4]], -1)], -2)
    B = np.stack(T, -1)
    n = S[0]
    with np.errstate(divide="ignore", invalid="ignore"):
        det = np.linalg.det(A)
        scale = np.abs(S[0] * S[2] * S[4])
        bad = ~(n >= 3) | ~(np.abs(det) > 1e-10 * np.maximum(scale, 1e-300))
        A = np.where(bad[..., None, None], np.eye(3), A)
        b = np.linalg.solve(A, B[..., None])[..., 0]
        b0, b1, b2 = b[..., 0], b[..., 1], b[..., 2]
        sse = Q - (b0 * T[0] + b1 * T[1] + b2 * T[2])
        sst = Q - T[0] * T[0] / n
        r2 = np.clip(1 - sse / sst, 0.0, 1.0)
    r2 = np.where(bad | ~(sst > 1e-12 * np.maximum(Q, 1e-300)), np.nan, r2)
    c, s_ = cx[:, None], sd[:, None]
    a2 = b2 / s_ ** 2
    a1 = b1 / s_ - 2 * b2 * c / s_ ** 2
    a0 = b0 - b1 * c / s_ + b2 * c * c / s_ ** 2 + cy[None, :]
    nan = np.where(bad, np.nan, 1.0)
    return {"n": n.astype(int), "a2": a2 * nan, "a1": a1 * nan,
            "a0": a0 * nan, "r2": r2}


def huber_block(xb: np.ndarray, y: np.ndarray) -> dict[str, np.ndarray]:
    """Huber 로버스트 1차 회귀를 X 열마다(대상 y 하나) 한 번에 — IRLS.

    시작은 최소제곱, 척도는 잔차 |r|의 중앙값/0.6745(MAD), 가중치는
    min(1, c·s/|r|). 기울기가 더 움직이지 않으면 멈춘다. 반환: n·slope·
    intercept·r2(가중 R²)·r(가중 상관, 부호 = 기울기).
    """
    y = np.asarray(y, dtype=float).reshape(-1)
    m = np.isfinite(xb) & np.isfinite(y)[:, None]
    u, cu = _centered(xb, m)
    yy = np.where(np.isfinite(y), y, np.nan)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        cv = np.nanmean(np.where(m, yy[:, None], np.nan), axis=0)
    cv = np.where(np.isfinite(cv), cv, 0.0)
    v = np.where(m, yy[:, None] - cv, 0.0)
    w = m.astype(float)
    n = w.sum(axis=0)
    a = np.full(xb.shape[1], np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        for _ in range(HUBER_ITER):
            W = w.sum(axis=0)
            ub = (w * u).sum(axis=0) / W
            vb = (w * v).sum(axis=0) / W
            du, dv = u - ub, v - vb
            suu = (w * du * du).sum(axis=0)
            new = (w * du * dv).sum(axis=0) / suu
            b = vb - new * ub
            r = np.where(m, v - (new * u + b), np.nan)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                s = np.nanmedian(np.abs(r), axis=0) / 0.6745
            s = np.where(np.isfinite(s) & (s > 0), s, 1e-300)
            ar = np.abs(np.where(m, r, 0.0))
            w = np.where(m, np.minimum(1.0, HUBER_C * s / np.maximum(ar, 1e-300)),
                         0.0)
            done = np.all(~np.isfinite(new) | (np.abs(new - a)
                                                <= 1e-12 * (1 + np.abs(new))))
            a = new
            if done:
                break
        W = w.sum(axis=0)
        ub = (w * u).sum(axis=0) / W
        vb = (w * v).sum(axis=0) / W
        b = vb - a * ub
        res = np.where(m, v - (a * u + b), 0.0)
        sse = (w * res * res).sum(axis=0)
        sst = (w * (v - vb) ** 2).sum(axis=0)
        suu = (w * (u - ub) ** 2).sum(axis=0)
        r2 = np.clip(1 - sse / sst, 0.0, 1.0)
    bad = ~(n >= 2) | ~(suu > 0) | ~(sst > 0) | ~np.isfinite(a)
    r2 = np.where(bad, np.nan, r2)
    a = np.where(bad, np.nan, a)
    intercept = np.where(bad, np.nan, b + cv - a * cu)
    return {"n": n.astype(int), "slope": a, "intercept": intercept,
            "r2": r2, "r": np.sign(a) * np.sqrt(r2)}


def fit_line(xs, ys, logx: bool = False, logy: bool = False,
             method: str = "ols") -> Fit | None:
    """(x, y) → Fit. 쓸 수 있는 점이 2개 미만이거나 x가 전부 같으면 None.

    NULL·NaN·inf는 뺀다. 로그 축이면 그 축의 0 이하 값도 뺀다(그려지지도 않는다).
    `method`는 ols·huber·quad(위 모듈 설명).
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
    if method in ("huber", "quad"):
        if method == "quad":
            q = quad_block(u[:, None], v[:, None])
            a2, a1, a0, r2q = (float(q[k][0, 0]) for k in ("a2", "a1", "a0", "r2"))
            if not math.isfinite(a1):
                return None
            return Fit(slope=a1, intercept=a0,
                       r2=r2q if math.isfinite(r2q) else None, n=int(x.size),
                       logx=logx, logy=logy, u_lo=float(u.min()),
                       u_hi=float(u.max()), method="quad", curv=a2)
        h = huber_block(u[:, None], v)
        a, b, r2h = (float(h[k][0]) for k in ("slope", "intercept", "r2"))
        if not math.isfinite(a):
            return None
        return Fit(slope=a, intercept=b, r2=r2h if math.isfinite(r2h) else None,
                   n=int(x.size), logx=logx, logy=logy, u_lo=float(u.min()),
                   u_hi=float(u.max()), method="huber")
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
    v = fit.curv * u * u + fit.slope * u + fit.intercept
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
    if fit.method == "quad":
        s1 = "-" if fit.slope < 0 else "+"
        return (f"{ys} = {_num(fit.curv)}·{xs}² {s1} {_num(abs(fit.slope))}·{xs}"
                f" {sign} {_num(abs(b))}")
    return f"{ys} = {_num(fit.slope)}·{xs} {sign} {_num(abs(b))}"


def r2_text(fit: Fit) -> str:
    tag = "(가중) " if fit.method == "huber" else ""
    return f"R² {tag}= —" if fit.r2 is None else f"R² {tag}= {fit.r2:.3f}"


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
