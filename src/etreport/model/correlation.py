"""회귀 스크리닝 — 숫자 열끼리 1차 회귀를 한꺼번에 돌려 유의 인자를 줄 세운다.

**대상 하나 vs 나머지**(대상 Y를 고르면 다른 숫자 열 전부를 X로) 또는 **모든
쌍**을 맞춘다. 결과 한 줄을 고르면 탭이 그 산점도를 회귀선과 함께 그린다 —
그때 그림 위 R²가 이 표의 R²와 같아야 하므로, 이 모듈은 **그림이 하는 것과
똑같이** 맞춘다:

- **보이는 공간에서 맞춘다** — item 이름이 로그 패턴(`ranges.resolve_log`)에
  걸리면 그 축은 log10 공간이고 0 이하 값은 뺀다(`render/regression.py`와 같은
  규칙). 그래서 누설·저항처럼 자릿수가 여럿인 item도 그림대로 R²를 낸다.
- **그림에 찍히는 점만 쓴다** — `state.active()`(제외·이상치 필터 반영)에서
  보이는 그룹만. 집계 모드(wafer 평균·중앙값)면 렌더러처럼 (그룹, lot, wafer)마다
  한 점이고 x·y를 따로 집계한다(`aggregate.agg_expr`).

계산은 쌍마다 돌지 않는다. 열 묶음 두 개(X 블록·Y 블록)의 **NULL 마스크
행렬곱**으로 모든 쌍의 n·Σx·Σy·Σx²·Σy²·Σxy를 한 번에 얻는다(쌍마다 둘 다
값이 있는 행만 — pairwise complete). 값은 열 평균을 먼저 빼고 곱한다 — 1e3짜리
저항의 분산이 1e-3이면 날 값으로 제곱합을 빼는 순간 자릿수가 사라진다.

Qt를 모른다. 탭은 이 함수를 워커 스레드에서 부르기만 한다.
"""
from __future__ import annotations

import math
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
import polars as pl

from etreport.render.ranges import resolve_log
from etreport.render.regression import huber_block, quad_block

#: 맞춤에 쓸 최소 점 수 — 2~3점짜리 직선은 R²가 늘 높게 나와 맨 위를 차지한다
MIN_N = 5
#: '모든 쌍'에서 다룰 열 수 상한 — 쌍 수가 열 수의 제곱으로 는다(300열 = 4.5만 쌍)
MAX_PAIR_COLUMNS = 300
#: 표에 남길 줄 수 상한 — 정렬한 뒤 위에서부터
MAX_ROWS = 2000
#: 한 블록(행 × 열 × 8바이트)의 크기 — 블록 두 개와 그 마스크가 동시에 산다
BLOCK_BYTES = 64 * 1024 * 1024

#: 점 모드 — 탐색 탭의 [점]과 같은 값(`specs.POINT_MODES`의 앞 셋)
MODES = ("site", "avg", "med")
MODE_LABELS = ("측정점 그대로", "wafer 평균", "wafer 중앙값")
#: 모든 쌍 + 로버스트에서 다시 맞출 쌍 수 — 최소제곱 R² 순 위에서부터.
#: Huber는 반복(IRLS)이라 쌍마다 행 전체를 수십 번 훑는다(300열이면 4.5만 쌍).
MAX_ROBUST_REFIT = 2000


@dataclass
class PairResult:
    x: str
    y: str
    n: int
    slope: float
    intercept: float
    r: float
    r2: float
    p: float                 # 기울기 = 0 검정(t, 자유도 n-2) 양측 p
    logx: bool
    logy: bool
    curv: float = 0.0        # 2차일 때 x²의 계수(맞춤 공간)


@dataclass
class ScreenResult:
    rows: list[PairResult] = field(default_factory=list)
    mode: str = "site"
    target: str = ""          # 빈 값 = 모든 쌍
    method: str = "ols"       # ols | huber | quad (`specs.FIT_METHODS`)
    columns: int = 0          # 훑은 열 수
    pairs: int = 0            # 맞춘 쌍 수(MIN_N 통과)
    notes: list[str] = field(default_factory=list)


