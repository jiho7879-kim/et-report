"""새 버전 확인 — 사내 GitHub(Enterprise) 또는 로컬 폴더.

어디서 새 exe를 찾나 (`check()`가 이 순서로 본다)
-------------------------------------------------
1. **GitHub Releases** — 태그 ``vX.Y.Z`` 에 자산 ``ETReport-X.Y.Z-win64.exe``
   (예전 onedir은 ``…zip``). `build/build_release.py --publish`가 이렇게 올린다.
2. **저장소에 커밋된 exe** — Releases가 하나도 없으면 저장소 폴더(`REPO_PATHS`)에서
   이름에 버전이 든 exe(``ETReport-1.6.0-win64.exe``·``ETReport_v1.6.0.exe`` …)를
   찾는다. exe를 손으로 저장소에 올려 버전을 관리하는 흐름이 있어서다 — 예전에는
   Releases만 봐서 이 경우 "새 버전 없음"으로 조용히 끝났다.
3. **로컬 폴더** — `ETREPORT_UPDATE_SOURCE`(또는 `--update-source`)가 폴더면
   GitHub 대신 그 폴더의 exe를 본다. 업데이트 흐름을 네트워크·릴리스 없이
   시험하는 길이다(README "업데이트 시험").

버전은 **태그 / 파일 이름에서 숫자만** 읽는다(`parse_version`) — ``v1.6.0``,
``V1.6.0``, ``ETReport-1.6.0``, ``release-1.6`` 이 전부 같은 규칙을 탄다. 예전에는
``tag.lstrip("v")``만 해서 표기가 조금만 달라도 조용히 None이었다.

가장 높은 버전을 고른다. `releases/latest`는 "가장 최근에 만든 릴리스"라 예전
버전을 고쳐 다시 올리면 그것이 최신으로 잡혔다.

**exe를 먼저 고른다.** 둘 다 올라와 있으면 파일 하나만 바꾸면 되는 쪽이 안전하다.
실행 중인 exe는 Windows에서 잠겨 있으므로, 어느 쪽이든 앱이 끝난 뒤 배치가
교체한다(apply.py 참고).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests
from packaging.version import InvalidVersion, Version

log = logging.getLogger(__name__)

# ── 사내 환경 설정 ────────────────────────────────────────────────
# GitHub Enterprise API 베이스.
API_BASE = os.environ.get("ETREPORT_GH_API", "https://github.samsungds.net/api/v3")
OWNER = os.environ.get("ETREPORT_GH_OWNER", "jiho7879-kim")
REPO = os.environ.get("ETREPORT_GH_REPO", "PA3_SRAM")
# 토큰 — **소스에 적지 않는다**(이 저장소는 공개라 커밋한 토큰은 누구나 읽는다).
# 찾는 순서는 `_load_token()` 참고: 환경변수 → %APPDATA% 파일 → 빌드 때 구운 파일.
TOKEN_ENV = "ETREPORT_GH_TOKEN"
TOKEN_FILE = "gh_token.txt"
# 사내 CA 인증서 경로. 사내 GHE는 사설 CA라 requests 기본 번들로는 검증이 깨진다.
CA_BUNDLE: str | bool = False
TIMEOUT = 10  # 초 — 실패해도 앱 시작을 막지 않도록 짧게
#: 릴리스가 없을 때 exe를 찾아볼 저장소 폴더("" = 맨 위). 쉼표로 덮어쓸 수 있다.
REPO_PATHS: tuple[str, ...] = tuple(
    p.strip().strip("/") for p in
    os.environ.get("ETREPORT_GH_PATHS", ",release,releases,dist,exe").split(","))
#: 시험용 로컬 폴더(또는 GitHub 대신 쓸 다른 API 베이스) — 비면 GitHub.
SOURCE_ENV = "ETREPORT_UPDATE_SOURCE"

if CA_BUNDLE is False:
    # 검증을 끈 채로 부르면 요청마다 InsecureRequestWarning이 로그를 덮는다.
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:                        # noqa: BLE001 — 경고 끄기는 선택
        pass


def _load_token() -> tuple[str | None, str]:
    """(토큰, 어디서 읽었나). 없으면 (None, "없음").

    1. 환경변수 `ETREPORT_GH_TOKEN` — 토큰을 돌리거나 시험할 때
    2. `%APPDATA%\\ETReport\\gh_token.txt` — PC 한 대만 다른 토큰을 쓸 때
    3. 번들의 `assets/gh_token.txt` — `build_release.py`가 빌드 때 굽는다(커밋 안 함)
    """
    if tok := (os.environ.get(TOKEN_ENV) or "").strip():
        return tok, f"환경변수 {TOKEN_ENV}"
    files: list[tuple[Path, str]] = []
    try:
        from etreport import paths
        files.append((paths.appdata_dir() / TOKEN_FILE, "%APPDATA% 파일"))
    except Exception:                        # noqa: BLE001 — 경로를 못 구하면 다음 후보
        pass
    try:
        from etreport import resources
        if (p := resources.find(f"assets/{TOKEN_FILE}")) is not None:
            files.append((p, "빌드에 구운 파일"))
    except Exception:                        # noqa: BLE001
        pass
    for path, label in files:
        try:
            tok = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if tok:
            return tok, f"{label} ({path})"
    return None, "없음"


TOKEN, TOKEN_SOURCE = _load_token()


def _masked(tok: str | None) -> str:
    return f"…{tok[-4:]}" if tok and len(tok) > 8 else ("있음" if tok else "없음")


@dataclass(frozen=True)
class UpdateInfo:
    version: str            # "1.4.0"
    tag: str                # "v1.4.0" (저장소·로컬 파일이면 파일 이름)
    notes: str              # 릴리스 노트(markdown)
    asset_name: str
    asset_url: str          # 받을 주소 — http(s) URL 또는 로컬 파일 경로
    asset_size: int
    api_url: str = ""       # GitHub API 자산 주소(private 저장소에서 받는 정식 경로)
    source: str = "release"  # release | repo | local


@dataclass
class CheckResult:
    """확인 결과 전부 — [업데이트 확인] 창과 `--check-update`가 그대로 보여 준다.

    `info`가 None이면 새 버전이 없거나 확인에 실패한 것이고, 둘은 `error`로 가른다.
    """
    current: str
    info: UpdateInfo | None = None
    latest: str = ""                 # 찾은 것 중 가장 높은 버전("" = 하나도 없음)
    error: str = ""
    where: str = ""                  # 어디를 봤나(사람이 읽는 한 줄)
    seen: list[str] = field(default_factory=list)   # 찾은 후보(버전 · 이름)
    #: 확인 과정 한 줄씩 — 요청 주소·HTTP 상태·후보마다 고르거나 뺀 이유·판정.
    #: [업데이트 확인] 창이 그대로 보여 준다. 같은 버전이라 "아무 일도 없을 때"
    #: 그게 같은 버전 때문인지·못 찾아서인지·실패인지를 가르는 근거다.
    trace: list[str] = field(default_factory=list)

    def note(self, msg: str) -> None:
        self.trace.append(msg)
        log.debug("업데이트 확인 · %s", msg)

    def summary(self) -> str:
        if self.error:
            return f"확인 실패 — {self.error}\n({self.where})"
        if self.info:
            return (f"새 버전 v{self.info.version}이 있습니다 "
                    f"(현재 v{self.current}, {self.info.asset_name})")
        if not self.latest:
            return f"올라온 exe를 찾지 못했습니다.\n({self.where})"
        return f"최신 버전입니다 (현재 v{self.current}, 올라온 최신 v{self.latest})"


def _headers(accept: str = "application/vnd.github+json",
             token: str | bool | None = True) -> dict[str, str]:
    """요청 머리글. `token=False`면 토큰 없이(익명).

    `Authorization: token …` 형식을 쓴다 — `Bearer`는 GHE 버전에 따라 받지 않는
    곳이 있고, 받지 않으면 오류 없이 **익명 요청**으로 처리된다.
    """
    h = {"Accept": accept}
    tok = TOKEN if token is True else (token or None)
    if tok:
        h["Authorization"] = f"token {tok}"
    return h


#: 내려받을 자산 확장자 — **앞쪽이 우선**. exe 한 장이 폴더째 붓는 것보다 안전하다.
ASSET_SUFFIXES = (".exe", ".zip")

_VER_RE = re.compile(r"(?<![\d.])v?(\d+(?:\.\d+){1,3})(?![\d])", re.IGNORECASE)


def parse_version(text: str) -> Version | None:
    """태그·파일 이름에서 버전 숫자를 읽는다. 없으면 None.

    `win64`의 64처럼 점 없는 숫자는 버전으로 보지 않는다(점이 하나 이상 필요).
    """
    for m in _VER_RE.finditer(str(text or "")):
        try:
            return Version(m.group(1))
        except InvalidVersion:
            continue
    return None


def pick_asset(assets: list[dict]) -> dict | None:
    """릴리스 자산 목록에서 내려받을 것 하나. 없으면 None.

    같은 확장자가 여럿이면 **이름 순 첫 번째**를 쓴다 — 릴리스마다 자산 순서가
    흔들려도 고르는 결과가 같아야 한다(디버깅 가능성).
    """
    for suffix in ASSET_SUFFIXES:
        hit = sorted((a for a in assets
                      if str(a.get("name", "")).lower().endswith(suffix)),
                     key=lambda a: str(a.get("name", "")))
        if hit:
            return hit[0]
    return None


def _newer(found: list[tuple[Version, UpdateInfo]], res: CheckResult) -> CheckResult:
    """후보 중 가장 높은 버전 → 현재보다 높으면 res.info."""
    if not found:
        res.note("판정: 비교할 후보가 없다 → 아무것도 하지 않음")
        return res
    found.sort(key=lambda t: t[0])
    res.seen = [f"v{v} · {i.asset_name}" for v, i in reversed(found)]
    top_v, top = found[-1]
    res.latest = str(top_v)
    try:
        cur = Version(res.current)
    except InvalidVersion:
        res.error = f"현재 버전을 해석할 수 없습니다: {res.current!r}"
        return res
    if top_v > cur:
        res.info = top
        res.note(f"판정: 올라온 최신 v{top_v} > 현재 v{cur} → 새 버전 안내")
    elif top_v == cur:
        res.note(f"판정: 올라온 최신 v{top_v} = 현재 v{cur} → 같은 버전이라 아무것도 하지 않음")
    else:
        res.note(f"판정: 올라온 최신 v{top_v} < 현재 v{cur} → 현재가 더 새로워 아무것도 하지 않음")
    return res


# ── 소스 1·2: GitHub ──────────────────────────────────────────────
class LoginRedirect(Exception):
    """API가 JSON 대신 로그인(SSO) 페이지로 돌려보냈다."""


def _get(url: str, token: str | bool | None = True, **kw):
    # 리다이렉트를 자동으로 따라가지 않는다 — 다른 호스트(SSO 로그인)로 가면 requests가
    # 토큰을 떼고 따라가 로그인 HTML을 200으로 받아, "로그인해야 된다"가 "응답 해석
    # 실패"로만 보였다. 같은 호스트의 API 이동(저장소 개명 등)만 따라간다.
    for _ in range(4):
        r = requests.get(url, headers=_headers(token=token), timeout=TIMEOUT,
                         verify=CA_BUNDLE, allow_redirects=False, **kw)
        if not (300 <= r.status_code < 400):
            return r
        loc = urljoin(url, r.headers.get("Location", ""))
        if urlparse(loc).hostname != urlparse(url).hostname or "/api/" not in loc:
            raise LoginRedirect(f"HTTP {r.status_code} → {loc}")
        url, kw = loc, {k: v for k, v in kw.items() if k != "params"}
    return r


def _get_json(url: str, res: CheckResult, **kw):
    """GET → JSON. 거부·로그인 페이지는 사람이 읽을 수 있는 이유로 바꿔 던진다."""
    r = _get(url, **kw)
    res.note(f"  → HTTP {r.status_code}")
    if r.status_code == 401 and TOKEN:
        # 토큰이 만료·폐기됐어도 저장소가 익명으로 보이면 확인은 된다.
        res.note("  토큰이 거부됨(401) → 토큰 없이 다시 시도")
        r = _get(url, token=False, **kw)
        res.note(f"  → HTTP {r.status_code} (토큰 없이)")
    r.raise_for_status()
    ctype = str(r.headers.get("Content-Type", ""))
    if ctype and "json" not in ctype.lower():
        raise LoginRedirect(f"JSON이 아니라 {ctype.split(';')[0]}을 받음(로그인 페이지로 보임)")
    return r, r.json()


def _from_releases(api: str, res: CheckResult) -> list[tuple[Version, UpdateInfo]]:
    url = f"{api}/repos/{OWNER}/{REPO}/releases"
    res.note(f"GET {url}")
    _, rels = _get_json(url, res, params={"per_page": 50})
    rels = rels or []
    res.note(f"  릴리스 {len(rels)}개")
    out = []
    for rel in rels:
        tag = str(rel.get("tag_name") or "")
        if rel.get("draft"):
            res.note(f"  · {tag}: 초안(draft)이라 뺌")
            continue
        names = [str(a.get("name")) for a in rel.get("assets") or []]
        asset = pick_asset(rel.get("assets") or [])
        if asset is None:
            res.note(f"  · {tag}: .exe/.zip 자산이 없어 뺌 (자산: {names or '없음'})")
            continue
        v = parse_version(tag) or parse_version(asset.get("name", ""))
        if v is None:
            res.note(f"  · {tag}: 태그·자산 이름에서 버전을 읽지 못해 뺌")
            continue
        res.note(f"  · {tag}: v{v} · {asset.get('name')} "
                 f"({int(asset.get('size') or 0) / 1e6:.1f} MB)"
                 + (" · prerelease" if rel.get("prerelease") else ""))
        out.append((v, UpdateInfo(
            version=str(v), tag=tag or f"v{v}",
            notes=rel.get("body") or "(릴리스 노트 없음)",
            asset_name=str(asset.get("name")),
            asset_url=str(asset.get("browser_download_url") or ""),
            asset_size=int(asset.get("size") or 0),
            api_url=str(asset.get("url") or ""),
            source="release")))
    return out


def _from_repo(api: str, res: CheckResult) -> list[tuple[Version, UpdateInfo]]:
    """저장소 폴더에 커밋된 exe/zip — 이름에 버전이 있는 것만."""
    out = []
    for sub in REPO_PATHS:
        url = f"{api}/repos/{OWNER}/{REPO}/contents/{quote(sub)}".rstrip("/")
        res.note(f"GET {url}")
        try:
            _, items = _get_json(url, res)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                continue
            raise
        if not isinstance(items, list):
            continue
        for it in items:
            name = str(it.get("name") or "")
            if it.get("type") != "file" or not name.lower().endswith(ASSET_SUFFIXES):
                continue
            v = parse_version(name)
            if v is None:
                res.note(f"  · {name}: 이름에 버전이 없어 비교할 수 없음")
                continue
            res.note(f"  · {name}: v{v}")
            out.append((v, UpdateInfo(
                version=str(v), tag=name,
                notes=f"저장소 `{it.get('path', name)}`에 올라온 파일",
                asset_name=name,
                asset_url=str(it.get("download_url") or ""),
                asset_size=int(it.get("size") or 0),
                api_url=str(it.get("url") or ""),
                source="repo")))
    # 같은 버전의 exe와 zip이 함께 있으면 exe를 남긴다(ASSET_SUFFIXES 순서).
    best: dict[Version, tuple[Version, UpdateInfo]] = {}
    for v, i in out:
        rank = ASSET_SUFFIXES.index(Path(i.asset_name).suffix.lower())
        if v not in best or rank < ASSET_SUFFIXES.index(
                Path(best[v][1].asset_name).suffix.lower()):
            best[v] = (v, i)
    return list(best.values())


# ── 소스 3: 로컬 폴더(시험) ───────────────────────────────────────
def _from_folder(folder: Path, res: CheckResult) -> list[tuple[Version, UpdateInfo]]:
    out = []
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.suffix.lower() not in ASSET_SUFFIXES:
            continue
        v = parse_version(p.name)
        if v is None:
            res.note(f"  · {p.name}: 이름에 버전이 없어 뺌")
            continue
        res.note(f"  · {p.name}: v{v}")
        notes = p.with_suffix(".md")
        out.append((v, UpdateInfo(
            version=str(v), tag=p.name,
            notes=(notes.read_text(encoding="utf-8") if notes.is_file()
                   else f"로컬 시험 소스 `{p}`"),
            asset_name=p.name, asset_url=str(p), asset_size=p.stat().st_size,
            source="local")))
    return out


_source_override: str | None = None


def set_source(src: str | None) -> None:
    """`--update-source` — 환경변수보다 앞선다."""
    global _source_override
    _source_override = src or None


def source() -> str:
    """지금 확인할 곳: 로컬 폴더 경로 또는 GitHub API 베이스."""
    return _source_override or os.environ.get(SOURCE_ENV) or API_BASE


def check(current: str | None = None) -> CheckResult:
    """새 버전 확인. **예외를 던지지 않는다** — 실패는 `error`에 담긴다."""
    from etreport import __version__, version
    res = CheckResult(current=current or version.current())
    src = source()
    res.note(f"현재 버전 v{res.current}"
             + (f"  (시험 — 실제 v{__version__})" if res.current != __version__ else ""))
    how = ("--update-source" if _source_override else
           SOURCE_ENV if os.environ.get(SOURCE_ENV) else "기본값")
    res.note(f"확인할 곳 {src}  ({how})")
    try:
        if not src.lower().startswith(("http://", "https://")):
            folder = Path(src)
            res.where = f"로컬 폴더 {folder}"
            if not folder.is_dir():
                res.error = f"업데이트 소스 폴더가 없습니다: {folder}"
                res.note(f"실패: {res.error}")
                return res
            return _newer(_from_folder(folder, res), res)
        api = src.rstrip("/")
        res.where = f"{api} · {OWNER}/{REPO}"
        res.note(f"토큰 {_masked(TOKEN)}  ({TOKEN_SOURCE})")
        proxy = requests.utils.get_environ_proxies(api).get(urlparse(api).scheme)
        res.note(f"프록시 {proxy or '없음(직접 연결)'}")
        found = _from_releases(api, res)
        if not found:
            res.note("쓸 수 있는 릴리스가 없어 저장소 폴더의 exe를 찾는다")
            found = _from_repo(api, res)
            res.where += " (Releases 없음 → 저장소 파일)"
        return _newer(found, res)
    except LoginRedirect as e:
        res.error = (f"로그인 페이지로 돌려보냄 — {e}. "
                     + ("토큰이 받아들여지지 않았습니다(만료·폐기·SSO 미승인 확인)"
                        if TOKEN else "토큰이 없어 익명으로 물었습니다(gh_token.txt 확인)"))
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        no_tok = "" if TOKEN else " — 토큰이 없습니다(gh_token.txt 확인)"
        hint = {401: "토큰이 만료됐거나 틀렸습니다",
                403: "토큰 권한이 없거나 요청 한도를 넘었습니다",
                404: "저장소를 찾지 못했습니다(이름·권한 확인)"}.get(code, "")
        res.error = (f"HTTP {code} {hint}".strip() + no_tok)
    except requests.RequestException as e:
        res.error = f"연결 실패: {e.__class__.__name__}: {e}"
    except (json.JSONDecodeError, ValueError, TypeError, KeyError, OSError) as e:
        res.error = f"응답을 해석하지 못했습니다: {e}"
    res.note(f"실패: {res.error}")
    log.warning("업데이트 확인 실패(%s): %s", res.where, res.error)
    return res


def check_for_update(current: str | None = None) -> UpdateInfo | None:
    """새 버전이 있으면 UpdateInfo, 없거나 확인 실패면 None (예전 API)."""
    r = check(current)
    log.info("업데이트 확인: %s", r.summary().replace("\n", " "))
    return r.info


# ── 내려받기 ──────────────────────────────────────────────────────
class DownloadError(RuntimeError):
    pass


def verify(path: Path, info: UpdateInfo) -> None:
    """받은 파일이 정말 exe/zip인지 — 로그인 HTML·LFS 포인터를 exe로 덮는 사고 방지.

    private 저장소에서 `browser_download_url`을 토큰 헤더로 받으면 GHE가 로그인
    페이지(HTML)를 200으로 돌려준다. 그걸 exe 자리에 덮어쓰면 앱이 다시 뜨지
    않는다 — 그래서 **교체 전에** 머리 바이트를 본다.
    """
    size = path.stat().st_size
    with open(path, "rb") as f:
        head = f.read(4)
    suffix = Path(info.asset_name).suffix.lower()
    want = {".exe": b"MZ", ".zip": b"PK"}.get(suffix)
    if want and not head.startswith(want):
        txt = head.decode("latin-1", "replace")
        why = ("Git LFS 포인터 파일입니다 — LFS 말고 Releases로 올려 주세요"
               if txt.startswith("vers") else
               "HTML/텍스트가 내려왔습니다 — 토큰·권한을 확인하세요")
        raise DownloadError(f"받은 파일이 {suffix}이 아닙니다({why}).")
    if info.asset_size and size != info.asset_size:
        raise DownloadError(
            f"받은 크기가 다릅니다: {size:,} / 예상 {info.asset_size:,} 바이트")


def download(info: UpdateInfo, dest, progress=None) -> None:
    """자산을 dest 경로로 받고 검사한다. progress(done, total) 콜백."""
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".part")
    if info.source == "local":
        total = Path(info.asset_url).stat().st_size
        with open(info.asset_url, "rb") as src, open(tmp, "wb") as out:
            done = 0
            while chunk := src.read(1 << 20):
                out.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    else:
        _download_http(info, tmp, progress)
    try:
        verify(tmp, info)
    except DownloadError:
        tmp.unlink(missing_ok=True)
        raise
    shutil.move(str(tmp), str(dest))


def _download_http(info: UpdateInfo, tmp: Path, progress) -> None:
    # private 저장소는 API 주소 + octet-stream(릴리스) / raw(저장소 파일)이 정식 경로다.
    # browser_download_url은 공개 저장소에서만 확실하다 — API 주소가 없을 때만 쓴다.
    tries: list[tuple[str, dict]] = []
    if info.api_url:
        accept = ("application/octet-stream" if info.source == "release"
                  else "application/vnd.github.raw")
        tries.append((info.api_url, _headers(accept)))
    if info.asset_url:
        tries.append((info.asset_url, _headers("application/octet-stream")))
    last: Exception | None = None
    for url, headers in tries:
        try:
            with requests.get(url, headers=headers, timeout=60,
                              verify=CA_BUNDLE, stream=True) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length") or info.asset_size or 0)
                done = 0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1 << 20):
                        f.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total)
            verify(tmp, info)
            return
        except (requests.RequestException, DownloadError) as e:
            log.warning("내려받기 실패(%s): %s", url, e)
            last = e
    raise DownloadError(f"내려받기 실패: {last}")
