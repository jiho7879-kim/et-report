"""자동 업데이트 — 버전 원본 · 확인 · 받기 검사 · 시험 수단.

GitHub는 가짜 `requests.get`으로, 로컬 소스는 tmp 폴더로 대신한다.
"""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

import pytest
import requests

from etreport import __version__, version
from etreport.update import checker

ROOT = Path(__file__).resolve().parents[1]
EXE = b"MZ" + b"\0" * 62


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(checker.SOURCE_ENV, raising=False)
    yield
    version.set_pretend(None)
    checker.set_source(None)


# ── 버전 원본 ─────────────────────────────────────────────
def test_version_has_one_source_and_is_deployed_value():
    assert __version__ == "1.6.0"
    proj = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in proj["project"]          # 숫자를 두 곳에 두지 않는다
    assert "version" in proj["project"]["dynamic"]
    assert proj["tool"]["setuptools"]["dynamic"]["version"]["attr"] == \
        "etreport.__version__"


@pytest.mark.parametrize("text,want", [
    ("v1.6.0", "1.6.0"), ("V1.6.0", "1.6.0"), ("1.6", "1.6"),
    ("ETReport-1.7.2-win64.exe", "1.7.2"), ("ETReport_v2.0.1.exe", "2.0.1"),
    ("release-1.10.0", "1.10.0"),
])
def test_parse_version_reads_tags_and_file_names(text, want):
    assert str(checker.parse_version(text)) == want


def test_parse_version_ignores_bare_numbers():
    assert checker.parse_version("ETReport-win64.exe") is None
    assert checker.parse_version("") is None


def test_pretend_version_is_for_comparison_and_labelled():
    version.set_pretend("v1.0.0")
    assert version.current() == "1.0.0" and version.is_pretend()
    assert "시험" in version.label() and __version__ in version.label()
    version.set_pretend(None)
    assert version.current() == __version__
    with pytest.raises(ValueError):
        version.set_pretend("abc")


# ── 로컬 소스 ─────────────────────────────────────────────
def _release_dir(tmp_path, *names):
    d = tmp_path / "release"
    d.mkdir()
    for n in names:
        (d / n).write_bytes(EXE)
    return d


def test_local_source_finds_the_highest_version(tmp_path):
    d = _release_dir(tmp_path, "ETReport-1.5.0-win64.exe",
                     "ETReport-1.7.0-win64.exe", "readme.txt")
    checker.set_source(str(d))
    res = checker.check("1.6.0")
    assert res.info and res.info.version == "1.7.0" and res.info.source == "local"
    assert res.seen[0].startswith("v1.7.0")
    assert checker.check("1.7.0").info is None
    assert "최신" in checker.check("1.7.0").summary()


def test_env_source_is_used_and_pretend_drives_comparison(tmp_path, monkeypatch):
    d = _release_dir(tmp_path, f"ETReport-{__version__}-win64.exe")
    monkeypatch.setenv(checker.SOURCE_ENV, str(d))
    assert checker.check().info is None                  # 같은 버전 → 묻지 않는다
    version.set_pretend("1.0.0")
    assert checker.check().info.version == __version__


def test_missing_source_folder_is_an_error_not_an_exception(tmp_path):
    checker.set_source(str(tmp_path / "nope"))
    res = checker.check("1.0.0")
    assert res.info is None and "없습니다" in res.error


def test_local_download_is_copied_and_verified(tmp_path):
    d = _release_dir(tmp_path, "ETReport-2.0.0-win64.exe")
    checker.set_source(str(d))
    info = checker.check("1.0.0").info
    dest = tmp_path / "got.exe"
    seen = []
    checker.download(info, dest, lambda a, b: seen.append((a, b)))
    assert dest.read_bytes() == EXE and seen[-1] == (len(EXE), len(EXE))


def test_verify_rejects_html_instead_of_exe(tmp_path):
    p = tmp_path / "x.exe"
    p.write_bytes(b"<!DOCTYPE html><html>login</html>")
    info = checker.UpdateInfo("2.0.0", "v2.0.0", "", "x.exe", "", 0)
    with pytest.raises(checker.DownloadError, match="HTML"):
        checker.verify(p, info)
    p.write_bytes(b"version https://git-lfs.github.com/spec/v1\n")
    with pytest.raises(checker.DownloadError, match="LFS"):
        checker.verify(p, info)


# ── GitHub (가짜) ─────────────────────────────────────────
class _Resp:
    def __init__(self, data=None, status=200, body=b"", headers=None):
        self._data, self.status_code, self._body = data, status, body
        self.headers = {"Content-Length": str(len(body))} if body else {}
        self.headers.update(headers or {})

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def iter_content(self, chunk_size):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _rel(tag, name, draft=False):
    return {"tag_name": tag, "draft": draft, "body": f"notes {tag}",
            "assets": [{"name": name, "size": len(EXE),
                        "url": f"https://api/assets/{tag}",
                        "browser_download_url": f"https://web/{name}"}]}


