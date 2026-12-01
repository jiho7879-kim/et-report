"""적재가 끝난 wide 데이터를 CSV/SBDF로 내보낸다 — Qt가 없는 계층.

pipeline.run(§13 예약 실행 포함)이 적재 직후 프리셋 옵션대로 부르고, SQL
조회 창(sql_dialog)도 여기 copy_to·export_sbdf를 공유한다. SBDF는 외부
라이브러리 없이 `sbdf_writer`가 행 묶음으로 흘려 쓴다. 헤드리스 실행은 질문할
수 없으므로, 내보내기가 실패해도 이미 끝난 적재 결과를 되돌리거나 파이프라인을
실패시키지 않는다.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

import duckdb

log = logging.getLogger(__name__)

#: SBDF 임시 parquet을 쓸 때의 DuckDB 상한 = 바닥값 + 열마다 고정해 두는 블록 몫
#: (실측 ≈0.5MB, 여유 두 배). 표 크기와 무관하다 — 캐시가 표만큼 자라지 않게.
#: 이 상한으로 모자라면(정렬·집계가 큰 사용자 SQL) 상한을 풀어 한 번 더 한다.
COPY_BYTES_PER_COL = 1 << 20
COPY_BASE_BYTES = 512 << 20
#: DuckDB는 parquet row group을 벡터(2,048행) 단위로 끊는다
MIN_GROUP_ROWS = 2048


def export_sbdf(db_path: str, sql: str, out: str,
                report: Callable[[str], None] | None = None) -> int:
    """조회 결과를 SBDF 파일 하나로 — SQL 창·적재 후 저장 공용. 행 수를 돌려준다.

    **표 크기와 무관하게 행 묶음 하나(약 `loader.CHUNK_BYTES`)만큼만** 메모리를
    쓴다. 예전에는 `spotfire.sbdf.export_data(pandas 프레임)`에 넘겼는데, 그 함수는
    표 전체를 pandas로 받아 안에서 열마다 사본·NULL 마스크를 한 벌 더 만들어서
    피크가 표의 2~3배였다 — 열을 나눠 읽는 것으로는 이 벽을 못 넘는다(한 달간의
    메모리 오류). 이제 SBDF를 직접 흘려 쓴다(`data/sbdf_writer.py`, 공식 구현과
    바이트가 같다). spotfire 패키지도 필요 없다.
      ① DuckDB가 결과를 임시 parquet에 바로 쓴다(`COPY`, 행 순서 보존). row
         group을 행 묶음 크기로 잘게 끊는다. 연결은 `loader.private_query` —
         작은 상한의 별도 인스턴스이고, 그 상한에 걸리면 상한을 풀어 다시 한다.
      ② 연결을 닫는다 — DuckDB 캐시가 인스턴스와 함께 사라진다.
      ③ row group을 하나씩 읽어 SBDF table slice로 쓰고 버린다.
    사용자 SQL을 묶음마다 다시 돌리지 않는 이유: `ORDER BY` 없는 조회는 실행마다
    행 순서가 같다는 보장이 없다. 쓰는 중에는 `<out>.part`에 쓰고 끝나면 바꿔
    단다 — 중간에 실패해도 반쯤 쓴 SBDF가 완성본처럼 남지 않는다.

    `report(라벨)`로 단계를 알린다(수 GB면 분 단위라 단계가 안 보이면 멈춘 것과
    구별되지 않는다).
    """
    import pyarrow.parquet as pq

    from etreport.data.sbdf_writer import SbdfWriter
    say = report or (lambda _label: None)
    t0 = time.monotonic()
    body = sql.strip().rstrip(";")
    target = Path(out)
    tmp = target.with_name(target.name + ".part.parquet")
    part = target.with_name(target.name + ".part")
    try:
        say("DB에서 읽어 임시 파일로 옮기는 중…")
        _copy_parquet(db_path, body, tmp, say)
        pf = pq.ParquetFile(tmp)
        rows = pf.metadata.num_rows
        cols = len(pf.schema_arrow.names)
        say(f"{rows:,}행 × {cols:,}열 ({time.monotonic() - t0:.0f}초) · SBDF 쓰는 중…")
        with part.open("wb", buffering=1 << 20) as f:
            w = SbdfWriter(f, pf.schema_arrow)
            for g in range(pf.num_row_groups):
                # 묶음 하나만 메모리에 — 쓰고 나면 다음 묶음이 자리를 넘겨받는다
                w.write(pf.read_row_group(g))
                say(f"SBDF 쓰는 중… {w.rows:,} / {rows:,}행")
            w.close()
        del pf
        part.replace(target)
    except (MemoryError, duckdb.OutOfMemoryException) as e:
        raise MemoryError(
            f"SBDF로 옮길 메모리가 모자랍니다 — {e}\n\n"
            "CSV나 parquet으로 저장하면 메모리를 거의 쓰지 않습니다"
            "(Spotfire에서 같은 결과로 열립니다).") from e
    finally:
        tmp.unlink(missing_ok=True)
        part.unlink(missing_ok=True)
    log.info("SBDF 저장 %s — %d행 × %d열, %.0f초", out, rows, cols,
             time.monotonic() - t0)
    return rows


def _copy_parquet(db_path: str, body: str, tmp: Path,
                  say: Callable[[str], None]) -> None:
    """사용자 SQL 결과를 row group이 작은 parquet으로 — SBDF 묶음의 원천.

    row group 하나가 곧 SBDF에 쓸 때 메모리에 올라오는 묶음이다(`CHUNK_BYTES`).
    처음에는 열 수로 정한 작은 상한으로 하고(캐시가 표만큼 자라지 않게), DuckDB가
    그 상한에서 모자라다고 하면 **상한을 풀어**(물리 메모리의 80%, DuckDB 기본값)
    한 번 더 한다 — 넘는 몫은 `temp_directory`로 흘러가 느려질 뿐 저장은 된다.
    """
    from etreport.data.loader import CHUNK_BYTES, private_query, total_memory_bytes
    path = str(tmp).replace("'", "''")
    need = None
    for attempt in range(2):
        limit = (f"{COPY_BASE_BYTES >> 20}MiB" if attempt == 0 else
                 f"{max(need or 0, int((total_memory_bytes() or 8 << 30) * 0.8)) >> 20}MiB")
        try:
            with private_query(db_path, limit) as con:
                ncols = len(con.execute(f"SELECT * FROM (\n{body}\n) LIMIT 0")
                            .description)
                if attempt == 0:
                    # 이 연결만의 인스턴스라 상한을 바꿔도 다른 조회와 상관없다
                    need = COPY_BASE_BYTES + ncols * COPY_BYTES_PER_COL
                    con.execute(f"SET memory_limit='{need >> 20}MiB'")
                group = max(MIN_GROUP_ROWS, CHUNK_BYTES // (8 * max(1, ncols)))
                con.execute(f"COPY (\n{body}\n) TO '{path}' "
                            f"(FORMAT PARQUET, ROW_GROUP_SIZE {group})")
            return
        except duckdb.OutOfMemoryException as e:
            if attempt:
                raise
            log.warning("SBDF 임시 파일 — 작은 상한에서 모자람(%s), 상한을 풀어 다시", e)
            say("메모리 상한을 풀어 다시 옮기는 중… (느려질 수 있습니다)")
            tmp.unlink(missing_ok=True)


def copy_to(db_path: str, sql: str, out: str, fmt: str) -> str:
    """조회 결과를 DuckDB가 **파일로 직접** 쓰게 한다 (메모리 경유 없음).

    fmt는 "csv" 또는 "parquet". CSV는 엑셀에서 한글이 깨지지 않도록 BOM을
    앞에 붙인다 — DuckDB가 다 쓴 뒤 3바이트만 앞에 이어 붙인다.
    """
    from etreport.data.loader import readonly_query
    opts = ("FORMAT CSV, HEADER" if fmt == "csv" else "FORMAT PARQUET")
    target = Path(out)
    tmp = target.with_name(target.name + ".part") if fmt == "csv" else target
    with readonly_query(db_path, uncapped=True) as con:
        con.execute(f"COPY (\n{sql}\n) TO '{str(tmp).replace(chr(39), chr(39) * 2)}'"
                    f" ({opts})")
    if fmt == "csv":
        with target.open("wb") as dst:
            dst.write(b"\xef\xbb\xbf")
            with tmp.open("rb") as src:
                while chunk := src.read(1 << 20):
                    dst.write(chunk)
        tmp.unlink(missing_ok=True)
    return out


def save_wide(preset, on_log: Callable[[str], None] | None = None) -> list[str]:
    """적재가 끝난 wide et_data를 프리셋 옵션대로 CSV/SBDF로 내보낸다.

    대상은 ``SELECT * FROM et_data`` (적재 결과 그대로). 위치는
    ``preset.out_dir``(비면 DB 파일 옆), 파일명은 `et_data.csv` /
    `et_data.sbdf` 고정 — S3 업로드가 같은 이름을 기대한다.

    헤드리스(§13 예약 실행)에서도 돌므로 모달을 띄우지 않는다. 실패는 로그로만
    남기고 넘어간다 — 적재는 이미 끝났고, 내보내기 하나가 실패했다고 파이프라인
    전체를 실패시키면 안 된다.

    반환: 실제로 저장한 파일 경로 목록.
    """
    if not (preset.save_csv or preset.save_sbdf):
        return []
    say = on_log or log.info
    db_path = preset.db_path
    if not db_path:
        say("⚠ CSV/SBDF 저장 건너뜀 — DB 경로가 비어 있습니다")
        return []
    target_dir = Path(preset.out_dir) if preset.out_dir else Path(db_path).parent
    target_dir.mkdir(parents=True, exist_ok=True)
    base = target_dir / "et_data"
    saved: list[str] = []

    if preset.save_csv:
        try:
            copy_to(db_path, "SELECT * FROM et_data", str(base) + ".csv", "csv")
            saved.append(str(base) + ".csv")
        except Exception as e:                       # noqa: BLE001
            say(f"⚠ et_data.csv 저장 실패 — {e}")

    if preset.save_sbdf:
        try:
            export_sbdf(db_path, "SELECT * FROM et_data", str(base) + ".sbdf",
                        report=say)
            saved.append(str(base) + ".sbdf")
        except Exception as e:                       # noqa: BLE001
            say(f"⚠ et_data.sbdf 저장 실패 — {e}")
    return saved
