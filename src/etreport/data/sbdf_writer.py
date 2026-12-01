"""SBDF 파일을 **행 묶음 단위로 흘려 쓰는** 작성기 — 표 전체를 메모리에 올리지 않는다.

왜 직접 쓰나: `spotfire.sbdf.export_data()`는 pandas 프레임 **하나**만 받는다.
그래서 표 전체가 pandas로 먼저 올라와야 하고, 안에서 열마다 `fillna()` 사본과
NULL 마스크를 한 벌 더 만든다(`_export_obj_dataframe`) — 피크가 표 크기의 2~3배다.
표가 커지면 이 방식은 어떻게 나눠 읽어도 결국 메모리 오류가 난다.

SBDF 형식 자체는 원래 **table slice**(행 묶음) 단위로 이어 쓰는 구조라서, 묶음
하나를 쓰고 버리면 메모리는 묶음 크기만큼만 든다. 이 모듈은 공식 구현
(spotfire 패키지에 들어 있는 TIBCO sbdf-c)의 쓰기 순서를 바이트 단위로 그대로
따른다. `tests/test_sbdf_writer.py`가 공식 `export_data(encoding_rle=False)`
결과와 **바이트가 같은지**, 공식 `import_data`로 되읽은 값이 같은지 확인한다.

형식 요약(리틀 엔디언):
  섹션 머리 = 0xDF 0x5B <섹션 id>
  파일 머리(1) · 표 메타데이터(2) · table slice(3) × N · 표 끝(5)
  table slice = 열 수(int32) + column slice(4) × 열 수
  column slice = 값 배열 + 속성 수 + ("IsInvalid", 비트 배열)
값 배열은 평문(plain) 인코딩만 쓴다 — bool만 공식 구현처럼 비트 배열이다.
"""
from __future__ import annotations

import struct
from collections.abc import Iterable
from typing import BinaryIO

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

# 섹션 id
_FILEHEADER, _TABLEMETADATA, _TABLESLICE, _COLUMNSLICE, _TABLEEND = 1, 2, 3, 4, 5
# 값 인코딩
_PLAIN, _BITARRAY = 1, 3
# 값 타입 id (sbdf-c valuetypeid.h)
BOOL, INT, LONG, FLOAT, DOUBLE = 0x01, 0x02, 0x03, 0x04, 0x05
DATETIME, DATE, TIME, TIMESPAN = 0x06, 0x07, 0x08, 0x09
STRING, BINARY = 0x0A, 0x0C

#: 0001-01-01 ~ 1970-01-01 (ms) — SBDF 날짜·시각은 0001-01-01부터의 밀리초다
_EPOCH_OFFSET_MS = 62_135_596_800_000
_MS_PER_DAY = 86_400_000

_NUMPY_OF = {INT: "<i4", LONG: "<i8", FLOAT: "<f4", DOUBLE: "<f8",
             DATETIME: "<i8", DATE: "<i8", TIME: "<i8", TIMESPAN: "<i8"}


def _i32(v: int) -> bytes:
    return struct.pack("<i", v)


def _string(s: str) -> bytes:
    raw = s.encode("utf-8")
    return _i32(len(raw)) + raw


def _section(sid: int) -> bytes:
    return bytes((0xDF, 0x5B, sid))


def sbdf_type(t: pa.DataType) -> int:
    """arrow 타입 → SBDF 값 타입. 모르는 타입은 문자열로 쓴다(값을 잃지 않게)."""
    if pa.types.is_dictionary(t):
        return sbdf_type(t.value_type)
    if pa.types.is_boolean(t):
        return BOOL
    if pa.types.is_int8(t) or pa.types.is_int16(t) or pa.types.is_int32(t) \
            or pa.types.is_uint8(t) or pa.types.is_uint16(t):
        return INT
    if pa.types.is_integer(t):
        return LONG
    if pa.types.is_float16(t) or pa.types.is_float32(t):
        return FLOAT
    if pa.types.is_floating(t) or pa.types.is_decimal(t):
        return DOUBLE
    if pa.types.is_timestamp(t):
        return DATETIME
    if pa.types.is_date(t):
        return DATE
    if pa.types.is_time(t):
        return TIME
    if pa.types.is_duration(t):
        return TIMESPAN
    if pa.types.is_binary(t) or pa.types.is_large_binary(t) \
            or pa.types.is_fixed_size_binary(t):
        return BINARY
    return STRING


