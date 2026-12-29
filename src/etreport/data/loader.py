"""DuckDB → AppState 로딩. 분석 화면은 DB를 **읽기 전용**으로만 연다.

- 테이블 이름은 et_data 우선 (손코딩 시절 `select * from et_data` 그대로).
  없으면 fact, 그것도 없으면 가장 컬럼이 많은 테이블을 골라 쓴다.
- 컬럼 이름은 별칭 사전으로 자동 인식(compat.py) — 스키마가 달라도 읽는다.
- long(item_id/value) 테이블이면 읽으면서 PIVOT으로 wide화한다.
- 제외 포인트는 원본 DB에 쓰지 않고 사이드카 JSON에 둔다(exclusions.py).
"""
from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import duckdb
import polars as pl

from etreport.data import compat, exclusions
from etreport.model import conditions, wafers
from etreport.model.state import AppState

log = logging.getLogger(__name__)

#: 분석 wide 프레임에서 item이 **아닌** 컬럼. 나머지가 전부 item이다.
#: step/temp/site는 측정 조건 — 그룹 편집의 4단 필터와 배정 범위가 쓴다(§9.1).
RESERVED = ("key", "lot", "wafer", "gid", "step", "temp", "site")

#: item이 이 수 이하인 DB는 [적용] 때 작업 세트에 전부 담는다 — 작은 DB의 동작
#: (커버리지·이상치가 item 전부를 본다)을 바꾸지 않고, 수천 개짜리만 템플릿 item으로
#: 좁힌다. 나머지는 고를 때 `ensure_items`가 열 단위로 읽는다.
LOAD_ALL_ITEMS = 300

#: 값을 묶음으로 읽을 때 한 묶음의 상한(행 × item × 8바이트). 요약 표·이상치·
#: 커버리지가 item 수백 개를 한꺼번에 올리지 않게 한다(`item_batches`).
CHUNK_BYTES = 64 << 20


def total_memory_bytes() -> int | None:
    """물리 메모리 총량(알 수 없으면 None). Windows는 `os.sysconf`가 없어 Win32 API로."""
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        pass
    return windows_memory("ullTotalPhys")


def windows_memory(field: str) -> int | None:
    """`GlobalMemoryStatusEx`의 한 필드(Windows가 아니거나 못 읽으면 None)."""
    try:
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        st = _MemStatus()
        st.dwLength = ctypes.sizeof(st)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return int(getattr(st, field))
    except Exception:                          # noqa: BLE001 — 못 읽으면 기본값
        pass
    return None


def duckdb_memory_limit(total: int | None = None) -> str:
    """DuckDB 메모리 상한 — 물리 메모리의 35%, 2~6GB 사이.

    예전에는 4GB 고정이었다. 8GB PC에서는 Excel과 함께 돌기에 너무 크고, 16GB
    PC에서는 쓸 수 있는 몫을 버렸다. 상한을 넘는 몫은 `temp_directory`로 흘러
    가므로 낮게 잡아도 죽지 않고 느려질 뿐이다 — 적재가 열 500개 테이블로
    나뉜 뒤(db.ITEMS_PER_TABLE)로는 쓰기에 1GB면 충분하다.

    **총량**을 쓰는 이유: 같은 파일의 연결은 설정이 글자까지 같아야 함께 열린다
    (readonly_config). 가용 메모리처럼 순간마다 바뀌는 값을 쓰면 두 번째 연결이
    `different configuration`으로 떨어진다.
    """
    total = total_memory_bytes() if total is None else total
    gb = 4 if not total else min(6, max(2, int(total * 0.35 / (1 << 30))))
    return f"{gb}GB"


def readonly_config() -> dict:
    """읽기 전용 연결의 **공통 설정**.

    DuckDB는 같은 파일에 대해 설정이 다른 연결을 동시에 열지 못한다
    (`can't open a connection to same database file with a different
    configuration than existing connections`). 그래서 읽기 전용으로 여는
    자리는 전부 이 설정을 쓴다 — 새 코드가 `duckdb.connect(...)`를 직접
    부르면 그 순간 충돌한다.

    `temp_directory`는 큰 조회에서 디스크로 흘려보내기 위한 것이다. 없으면
    결과를 통째로 메모리에 만들다 `Out of Memory Error: Arrow buffer failed
    to allocate`로 죽는다.
    """
    from etreport.paths import appdata_dir
    tmp = appdata_dir() / "duckdb_tmp"
    try:
        tmp.mkdir(parents=True, exist_ok=True)
    except OSError as e:                       # 권한이 없으면 기본값으로
        log.debug("DuckDB 임시 폴더를 만들지 못했습니다(%s) — 기본값 사용", e)
        return {"threads": 4, "memory_limit": duckdb_memory_limit()}
    return {"threads": 4, "memory_limit": duckdb_memory_limit(),
            "temp_directory": str(tmp)}


def open_readonly(db_path: str) -> duckdb.DuckDBPyConnection:
    """읽기 전용 연결 — 원본 파일을 절대 수정하지 않는다.

    **DB를 읽는 모든 자리가 이 함수를 쓴다.** 설정이 하나로 유지돼야
    같은 파일을 동시에 열 수 있다(readonly_config 참조).
    """
    try:
        return duckdb.connect(db_path, read_only=True,
                              config=readonly_config())
    except duckdb.Error as e:
        raise RuntimeError(explain_conn_error(e, db_path, write=False)) from e


