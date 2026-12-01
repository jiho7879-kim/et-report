"""앱 부팅 — 설정·카탈로그 → 상태 → 창 → 업데이트 확인(비동기).

사양서 §13의 부팅 순서를 그대로 따른다. 이 파일이 하는 일은 넷뿐이다.
  ① CLI 파싱 · 로깅 준비
  ② 전역 리소스: 폰트·QSS·설정·컬럼 카탈로그
  ③ 상태를 만들고 창 띄우기
  ④ 종료 시 설정 저장
화면 로직은 전부 ui/ 아래에 둔다 — 여기에 기능을 붙이지 말 것.

배포 형태(PyInstaller --onedir --windowed)에는 콘솔이 없어 `sys.stderr`가
None이고, 예외 트레이스백이 어디에도 남지 않는다. 사내 PC에서 "그냥 아무
반응이 없어요"를 진단할 수단이 필요하므로 파일 로그(`%APPDATA%\\ETReport\\logs`)와
excepthook을 여기서 건다. 앱을 죽이지는 않는다 — 사양서 전반의 오류 처리 방식
그대로 "중단하지 않고 남기고 알린다".
"""
from __future__ import annotations

import logging
import logging.handlers
import sys

from etreport import APP_NAME, __version__
from etreport.paths import log_file

LOG_FORMAT = "%(asctime)s  %(levelname)-7s %(name)s  %(message)s"
LOG_MAX_BYTES = 1_000_000        # 회전 1MB × 3개 — 로그가 디스크를 먹지 않게
LOG_BACKUPS = 3
# --log-level DEBUG로 켜도 우리 로그가 남의 라이브러리 수다에 묻히지 않게 한다
# (matplotlib 하나가 부팅 한 번에 수백 줄을 쓴다).
QUIET_LOGGERS = ("matplotlib", "PIL", "fontTools", "urllib3", "asyncio")


# ── ① 로깅 ────────────────────────────────────────────────────
def _setup_logging(level: str) -> None:
    """콘솔(있을 때만) + %APPDATA%\\ETReport\\logs\\etreport.log 회전 파일.

    basicConfig를 쓰지 않는 이유: --windowed exe에서는 sys.stderr가 None이라
    StreamHandler가 첫 로그에서 터진다. 핸들러를 직접 고른다.
    """
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    for h in list(root.handlers):            # 재진입(테스트·재실행) 시 중복 방지
        root.removeHandler(h)

    fmt = logging.Formatter(LOG_FORMAT)
    if sys.stderr is not None:
        con = logging.StreamHandler(sys.stderr)
        con.setFormatter(fmt)
        root.addHandler(con)
    try:
        fh = logging.handlers.RotatingFileHandler(
            log_file(), maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
            encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError as e:                     # 권한·경로 문제 — 콘솔 로그로 계속
        logging.getLogger("etreport").warning("로그 파일을 열지 못했습니다: %s", e)

    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(root.level, logging.WARNING))


def _install_excepthook(log: logging.Logger) -> None:
    """처리되지 않은 예외를 로그에 남기고 한 번만 알린다(앱은 계속 뜬 채로).

    PySide6는 슬롯 안에서 터진 예외를 sys.excepthook으로 넘긴다. 기본 훅은
    stderr에 찍고 마는데, 배포 exe에는 stderr가 없어 아무 일도 일어나지 않은
    것처럼 보인다. 같은 오류가 반복(예: paint 이벤트)될 때 모달이 쌓이지
    않도록 (타입, 메시지)별로 처음 한 번만 창을 띄운다.
    """
    seen: set[tuple[str, str]] = set()
    default = sys.excepthook

    def hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            default(exc_type, exc, tb)
            return
        log.critical("처리되지 않은 예외", exc_info=(exc_type, exc, tb))
        sig = (exc_type.__name__, str(exc))
        if sig in seen:
            return
        seen.add(sig)
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox
            if QApplication.instance() is None:      # 창이 뜨기 전이면 로그로 충분
                return
            QMessageBox.warning(
                None, f"{APP_NAME} — 오류",
                "예기치 않은 오류가 발생했습니다. 이어서 쓸 수 있지만 결과가 "
                "이상하면 앱을 다시 시작하세요.\n\n"
                f"{exc_type.__name__}: {exc}\n\n자세한 내용: {log_file()}")
        except Exception:                    # 알림 실패로 죽지는 않는다
            log.debug("오류 알림 창을 띄우지 못했습니다", exc_info=True)

    sys.excepthook = hook