def _bits(mask: np.ndarray) -> bytes:
    """bool 배열 → 비트 배열(앞 원소가 상위 비트, 마지막 바이트는 오른쪽을 0으로)."""
    return _i32(len(mask)) + np.packbits(mask, bitorder="big").tobytes()


def _invalid_mask(arr: pa.Array, vt: int) -> np.ndarray:
    """NULL(그리고 실수의 NaN)을 IsInvalid로 — pandas `isnull`과 같은 판정."""
    mask = arr.is_null()
    if vt in (FLOAT, DOUBLE) and pa.types.is_floating(arr.type):
        mask = pc.or_(mask, pc.fill_null(pc.is_nan(arr), False))
    return mask.to_numpy(zero_copy_only=False)


def _fixed_values(arr: pa.Array, vt: int, invalid: np.ndarray) -> bytes:
    """고정 폭 값(숫자·날짜·시각) → 리틀 엔디언 바이트. 무효 칸은 0."""
    t = arr.type
    if vt == DATETIME:
        if t.tz is not None:                     # 시간대가 있으면 UTC 벽시계로
            arr = arr.cast(pa.timestamp(t.unit))
        ms = arr.cast(pa.timestamp("ms"), safe=False).cast(pa.int64())
        arr = pc.add(ms, _EPOCH_OFFSET_MS)
    elif vt == DATE:
        days = arr.cast(pa.date32()).cast(pa.int32()).cast(pa.int64())
        arr = pc.add(pc.multiply(days, _MS_PER_DAY), _EPOCH_OFFSET_MS)
    elif vt == TIME:
        arr = arr.cast(pa.time64("us")).cast(pa.int64())
        arr = pc.divide(arr, 1000)
    elif vt == TIMESPAN:
        arr = arr.cast(pa.duration("ms"), safe=False).cast(pa.int64())
    elif pa.types.is_decimal(t):
        arr = arr.cast(pa.float64())
    dtype = _NUMPY_OF[vt]
    zero = 0.0 if vt in (FLOAT, DOUBLE) else 0
    vals = pc.fill_null(arr, zero).to_numpy(zero_copy_only=False)
    vals = vals.astype(dtype, copy=False)
    if invalid.any():                            # NaN도 0으로(공식 구현과 같다)
        vals = np.where(invalid, np.zeros(1, dtype=dtype), vals)
    return _i32(len(vals)) + vals.tobytes()


def _varlen_values(arr: pa.Array, vt: int) -> bytes:
    """문자열·바이너리 → 개수 + 전체 바이트 수 + (7비트 길이 + 바이트) × n.

    파이썬 루프 없이 numpy로 조립한다 — lot id 같은 문자열 열이 행마다 돈다.
    """
    if vt == STRING:
        if not (pa.types.is_string(arr.type) or pa.types.is_large_string(arr.type)):
            arr = _as_text(arr)
        arr = pc.fill_null(arr, "").cast(pa.large_string())
    else:
        arr = pc.fill_null(arr.cast(pa.large_binary()), b"")
    n = len(arr)
    bufs = arr.buffers()
    offs = np.frombuffer(bufs[1], dtype="<i8")[arr.offset:arr.offset + n + 1]
    data = (np.frombuffer(bufs[2], dtype=np.uint8) if bufs[2] is not None
            else np.zeros(0, np.uint8))
    lens = np.diff(offs)
    # 7비트 길이의 바이트 수: <2^7 → 1, <2^14 → 2, …
    nb = np.ones(n, dtype=np.int64)
    for k in (7, 14, 21, 28):
        nb += lens >= (1 << k)
    size = nb + lens
    total = int(size.sum())
    out = np.empty(total, dtype=np.uint8)
    start = np.cumsum(size) - size
    for k in range(int(nb.max()) if n else 0):
        sel = nb > k
        byte = (lens[sel] >> (7 * k)) & 0x7F
        byte |= np.where(nb[sel] > k + 1, 0x80, 0)
        out[start[sel] + k] = byte
    if total and lens.sum():
        src0 = offs[:-1]
        dest = np.repeat(start + nb - src0, lens) + np.arange(offs[0], offs[-1])
        out[dest] = data[offs[0]:offs[-1]]
    return _i32(n) + _i32(total) + out.tobytes()