# ── 순수 계산 ────────────────────────────────────────────────────
def to_fit_space(values: np.ndarray, log: bool) -> np.ndarray:
    """그림이 보이는 공간으로 — log면 log10, 0 이하·NaN·inf는 NaN."""
    v = np.asarray(values, dtype=float)
    v = np.where(np.isfinite(v), v, np.nan)
    if log:
        with np.errstate(divide="ignore", invalid="ignore"):
            v = np.where(v > 0, np.log10(np.where(v > 0, v, 1.0)), np.nan)
    return v


def p_values(r: np.ndarray, n: np.ndarray) -> np.ndarray:
    """상관계수 r·점 수 n → 기울기 0 검정의 양측 p(자유도 n-2)."""
    from scipy.special import stdtr
    r = np.asarray(r, dtype=float)
    df = np.asarray(n, dtype=float) - 2
    with np.errstate(divide="ignore", invalid="ignore"):
        t = r * np.sqrt(df / np.maximum(1 - r * r, 0.0))
    p = 2 * stdtr(np.where(df > 0, df, 1), -np.abs(t))
    p = np.where(np.abs(r) >= 1, 0.0, p)
    return np.where(df > 0, p, np.nan)


def p_values_quad(r2: np.ndarray, n: np.ndarray) -> np.ndarray:
    """2차 회귀 전체 F 검정(분자 자유도 2, 분모 n-3)의 p."""
    from scipy.special import fdtrc
    r2 = np.asarray(r2, dtype=float)
    d2 = np.asarray(n, dtype=float) - 3
    with np.errstate(divide="ignore", invalid="ignore"):
        f = (r2 / 2) / (np.maximum(1 - r2, 0.0) / d2)
    p = fdtrc(2, np.where(d2 > 0, d2, 1), np.where(np.isfinite(f), f, 0.0))
    p = np.where(r2 >= 1, 0.0, p)
    return np.where(d2 > 0, p, np.nan)


def method_stats(xb: np.ndarray, yb: np.ndarray, method: str
                 ) -> dict[str, np.ndarray]:
    """맞춤 방식별 블록 통계 — 렌더러(`regression.fit_line`)와 같은 함수를 쓴다.

    huber는 Y가 한 열일 때만(IRLS 가중치가 쌍마다 행 전체라서) — 여러 열이면
    최소제곱으로 두고 `screen`이 위 쌍만 다시 맞춘다.
    """
    if method == "quad":
        q = quad_block(xb, yb)
        return {"n": q["n"], "slope": q["a1"], "intercept": q["a0"],
                "curv": q["a2"], "r2": q["r2"], "r": np.sqrt(q["r2"])}
    if method == "huber" and yb.shape[1] == 1:
        h = huber_block(xb, yb[:, 0])
        return {k: v[:, None] for k, v in h.items()}
    return block_stats(xb, yb)


