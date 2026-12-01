"""Post-extraction handoff and whole-frame export safety regressions."""
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
import pytest

from etreport.data import exporting


@pytest.fixture
def con():
    db = duckdb.connect()
    yield db
    db.close()


def _wide_db(tmp_path, rows=20000, items=300) -> str:
    path = tmp_path / "data.duckdb"
    db = duckdb.connect(str(path))
    cols = ", ".join(f"random() AS i{n}" for n in range(items))
    db.execute(f"create table et_data as select range AS k, {cols} from range({rows})")
    db.close()
    return str(path)


def _read_sbdf(path):
    """SBDF를 되읽는다 — 공식 spotfire 리더가 있으면 그것으로, 없으면 건너뛴다."""
    sbdf = pytest.importorskip("spotfire.sbdf")
    return sbdf.import_data(str(path))


def test_sbdf_is_not_gated_by_memory_estimate(tmp_path, monkeypatch):
    """★ SBDF는 추정으로 미리 거부하지 않는다 — 가용 메모리가 바닥이라 읽혀도 쓴다.

    예전 사전 점검(가용 메모리 × 0.5 ÷ 3)이 예전 버전에서 잘 되던 수 GB
    내보내기까지 막았다. 모자라면 실제 할당에서 실패할 뿐이다.
    """
    from etreport.data import extractor
    monkeypatch.setattr(extractor, "available_memory_bytes", lambda: 10)
    labels = []
    out = tmp_path / "out.sbdf"
    n = exporting.export_sbdf(_wide_db(tmp_path), "select * from et_data;",
                              str(out), report=labels.append)
    assert n == 20000
    assert out.stat().st_size > 20000 * 300 * 8
    assert any("20,000행 × 301열" in s for s in labels)     # 단계가 보인다
    assert labels[-1] == "SBDF 쓰는 중… 20,000 / 20,000행"


def test_wide_db_export_is_not_blocked_by_read_cap(tmp_path, monkeypatch):
    """★ 열이 많은 DB도 SQL 창 미리보기·CSV/parquet·SBDF가 읽기 상한에 막히지 않는다.

    DuckDB 스캔은 열마다 블록을 고정해 두어서(열 하나 ≈ 0.5MB) item 5,000열이면
    결과 크기와 상관없이 2.5GB가 먼저 든다. 2~6GB 상한 아래에서는 미리보기 200행도
    시작하자마자 `failed to pin block`으로 떨어졌다 — 같은 비율을 작게 만든다.
    """
    from etreport.data import loader
    from etreport.ui.widgets.sql_dialog import preview_query
    db = _wide_db(tmp_path, rows=40000, items=200)
    monkeypatch.setattr(loader, "duckdb_memory_limit", lambda total=None: "16MB")
    sql = "select * from et_data"
    assert preview_query(db, sql)[0].shape == (200, 201)
    exporting.copy_to(db, sql, str(tmp_path / "q.parquet"), "parquet")
    assert exporting.export_sbdf(db, sql, str(tmp_path / "q.sbdf")) == 40000


def test_sbdf_streams_row_groups_and_round_trips(tmp_path, monkeypatch):
    """★ 행 묶음으로 나눠 써도 한 번에 읽은 것과 값·열 순서·행 순서가 같다.

    같은 이름 열(`a_1`로 바뀐다)·문자열·NULL을 섞는다. 묶음이 여러 개 생기고
    임시 parquet·`.part` 파일은 남지 않는다.
    """
    import numpy as np

    from etreport.data import loader
    db = _wide_db(tmp_path, rows=9000, items=40)
    monkeypatch.setattr(loader, "CHUNK_BYTES", 8 * 42 * 2048)  # 2,048행씩 → 5묶음
    sql = ("select i3 as a, i5 as a, 'L' || k as lot, "
           "case when k % 7 = 0 then null else i1 end as holes, * "
           "from et_data order by k desc")
    labels = []
    out = tmp_path / "x.sbdf"
    assert exporting.export_sbdf(db, sql, str(out), report=labels.append) == 9000
    assert sum("SBDF 쓰는 중… " in s and "/" in s for s in labels) == 5
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data.duckdb", "x.sbdf"]
    got = _read_sbdf(out)
    with duckdb.connect(db, read_only=True) as c:
        want = c.execute(sql).df()
    assert list(got.columns) == ["a", "a_1", *want.columns[2:]]
    assert list(got["lot"]) == list(want["lot"])
    num = [c for c in want.columns[2:] if c != "lot"]
    np.testing.assert_array_equal(got[num].to_numpy(float), want[num].to_numpy(float))
    assert got["holes"].isna().sum() == want["holes"].isna().sum() > 0


def test_sbdf_retries_copy_without_cap_when_duckdb_runs_out(tmp_path, monkeypatch):
    """★ 작은 상한에서 DuckDB가 모자라다고 하면 상한을 풀어 다시 한다(느려도 저장)."""
    from contextlib import contextmanager

    from etreport.data import loader
    real, limits = loader.private_query, []

    @contextmanager
    def flaky(db_path, memory_limit):
        limits.append(memory_limit)
        with real(db_path, memory_limit) as con:
            if len(limits) == 1:
                raise duckdb.OutOfMemoryException("Out of Memory Error: test")
            yield con
    monkeypatch.setattr(loader, "private_query", flaky)
    labels = []
    n = exporting.export_sbdf(_wide_db(tmp_path, 100, 3), "select * from et_data",
                              str(tmp_path / "o.sbdf"), report=labels.append)
    assert n == 100 and len(limits) == 2
    assert any("상한을 풀어" in s for s in labels)


def test_sbdf_memory_failure_points_to_streaming_formats(tmp_path, monkeypatch):
    from etreport.data import sbdf_writer

    def boom(*_a, **_k):
        raise MemoryError("boom")
    monkeypatch.setattr(sbdf_writer.SbdfWriter, "write", boom)
    out = tmp_path / "out.sbdf"
    with pytest.raises(MemoryError, match="CSV나 parquet"):
        exporting.export_sbdf(_wide_db(tmp_path, 10, 2), "select * from et_data",
                              str(out))
    assert not out.exists() and not (tmp_path / "out.sbdf.part").exists()


def test_handoff_populates_lots_without_applying():
    from etreport.ui.analysis_ws import AnalysisWorkspace
    config = SimpleNamespace(db_path="")
    ws = SimpleNamespace(cfg=lambda: config, _load_lots=Mock(),
                         _mark_unapplied=Mock(), apply_config=Mock())
    AnalysisWorkspace.connect_db(ws, "new.duckdb")
    assert config.db_path == "new.duckdb"
    ws._load_lots.assert_called_once_with("new.duckdb")
    ws._mark_unapplied.assert_called_once()
    ws.apply_config.assert_not_called()


@pytest.mark.parametrize("fmt", ["csv", "parquet"])
def test_streaming_exports_write_files(tmp_path, fmt):
    path = tmp_path / "data.duckdb"
    db = duckdb.connect(str(path))
    db.execute("create table et_data as select * from range(5)")
    db.close()
    target = tmp_path / f"data.{fmt}"
    assert exporting.copy_to(str(path), "select * from et_data", str(target), fmt) == str(target)
    assert target.stat().st_size > 0