# ── ② 전역 리소스 ─────────────────────────────────────────────
def _load_style(app) -> None:
    """폰트·스타일 — 실제 내용은 ui/theme.py가 갖는다(시각 단일 진실)."""
    from etreport.ui import theme

    theme.apply(app)


def _make_qapp(qt_args: list[str]):
    """QApplication 생성 — 인스턴스 만들기 전에 끝내야 하는 설정을 먼저 건다."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    # 125%·150% 배율 Windows에서 정수 반올림 때문에 레이아웃이 튀는 것을 막는다.
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    # 우리 플래그는 argparse가 먹었고, 남은 것(-platform offscreen 등)만 Qt에 넘긴다.
    app = QApplication(sys.argv[:1] + qt_args)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setOrganizationName("ETReport")       # QStandardPaths·QSettings 기준 이름
    _install_qt_korean(app)
    _set_windows_app_id()
    return app


def _install_qt_korean(app):
    """Qt 표준 문구(닫기·확인·취소·예/아니요)를 한국어로.

    번역을 싣지 않으면 QDialogButtonBox·QMessageBox의 버튼이 앱 전체에서
    `Close`·`Cancel`로 나온다. exe에서는 QLibraryInfo 경로가 번들 안을 가리키지
    않을 수 있어 PySide6 폴더 옆(`collect_all`이 싣는 자리)도 찾는다.
    없으면 영어로 남을 뿐이라 조용히 넘어간다.
    """
    from pathlib import Path

    import PySide6
    from PySide6.QtCore import QLibraryInfo, QTranslator

    dirs = [QLibraryInfo.path(QLibraryInfo.TranslationsPath),
            str(Path(PySide6.__file__).parent / "Qt" / "translations")]
    tr = QTranslator(app)                     # 부모를 app으로 — 앱과 수명이 같다
    if any(tr.load("qtbase_ko", d) for d in dirs if d):
        app.installTranslator(tr)
        return tr
    logging.getLogger(__name__).info("Qt 한국어 번역(qtbase_ko)을 찾지 못했습니다")
    return None


def _set_windows_app_id() -> None:
    """작업표시줄에서 python.exe가 아니라 ET Report로 묶이게 한다(Windows 전용)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PDE.ETReport")
    except Exception:                          # 작업표시줄 표시상의 문제일 뿐
        logging.getLogger("etreport").debug("AppUserModelID 설정 생략", exc_info=True)


def _prepare_catalog(log: logging.Logger):
    """컬럼 카탈로그 확보 — 캐시 → bdq 조회 → 기본 목록 순으로 물러선다.

    `ensure()`를 그대로 부르지 않는 이유: 캐시 JSON이 깨져 있으면 캐시 읽기에서
    예외가 나 조회까지 가지 못한다. 깨진 캐시는 버리고 조회로 넘어가야 한다
    (조회에 성공하면 캐시도 새로 쓰인다). bdq가 없는 개발 PC면 기본 목록.
    """
    from etreport.config.catalog import Catalog

    catalog = Catalog()
    try:
        if catalog.load_cache():
            return catalog
    except Exception as e:               # noqa: BLE001 — 캐시는 언제든 버릴 수 있다
        log.warning("카탈로그 캐시가 손상돼 무시합니다(%s)", e)
    try:
        catalog.refresh()                # bdq.getColumnInfo → 캐시 갱신
    except Exception as e:               # noqa: BLE001 — 없어도 앱은 떠야 한다
        log.warning("컬럼 카탈로그 조회 실패(%s) — 기본 컬럼 목록 사용", e)
        _seed_catalog(catalog)
    return catalog


