"""표시 스펙 — 화면(pyqtgraph)과 PPT(matplotlib)가 공유하는 단일 진실.

자릿수 규칙(확정): |값| < 1 → 소수 3자리 · 1 ≤ |값| ≤ 10 → 2자리 · > 10 → 1자리
"""
from __future__ import annotations

from dataclasses import dataclass, field


def fmt_value(v: float | None, delta: bool = False) -> str:
    if v is None:
        return ""
    a = abs(v)
    if a < 1:
        s = f"{v:.3f}"
    elif a <= 10:
        s = f"{v:.2f}"
    else:
        s = f"{v:.1f}"
    return f"+{s}" if delta and v >= 0 else s


#: plot 하나가 점을 무엇으로 찍을지 — 템플릿의 Mode 열과 같은 값.
#: site=측정점 그대로, 나머지는 (lot, wafer) 집계 한 점.
POINT_MODES = ("site", "avg", "med", "std")

#: plot 종류 — 템플릿의 `Type` 열과 같은 값. **화면 콤보와 템플릿이 같은 목록을
#: 본다**(둘이 갈리면 템플릿으로 저장했다 다시 열 때 종류가 바뀐다).
#: table은 표 전용 페이지라 사용자가 고르는 종류가 아니다(pptgen이 따로 만든다).
PLOT_TYPES = ("scatter", "box", "bar", "trend")
PLOT_TYPE_LABELS = {
    "scatter": "산점도",
    "box":     "boxplot (범주별 분포)",
    "bar":     "bar chart (범주별 평균)",
    "trend":   "W/L Trend",
}

#: x가 **범주**인 종류 — boxplot과 bar chart는 입력 규칙이 같다(x=나눌 기준,
#: y=item). 검증·자동완성·렌더러 분기가 전부 이 집합 하나를 본다.
CAT_PLOTS = ("box", "bar")

GEOM_COLUMNS = ("W", "L")   # trend chart X축 식별자 — 리포메터 WIDTH/LENGTH 컬럼에 매핑


@dataclass
class GroupStyle:
    gid: str
    name: str
    color: str = "#0071e3"
    symbol: str = "o"        # o s t d +   (pyqtgraph/mpl 공용 매핑은 render에서)
    size: int = 6
    visible: bool = True
    ref: bool = False
    # 회귀선을 켠 plot에서 **이 그룹에도** 선을 그을지(범례 항목별 선택).
    # 기본은 켬 — plot에서 회귀선을 켜면 보이는 그룹마다 선이 하나씩 생기고,
    # 필요 없는 그룹만 끈다.
    fit: bool = True
    # 실험 조건이 만든 그룹이면 **어느 조건인지** — ((factor, 코드), …). gid(`x0`…)는
    # 조합 순서일 뿐이라 factor를 바꾸면 같은 gid가 다른 조건을 가리킨다.
    # 손으로 만든 그룹은 None.
    origin: tuple | None = None
    # 자동으로 붙인 이름 — `name`과 다르면 사용자가 고친 이름이다.
    auto_name: str = ""


@dataclass
class PlotSpec:
    """plot 템플릿 한 행(또는 탐색 화면 상태)과 1:1.

    x·y는 쉼표 구분 다중 ALIAS 허용 — 순서대로 xy쌍이 되어 겹쳐 그린다.
    축 스케일·범위는 auto가 기본이고 plot별 오버라이드를 가진다.
    """
    title: str = ""
    x: str = ""
    y: str = ""
    x_name: str = ""
    y_name: str = ""
    type: str = "scatter"            # scatter | box | trend | table(표 전용 페이지)
    mode: str = "site"               # site | avg | med | std — 그릴 데이터 레벨
    # 빈 값은 종전 SPECLOW/SPECHIGH 규격 창. global/functional이면 리포메터의
    # 대응 corner 규격으로 만든 창을 쓴다.
    spec: str = ""
    logx_mode: str = "auto"          # auto | log | linear
    logy_mode: str = "auto"
    range_mode: str = "auto"         # auto | manual
    xmin: float | None = None
    xmax: float | None = None
    ymin: float | None = None
    ymax: float | None = None
    # 회귀선(산점도 전용) — 그룹마다 1차 최소제곱. 로그 축이면 **보이는 공간**
    # (log10)에서 맞춘다(`render/regression.py`). 템플릿의 선택 열 `fit`.
    fit: bool = False
    fit_r2: bool = False             # R² 표시
    fit_eq: bool = False             # 회귀식 표시
    # group = 범례(그룹)마다 한 줄 · all = 범례와 상관없이 보이는 점 전체로 한 줄
    fit_scope: str = "group"
    # ols = 최소제곱 1차 · huber = 이상치에 강한 1차 · quad = 2차(`render/regression.py`)
    fit_method: str = "ols"
    # 이 plot에서만 뺀 점(key) — [모든 plot에서 함께 제외]를 끈 채 찍은 것.
    # 세션 안에서만 산다(템플릿에 되쓰지 않는다). 비교·repr에서 뺀다.
    local_excluded: set[str] = field(default_factory=set, compare=False,
                                     repr=False)

    def pairs(self) -> list[tuple[str, str]]:
        xs = [t.strip() for t in self.x.split(",") if t.strip()]
        ys = [t.strip() for t in self.y.split(",") if t.strip()]
        n = max(len(xs), len(ys))
        return [(xs[min(i, len(xs) - 1)], ys[min(i, len(ys) - 1)])
                for i in range(n)]