@contextmanager
def readonly_query(db_path: str,
                   uncapped: bool = False) -> Iterator[duckdb.DuckDBPyConnection]:
    """한 번 쓰고 닫는 읽기 전용 연결. **DB를 읽는 자리는 전부 이것을 쓴다.**

    DuckDB는 같은 파일·같은 설정의 연결을 **인스턴스 하나로 묶고**, 그 인스턴스의
    버퍼 캐시(최대 `duckdb_memory_limit()`)는 마지막 연결이 닫힐 때에야 풀린다.
    예전에는 분석 화면이 연결(`state.store`)을 계속 열어 두어서, SQL 창에서 한 번
    무거운 조회를 돌리면 그 캐시가 분석 데이터·Excel 위에 그대로 남았고 그 뒤의
    모든 조회가 `Out of Memory Error`로 떨어졌다. 그래서 연결을 오래 쥐고 있는
    곳을 없앴다 — 열고, 읽고, 바로 닫는다.

    캐시를 비우려고 `SET memory_limit`을 잠깐 낮추는 방법은 쓰지 않는다. 상한은
    인스턴스 전역이라 다른 스레드(백그라운드 작업)가 같은 파일을 읽는 중이면
    그 조회가 OOM으로 떨어진다.

    `uncapped=True`는 열을 전부 훑는 조회(SQL 창·내보내기)용이다 — 상한을 물리
    메모리의 80%(DuckDB 기본값, 초기 버전과 같다)로 올린다. 스캔은 열마다 블록을
    고정해 두므로(열 하나 ≈ 0.5MB) item 5,000열이면 결과 크기와 상관없이 2.5GB가
    먼저 든다. 그래서 2~6GB 상한 아래에서는 미리보기 200행조차 시작하자마자
    `failed to pin block`으로 떨어졌다. 열 때 설정을 바꾸면 같은 파일의 다른 연결과
    충돌하므로 연 뒤에 올린다 — 인스턴스 전역이지만 **올리는** 쪽이라 다른 조회를
    떨어뜨리지 않고, 마지막 연결이 닫히면 인스턴스와 함께 사라진다.
    `RESET memory_limit`은 쓰지 않는다 — 표시 값만 바뀌고 실제 상한은 그대로다.
    """
    con = open_readonly(db_path)
    try:
        if uncapped and (total := total_memory_bytes()):
            con.execute(f"SET memory_limit='{int(total * 0.8) >> 20}MiB'")
        yield con
    finally:
        con.close()


@contextmanager
def private_query(db_path: str,
                  memory_limit: str) -> Iterator[duckdb.DuckDBPyConnection]:
    """**자기 상한을 가진** 읽기 연결 — 빈 메모리 DB에 파일을 READ_ONLY로 붙인다.

    `readonly_query`의 인스턴스는 같은 파일의 연결이 함께 쓰므로 상한을 내릴 수
    없다(위 참조). 그런데 DuckDB는 읽은 블록을 상한까지 캐시로 쥐고 있어서, 표를
    통째로 훑는 내보내기는 상한이 클수록 캐시도 같이 커진다(600MB 표 COPY에 2GB).
    인스턴스를 따로 두면 상한을 작게 잡아도 아무도 떨어뜨리지 않고, 같은 파일을
    다른 연결이 열고 있어도 설정 충돌이 없다. 조회는 `USE`로 붙인 DB를 기본으로 본다.
    """
    cfg = {k: v for k, v in readonly_config().items() if k != "memory_limit"}
    con = duckdb.connect(":memory:", config={**cfg, "memory_limit": memory_limit})
    try:
        try:
            con.execute(f"ATTACH '{db_path.replace(chr(39), chr(39) * 2)}'"
                        " AS src (READ_ONLY)")
        except duckdb.Error as e:
            raise RuntimeError(explain_conn_error(e, db_path, write=False)) from e
        con.execute("USE src")
        yield con
    finally:
        con.close()


def explain_conn_error(e: Exception, db_path: str, write: bool) -> str:
    """DuckDB 연결 오류를 사람이 읽을 수 있는 안내로 바꾼다.

    현장에서 가장 많이 보는 것이 "설정이 다른 연결" 오류인데, 원문만으로는
    무엇을 해야 하는지 알 수 없다. 원인은 하나다 — **같은 파일을 쓰기와 읽기
    전용으로 동시에 열었다**(적재 중에 분석 화면이 그 DB를 붙잡고 있거나,
    그 반대).
    """
    msg = str(e)
    if "different configuration" not in msg and "already open" not in msg:
        return f"DB를 열지 못했습니다: {msg}"
    what = ("적재(쓰기)" if write else "분석(읽기 전용)")
    other = ("분석 화면" if write else "데이터 화면의 적재")
    return (f"{Path(db_path).name}을(를) {what}로 열 수 없습니다 — "
            f"같은 파일을 {other}이(가) 이미 다른 방식으로 열고 있습니다.\n\n"
            f"[분석] 화면에서 다른 DB를 고르거나 [적용]을 다시 누른 뒤, "
            f"또는 앱을 재시작한 뒤 다시 시도하세요.\n\n원문: {msg}")


def item_columns(df: pl.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in RESERVED]


def apply_absolute(df: pl.DataFrame, rf) -> tuple[pl.DataFrame, int]:
    """ABSOLUTE 항목에 절대값을 **다시** 적용한다. 적용한 item 수를 함께 반환.

    계획서 §10.2 — 추출 시점에만 적용하면, 이미 음수로 적재된 DB는 리포메터를
    고쳐도 그대로다("ABSOLUTE가 안 먹는 것처럼 보이는" 문제). 그래서 분석
    로딩·[적용] 시점에도 건다. 절대값은 멱등(`|x|` 두 번 = `|x|`)이라 몇 번을
    걸어도 값이 같다.

    **스케일은 멱등이 아니므로 여기서 절대 재적용하지 않는다** — 다시 곱하면
    적재된 값이 배율만큼 어긋난다.
    """
    rules = getattr(rf, "rules", None) or []
    cols = list(dict.fromkeys(          # 같은 alias가 두 번 있어도 한 번만
        r.alias for r in rules
        if r.absolute and r.alias in df.columns and r.alias not in RESERVED
        and df.schema[r.alias].is_numeric()))
    if not cols:
        return df, 0
    return df.with_columns([pl.col(c).abs() for c in cols]), len(cols)


