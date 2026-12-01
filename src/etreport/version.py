"""지금 실행 중인 버전 — 업데이트 비교와 화면 표기가 읽는 곳.

원본은 `etreport.__version__` 하나다. 여기에는 **시험용 덮어쓰기** 하나만 더 있다:
`--as-version 1.5.0`으로 띄우면 앱이 자기를 1.5.0이라고 여기고 업데이트를
확인한다. 예전에는 업데이트를 시험하려고 `__init__.py`의 숫자를 손으로 바꿔
빌드했고, 그 숫자가 원래대로 돌아오지 않은 채 배포되는 일이 생겼다(1.3.0 소스로
1.6.0을 배포 → 실행할 때마다 "새 버전이 있습니다").

**환경변수로는 받지 않는다.** 업데이트 배치가 새 exe를 다시 띄울 때 환경을
물려주므로, 환경변수로 버전을 속이면 갱신된 exe도 자기를 옛 버전으로 보고
업데이트 창을 끝없이 다시 띄운다. 명령줄 인자는 재시작에 따라가지 않는다.
"""
from __future__ import annotations

from packaging.version import InvalidVersion, Version

from etreport import __version__

_pretend: str | None = None


def set_pretend(v: str | None) -> None:
    """시험용 버전을 정한다(None이면 해제). 버전 형식이 아니면 ValueError."""
    global _pretend
    if not v:
        _pretend = None
        return
    try:
        _pretend = str(Version(v.strip().lstrip("vV")))
    except InvalidVersion as e:
        raise ValueError(f"버전 형식이 아닙니다: {v!r} (예: 1.5.0)") from e


def current() -> str:
    """업데이트 비교에 쓰는 지금 버전 — 시험용 값이 있으면 그것."""
    return _pretend or __version__


def is_pretend() -> bool:
    return _pretend is not None


def label() -> str:
    """화면 표기. 시험 중이면 진짜 버전을 함께 적어 헷갈리지 않게 한다."""
    if _pretend:
        return f"v{_pretend} (시험 — 실제 v{__version__})"
    return f"v{__version__}"