def block_stats(xb: np.ndarray, yb: np.ndarray) -> dict[str, np.ndarray]:
    """X 블록(행 × kx)·Y 블록(행 × ky) → 쌍마다 (kx × ky) 회귀 통계.

    입력은 이미 맞춤 공간(`to_fit_space`)이고 NaN은 '값 없음'이다. 쌍마다 둘 다
    값이 있는 행만 쓴다. 반환: n·slope·intercept·r·r2(정의되지 않으면 NaN).
    """
    mx = np.isfinite(xb)
    my = np.isfinite(yb)
    # 열 평균을 빼 두면 제곱합 뺄셈에서 자릿수가 사라지지 않는다(쌍 평균은 뒤에서)
    with warnings.catch_warnings():          # 값이 하나도 없는 열 — 0으로 둔다
        warnings.simplefilter("ignore", RuntimeWarning)
        cx = np.nanmean(np.where(mx, xb, np.nan), axis=0)
        cy = np.nanmean(np.where(my, yb, np.nan), axis=0)
    cx = np.where(np.isfinite(cx), cx, 0.0)
    cy = np.where(np.isfinite(cy), cy, 0.0)
    x0 = np.where(mx, xb - cx, 0.0)
    y0 = np.where(my, yb - cy, 0.0)
    fx, fy = mx.astype(float), my.astype(float)
    n = fx.T @ fy
    sx = x0.T @ fy
    sy = fx.T @ y0
    sxx = (x0 * x0).T @ fy
    syy = fx.T @ (y0 * y0)
    sxy = x0.T @ y0
    with np.errstate(divide="ignore", invalid="ignore"):
        Sxx = sxx - sx * sx / n
        Syy = syy - sy * sy / n
        Sxy = sxy - sx * sy / n
        slope = Sxy / Sxx
        mean_x = sx / n + cx[:, None]
        mean_y = sy / n + cy[None, :]
        intercept = mean_y - slope * mean_x
        r = Sxy / np.sqrt(Sxx * Syy)
    tiny = 1e-12
    bad = ~(Sxx > tiny * np.maximum(sxx, tiny)) | ~(Syy > tiny * np.maximum(syy, tiny))
    r = np.clip(np.where(bad, np.nan, r), -1.0, 1.0)
    slope = np.where(bad, np.nan, slope)
    intercept = np.where(bad, np.nan, intercept)
    return {"n": n.astype(int), "slope": slope, "intercept": intercept,
            "r": r, "r2": r * r}


def formula_ancestors(rf) -> dict[str, set[str]]:
    """ADDP alias → 그 수식이 (연쇄로) 기대는 alias 전부.

    `Idsat N/P = {Idsat N SVT}/{Idsat P}`는 Idsat N SVT와 당연히 상관이 높다 —
    측정이 아니라 **정의**가 만든 상관이라 유의 인자 목록 맨 위를 차지하면 안 된다.
    """
    import re
    ref = re.compile(r"\{([^{}]+)\}")
    direct = {r.alias: set(ref.findall(r.formula or ""))
              for r in getattr(rf, "rules", []) if r.category == "ADDP"}
    out: dict[str, set[str]] = {}

    def walk(a: str, seen: set[str]) -> set[str]:
        if a in out:
            return out[a]
        acc: set[str] = set()
        for d in direct.get(a, ()):
            if d in seen:                 # 순환은 validate가 이미 뺐다 — 방어만
                continue
            acc |= {d} | walk(d, seen | {d})
        out[a] = acc
        return acc

    for a in direct:
        walk(a, {a})
    return out


def linked(a: str, b: str, anc: dict[str, set[str]]) -> bool:
    """한쪽이 다른 쪽의 수식 재료인가(연쇄 포함)."""
    return a in anc.get(b, ()) or b in anc.get(a, ())


def siblings(a: str, b: str, anc: dict[str, set[str]]) -> bool:
    """둘 다 수식(ADDP)이고 재료를 하나라도 함께 쓰는가(연쇄 포함).

    `Vt 편차 근사 = Sqrt(Abs({Vt delta N}))`와 `Exp 항 = Exp(-{Vt delta N}*10)`는
    서로 재료는 아니지만 같은 값의 두 변환이라 R²가 1에 붙는다.
    """
    return bool(anc.get(a)) and bool(anc.get(b)) and bool(anc[a] & anc[b])