def apply_manual_groups(df: pl.DataFrame,
                        groups: dict[tuple, str]) -> pl.DataFrame:
    """그룹 편집에서 손으로 배정한 것을 프레임에 반영한다.

    키는 `(lot, wafer, step, temp, site)`이고 **None은 '조건 무관'**이다.
    필터를 좁혀 배정했다면 그 범위의 행에만 gid가 붙는다(§9.1) — 같은 wafer라도
    step·온도·site가 다르면 다른 측정점이기 때문이다. 값이 빈 문자열이면
    '미배정'을 명시한 것이므로 실험 조건이 붙여 둔 gid도 지운다.

    조건 비교는 문자열로 한다 — 온도 25.0을 콤보에서 고를 때와 프레임에 든
    값이 같은 표기가 되도록.

    lot·wafer는 **정규화한 표기로 비교한다**(`model/wafers`) — 붙여넣기로 적어
    둔 `1`과 DB의 `W01`이 같은 wafer로 붙어야 한다.
    """
    if df is None or not groups or "gid" not in df.columns:
        return df
    lot_k = wafers.lot_key_expr("lot")
    waf_k = wafers.wafer_key_expr("wafer")
    expr = pl.col("gid")
    for key, gid in groups.items():          # 나중에 배정한 것이 이긴다
        lot, wafer, *ctx = key
        cond = (lot_k == wafers.norm_lot(lot)) & (waf_k == wafers.norm_wafer(wafer))
        for name, val in zip(compat.CTX_ROLES, ctx):
            if val is not None and name in df.columns:
                cond = cond & (pl.col(name).cast(pl.Utf8) == val)
        expr = pl.when(cond).then(pl.lit(gid)).otherwise(expr)
    return df.with_columns(expr.alias("gid"))


#: `key_groups`에서 '그룹이 없는 나머지 점 전부'를 뜻하는 키
KEY_GROUP_REST = "*"


def apply_key_groups(df: pl.DataFrame, groups: dict[str, str]) -> pl.DataFrame:
    """plot에서 고른 측정점의 그룹(`state.key_groups`, key → gid)을 붙인다.

    wafer 단위 배정(`apply_manual_groups`)보다 **뒤에** 건다 — 점을 골라 지정한
    쪽이 더 구체적이다. 키가 프레임에 없으면(다른 lot만 읽었을 때) 그냥 지나간다.
    `KEY_GROUP_REST`는 그룹이 없는 점 전부의 그룹이다(먼저 걸고 고른 점이 덮는다).
    """
    if df is None or not groups or "gid" not in df.columns:
        return df
    rest = groups.get(KEY_GROUP_REST)
    if rest is not None:          # 그룹이 없던 점 → '나머지'(지정 때 그룹이 없었던 점)
        df = df.with_columns(
            pl.when(pl.col("gid").fill_null("") == "").then(pl.lit(rest))
            .otherwise(pl.col("gid")).alias("gid"))
    picked = {k: v for k, v in groups.items() if k != KEY_GROUP_REST}
    if not picked:
        return df
    keys = pl.DataFrame({"key": list(picked), "__kg": list(picked.values())},
                        schema={"key": pl.Utf8, "__kg": pl.Utf8})
    return (df.join(keys, on="key", how="left", maintain_order="left")
            .with_columns(pl.coalesce("__kg", "gid").alias("gid"))
            .drop("__kg"))


def wafer_index_from_frame(df: pl.DataFrame) -> pl.DataFrame:
    """이미 읽어 둔 분석 프레임 → (lot, wafer, step, temp, site, n)."""
    cols = ["lot", "wafer"]
    have = [c for c in compat.CTX_ROLES if c in df.columns]
    idx = (df.group_by([*cols, *have]).len()
           .rename({"len": "n"})
           .with_columns([pl.col(c).cast(pl.Utf8) for c in have]))
    missing = [c for c in compat.CTX_ROLES if c not in have]
    if missing:
        idx = idx.with_columns([pl.lit(None, dtype=pl.Utf8).alias(c)
                                for c in missing])
    return idx.select(["lot", "wafer", *compat.CTX_ROLES, "n"])


def wafer_index_from_db(db_path: str,
                        lots: list[str] | None = None) -> pl.DataFrame:
    """DB를 읽기 전용으로 열어 조회 — **[적용] 없이도 동작해야 한다**(§9.1).

    item 컬럼을 만지지 않으므로 큰 DB에서도 가볍다. `lots`를 주면 도크에서 고른
    lot으로 좁힌다 — 그룹 편집이 분석 대상과 같은 범위를 보게 하기 위해서다.
    """
    with readonly_query(db_path) as con:
        tbl = compat.pick_table(con)
        if tbl is None:
            return wafer_index_empty()
        prof = compat.profile(con, tbl)
        idx = con.execute(compat.wafer_index_sql(prof, lots)).pl()
    return idx.with_columns([pl.col(c).cast(pl.Utf8) for c in compat.CTX_ROLES])