def parse_fit(text) -> tuple[bool, bool, bool]:
    """템플릿 `fit` 열 → (회귀선, R², 식).

    빈칸·`off`·`n`·`0`은 끔. 그 밖에는 켬이고, 글자 안에 `r2`/`rsq`가 있으면 R²,
    `eq`가 있으면 식도 표시한다(`line,r2,eq` · `R2` · `Y` 모두 받는다).
    """
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        # 엑셀 숫자 셀(1.0/0.0) — NaN은 빈칸으로 본다
        return (bool(text == text and text), False, False)
    t = str(text or "").strip().lower()
    if t in ("", "off", "n", "no", "0", "false", "x", "none"):
        return (False, False, False)
    toks = {w for w in t.replace(";", ",").replace(" ", ",").split(",") if w}
    return (True, bool(toks & {"r2", "rsq", "r²"}), "eq" in toks)


FIT_SCOPES = ("group", "all")
#: 화면 콤보 글자 — FIT_SCOPES와 같은 순서
FIT_SCOPE_LABELS = ("범례(그룹)마다", "전체 하나")


def parse_fit_scope(text) -> str:
    """템플릿 `fit` 열의 범위 — 글자 안에 `all`(또는 `전체`)이 있으면 all."""
    if isinstance(text, (int, float, bool)) or text is None:
        return "group"
    toks = {w for w in str(text).strip().lower().replace(";", ",")
            .replace(" ", ",").split(",") if w}
    return "all" if toks & {"all", "전체"} else "group"


FIT_METHODS = ("ols", "huber", "quad")
#: 화면 콤보 글자 — FIT_METHODS와 같은 순서
FIT_METHOD_LABELS = ("최소제곱 (1차)", "로버스트 (Huber)", "2차")
_METHOD_TOKENS = {"huber": {"huber", "robust", "로버스트"},
                  "quad": {"quad", "2차", "poly2", "quadratic"}}


def parse_fit_method(text) -> str:
    """템플릿 `fit` 열의 맞춤 방식 — `robust`/`huber`면 huber, `quad`/`2차`면 quad."""
    if isinstance(text, (int, float, bool)) or text is None:
        return "ols"
    toks = {w for w in str(text).strip().lower().replace(";", ",")
            .replace(" ", ",").split(",") if w}
    for method, names in _METHOD_TOKENS.items():
        if toks & names:
            return method
    return "ols"


def fit_text(spec: PlotSpec) -> str:
    """`parse_fit`·`parse_fit_scope`·`parse_fit_method`의 역 — 템플릿에 되쓸 값."""
    if not spec.fit:
        return ""
    method = {"huber": ["robust"], "quad": ["quad"]}.get(spec.fit_method, [])
    return ",".join(["line"] + method + (["all"] if spec.fit_scope == "all" else [])
                    + (["r2"] if spec.fit_r2 else [])
                    + (["eq"] if spec.fit_eq else []))


FIT_FIELDS = ("fit", "fit_r2", "fit_eq", "fit_scope", "fit_method")


def copy_fit(src: PlotSpec, dst: PlotSpec) -> None:
    """회귀선 설정만 옮긴다 — 리포트 [회귀선 설정을 전 슬롯에]."""
    for name in FIT_FIELDS:
        setattr(dst, name, getattr(src, name))


@dataclass
class PageSpec:
    number: int
    title: str = ""                  # title2 (페이지 제목)
    slots: list[PlotSpec | None] = field(default_factory=lambda: [None] * 6)


@dataclass
class TableRowSpec:
    """table 템플릿 한 행. item_id는 리포메터 ALIAS와 동일.

    **CAT 개수는 고정하지 않는다**(§3.3 확정) — 템플릿에 CAT4·CAT5를 더 두면
    그만큼 계층이 늘어난다. `cats[0]`(=CAT1)은 표를 나누는 기준이고 나머지는
    표 안의 계층이다.
    """
    item_id: str
    cats: list[str] = field(default_factory=list)   # CAT1, CAT2, … 번호순

    @property
    def cat1(self) -> str:
        """표를 나누는 기준 — CAT1 하나 = 표 하나 = 시트 하나 = PPT 한 장."""
        return self.cats[0] if self.cats else ""

    @property
    def subcats(self) -> list[str]:
        """표 안의 계층 (CAT2 이후)."""
        return self.cats[1:]


@dataclass
class ReportSpec:
    """Report 이름 하나에 대응하는 전체 구성."""
    report: str
    pages: list[PageSpec] = field(default_factory=list)
    table_rows: list[TableRowSpec] = field(default_factory=list)
    #: 표 안 계층 열의 이름 (CAT2 이후). 개수는 템플릿이 정한다(§3.3).
    cat_names: list[str] = field(default_factory=list)

    def table_names(self) -> list[str]:
        out: list[str] = []
        for r in self.table_rows:
            if r.cat1 not in out:
                out.append(r.cat1)
        return out