# ── 상태 위에서 ──────────────────────────────────────────────────
def candidates(state) -> list[str]:
    """스크리닝 대상이 될 수 있는 숫자 열 — **지금 값을 읽을 수 있는 것**만.

    산점도 축 후보(`state.value_columns()`)에서 메모리·작업 세트에 있는 item과
    붙여 둔 계측 열만 남긴다. DB에만 있는 item(작업 세트 상한을 넘는 큰 DB)을
    여기서 읽으면 수천 열을 메모리에 올리게 되므로 넣지 않는다.
    """
    from etreport.data import loader
    if state.data is None:
        return []
    readable = set(loader.value_items(state))
    cols = state.data.columns
    readable |= {c for c in getattr(state, "met_columns", ()) if c in cols}
    out = [c for c in state.value_columns() if c in readable]
    out += [c for c in loader.value_items(state) if c not in out]
    return list(dict.fromkeys(out))


def plot_frame(state) -> pl.DataFrame:
    """그림에 찍힐 행 — `active()`에서 보이는 그룹만(렌더러와 같은 기준)."""
    df = state.active()
    if state.groups and "gid" in df.columns:
        shown = [g.gid for g in state.groups if g.visible]
        df = df.filter(pl.col("gid").is_in(shown))
    return df


def _columns_block(state, base: pl.DataFrame, names: list[str], mode: str,
                   logs: dict[str, bool]) -> np.ndarray:
    """`names` 열을 (행 × 열) 맞춤 공간 행렬로 — 값은 그 열만 읽는다."""
    from etreport.data import loader
    from etreport.model.aggregate import agg_expr
    df = loader.with_values(state, base, names)
    if mode != "site":
        keys = [k for k in ("gid", "lot", "wafer") if k in df.columns]
        df = df.group_by(keys, maintain_order=True).agg(
            [agg_expr(mode, c).alias(c) for c in names])
    out = np.empty((df.height, len(names)), dtype=float)
    for j, c in enumerate(names):
        col = df[c] if c in df.columns else pl.Series([None] * df.height)
        out[:, j] = to_fit_space(col.cast(pl.Float64, strict=False)
                                 .to_numpy(), logs[c])
    return out