def part_index(state: AppState, db_path: str = "") -> pl.DataFrame:
    """(lot, wafer) → part_id. partid7 자동 그룹핑이 쓴다.

    DB에 part_id가 함께 적재돼 있으면 거기서(가벼운 DISTINCT), 없으면 fab
    tracking 조회 결과(`state.track_frame`)에서 가져온다 — part_id를 싣기 전에
    적재한 DB도 tracking만 조회하면 묶을 수 있다. 둘 다 없으면 빈 프레임.
    """
    empty = pl.DataFrame(schema={"lot": pl.Utf8, "wafer": pl.Utf8, "part": pl.Utf8})
    path = db_path or getattr(state, "db_path", "")
    if path and Path(path).exists():
        with readonly_query(path) as con:
            tbl = compat.pick_table(con)
            r = compat.profile(con, tbl).roles if tbl else {}
            if {"lot", "wafer", "part"} <= set(r):
                got = con.execute(
                    f'SELECT DISTINCT CAST("{r["lot"]}" AS VARCHAR) AS lot, '
                    f'CAST("{r["wafer"]}" AS VARCHAR) AS wafer, '
                    f'CAST("{r["part"]}" AS VARCHAR) AS part FROM "{tbl}" '
                    f'WHERE "{r["part"]}" IS NOT NULL').pl()
                if not got.is_empty():
                    return got
    tf = getattr(state, "track_frame", None)
    if tf is not None and {"root_lot_id", "wafer_id", "part_id"} <= set(tf.columns):
        return (tf.select(pl.col("root_lot_id").cast(pl.Utf8).alias("lot"),
                          pl.col("wafer_id").cast(pl.Utf8).alias("wafer"),
                          pl.col("part_id").cast(pl.Utf8).alias("part"))
                .drop_nulls().unique(maintain_order=True))
    return empty


def lot_index(db_path: str) -> pl.DataFrame:
    """DB에 들어 있는 lot 목록 — `(lot, wafers)`. 도크 lot 리스트가 쓴다.

    DB를 **고르는 즉시**(=[적용] 전에) 도는 조회다. 그래서 item도 die 좌표도 보지
    않고 lot·wafer만 센다. 읽기 전용 연결은 반드시 `readonly_query()`를 거친다 —
    설정이 다른 연결을 같은 파일에 하나라도 더 열면 그 순간 DuckDB가 막는다.
    """
    empty = pl.DataFrame(schema={"lot": pl.Utf8, "wafers": pl.Int64})
    if not Path(db_path).exists():
        return empty
    with readonly_query(db_path) as con:
        tbl = compat.pick_table(con)
        if tbl is None:
            return empty
        sql = compat.lot_index_sql(compat.profile(con, tbl))
        if not sql:                      # lot 컬럼을 못 찾은 스키마
            return empty
        idx = con.execute(sql).pl()
    return idx.with_columns(pl.col("lot").cast(pl.Utf8))


def cond_index(db_path: str) -> dict[str, list[str]]:
    """DB에 들어 있는 측정 조건 값 — `{step: [...], site: [...], temp: [...]}`.

    lot 목록(`lot_index`)과 같은 관용구다. DB를 **고르는 즉시**(=[적용] 전에)
    돌아야 레일의 조건 콤보가 비어 있지 않다. item 컬럼은 건드리지 않는다.
    """
    if not Path(db_path).exists():
        return {}
    try:
        return conditions.choices(wafer_index_from_db(db_path))
    except Exception as e:                      # noqa: BLE001 — 못 읽어도 막지 않는다
        log.info("측정 조건 목록 조회 실패(전체로 진행): %s", e)
        return {}


def wafer_index_empty() -> pl.DataFrame:
    return pl.DataFrame(schema={"lot": pl.Utf8, "wafer": pl.Utf8,
                                "step": pl.Utf8, "temp": pl.Utf8,
                                "site": pl.Utf8, "n": pl.Int64})


def close_store(state: AppState) -> None:
    """남아 있는 읽기 전용 연결을 닫는다.

    `load_state`는 이제 연결을 쥐고 있지 않으므로 보통은 할 일이 없다. 예전
    코드·테스트가 `state.store`에 연결을 넣어 둔 경우를 위한 안전장치다 —
    열린 연결이 하나라도 남으면 DuckDB 캐시와 파일 잠금이 함께 남는다.
    """
    con = getattr(state, "store", None)
    if con is None:
        return
    try:
        con.close()
    except Exception as e:                          # noqa: BLE001 — 이미 닫혔을 수 있다
        log.debug("이전 DB 연결 닫기 실패(무시): %s", e)
    state.store = None


def db_items(con: duckdb.DuckDBPyConnection,
             prof: compat.TableProfile) -> list[str]:
    """DB에 들어 있는 item 이름 전부 — 값은 읽지 않는다."""
    if not prof.is_long:
        return list(prof.items)
    col = prof.roles["item"]
    return [r[0] for r in con.execute(
        f'SELECT DISTINCT "{col}" FROM "{prof.table}" ORDER BY 1').fetchall()]