# ── 진입점 ────────────────────────────────────────────────────
def _build_parser():
    import argparse

    ap = argparse.ArgumentParser(
        prog="etreport", description=f"{APP_NAME} — ET 데이터 리포트 자동화")
    ap.add_argument("--demo", action="store_true",
                    help="데모 데이터로 실행 (DB·Excel·bdq 없이 모든 기능 확인)")
    ap.add_argument("--demo-dir", default="",
                    help="데모 번들 위치 (기본 %%APPDATA%%\\ETReport\\demo)")
    ap.add_argument("--demo-rebuild", action="store_true",
                    help="데모 번들(DuckDB·템플릿)을 다시 만든다")
    ap.add_argument("--demo-lite", action="store_true",
                    help="데모를 화면에만 올린다 — 번들 파일·가짜 소스 없이")
    ap.add_argument("--no-update", action="store_true",
                    help="시작 시 새 버전 확인을 건너뛴다")
    # 업데이트 시험 — 소스의 버전 숫자를 고쳐 빌드하지 않고 흐름 전체를 밟는다.
    ap.add_argument("--as-version", metavar="X.Y.Z", default="",
                    help="이 버전인 척 업데이트를 확인한다(시험용 — 재시작에 따라가지 않음)")
    ap.add_argument("--update-source", metavar="폴더|URL", default="",
                    help="GitHub 대신 이 폴더의 exe(이름에 버전)로 업데이트를 확인한다 "
                         "(환경변수 ETREPORT_UPDATE_SOURCE와 같다)")
    ap.add_argument("--check-update", action="store_true",
                    help="창 없이 업데이트 확인 결과만 적고 끝낸다 "
                         "(종료 코드 0=최신 · 10=새 버전 · 1=실패)")
    # 예약 실행(§13) — 창을 띄우지 않고 추출·적재만 하고 끝난다.
    # 작업 스케줄러가 이 인자로 exe를 부른다(etreport/schedule.py).
    ap.add_argument("--run-extract", metavar="프리셋",
                    help="창 없이 그 추출 프리셋으로 추출·적재하고 종료한다")
    ap.add_argument("--days", type=int, default=1,
                    help="--run-extract의 추출 기간 (오늘 포함 최근 N일, 기본 1)")
    ap.add_argument("--log-level", default="INFO",
                    choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                    help="로그 상세도 (기본 INFO)")
    ap.add_argument("--version", action="version",
                    version=f"{APP_NAME} {__version__}")
    return ap


def main(argv: list[str] | None = None) -> int:
    args, qt_args = _build_parser().parse_known_args(argv)

    _setup_logging(args.log_level)
    log = logging.getLogger("etreport")
    # **빌드 스탬프를 맨 앞에 남긴다.** "코드를 고쳤는데 exe가 그대로"라는 신고가
    # 오면 이 한 줄이 새 빌드를 실행 중인지부터 갈라 준다(etreport/buildinfo.py).
    from etreport.buildinfo import get as build_info
    log.info("%s 시작 — %s · Python %s · %s", APP_NAME, build_info().label(),
             sys.version.split()[0], sys.platform)
    _install_excepthook(log)

    from etreport import version
    from etreport.update import checker
    try:
        version.set_pretend(args.as_version)
    except ValueError as e:
        log.error("%s", e)
        return 2
    if args.update_source:
        checker.set_source(args.update_source)
    if version.is_pretend() or args.update_source:
        log.info("업데이트 시험 — 현재 %s · 소스 %s", version.label(), checker.source())
    if args.check_update:
        return _check_update_cli(log)

    # 예약 실행 — **창을 만들기 전에** 갈라진다. QApplication을 띄우지 않는다
    # (창 없는 세션에서 그 자리에 멈출 수 있고, 파이프라인은 Qt가 필요 없다).
    # 종료 코드가 그대로 작업 스케줄러의 실행 이력이 된다.
    if args.run_extract:
        from etreport.schedule import run_headless
        return run_headless(args.run_extract, args.days, args.log_level)

    from etreport import demo
    from etreport.config.settings import Settings
    from etreport.model.state import AppState
    from etreport.ui.mainwindow import MainWindow

    app = _make_qapp(qt_args)
    _load_style(app)

    settings = Settings.load()                # 깨졌으면 기본값으로 복구(§10.8)
    catalog = _prepare_catalog(log)

    state = AppState()
    if args.demo:
        if args.demo_lite:
            demo.load_demo(state)              # 화면만 — 파일도 가짜 소스도 없이
        else:
            demo.prepare(state, settings, root=args.demo_dir or None,
                         rebuild=args.demo_rebuild)
        log.info("데모 모드 — %d 포인트 · item %d · lot %d",
                 state.data.height, len(state.aliases()),
                 state.data["lot"].n_unique())

    win = MainWindow(settings, catalog, state)
    if args.demo and not args.demo_lite:
        demo.stage_window(win)
    win.show()

    # 업데이트 확인은 창이 뜬 뒤 백그라운드로. 실패는 조용히 무시한다(§11.5).
    if args.no_update or args.demo:
        log.info("업데이트 확인 건너뜀 (%s)", "--no-update" if args.no_update else "데모")
    else:
        try:
            from etreport.update.dialog import check_async
            check_async(win, settings)       # 새 버전 있으면 선택 창
        except Exception as e:               # noqa: BLE001
            log.warning("업데이트 확인 생략: %s", e)

    _note_version_change(win, settings, log)

    code = app.exec()
    try:
        # 데모는 설정을 저장하지 않는다 — 사용자의 settings.json에 데모 파일
        # 경로가 남으면 다음 실사용에서 엉뚱한 파일을 가리킨다.
        if args.demo:
            log.info("데모 모드 — 설정을 저장하지 않습니다")
        else:
            settings.save()
    except Exception as e:                   # noqa: BLE001 — 종료는 막지 않는다
        log.error("설정 저장 실패: %s", e)
    log.info("종료 (code=%d)", code)
    return code