@pytest.fixture
def fake_gh(monkeypatch):
    calls = []
    routes = {}

    def get(url, headers=None, **kw):
        calls.append((url, dict(headers or {})))
        for key, resp in routes.items():
            if url.endswith(key):
                return resp() if callable(resp) else resp
        return _Resp(status=404)

    monkeypatch.setattr(checker.requests, "get", get)
    checker.set_source("https://ghe.example/api/v3")
    return routes, calls


def test_highest_release_wins_and_drafts_are_skipped(fake_gh):
    routes, _ = fake_gh
    routes["/releases"] = _Resp([
        _rel("v1.6.1", "ETReport-1.6.1-win64.exe"),          # 가장 최근에 만든 것
        _rel("ETReport-1.7.0", "ETReport-1.7.0-win64.exe"),  # 태그 표기가 달라도
        _rel("v9.0.0", "ETReport-9.0.0-win64.exe", draft=True),
    ])
    res = checker.check("1.6.0")
    assert res.info.version == "1.7.0" and res.info.source == "release"


def test_release_download_uses_the_api_url_with_octet_stream(fake_gh, tmp_path):
    """private 저장소에서는 browser_download_url이 로그인 페이지를 준다."""
    routes, calls = fake_gh
    routes["/releases"] = _Resp([_rel("v1.7.0", "ETReport-1.7.0-win64.exe")])
    routes["/assets/v1.7.0"] = lambda: _Resp(body=EXE)
    info = checker.check("1.6.0").info
    checker.download(info, tmp_path / "n.exe")
    url, headers = calls[-1]
    assert url == "https://api/assets/v1.7.0"
    assert headers["Accept"] == "application/octet-stream"
    assert (tmp_path / "n.exe").read_bytes() == EXE


def test_download_falls_back_when_api_returns_html(fake_gh, tmp_path):
    routes, _ = fake_gh
    routes["/releases"] = _Resp([_rel("v1.7.0", "ETReport-1.7.0-win64.exe")])
    routes["/assets/v1.7.0"] = lambda: _Resp(body=b"<html>" + b"x" * 58)
    routes["/ETReport-1.7.0-win64.exe"] = lambda: _Resp(body=EXE)
    info = checker.check("1.6.0").info
    checker.download(info, tmp_path / "n.exe")
    assert (tmp_path / "n.exe").read_bytes() == EXE


def test_repo_files_are_used_when_there_are_no_releases(fake_gh):
    routes, _ = fake_gh
    routes["/releases"] = _Resp([])
    routes["/contents/release"] = _Resp([
        {"type": "file", "name": "ETReport-1.8.0-win64.exe", "path": "release/x",
         "size": 2, "url": "https://api/c", "download_url": "https://raw/c"},
        {"type": "file", "name": "ETReport.exe", "size": 2},     # 버전 없음 → 무시
    ])
    res = checker.check("1.6.0")
    assert res.info.version == "1.8.0" and res.info.source == "repo"
    assert "저장소 파일" in res.where


def test_http_errors_become_readable_reasons(fake_gh):
    routes, _ = fake_gh
    routes["/releases"] = _Resp(status=401)
    res = checker.check("1.6.0")
    assert res.info is None and "401" in res.error and "토큰" in res.error
    assert "실패" in res.summary()


# ── 로그인 없이 확인(토큰·리다이렉트) ─────────────────────
def test_sso_redirect_is_reported_not_followed(fake_gh, monkeypatch):
    """다른 호스트(로그인)로 보내면 따라가지 않고 그렇게 말한다 — 예전에는 토큰을
    떼고 따라가 로그인 HTML을 받아 '응답 해석 실패'로만 보였다."""
    routes, calls = fake_gh
    monkeypatch.setattr(checker, "TOKEN", "t0ken-abcd")
    routes["/releases"] = _Resp(status=302,
                                headers={"Location": "https://sso.example/login"})
    res = checker.check("1.6.0")
    assert res.info is None and "로그인" in res.error and "sso.example" in res.error
    assert len(calls) == 1
    assert any("…abcd" in t for t in res.trace)          # 어떤 토큰을 썼는지 보인다


def test_html_200_is_a_login_page_error(fake_gh):
    routes, _ = fake_gh
    routes["/releases"] = _Resp(data=None, headers={"Content-Type": "text/html"})
    res = checker.check("1.6.0")
    assert "로그인" in res.error


def test_same_host_api_redirect_is_followed(fake_gh):
    routes, _ = fake_gh
    routes["PA3_SRAM/releases"] = _Resp(
        status=301, headers={"Location": "https://ghe.example/api/v3/repositories/7/releases"})
    routes["/repositories/7/releases"] = _Resp([_rel("v1.7.0", "ETReport-1.7.0-win64.exe")])
    assert checker.check("1.6.0").info.version == "1.7.0"