def load_state(state: AppState, db_path: str, table: str | None = None,
               lots: list[str] | None = None,
               items: list[str] | None = None) -> str:
    """DB를 열어 state.data(키 프레임)와 작업 세트를 채우고 상태 요약을 반환.

    `lots`가 있으면 그 lot만 읽는다(§9.2). 읽는 양 자체가 줄어드는 것이 요점이라
    프레임을 다 만든 뒤 거르지 않고 **SQL에서** 좁힌다. 빈 리스트·None은 '전부'다.

    **값은 메모리에 올리지 않는다**(2026-10-13). 고른 lot·item은 DuckDB가 작업 세트
    parquet으로 흘려 쓰고(`data/workset.py`), `state.data`에는 키 열만 남는다 —
    값은 쓰는 곳이 `frame()`으로 그 열만 읽는다. 손으로 만든 long DB만 예전처럼
    통째로 읽는다(PIVOT 결과의 키를 파이썬에서 만든다).

    `items`를 주면 그 item 열만 작업 세트에 담는다(None = 전부, 빈 리스트 = 키만).
    item이 수천 개인 DB는 [적용]이 템플릿 item만 주고, 나머지는 화면이 고를 때
    `ensure_items`가 열 단위로 더 읽는다. 무엇이 DB에 있는지는 `state.db_items`가
    값 없이 들고 있다.
    """
    if not Path(db_path).exists():
        raise FileNotFoundError(f"파일이 없습니다: {db_path}")

    close_store(state)                              # 이전 연결부터 정리
    # **옛 프레임부터 놓는다.** 새 결과를 만드는 동안 이전 lot의 프레임과 그
    # 파생 캐시(active·hidden)가 함께 살아 있으면 피크가 두 배가 된다 — lot을
    # 바꿔 [적용]할 때만 간헐적으로 OOM이 나던 이유다. 조회가 실패하면 예전
    # lot의 데이터가 새 설정 이름표를 달고 남는 것보다 비어 있는 편이 낫다.
    state.data = state.workset = None
    state._active_cache = state._hidden_cache = None
    # 연결은 읽는 동안만 연다(readonly_query 참조). 열어 두면 조회 캐시가
    # 화면 수명만큼 남아 이후 모든 DuckDB 접근이 OOM이 된다.
    with readonly_query(db_path) as con:
        tbl = compat.pick_table(con, table)
        if tbl is None:
            state.data = None
            state.db_label = Path(db_path).name
            return "테이블이 없습니다 — [데이터]에서 먼저 추출·적재하세요"
        prof = compat.profile(con, tbl)
        log.info("조회 테이블 %s", prof.describe())
        state.db_items = db_items(con, prof)
        if items is not None and len(state.db_items) <= LOAD_ALL_ITEMS:
            items = None
        sql = compat.select_sql(prof, lots=lots, items=items)
        if prof.is_long:
            df = _normalize_pivoted(con.execute(sql).pl(), prof)
        else:
            from etreport.data import workset
            state.workset = workset.open_set(con, db_path, sql, RESERVED)
            df = state.workset.keys(list(RESERVED))
    df, n_abs = apply_absolute(df, state.rf)     # 음수로 적재된 기존 DB도 교정
    if state.workset is not None:                # 작업 세트 값은 읽을 때 건다(frame)
        n_abs = len({r.alias for r in state.rf.rules if r.absolute}
                    & set(state.workset.items))

    # 측정 조건 필터(step·site·temp) — **여기 한 곳에서만** 좁힌다. 좁힌 결과가
    # 곧 `state.data`라, 표·plot·PPT·복사가 저마다 필터를 기억할 필요가 없다.
    # 콤보 목록은 좁히기 **전** 프레임으로 만든다(좁힌 뒤면 되돌릴 수 없다).
    state.cond_choices = conditions.choices(df)
    df, n_cond = conditions.apply(df, state.cond_filter)

    state.table = tbl
    state.profile = prof
    state.data = df
    state.db_path = db_path
    state.excl_points = exclusions.load(db_path)
    state.excluded = set(state.excl_points)
    state.undo_stack.clear()
    state.db_label = Path(db_path).name

    if state.split is not None and state.factors:
        assign = state.split.assignment(state.factors)
        state.groups = merge_split_styles(state)
        state.data = state.data.with_columns(pl.Series(
            "gid", wafers.map_gids(df["lot"], df["wafer"], assign)))
    # 손으로 배정한 그룹은 [적용]으로 DB를 다시 읽어도 살아남는다. 실험 조건
    # 배정보다 뒤에 걸어 사용자가 직접 고른 쪽이 이기게 한다.
    state.data = apply_manual_groups(state.data, state.manual_groups)
    state.data = apply_key_groups(state.data, state.key_groups)
    state.data = reattach_sources(state.data, state)

    items = value_items(state)
    n_lot = state.data["lot"].n_unique() if "lot" in state.data.columns else 0
    # lot을 골라 읽었으면 '3/12'로 적는다 — 화면에 없는 lot이 DB에는 있다는 사실을
    # 요약 한 줄이 말해 주지 않으면, 빠진 lot을 데이터가 없는 것으로 오해한다.
    total = len(state.lots_all)
    lot_txt = f"{n_lot}/{total}" if lots and total > n_lot else str(n_lot)
    cond_txt = conditions.label(state.cond_filter)
    n_db = len(state.db_items)
    item_txt = (f"{len(items)}/{n_db}" if n_db > len(items) else str(len(items)))
    return (f"{tbl} · {state.data.height:,} 포인트 · lot {lot_txt} "
            f"· item {item_txt} · 제외 {len(state.excluded)}"
            + (f" · 절대값 {n_abs}" if n_abs else "")
            + (f" · 조건 {cond_txt} ({n_cond:,}행 제외)" if cond_txt else ""))


def ensure_items(state: AppState, names) -> list[str]:
    """`names` 중 DB에는 있는데 `state.data`에 아직 없는 item을 **그 열만** 더 읽는다.

    [적용]은 템플릿이 쓰는 item만 읽는다(`load_state(items=…)`). 탐색 탭이나
    리포트 슬롯에서 다른 item을 고르면 그리기 직전에 여기서 채운다 — 화면
    (`PlotCanvas.draw_spec`)과 PPT(`deckbuild`)가 같은 함수를 부르므로 둘이
    갈리지 않는다. 같은 SQL(lot 선택·병합·retest)로 읽어 `key`로 붙이므로 값은
    처음부터 함께 읽은 것과 같다. 새로 읽은 이름을 돌려준다.
    """
    df = state.data
    path = getattr(state, "db_path", "")
    if df is None or not path or not Path(path).exists():
        return []
    have = set(getattr(state, "db_items", ()) or ()) - set(_ws_items(state))
    want = [n for n in dict.fromkeys(names or ())
            if n and n not in df.columns and n in have]
    if not want:
        return []
    with readonly_query(path) as con:
        prof = compat.profile(con, state.table)
        extra = con.execute(compat.select_sql(
            prof, lots=state.lots_selected or None, items=want)).pl()
    if prof.is_long:
        extra = _normalize_pivoted(extra, prof)
    extra, _ = apply_absolute(extra, state.rf)
    got = [c for c in want if c in extra.columns]
    if not got:
        return []
    state.data = df.join(extra.select(["key", *got]), on="key", how="left",
                         maintain_order="left")
    log.info("item %d개 추가로 읽음: %s", len(got), ", ".join(got[:5]))
    if getattr(state, "tukey", None) is not None and state.tukey.enabled:
        # 이상치 판정은 읽어 둔 item 전부로 한다 — 새 item도 넣어 다시 건다
        from etreport.model.outliers import apply as tukey_apply
        tukey_apply(state)
    return got


