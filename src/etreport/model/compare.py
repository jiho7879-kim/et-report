"""선택 vs 나머지 비교 — 고른 점이 나머지와 어느 item에서 다른가(2026-12-16 요청).

drill-down 메뉴의 [선택 vs 나머지 비교]가 부른다. 그림에 찍힌 점(`plot_frame`)을
**고른 점**과 **나머지**로 나눠, 읽을 수 있는 숫자 열(`correlation.candidates`)
전부에 대해 두 묶음의 차이를 재고 **효과 크기 |d|가 큰 순서**로 줄 세운다 —
불량 점을 고르면 그 원인 후보 item이 맨 위로 올라온다.

- **보이는 공간에서 잰다** — 로그 패턴 item은 log10 공간(0 이하 제외). 회귀
  스크리닝·그림과 같은 규칙이라, 자릿수가 여럿인 누설도 그림에서 보이는 만큼의
  차이로 순위가 매겨진다. 평균은 원래 단위로 돌려 적는다(로그 item은 기하평균).
- **효과 크기 d** = (선택 평균 − 나머지 평균) / 합동 표준편차(Cohen's d).
  측정점이 수만 개면 p가 전부 0에 붙어 순위를 가르지 못하므로 정렬은 |d|가 먼저,
  같으면 p(Welch t 검정, 양측).
- 측정점 단위다(집계하지 않는다) — 선택이 측정점 단위이기 때문이다.
- 값은 열 묶음(`correlation.BLOCK_BYTES`) 단위로 읽는다 — item 수천 개도 한 번에
  메모리에 올리지 않는다.

Qt를 모른다.
"""
from __future__ import annotations

import math
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
import polars as pl

from etreport.model import correlation as corr
from etreport.render.ranges import resolve_log

#: 한쪽 묶음에 이만큼은 값이 있어야 비교한다(표준편차가 의미를 가지려면)
MIN_N = 3


@dataclass
class CompareRow:
    item: str
    n_sel: int
    n_rest: int
    mean_sel: float          # 원래 단위(로그 item은 기하평균)
    mean_rest: float
    d: float                 # 효과 크기(보이는 공간)
    p: float                 # Welch t 양측 p
    log: bool

    @property
    def diff_text(self) -> str:
        """차이 — 로그 item은 배수(×), 아니면 뺄셈."""
        from etreport.model.specs import fmt_value
        if self.log:
            if self.mean_rest > 0 and math.isfinite(self.mean_sel):
                return f"×{self.mean_sel / self.mean_rest:.3g}"
            return "—"
        delta = self.mean_sel - self.mean_rest
        return ("+" if delta >= 0 else "") + fmt_value(delta)


@dataclass
class CompareResult:
    rows: list[CompareRow] = field(default_factory=list)
    n_sel: int = 0           # 비교에 쓴 고른 점(그림에 찍힌 것만)
    n_rest: int = 0
    columns: int = 0
    notes: list[str] = field(default_factory=list)


# ── 순수 계산 ────────────────────────────────────────────────────
def welch_p(m1, v1, n1, m2, v2, n2) -> np.ndarray:
    """두 묶음의 평균·분산(n-1)·개수 → Welch t 검정 양측 p."""
    from scipy.special import stdtr
    m1, v1, n1, m2, v2, n2 = (np.asarray(a, dtype=float)
                              for a in (m1, v1, n1, m2, v2, n2))
    with np.errstate(divide="ignore", invalid="ignore"):
        a, b = v1 / n1, v2 / n2
        se = np.sqrt(a + b)
        t = (m1 - m2) / se
        df = (a + b) ** 2 / (a * a / (n1 - 1) + b * b / (n2 - 1))
    p = 2 * stdtr(np.where(df > 0, df, 1), -np.abs(t))
    same = ~(se > 0)
    p = np.where(same, np.where(m1 == m2, 1.0, 0.0), p)
    return np.where((n1 >= 2) & (n2 >= 2), p, np.nan)