def test_rejected_token_retries_anonymously(fake_gh, monkeypatch):
    routes, calls = fake_gh
    monkeypatch.setattr(checker, "TOKEN", "expired-token")
    answers = iter([_Resp(status=401),
                    _Resp([_rel("v1.7.0", "ETReport-1.7.0-win64.exe")])])
    routes["/releases"] = lambda: next(answers)
    res = checker.check("1.6.0")
    assert res.info.version == "1.7.0"
    assert "Authorization" in calls[0][1] and "Authorization" not in calls[1][1]


def test_token_is_read_from_env_then_appdata_file(tmp_path, monkeypatch):
    from etreport import paths
    monkeypatch.setattr(paths, "appdata_dir", lambda: tmp_path)
    monkeypatch.delenv(checker.TOKEN_ENV, raising=False)
    (tmp_path / checker.TOKEN_FILE).write_text(" file-token \n", encoding="utf-8")
    tok, where = checker._load_token()
    assert tok == "file-token" and "APPDATA" in where
    monkeypatch.setenv(checker.TOKEN_ENV, "env-token")
    assert checker._load_token()[0] == "env-token"


def test_no_token_is_committed_in_source():
    src = Path(checker.__file__).read_text(encoding="utf-8")
    assert not re.search(r"gh[pousr]_[A-Za-z0-9]{20,}", src)


# ── 명령줄 ────────────────────────────────────────────────
def test_check_update_cli_exit_codes(tmp_path, appdata):
    from etreport import app
    d = _release_dir(tmp_path, f"ETReport-{__version__}-win64.exe")
    base = ["--check-update", "--update-source", str(d)]
    assert app.main([*base, "--as-version", "1.0.0"]) == 10
    version.set_pretend(None)
    assert app.main(base) == 0
    assert app.main(["--check-update", "--update-source",
                     str(tmp_path / "nope")]) == 1
    assert app.main(["--check-update", "--as-version", "x.y"]) == 2


def test_release_notes_take_only_this_versions_section():
    sys.path.insert(0, str(ROOT / "build"))
    try:
        import build_release
    finally:
        sys.path.pop(0)
    notes = build_release.release_notes("1.6.0")
    assert "Excel 캐시 계층" in notes and "## " not in notes
    assert build_release.release_notes("0.0.0") == "ETReport v0.0.0"


# ── 확인 기록(같은 버전이라 아무 일도 없을 때 이유가 보이는가) ─────────
def test_trace_says_why_nothing_happens_at_the_same_version(fake_gh):
    """GitHub 최신 1.6.2를 1.6.2 소스로 실행 — '같은 버전'이 판정 줄에 적힌다."""
    routes, _ = fake_gh
    routes["/releases"] = _Resp([
        _rel("v1.6.2", "ETReport-1.6.2-win64.exe"),
        _rel("v1.6.3", "notes.txt"),                       # 자산 없음
        _rel("v9.0.0", "ETReport-9.0.0-win64.exe", draft=True),
    ])
    res = checker.check("1.6.2")
    text = "\n".join(res.trace)
    assert "HTTP 200" in text and "릴리스 3개" in text
    assert "v1.6.3: .exe/.zip 자산이 없어 뺌" in text
    assert "초안(draft)" in text
    assert "같은 버전이라 아무것도 하지 않음" in res.trace[-1]
    assert "새 버전 안내" in checker.check("1.6.0").trace[-1]


def test_trace_records_failures(fake_gh):
    routes, _ = fake_gh
    routes["/releases"] = _Resp(status=403)
    res = checker.check("1.6.0")
    assert res.trace[-1].startswith("실패: HTTP 403")


def test_update_log_dialog_shows_trace_and_recheck_with_another_version(
        qapp, tmp_path, appdata):
    from etreport.config.settings import Settings
    from etreport.update import dialog

    d = _release_dir(tmp_path, f"ETReport-{__version__}-win64.exe")
    checker.set_source(str(d))
    s = Settings()
    s.skipped_version = "9.9.9"
    dlg = dialog.UpdateLogDialog(s)
    dlg._th.wait(5000)
    qapp.processEvents()
    body = dlg.text.toPlainText()
    assert "같은 버전이라 아무것도 하지 않음" in body
    assert "건너뛰기로 고른 버전: v9.9.9" in body and "소스 실행" in body
    assert not dlg.btn_get.isEnabled()
    assert dlg.btn_unskip.isVisibleTo(dlg)

    dlg.ver.setText("1.0.0")                     # 이 창 안에서만 낮은 버전으로
    dlg.run_check()
    dlg._th.wait(5000)
    qapp.processEvents()
    assert "새 버전 안내" in dlg.text.toPlainText()
    assert dlg.btn_get.isEnabled()
    assert version.current() == __version__      # 앱 전체 버전은 그대로
    dlg.close()