def _ws_items(state: AppState) -> list[str]:
    ws = getattr(state, "workset", None)
    return ws.items if ws is not None else []


def value_items(state: AppState) -> list[str]:
    """지금 값을 읽을 수 있는 item — 메모리(`state.data`) + 작업 세트."""
    mem = item_columns(state.data) if state.data is not None else []
    return list(dict.fromkeys([*mem, *_ws_items(state)]))


def with_values(state: AppState, df: pl.DataFrame | None, names) -> pl.DataFrame | None:
    """`df`(키 프레임에서 나온 행들)에 작업 세트의 `names` 열을 key로 붙인다.

    파일에서 **그 열만** 읽으므로 plot 하나는 x·y 두 열, 묶음 집계는 묶음만큼만
    메모리를 쓴다. 이미 `df`에 있는 열과 작업 세트에 없는 이름은 건드리지 않는다
    (DB에서 더 읽어야 하는 item은 `ensure_items`의 몫). ABSOLUTE는 여기서 건다.
    """
    if df is None:
        return None
    cols = [n for n in dict.fromkeys(names or ())
            if n and n not in df.columns and n in _ws_items(state)]
    if not cols:
        return df
    vals, _ = apply_absolute(state.workset.read(cols), state.rf)
    return df.join(vals, on="key", how="left", maintain_order="left")


def frame(state: AppState, names=()) -> pl.DataFrame:
    """분석 프레임 + `names` item 열. **값이 필요한 곳은 전부 이걸로 읽는다.**

    작업 세트에 있으면 그 열만 읽어 붙이고, DB에만 있으면 `ensure_items`가 더
    읽는다. 메모리에 있는 것(long DB·데모·이미 읽은 item)은 그대로다.
    """
    if state.data is None:
        return pl.DataFrame()
    ensure_items(state, names)
    return with_values(state, state.data, names)


DIE_COLUMNS = ("chip_x_pos", "chip_y_pos")


def die_positions(state: AppState, pairs) -> pl.DataFrame:
    """(lot, wafer) 묶음의 **모든 측정점** die 좌표 — `key, lot, wafer, chip_x, chip_y`.

    키 프레임에는 die 좌표가 없다(`RESERVED`) — wafer map을 열 때만 그 wafer들을
    DB에서 가볍게 읽는다(item 열을 건드리지 않는다). 좌표는 DB 값 그대로이고
    좌상단이 (1, 1)인 좌표계로 그린다(`render/wafermap.py`). 프레임에 이미
    `chip_x_pos`·`chip_y_pos`가 있으면(손으로 만든 상태) 그것을 쓴다.
    좌표를 찾지 못하면 빈 프레임이다.
    """
    want = {(str(lot), str(waf)) for lot, waf in pairs}
    empty = pl.DataFrame(schema={"key": pl.Utf8, "lot": pl.Utf8, "wafer": pl.Utf8,
                                 "chip_x": pl.Int64, "chip_y": pl.Int64})
    if not want:
        return empty
    df = state.data
    if df is not None and all(c in df.columns for c in DIE_COLUMNS):
        out = df.select("key", "lot", "wafer", pl.col("chip_x_pos").alias("chip_x"),
                        pl.col("chip_y_pos").alias("chip_y"))
        return _only_pairs(out, want)
    path = getattr(state, "db_path", "")
    if not path or not Path(path).exists():
        return empty
    lots = sorted({lot for lot, _ in want})
    with readonly_query(path) as con:
        prof = compat.profile(con, state.table)
        x, y = prof.roles.get("x"), prof.roles.get("y")
        lot, waf = prof.roles.get("lot"), prof.roles.get("wafer")
        if not (x and y and lot and waf):
            return empty
        where = compat.lot_filter(prof, lots)
        if prof.is_long:
            roles = ("x", "y", "temp", "step", "seq", "site", "time")
            group = [lot, waf] + [prof.roles[r] for r in roles if r in prof.roles]
            temp_col = prof.roles.get("temp")
            sel = ", ".join(f'{compat.temp_expr(c)} AS "{c}"' if c == temp_col
                            else f'"{c}"' for c in group)
            raw = con.execute(
                f'SELECT DISTINCT {sel} FROM "{prof.table}"{where}').pl()
        else:
            raw = con.execute(
                f'SELECT {compat.key_expr(prof)} AS key, "{lot}" AS lot, '
                f'"{waf}" AS wafer, "{x}" AS chip_x, "{y}" AS chip_y '
                f'FROM "{prof.table}"{where}').pl()
    if prof.is_long:
        ren = {lot: "lot", waf: "wafer"}
        for role in compat.CTX_ROLES:
            if (col := prof.roles.get(role)) and col in raw.columns:
                ren[col] = role
        raw = raw.rename(ren)
        others = {prof.roles.get(r) for r in ("x", "y", "seq", "time")}
        raw = raw.with_columns(_long_key(raw, others).alias("key")).select(
            "key", "lot", "wafer", pl.col(x).alias("chip_x"),
            pl.col(y).alias("chip_y"))
    return _only_pairs(raw, want)


