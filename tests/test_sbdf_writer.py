"""SBDF 흘려 쓰기 — 공식 구현과 바이트가 같고, 되읽으면 값이 같다.

`spotfire` 패키지가 있으면 공식 `export_data(encoding_rle=False)`와 바이트를
대조하고 공식 `import_data`로 되읽는다. 없으면 아래 작은 리더로 구조와 값을
확인한다(사내 PC·CI 어디서든 한쪽은 돈다).
"""
import datetime as dt
import io
import struct

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest

from etreport.data import sbdf_writer as sw


# ── 시험용 최소 리더(평문·비트 배열만) ───────────────────────
class _R:
    def __init__(self, b: bytes) -> None:
        self.b, self.i = b, 0

    def take(self, n):
        v = self.b[self.i:self.i + n]
        self.i += n
        return v

    def u8(self):
        return self.take(1)[0]

    def i32(self):
        return struct.unpack("<i", self.take(4))[0]

    def sec(self):
        assert self.take(2) == b"\xdf\x5b"
        return self.u8()

    def string(self):
        return self.take(self.i32()).decode()

    def varint(self):
        v = shift = 0
        while True:
            c = self.u8()
            v |= (c & 0x7F) << shift
            shift += 7
            if c < 0x80:
                return v

    def array(self):
        enc, vt = self.u8(), self.u8()
        n = self.i32()
        if enc == 3:
            bits = np.unpackbits(np.frombuffer(self.take((n + 7) // 8), np.uint8))
            return vt, bits[:n].astype(bool)
        assert enc == 1
        if vt in (sw.STRING, sw.BINARY):
            self.i32()
            vals = [self.take(self.varint()) for _ in range(n)]
            return vt, [v.decode() for v in vals] if vt == sw.STRING else vals
        dtype = sw._NUMPY_OF[vt]
        return vt, np.frombuffer(self.take(n * np.dtype(dtype).itemsize), dtype)


def _mini_read(raw: bytes) -> tuple[list[str], list[int], dict[str, list]]:
    r = _R(raw)
    assert r.sec() == 1 and r.take(2) == b"\x01\x00"
    assert r.sec() == 2 and r.i32() == 0
    ncol, nmd = r.i32(), r.i32()
    assert nmd == 2
    assert (r.string(), r.u8(), r.u8()) == ("Name", sw.STRING, 0)
    assert (r.string(), r.u8(), r.u8()) == ("DataType", sw.BINARY, 0)
    names, types = [], []
    for _ in range(ncol):
        assert r.u8() == 1
        names.append(r.string())
        assert r.u8() == 1 and r.i32() == 1
        types.append(r.u8())
    cols = {n: [] for n in names}
    while (sid := r.sec()) == 3:
        assert r.i32() == ncol
        for name in names:
            assert r.sec() == 4
            _vt, vals = r.array()
            vals = list(vals)
            for _ in range(r.i32()):
                assert r.string() == "IsInvalid"
                _b, bad = r.array()
                vals = [None if x else v for v, x in zip(vals, bad, strict=True)]
            cols[name].extend(vals)
    assert sid == 5 and r.i == len(raw)
    return names, types, cols


def _write(table: pa.Table, rows_per_slice=0) -> bytes:
    buf = io.BytesIO()
    w = sw.SbdfWriter(buf, table.schema)
    w.write(table, rows_per_slice)
    w.close()
    return buf.getvalue()


def _frame(n=23) -> pd.DataFrame:
    """슬라이스(7행)마다 NULL이 한 칸씩 — 공식 구현과 속성 유무가 같아지는 모양."""
    df = pd.DataFrame({
        "f": [np.nan if i % 7 == 0 else i * 0.37 for i in range(n)],
        "i64": np.arange(n, dtype="int64") - 5,
        "i32": np.arange(n, dtype="int32"),
        "s": [None if i % 7 == 0 else "로트" + "x" * (i * 900) for i in range(n)],
        "b": [i % 3 == 0 for i in range(n)],
        "t": pd.to_datetime([dt.datetime(2026, 1, 1, 12) + dt.timedelta(seconds=i * 3601.5)
                             for i in range(n)]),
    })
    df.loc[[0, 7, 14, 21], "t"] = pd.NaT
    return df


def _arrow(df: pd.DataFrame) -> pa.Table:
    t = pa.Table.from_pandas(df, preserve_index=False)
    return t.set_column(5, "t", t.column("t").cast(pa.timestamp("ms")))


def test_bytes_equal_official_writer(tmp_path):
    """★ 공식 sbdf-c 구현(encoding_rle=False)과 바이트까지 같다."""
    sbdf = pytest.importorskip("spotfire.sbdf")
    df = _frame()
    ref = tmp_path / "ref.sbdf"
    sbdf.export_data(df, str(ref), rows_per_slice=7, encoding_rle=False)
    assert _write(_arrow(df), rows_per_slice=7) == ref.read_bytes()


def test_official_reader_round_trip(tmp_path):
    sbdf = pytest.importorskip("spotfire.sbdf")
    df = _frame()
    out = tmp_path / "me.sbdf"
    out.write_bytes(_write(_arrow(df), rows_per_slice=5))
    got = sbdf.import_data(str(out))
    assert list(got.columns) == list(df.columns)
    np.testing.assert_array_equal(got["f"].isna(), df["f"].isna())
    assert list(got["s"].fillna("∅")) == list(df["s"].fillna("∅"))
    assert list(got["i64"]) == list(df["i64"])
    assert pd.to_datetime(got["t"]).equals(df["t"])


def test_mini_reader_values_and_slices():
    """spotfire 없이도 — 슬라이스를 나눠 써도 값·NULL·긴 문자열(7비트 길이 3바이트)."""
    df = _frame()
    df["s"] = [None if i % 7 == 0 else "가" * (i * 1000) for i in range(len(df))]
    names, types, cols = _mini_read(_write(_arrow(df), rows_per_slice=4))
    assert names == list(df.columns)
    assert types == [sw.DOUBLE, sw.LONG, sw.INT, sw.STRING, sw.BOOL, sw.DATETIME]
    assert cols["f"] == [None if np.isnan(v) else v for v in df["f"]]
    assert cols["s"] == [None if pd.isna(v) else v for v in df["s"]]
    assert cols["b"] == list(df["b"])
    t0 = cols["t"][1] - sw._EPOCH_OFFSET_MS
    assert dt.datetime(1970, 1, 1) + dt.timedelta(milliseconds=int(t0)) == df["t"][1]


def test_types_dates_binary_dictionary_and_empty():
    t = pa.table({
        "d": pa.array([dt.date(2026, 12, 1), None]),
        "tm": pa.array([dt.time(1, 2, 3, 4000), dt.time(0)]),
        "dur": pa.array([dt.timedelta(seconds=2), None], pa.duration("us")),
        "bin": pa.array([b"\x00\xff", None]),
        "cat": pa.array(["A", None]).dictionary_encode(),
        "u8": pa.array([1, 2], pa.uint8()),
        "nul": pa.array([None, None], pa.null()),
        "lst": pa.array([[1, 2], None]),
        "dec": pa.array([1, 2], pa.decimal128(5, 2)),
        "ts_tz": pa.array([0, None], pa.timestamp("us", tz="Asia/Seoul")),
    })
    _names, types, cols = _mini_read(_write(t))
    assert types == [sw.DATE, sw.TIME, sw.TIMESPAN, sw.BINARY, sw.STRING, sw.INT,
                     sw.STRING, sw.STRING, sw.DOUBLE, sw.DATETIME]
    assert cols["d"][0] == (dt.date(2026, 12, 1) - dt.date(1, 1, 1)).days * 86_400_000
    assert cols["tm"][0] == 3_723_004 and cols["dur"] == [2000, None]
    assert cols["bin"] == [b"\x00\xff", None] and cols["cat"] == ["A", None]
    assert cols["nul"] == [None, None] and cols["lst"][1] is None
    assert cols["ts_tz"] == [sw._EPOCH_OFFSET_MS, None]
    # 행이 없는 결과도 열 정의만 있는 SBDF가 된다
    names, _t, cols = _mini_read(_write(t.slice(0, 0)))
    assert names[0] == "d" and cols["d"] == []