def _blocks(names: list[str], rows: int) -> list[list[str]]:
    per = max(1, BLOCK_BYTES // (8 * max(1, rows)))
    return [names[i:i + per] for i in range(0, len(names), per)]


def screen(state, target: str = "", cols: list[str] | None = None,
           mode: str = "site", min_n: int = MIN_N,
           skip_linked: bool = True,
           method: str = "ols",
           skip_siblings: bool = False,
           base: pl.DataFrame | None = None,
           report: Callable[[int, int, str], None] | None = None
           ) -> ScreenResult:
    """회귀 스크리닝. `target`을 주면 그 열 vs 나머지, 비우면 모든 쌍.

    `method`는 ols·huber·quad — 줄을 고르면 그림이 같은 방식으로 맞춘다.
    `skip_siblings`면 재료를 함께 쓰는 수식끼리의 쌍도 뺀다.
    `skip_linked`면 한쪽이 다른 쪽의 ADDP 수식 재료인 쌍(정의가 만든 상관)을 뺀다.
    `base`는 그림에 찍힐 키 프레임(없으면 `plot_frame(state)`) — 탭은 UI
    스레드에서 만들어 넘기고 이 함수만 워커에서 돈다. 정렬은 R² 내림차순
    (같으면 p 오름차순). 측정점 수가 많으면 p가 전부 0에 붙어 순위를 가르지
    못하므로 효과 크기(R²)가 먼저다.
    """
    from etreport.model.specs import FIT_METHODS
    res = ScreenResult(mode=mode if mode in MODES else "site", target=target,
                       method=method if method in FIT_METHODS else "ols")
    mode, method = res.mode, res.method
    if base is None:
        base = plot_frame(state)
    names = list(dict.fromkeys(cols if cols is not None else candidates(state)))
    if base is None or base.is_empty() or len(names) < 2:
        res.notes.append("숫자 열이 둘 이상 있고 그려질 점이 있어야 합니다")
        return res
    patterns = list(getattr(state, "log_patterns", []) or [])
    logs = {c: resolve_log("auto", [c], patterns) for c in names}

    if target:
        if target not in names:
            res.notes.append(f"'{target}'은(는) 읽을 수 있는 숫자 열이 아닙니다")
            return res
        xs = [c for c in names if c != target]
        ys = [target]
    else:
        if len(names) > MAX_PAIR_COLUMNS:
            res.notes.append(f"모든 쌍은 열 {MAX_PAIR_COLUMNS}개까지 — 앞의 "
                             f"{MAX_PAIR_COLUMNS}개만 봅니다(전체 {len(names)}개). "
                             "대상을 하나 고르면 전부 봅니다")
            names = names[:MAX_PAIR_COLUMNS]
        xs = ys = names
    res.columns = len(names)
    anc = formula_ancestors(state.rf) if (skip_linked or skip_siblings) else {}
    n_linked = n_sib = 0

    rows_n = base.height
    xblocks = _blocks(xs, rows_n)
    yblocks = [ys] if target else xblocks
    # 모든 쌍은 위 삼각(블록 i ≤ j)만 — 같은 쌍을 두 번 세지 않는다
    jobs = [(i, j) for i in range(len(xblocks)) for j in range(len(yblocks))
            if target or i <= j]
    found: list[PairResult] = []
    cache: dict[int, np.ndarray] = {}
    ycache: np.ndarray | None = None
    for done, (i, j) in enumerate(jobs):
        if report is not None:
            report(done, len(jobs), f"블록 {done + 1}/{len(jobs)}")
        if i not in cache:
            cache.clear()                # 바깥 루프가 i라 i 블록 하나만 붙잡는다
            cache[i] = _columns_block(state, base, xblocks[i], mode, logs)
        xb = cache[i]
        if target:
            if ycache is None:
                ycache = _columns_block(state, base, ys, mode, logs)
            yb = ycache
        else:
            yb = xb if i == j else _columns_block(state, base, yblocks[j],
                                                  mode, logs)
        st = method_stats(xb, yb, method)
        xn, yn = xblocks[i], yblocks[j]
        for a in range(len(xn)):
            for b in range(len(yn)):
                if not target and (i == j and b <= a):
                    continue
                n = int(st["n"][a, b])
                r = float(st["r"][a, b])
                if n < min_n or not math.isfinite(r):
                    continue
                if skip_linked and linked(xn[a], yn[b], anc):
                    n_linked += 1
                    continue
                if skip_siblings and siblings(xn[a], yn[b], anc):
                    n_sib += 1
                    continue
                found.append(PairResult(
                    x=xn[a], y=yn[b], n=n, slope=float(st["slope"][a, b]),
                    intercept=float(st["intercept"][a, b]), r=r,
                    r2=float(st["r2"][a, b]), p=math.nan, logx=logs[xn[a]],
                    logy=logs[yn[b]],
                    curv=float(st["curv"][a, b]) if "curv" in st else 0.0))
    if n_linked:
        res.notes.append(f"계산항목 쌍 {n_linked}개는 뺐습니다"
                         "(한쪽이 다른 쪽의 ADDP 수식 재료)")
    if n_sib:
        res.notes.append(f"R² 1에 붙는 수식끼리의 쌍 {n_sib}개는 뺐습니다"
                         "(재료를 함께 쓰는 ADDP)")
    if method == "huber" and not target and found:
        found = _robust_refit(state, base, found, mode, logs, min_n, res)
    if report is not None:
        report(len(jobs), len(jobs), "정렬")
    if found:
        ns = np.array([f.n for f in found])
        ps = (p_values_quad(np.array([f.r2 for f in found]), ns)
              if method == "quad" else p_values(np.array([f.r for f in found]), ns))
        for f, p in zip(found, ps):
            f.p = float(p)
    found.sort(key=lambda f: (-f.r2, f.p if math.isfinite(f.p) else 1.0))
    res.pairs = len(found)
    if len(found) > MAX_ROWS:
        res.notes.append(f"쌍 {len(found):,}개 중 위 {MAX_ROWS:,}개만 표에 남깁니다")
        found = found[:MAX_ROWS]
    res.rows = found
    return res


def _robust_refit(state, base, found: list[PairResult], mode: str,
                  logs: dict[str, bool], min_n: int,
                  res: ScreenResult) -> list[PairResult]:
    """모든 쌍 + 로버스트 — 최소제곱 R² 위 `MAX_ROBUST_REFIT`쌍만 Huber로 다시 맞춘다.

    나머지는 표에서 뺀다(한 표에 두 방식이 섞이면 R²를 나란히 비교할 수 없다).
    """
    found.sort(key=lambda f: -f.r2)
    keep = found[:MAX_ROBUST_REFIT]
    if len(found) > len(keep):
        res.notes.append(f"로버스트는 최소제곱 R² 위 {len(keep):,}쌍만 다시 맞췄습니다"
                         f"(전체 {len(found):,}쌍). 대상 Y를 고르면 전부 맞춥니다")
    by_y: dict[str, list[PairResult]] = {}
    for f in keep:
        by_y.setdefault(f.y, []).append(f)
    out: list[PairResult] = []
    for y, rows in by_y.items():
        xs = [f.x for f in rows]
        block = _columns_block(state, base, [y, *xs], mode, logs)
        h = huber_block(block[:, 1:], block[:, 0])
        for k, f in enumerate(rows):
            if int(h["n"][k]) < min_n or not math.isfinite(float(h["r2"][k])):
                continue
            f.slope, f.intercept = float(h["slope"][k]), float(h["intercept"][k])
            f.r2, f.r, f.n = float(h["r2"][k]), float(h["r"][k]), int(h["n"][k])
            out.append(f)
    return out


def plot_spec(row: PairResult, mode: str, method: str = "ols"):
    """결과 한 줄 → 그 산점도의 PlotSpec. 회귀선은 '전체 하나'(표의 R²와 같은 맞춤)."""
    from etreport.model.specs import PlotSpec
    return PlotSpec(title=f"{row.y} vs {row.x}", x=row.x, y=row.y,
                    type="scatter", mode=mode, fit=True, fit_r2=True,
                    fit_eq=True, fit_scope="all", fit_method=method)


def report_pages(rows: list[PairResult], mode: str, method: str,
                 start: int, title: str) -> list:
    """결과 줄 → 리포트 **새 페이지**들(6슬롯씩, 순서 그대로).

    있는 슬롯을 덮지 않고 뒤에 페이지를 더한다 — 템플릿으로 짜 둔 리포트를
    건드리지 않는다. PPT는 리포트 페이지에서 만들어지므로 그대로 따라간다.
    """
    from etreport.model.specs import PageSpec
    pages = []
    for k in range(0, len(rows), 6):
        chunk = rows[k:k + 6]
        no = start + len(pages)
        total = (len(rows) + 5) // 6
        name = title if total == 1 else f"{title} ({len(pages) + 1}/{total})"
        page = PageSpec(number=no, title=name)
        for i, f in enumerate(chunk):
            page.slots[i] = plot_spec(f, mode, method)
        pages.append(page)
    return pages


def fmt_p(p: float) -> str:
    if not math.isfinite(p):
        return "—"
    if p == 0:
        return "<1e-300"
    return f"{p:.2e}" if p < 1e-3 else f"{p:.4f}"


def to_tsv(res: ScreenResult, rows: list[PairResult] | None = None) -> str:
    """결과 표를 엑셀에 붙일 TSV로. `rows`를 주면 그 줄만(화면에서 거른 결과)."""
    head = ["순위", "Y", "X", "R²", "r", "기울기", "절편", "p", "n", "log x", "log y"]
    lines = ["\t".join(head)]
    for i, f in enumerate(res.rows if rows is None else rows, 1):
        lines.append("\t".join(map(str, [
            i, f.y, f.x, f"{f.r2:.4f}", f"{f.r:.4f}", f"{f.slope:.6g}",
            f"{f.intercept:.6g}", fmt_p(f.p), f.n,
            "Y" if f.logx else "", "Y" if f.logy else ""])))
    return "\n".join(lines)


# ── 결과 거르기 ──────────────────────────────────────────────────
#: 표 열 이름 → 결과 값. 화면 머리글·열 필터·복사가 같은 이름을 쓴다.
FILTER_COLUMNS = ("Y", "X", "R²", "|r|", "r", "기울기", "p", "n")
TEXT_COLUMNS = ("Y", "X")
#: 글자 열 연산 — `*`는 아무 글자(와일드카드)
TEXT_OPS = ("포함", "같음", "다름", "시작", "끝", "미포함")
#: 숫자 열 연산
NUM_OPS = (">=", ">", "<=", "<", "=", "≠")


def column_value(row: PairResult, col: str):
    return {"Y": row.y, "X": row.x, "R²": row.r2, "|r|": abs(row.r),
            "r": row.r, "기울기": row.slope, "p": row.p, "n": row.n}[col]


def wildcard_match(pattern: str, text: str, whole: bool = False) -> bool:
    """`*`(아무 글자)·`?`(한 글자) 와일드카드, 대소문자 무시.

    `whole`이 아니면 **어디든 들어 있으면** 맞는다 — `AA*S*`는 AA 뒤 어딘가에
    S가 있는 이름. 와일드카드가 없으면 그냥 '포함'이다.
    """
    import fnmatch
    p, t = pattern.strip().casefold(), (text or "").casefold()
    if not p:
        return True
    if not whole:
        p = f"*{p.strip('*')}*" if p.strip("*") else "*"
    return fnmatch.fnmatchcase(t, p)


def _num(text: str) -> float | None:
    try:
        return float(str(text).strip().replace(",", ""))
    except ValueError:
        return None


@dataclass(frozen=True)
class RowFilter:
    column: str
    op: str
    value: str

    def label(self) -> str:
        return f"{self.column} {self.op} {self.value}"

    def valid(self) -> bool:
        if self.column not in FILTER_COLUMNS:
            return False
        if self.column in TEXT_COLUMNS:
            return self.op in TEXT_OPS
        return self.op in NUM_OPS and _num(self.value) is not None

    def test(self, row: PairResult) -> bool:
        v = column_value(row, self.column)
        if self.column in TEXT_COLUMNS:
            s, q = str(v), self.value
            if self.op == "포함":
                return wildcard_match(q, s)
            if self.op == "미포함":
                return not wildcard_match(q, s)
            if self.op == "같음":
                return wildcard_match(q, s, whole=True)
            if self.op == "다름":
                return not wildcard_match(q, s, whole=True)
            if self.op == "시작":
                return wildcard_match(q.rstrip("*") + "*", s, whole=True)
            if self.op == "끝":
                return wildcard_match("*" + q.lstrip("*"), s, whole=True)
            return True
        q = _num(self.value)
        if q is None:
            return True
        x = float(v)
        if not math.isfinite(x):
            return False
        return {">=": x >= q, ">": x > q, "<=": x <= q, "<": x < q,
                "=": math.isclose(x, q, rel_tol=1e-9, abs_tol=1e-12),
                "≠": not math.isclose(x, q, rel_tol=1e-9, abs_tol=1e-12)
                }[self.op]


def keep_row(row: PairResult, search: str = "",
             filters: tuple[RowFilter, ...] | list[RowFilter] = ()) -> bool:
    """검색어(X·Y 어느 쪽이든 와일드카드로 맞으면)와 열 필터 전부(AND)."""
    if search.strip() and not (wildcard_match(search, row.x)
                               or wildcard_match(search, row.y)):
        return False
    return all(f.test(row) for f in filters if f.valid())