def _as_text(arr: pa.Array) -> pa.Array:
    """문자열로 바꿀 수 없는 타입(리스트·구조체 등)은 파이썬 표기로 적는다."""
    try:
        return arr.cast(pa.string())
    except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
        return pa.array([None if v is None else str(v) for v in arr.to_pylist()],
                        type=pa.string())


def _column_slice(arr: pa.Array, vt: int) -> bytes:
    if isinstance(arr, pa.ChunkedArray):
        arr = arr.combine_chunks()
    if pa.types.is_dictionary(arr.type):
        arr = arr.dictionary_decode()
    invalid = _invalid_mask(arr, vt)
    if vt == BOOL:
        vals = pc.fill_null(arr, False).to_numpy(zero_copy_only=False)
        body = bytes((_BITARRAY, BOOL)) + _bits(vals.astype(bool, copy=False))
    elif vt in (STRING, BINARY):
        body = bytes((_PLAIN, vt)) + _varlen_values(arr, vt)
    else:
        body = bytes((_PLAIN, vt)) + _fixed_values(arr, vt, invalid)
    if invalid.any():
        props = _i32(1) + _string("IsInvalid") + bytes((_BITARRAY, BOOL)) \
            + _bits(invalid)
    else:
        props = _i32(0)
    return _section(_COLUMNSLICE) + body + props


class SbdfWriter:
    """열 이름·타입을 먼저 정하고 행 묶음을 이어 쓴다.

        with SbdfWriter(f, schema) as w:
            for batch in batches:
                w.write(batch)
    """

    def __init__(self, f: BinaryIO, schema: pa.Schema) -> None:
        self.f = f
        self.names = list(schema.names)
        self.types = [sbdf_type(t) for t in schema.types]
        self.rows = 0
        f.write(_section(_FILEHEADER) + bytes((1, 0)))
        self._write_metadata()

    def _write_metadata(self) -> None:
        # 표 메타데이터 0개, 열 메타데이터 Name(String)·DataType(Binary 1바이트)
        head = [_section(_TABLEMETADATA), _i32(0), _i32(len(self.names)), _i32(2),
                _string("Name"), bytes((STRING, 0)),
                _string("DataType"), bytes((BINARY, 0))]
        self.f.write(b"".join(head))
        for name, vt in zip(self.names, self.types, strict=True):
            self.f.write(b"\x01" + _string(str(name)) + b"\x01" + _i32(1)
                         + bytes((vt,)))

    def write(self, batch: pa.RecordBatch | pa.Table, rows_per_slice: int = 0) -> None:
        """묶음 하나를 table slice로 쓴다(`rows_per_slice`가 있으면 그만큼 나눠)."""
        n = batch.num_rows
        if n == 0:
            return
        step = rows_per_slice if rows_per_slice > 0 else n
        for lo in range(0, n, step):
            part = batch.slice(lo, min(step, n - lo))
            self.f.write(_section(_TABLESLICE) + _i32(len(self.names)))
            for i, vt in enumerate(self.types):
                self.f.write(_column_slice(part.column(i), vt))
        self.rows += n

    def close(self) -> None:
        self.f.write(_section(_TABLEEND))

    def __enter__(self) -> SbdfWriter:
        return self

    def __exit__(self, exc_type, *_exc) -> None:
        if exc_type is None:
            self.close()


def write_sbdf(path: str, schema: pa.Schema,
               batches: Iterable[pa.RecordBatch | pa.Table],
               rows_per_slice: int = 0) -> int:
    """묶음들을 SBDF 파일 하나로 쓰고 행 수를 돌려준다."""
    with open(path, "wb", buffering=1 << 20) as f, SbdfWriter(f, schema) as w:
        for b in batches:
            w.write(b, rows_per_slice)
    return w.rows