def _only_pairs(df: pl.DataFrame, want: set) -> pl.DataFrame:
    """고른 (lot, wafer)만 — 표기 타입(int·문자열)이 달라도 글자로 비교한다."""
    df = df.with_columns(pl.col("key").cast(pl.Utf8), pl.col("lot").cast(pl.Utf8),
                         pl.col("wafer").cast(pl.Utf8),
                         pl.col("chip_x").cast(pl.Int64, strict=False),
                         pl.col("chip_y").cast(pl.Int64, strict=False))
    pairs = pl.DataFrame({"lot": [a for a, _ in want], "wafer": [b for _, b in want]},
                         schema={"lot": pl.Utf8, "wafer": pl.Utf8})
    return (df.join(pairs, on=["lot", "wafer"], how="semi")
            .drop_nulls(["chip_x", "chip_y"]))


def item_batches(state: AppState, items: list[str]):
    """`items`를 묶음으로 — 한 묶음(행 × item × 8바이트)이 `CHUNK_BYTES`를 넘지 않게.

    항목이 없어도 빈 묶음 하나는 돌려준다(키만으로 셀 것이 있는 곳 — 제외 수 등).
    """
    rows = state.data.height if state.data is not None else 0
    n = max(1, CHUNK_BYTES // (8 * max(1, rows)))
    items = list(dict.fromkeys(items))
    for i in range(0, max(1, len(items)), n):
        yield items[i:i + n]


def reattach_sources(df: pl.DataFrame, state: AppState) -> pl.DataFrame:
    """붙여 둔 fab tracking·inline 계측 열을 다시 붙인다(§1·§2).

    [적용]은 DuckDB에서 프레임을 새로 만든다. 다시 붙이지 않으면 이름만
    `state.track_columns`·`met_columns`에 남고 **컬럼은 사라져서**, 축 후보에는
    보이는데 어디에도 반영되지 않는 상태가 된다("분석에 활용이 안 먹는다").
    붙일 원본이 없으면(조회 전) 아무 일도 하지 않는다.
    """
    if df is None:
        return df
    if state.split is not None:
        df = state.split.attach_conditions(df)
    if state.track_frame is not None:
        from etreport.data import fabtracking as ft
        df, _ = ft.attach(df, state.track_frame)
    if state.met_frame is not None:
        from etreport.data import metrology as mt
        df, _ = mt.attach(df, state.met_frame, state.met_level)
    return df


def _long_key(df: pl.DataFrame, others: set) -> pl.Expr:
    """long DB의 key — lot·wafer·조건 + die 좌표·seq·시각을 **프레임 열 순서대로** 해시.

    `_normalize_pivoted`(읽기)와 `die_positions`(wafer map)가 같은 식을 써야
    고른 점이 die 자리와 맞는다.
    """
    keyparts = [c for c in df.columns
                if c in ("lot", "wafer", *compat.CTX_ROLES) or c in others]
    if not keyparts:
        return pl.int_range(pl.len()).cast(pl.Utf8)
    return pl.concat_str([pl.col(c).cast(pl.Utf8).fill_null("_")
                          for c in keyparts], separator="|").hash().cast(pl.Utf8)


def _normalize_pivoted(df: pl.DataFrame, prof: compat.TableProfile) -> pl.DataFrame:
    """PIVOT 결과에 key/lot/wafer/gid + step/temp/site 표준 컬럼을 붙인다."""
    ren = {}
    if (lot := prof.roles.get("lot")) and lot in df.columns:
        ren[lot] = "lot"
    if (waf := prof.roles.get("wafer")) and waf in df.columns:
        ren[waf] = "wafer"
    for role in compat.CTX_ROLES:                 # step·temp·site는 이름만 맞춘다
        if (col := prof.roles.get(role)) and col in df.columns:
            ren[col] = role
    df = df.rename(ren)

    others = {prof.roles.get(r) for r in ("x", "y", "seq", "time")}
    df = df.with_columns(_long_key(df, others).alias("key"),
                         pl.lit("").alias("gid"))
    # die 좌표·seq·시각은 분석에 쓰이지 않으므로 떨군다 — wide 경로와 동일하게
    drop = [c for c in others if c and c in df.columns]
    if drop:
        df = df.drop(drop)
    for col, default in (("lot", "(lot?)"), ("wafer", "(wafer?)")):
        if col not in df.columns:
            df = df.with_columns(pl.lit(default).alias(col))
    for role in compat.CTX_ROLES:
        if role not in df.columns:
            df = df.with_columns(pl.lit(None).alias(role))
    front = list(RESERVED)
    return df.select(front + [c for c in df.columns if c not in front])


def merge_split_styles(state: AppState) -> list:
    """실험 조건 그룹을 새로 세우되 **사용자가 고친 스타일은 살린다**.

    예전에는 [적용]마다 `styles_for()`로 통째로 갈아 끼워서, 바꿔 둔 색·심볼·
    크기·보이기가 기본값으로 돌아가고 손으로 만든 그룹은 목록에서 사라졌다
    (점은 남아 있는데 그릴 스타일이 없어 화면에서 빠졌다). split이 만들지 않은
    그룹은 `manual_groups`가 쓰는 동안 남긴다.

    **같은 그룹인지는 gid가 아니라 조건(`GroupStyle.origin`)으로 가른다.** gid
    `x0`은 조합 순서라, gid로 짝지으면 factor를 M1에서 M5로 바꿨을 때 M1의 이름이
    M5 그룹에 남아 화면과 PPT에 틀린 조건 이름이 찍혔다. 이름은 사용자가 고친
    것만 물려받는다(자동 이름의 wafer 수는 새로 센다).

    손으로 배정한 wafer·고른 점은 **배정할 때의 조건**을 따라간다. 그 조건이 이번
    factor에 없으면 그룹을 새 gid로 옮겨 남긴다 — 그대로 두면 `x0`이 가리키는
    조건이 바뀌어, 옮겨 둔 wafer가 엉뚱한 조건에 들어간다.

    **목록 순서도 살린다** — 순서가 곧 그리는 앞뒤다(맨 위가 맨 앞). 새로 생긴
    그룹은 뒤에 붙는다. [적용]과 factor 편집(`_apply_split`)이 이 함수 하나를 탄다.
    """
    fresh = state.split.styles_for(state.factors)
    by_origin = {g.origin: g for g in fresh}
    new_gids = {g.gid for g in fresh}
    used = set(state.manual_groups.values()) | set(state.key_groups.values())
    taken = new_gids | used | {g.gid for g in state.groups}
    pos: dict[str, int] = {}
    moved: dict[str, str] = {}                # 예전 gid → 새 gid
    kept: list = []
    for i, old in enumerate(state.groups):
        g = by_origin.pop(old.origin, None) if old.origin is not None else None
        if g is not None:                     # 같은 조건 — 스타일을 물려준다
            if old.name != old.auto_name:
                g.name = old.name
            g.color, g.symbol, g.size, g.visible, g.fit = (
                old.color, old.symbol, old.size, old.visible, old.fit)
            pos[g.gid] = i
            moved[old.gid] = g.gid
        elif old.gid in used:
            gid = old.gid
            if gid in new_gids:               # 번호를 새 조건이 가져갔다
                n = 0
                while f"s{n}" in taken:
                    n += 1
                gid = f"s{n}"
                taken.add(gid)
            # 기준은 이번 factor의 REF 하나 — 예전 조건의 REF까지 남으면 둘이 된다
            ref = old.ref and not (old.origin is not None
                                   and any(f.ref for f in fresh))
            kept.append(replace(old, gid=gid, ref=ref))
            pos[gid] = i
            moved[old.gid] = gid
    for groups in (state.manual_groups, state.key_groups):
        for k, gid in groups.items():
            groups[k] = moved.get(gid, gid)
    return sorted(fresh + kept, key=lambda g: pos.get(g.gid, len(state.groups)))


def sync_exclusion(state: AppState, key: str | list[str], exclude: bool,
                   reason: str = "탐색 화면에서 제외") -> None:
    """제외/복원은 사이드카에만 기록 — 원본 DB는 건드리지 않는다.

    key는 여러 개여도 된다(드래그 선택) — 사이드카는 한 번만 쓴다.
    """
    if not getattr(state, "db_path", ""):
        return
    if exclude:
        exclusions.add(state.db_path, state.excl_points, key, reason)
    else:
        exclusions.remove(state.db_path, state.excl_points, key)


def exclusion_groups(state: AppState) -> pl.DataFrame:
    """손으로 뺀 점을 (lot, wafer, 사유, 시각)으로 묶은 목록 — 제외 목록 창용.

    드래그 한 번은 같은 시각으로 기록되므로 한 줄이 곧 한 번의 동작이다. 기준은
    `state.excluded`다 — 사이드카(`excl_points`)는 DB 경로가 없으면 기록되지
    않으므로 사유·시각만 거기서 빌린다. 읽지 않은 lot의 점은 lot·wafer가 빈다.
    열: lot · wafer · n · reason · at · keys(list).
    """
    schema = {"key": pl.Utf8, "reason": pl.Utf8, "at": pl.Utf8}
    pts = getattr(state, "excl_points", {}) or {}
    marks = pl.DataFrame({
        "key": list(state.excluded),
        "reason": [pts.get(k, {}).get("reason", "") for k in state.excluded],
        "at": [pts.get(k, {}).get("at", "") for k in state.excluded],
    }, schema=schema)
    if state.data is not None and {"lot", "wafer"} <= set(state.data.columns):
        where = state.data.select("key", pl.col("lot").cast(pl.Utf8),
                                  pl.col("wafer").cast(pl.Utf8))
        marks = marks.join(where, on="key", how="left")
    else:
        marks = marks.with_columns(lot=pl.lit(None, pl.Utf8),
                                   wafer=pl.lit(None, pl.Utf8))
    return (marks.group_by("lot", "wafer", "reason", "at")
            .agg(pl.len().alias("n"), pl.col("key").alias("keys"))
            .sort(["at", "lot", "wafer"], descending=[True, False, False],
                  nulls_last=True)
            .select("lot", "wafer", "n", "reason", "at", "keys"))


def exclusion_frame(state: AppState, include_filtered: bool = False
                    ) -> pl.DataFrame:
    """PPT 제외 이력 슬라이드용.

    `include_filtered=True`면 이상치 필터가 걸러 낸 점도 함께 싣는다. 기본값이
    False인 이유는 이 함수가 "**사람이** 뺀 점"을 뜻해 온 자리이기 때문이다 —
    세는 곳(화면의 '제외 N점')이 갑자기 수백으로 뛰면 안 된다. PPT는 무엇이
    빠졌는지 전부 남겨야 하므로 켜서 부른다.
    """
    schema = {"key_hash": pl.Utf8, "reason": pl.Utf8, "created_at": pl.Utf8}

    def _frame(pts: dict) -> pl.DataFrame:
        return pl.DataFrame({
            "key_hash": list(pts),
            "reason": [v.get("reason", "") for v in pts.values()],
            "created_at": [v.get("at", "") for v in pts.values()],
        }, schema=schema)

    out = _frame(getattr(state, "excl_points", {}) or {})
    if include_filtered:
        out = pl.concat([out, _frame(getattr(state, "filtered", {}) or {})])
    return out