def block_compare(block: np.ndarray, sel: np.ndarray) -> dict[str, np.ndarray]:
    """(행 × 열) 값 블록(NaN = 값 없음)·고른 행 마스크 → 열마다 두 묶음 통계."""
    out: dict[str, np.ndarray] = {}
    for tag, rows in (("s", block[sel]), ("r", block[~sel])):
        ok = np.isfinite(rows)
        n = ok.sum(axis=0)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            m = np.nanmean(np.where(ok, rows, np.nan), axis=0)
            v = np.nanvar(np.where(ok, rows, np.nan), axis=0, ddof=1)
        out["n" + tag], out["m" + tag], out["v" + tag] = n, m, v
    ns, nr = out["ns"].astype(float), out["nr"].astype(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        pooled = np.sqrt(((ns - 1) * out["vs"] + (nr - 1) * out["vr"])
                         / (ns + nr - 2))
        d = (out["ms"] - out["mr"]) / pooled
    # 두 묶음 모두 산포가 0인데 평균이 다르면 완전히 갈린 것 — 맨 위(±inf)
    split = np.copysign(np.inf, out["ms"] - out["mr"])
    d = np.where(pooled > 0, d, np.where(out["ms"] == out["mr"], 0.0, split))
    out["d"] = d
    out["p"] = welch_p(out["ms"], out["vs"], ns, out["mr"], out["vr"], nr)
    return out


def _back(m: float, log: bool) -> float:
    return 10 ** m if log and math.isfinite(m) else m


# ── 상태 위에서 ──────────────────────────────────────────────────
def compare(state, keys, cols: list[str] | None = None,
            base: pl.DataFrame | None = None, min_n: int = MIN_N,
            report: Callable[[int, int, str], None] | None = None
            ) -> CompareResult:
    """고른 점(`keys`) vs 그림에 찍힌 나머지 — item마다 차이를 재서 |d| 순으로."""
    res = CompareResult()
    if base is None:
        base = corr.plot_frame(state)
    if base is None or base.is_empty() or "key" not in base.columns:
        res.notes.append("그려질 점이 없습니다")
        return res
    chosen = set(keys)
    sel = base["key"].is_in(list(chosen)).to_numpy()
    res.n_sel, res.n_rest = int(sel.sum()), int((~sel).sum())
    if res.n_sel < min_n or res.n_rest < min_n:
        res.notes.append(f"고른 점과 나머지가 각각 {min_n}개 이상이어야 비교합니다"
                         f"(고른 점 {res.n_sel:,} · 나머지 {res.n_rest:,})")
        return res
    names = list(dict.fromkeys(cols if cols is not None else
                               corr.candidates(state)))
    if not names:
        res.notes.append("비교할 숫자 열이 없습니다")
        return res
    res.columns = len(names)
    patterns = list(getattr(state, "log_patterns", []) or [])
    logs = {c: resolve_log("auto", [c], patterns) for c in names}
    blocks = corr._blocks(names, base.height)
    found: list[CompareRow] = []
    for i, part in enumerate(blocks):
        if report is not None:
            report(i, len(blocks), f"열 묶음 {i + 1}/{len(blocks)}")
        st = block_compare(corr._columns_block(state, base, part, "site", logs),
                           sel)
        for j, c in enumerate(part):
            ns, nr = int(st["ns"][j]), int(st["nr"][j])
            d = float(st["d"][j])
            if ns < min_n or nr < min_n or math.isnan(d):
                continue
            found.append(CompareRow(
                item=c, n_sel=ns, n_rest=nr,
                mean_sel=_back(float(st["ms"][j]), logs[c]),
                mean_rest=_back(float(st["mr"][j]), logs[c]),
                d=d, p=float(st["p"][j]), log=logs[c]))
    if report is not None:
        report(len(blocks), len(blocks), "정렬")
    found.sort(key=lambda r: (-abs(r.d), r.p if math.isfinite(r.p) else 1.0,
                              r.item))
    skipped = len(names) - len(found)
    if skipped:
        res.notes.append(f"값이 모자라거나 두 묶음 모두 한 값인 열 {skipped}개는 뺐습니다")
    res.rows = found
    return res


def values_of(state, keys, item: str, base: pl.DataFrame | None = None
              ) -> tuple[np.ndarray, np.ndarray]:
    """그 item의 (고른 점 값, 나머지 값) — 원래 단위, 값 없는 행은 뺀다."""
    from etreport.data import loader
    if base is None:
        base = corr.plot_frame(state)
    df = loader.with_values(state, base, [item])
    if item not in df.columns:
        return np.array([]), np.array([])
    v = df[item].cast(pl.Float64, strict=False).to_numpy()
    sel = df["key"].is_in(list(set(keys))).to_numpy()
    ok = np.isfinite(v)
    return v[sel & ok], v[~sel & ok]


def to_tsv(res: CompareResult, rows: list[CompareRow] | None = None) -> str:
    head = ["순위", "item", "효과 크기 d", "p", "선택 평균", "나머지 평균", "차이",
            "n 선택", "n 나머지", "log"]
    lines = ["\t".join(head)]
    for i, r in enumerate(res.rows if rows is None else rows, 1):
        lines.append("\t".join(map(str, [
            i, r.item, f"{r.d:.4f}", corr.fmt_p(r.p), f"{r.mean_sel:.6g}",
            f"{r.mean_rest:.6g}", r.diff_text, r.n_sel, r.n_rest,
            "Y" if r.log else ""])))
    return "\n".join(lines)