def _check_update_cli(log) -> int:
    """`--check-update` — 결과를 콘솔(있으면)과 로그에 적고 종료 코드로 알린다."""
    from etreport.update import checker
    res = checker.check()
    lines = [res.summary(), *(f"  {s}" for s in res.seen)]
    for line in lines:
        log.info("%s", line)
    if sys.stdout is not None:             # 배포 exe(--windowed)에는 콘솔이 없다
        print("\n".join(lines))
    if res.error:
        return 1
    return 10 if res.info else 0


def _note_version_change(win, settings, log) -> None:
    """버전이 바뀌어 처음 뜬 실행이면 알린다 — 자동 교체가 됐다는 확인.

    교체 배치가 실패를 남겼으면(`apply_update.log`) 그것도 말한다. 배치는 창이
    없어서, 실패해도 예전 exe가 그냥 다시 떠서 사용자는 아무것도 모른다.
    """
    from etreport import __version__
    from etreport.paths import update_tmp_dir
    prev = settings.last_run_version
    settings.last_run_version = __version__
    msg = ""
    if prev and prev != __version__:
        msg = f"v{prev} → v{__version__} 업데이트되었습니다"
        log.info("%s", msg)
    blog = update_tmp_dir() / "apply_update.log"
    try:
        text = blog.read_text(encoding="ascii", errors="replace") if blog.exists() else ""
        if "failed after" in text:
            msg = "업데이트 교체에 실패했습니다 — 로그: " + str(blog)
            log.warning("%s\n%s", msg, text[-2000:])
        if text:
            # 지우지 않고 한 칸 물려 둔다 — [업데이트 확인] 창이 지난 교체 기록을 보여 준다.
            blog.replace(blog.with_name("apply_update.prev.log"))
    except OSError as e:
        log.debug("업데이트 로그를 읽지 못함: %s", e)
    if msg:
        from etreport.ui.widgets.toast import toast
        toast(win, msg)


def _seed_catalog(catalog) -> None:
    """bdq를 못 쓰는 개발 환경용 기본 컬럼 목록."""
    from etreport.config.catalog import ColumnInfo
    catalog.columns = [ColumnInfo(n, t) for n, t in [
        ("line_id", "STRING"), ("tkout_time", "TIMESTAMP"),
        ("root_lot_id", "STRING"), ("lot_id", "STRING"), ("wafer_id", "STRING"),
        ("slot_no", "INT"), ("chip_x_pos", "INT"), ("chip_y_pos", "INT"),
        ("site_no", "INT"), ("total_site_cnt", "INT"), ("temperature", "FLOAT"),
        ("step_id", "STRING"), ("step_seq", "STRING"), ("device_id", "STRING"),
        ("product_id", "STRING"), ("mask_set", "STRING"), ("flow_id", "STRING"),
        ("recipe_id", "STRING"), ("eqp_id", "STRING"), ("chamber_id", "STRING"),
        ("lot_type", "STRING"), ("item_id", "STRING"), ("value", "DOUBLE"),
        ("meas_flag", "INT"), ("retest_cnt", "INT"), ("create_dttm", "TIMESTAMP"),
    ]]
    catalog.fetched_at = "(기본값)"


if __name__ == "__main__":
    raise SystemExit(main())
