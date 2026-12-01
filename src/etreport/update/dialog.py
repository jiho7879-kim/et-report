"""업데이트 창 두 개.

- `UpdateDialog` — 새 버전 안내 [지금 업데이트] [나중에] [이 버전 건너뛰기].
  앱 시작 시 백그라운드 확인에서 새 버전이 있으면 뜬다. 강제하지 않는다.
- `UpdateLogDialog` — [도움말] → [업데이트 확인…]. 확인 과정을 한 줄씩(요청 주소·
  HTTP 상태·릴리스마다 고르거나 뺀 이유·판정) 보여 준다. 같은 버전으로 개발
  실행하면 "아무 일도 없는" 것이 정상인지 고장인지 구별이 안 됐다 — 이 창의
  마지막 `판정:` 줄이 그것을 말한다. 비교 버전을 바꿔 다시 확인할 수 있다.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QFontDatabase, QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)

from etreport import version
from etreport.paths import update_tmp_dir
from etreport.update import apply as upd_apply
from etreport.update import checker

#: 마지막 확인 결과 — 시작할 때 조용히 돈 확인도 [업데이트 확인] 창에서 보이게.
last_result: checker.CheckResult | None = None


class _CheckThread(QThread):
    found = Signal(object)          # CheckResult

    def __init__(self, parent=None, current: str | None = None) -> None:
        super().__init__(parent)
        self.current = current

    def run(self) -> None:
        global last_result
        try:
            res = checker.check(self.current)
        except Exception as e:      # noqa: BLE001 — 스레드에서 죽으면 아무도 모른다
            res = checker.CheckResult(current=version.current(),
                                      error=f"{e.__class__.__name__}: {e}")
        checker.log.info("업데이트 확인: %s", res.summary().replace("\n", " "))
        last_result = res
        self.found.emit(res)


class _DownloadThread(QThread):
    progress = Signal(int, int)
    done = Signal(object)           # Path | Exception

    def __init__(self, info: checker.UpdateInfo) -> None:
        super().__init__()
        self.info = info

    def run(self) -> None:
        dest = update_tmp_dir() / self.info.asset_name
        try:
            checker.download(self.info, dest, self.progress.emit)
            self.done.emit(dest)
        except Exception as e:                     # noqa: BLE001 — UI로 전달
            self.done.emit(e)


class UpdateDialog(QDialog):
    """업데이트 여부는 항상 사용자가 선택한다."""

    def __init__(self, info: checker.UpdateInfo, settings, parent=None) -> None:
        super().__init__(parent)
        self.info = info
        self.settings = settings
        self.setWindowTitle("ET Report 업데이트")
        self.setMinimumWidth(520)

        lay = QVBoxLayout(self)
        head = QLabel(
            f"<b style='font-size:15px'>새 버전이 있습니다</b><br>"
            f"현재 {version.label()}  →  <b>v{info.version}</b>"
            f"<br><span style='color:gray'>{info.asset_name}</span>"
        )
        head.setTextFormat(Qt.RichText)
        lay.addWidget(head)

        notes = QTextBrowser()
        notes.setMarkdown(info.notes)
        notes.setMaximumHeight(220)
        lay.addWidget(notes)

        self.bar = QProgressBar()
        self.bar.setVisible(False)
        lay.addWidget(self.bar)

        row = QHBoxLayout()
        self.btn_skip = QPushButton("이 버전 건너뛰기")
        self.btn_later = QPushButton("나중에")
        self.btn_go = QPushButton("지금 업데이트")
        self.btn_go.setDefault(True)
        row.addWidget(self.btn_skip)
        row.addStretch(1)
        row.addWidget(self.btn_later)
        row.addWidget(self.btn_go)
        lay.addLayout(row)

        self.btn_later.clicked.connect(self.reject)
        self.btn_skip.clicked.connect(self._skip)
        self.btn_go.clicked.connect(self._start_download)

    # ──────────────────────────────────────────────────────────
    def _skip(self) -> None:
        self.settings.skipped_version = self.info.version
        self.settings.save()
        self.reject()

    def _start_download(self) -> None:
        for b in (self.btn_go, self.btn_later, self.btn_skip):
            b.setEnabled(False)
        self.bar.setVisible(True)
        self._dl = _DownloadThread(self.info)
        self._dl.progress.connect(self._on_progress)
        self._dl.done.connect(self._on_done)
        self._dl.start()

    def _on_progress(self, done: int, total: int) -> None:
        self.bar.setMaximum(max(total, 1))
        self.bar.setValue(done)

    def _on_done(self, result) -> None:
        from PySide6.QtWidgets import QApplication, QMessageBox

        if isinstance(result, Exception):
            self._fail(f"다운로드 실패: {result}")
            return
        try:
            # 자산이 단일 exe면 파일 하나를 덮어쓰고, zip이면 풀어서 폴더째 붓는다.
            kind, source = upd_apply.plan(result)
            upd_apply.apply_and_restart(source, kind)
        except upd_apply.UpdateNotApplicable as e:
            # 소스 실행 등 — 교체할 설치 폴더가 없다. 절대 진행하지 않는다.
            QMessageBox.information(self, "업데이트", str(e))
            self._fail("적용하지 않았습니다")
            return
        except Exception as e:                       # noqa: BLE001 — UI로 전달
            QMessageBox.critical(self, "업데이트 실패",
                                 f"새 버전을 적용하지 못했습니다:\n{e}")
            self._fail("적용 실패")
            return
        # 다이얼로그를 닫고 앱을 종료하면 배치가 폴더를 교체하고 재시작한다.
        QApplication.instance().quit()

    def _fail(self, msg: str) -> None:
        self.bar.setFormat(msg)
        for b in (self.btn_go, self.btn_later, self.btn_skip):
            b.setEnabled(True)


def check_async(parent, settings) -> None:
    """앱 시작 후 호출 — 조용하다. 새 버전이 있고 건너뛴 버전이 아니면 창을 띄운다.

    실패·최신이면 로그만 남긴다. 무슨 일이 있었는지는 [도움말] → [업데이트 확인…]
    (`UpdateLogDialog`)에서 이 확인의 기록부터 볼 수 있다.
    """
    th = _CheckThread(parent)

    def _on_found(res) -> None:
        info = res.info
        if info is None:
            return
        if info.version == getattr(settings, "skipped_version", None):
            res.note(f"v{info.version}는 [이 버전 건너뛰기]로 고른 버전이라 시작할 때 묻지 않음")
            return
        UpdateDialog(info, settings, parent).exec()

    th.found.connect(_on_found)
    th.finished.connect(th.deleteLater)
    th.start()
    parent._update_check_thread = th   # GC 방지


def extra_notes(res: checker.CheckResult, settings) -> list[str]:
    """확인 기록에 덧붙일 '그래서 왜 아무 일도 없나' 줄들 — 창과 테스트가 함께 쓴다."""
    import sys
    out: list[str] = []
    skipped = getattr(settings, "skipped_version", None)
    if skipped:
        out.append(f"건너뛰기로 고른 버전: v{skipped}"
                   + ("  ← 지금 찾은 새 버전이라 시작할 때는 묻지 않는다"
                      if res.info and res.info.version == skipped else ""))
    if not getattr(sys, "frozen", False):
        out.append("소스 실행(.py) — [업데이트 받기]는 받기·검사까지만 하고 교체는 하지 "
                   "않는다. 교체까지 보려면 exe + tools/update_sandbox.py")
    for name in ("apply_update.log", "apply_update.prev.log"):
        f = update_tmp_dir() / name
        if f.is_file():
            try:
                body = f.read_text(encoding="ascii", errors="replace").strip()
            except OSError:
                continue
            out.append(f"지난 교체 기록 ({f}):")
            out.extend("  " + ln for ln in body.splitlines()[-15:])
            break
    return out


class UpdateLogDialog(QDialog):
    """[도움말] → [업데이트 확인…] — 확인 과정 전체를 보여 주고 다시 확인한다."""

    def __init__(self, settings, parent=None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.result: checker.CheckResult | None = None
        self.setWindowTitle("업데이트 확인")
        self.resize(720, 480)

        lay = QVBoxLayout(self)
        self.head = QLabel("확인 중…")
        self.head.setTextFormat(Qt.PlainText)
        self.head.setWordWrap(True)
        lay.addWidget(self.head)

        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        lay.addWidget(self.text, 1)

        row = QHBoxLayout()
        row.addWidget(QLabel("비교 버전"))
        self.ver = QLineEdit()
        self.ver.setPlaceholderText(version.current())
        self.ver.setToolTip("비우면 지금 버전. 1.0.0처럼 낮게 적으면 '새 버전이 있을 때'를 "
                            "시험할 수 있다(이 창 안에서만).")
        self.ver.setMaximumWidth(110)
        row.addWidget(self.ver)
        self.btn_again = QPushButton("다시 확인")
        self.btn_unskip = QPushButton("건너뛰기 해제")
        self.btn_copy = QPushButton("기록 복사")
        self.btn_get = QPushButton("업데이트 받기")
        self.btn_close = QPushButton("닫기")
        for b in (self.btn_again, self.btn_unskip, self.btn_copy):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(self.btn_get)
        row.addWidget(self.btn_close)
        lay.addLayout(row)

        self.btn_again.clicked.connect(self.run_check)
        self.ver.returnPressed.connect(self.run_check)
        self.btn_unskip.clicked.connect(self._unskip)
        self.btn_copy.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self.text.toPlainText()))
        self.btn_get.clicked.connect(self._get)
        self.btn_close.clicked.connect(self.accept)
        self.btn_get.setEnabled(False)
        self.btn_unskip.setVisible(bool(getattr(settings, "skipped_version", None)))

        if last_result is not None:                  # 시작할 때 돈 확인부터 보여 준다
            self.show_result(last_result, title="시작할 때 확인한 결과")
        self.run_check()

    # ──────────────────────────────────────────────────────────
    def run_check(self) -> None:
        cur = self.ver.text().strip() or None
        if cur:
            try:
                cur = str(checker.Version(cur.lstrip("vV")))
            except checker.InvalidVersion:
                self.head.setText(f"버전 형식이 아닙니다: {cur!r} (예: 1.5.0)")
                return
        self.btn_again.setEnabled(False)
        self.head.setText("확인 중…")
        self._th = _CheckThread(self, cur)
        self._th.found.connect(self.show_result)
        self._th.finished.connect(lambda: self.btn_again.setEnabled(True))
        self._th.start()

    def show_result(self, res: checker.CheckResult, title: str = "") -> None:
        self.result = res
        self.head.setText(res.summary())
        lines = [f"── {title} ──"] if title else []
        lines += [*res.trace, "", *extra_notes(res, self.settings)]
        self.text.setPlainText("\n".join(lines).rstrip())
        self.btn_get.setEnabled(res.info is not None)

    def _unskip(self) -> None:
        self.settings.skipped_version = None
        self.settings.save()
        self.btn_unskip.setVisible(False)
        self.run_check()

    def _get(self) -> None:
        if self.result and self.result.info:
            UpdateDialog(self.result.info, self.settings, self).exec()


def open_update_log(parent, settings) -> UpdateLogDialog:
    dlg = UpdateLogDialog(settings, parent)
    dlg.show()                     # 비모달 — 로그를 보면서 다른 창을 만질 수 있게
    return dlg
