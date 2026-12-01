"""자동 업데이트를 **버전 숫자를 고치지 않고** 처음부터 끝까지 밟아 보는 상자.

    python tools/update_sandbox.py                       # dist의 exe로 상자를 만들고 띄운다
    python tools/update_sandbox.py --exe D:\\ETReport.exe --from 1.5.0
    python tools/update_sandbox.py --no-launch           # 만들기만

만드는 것 (기본 %TEMP%\\etreport_update_test):

    app\\ETReport.exe                  ← "설치된 옛 버전" 역할 (같은 exe 사본)
    release\\ETReport-<버전>-win64.exe ← "올라온 새 버전" 역할 (+ 같은 이름 .md = 노트)

그리고 `app\\ETReport.exe --as-version <from>`을 `ETREPORT_UPDATE_SOURCE=release`
환경으로 띄운다. 앱은 자기를 <from>으로 여기므로 새 버전 창이 뜨고, [지금 업데이트]
→ 앱 종료 → 배치가 `app\\ETReport.exe`를 교체 → 다시 뜬다. 다시 뜬 exe에는
`--as-version`이 따라가지 않아 진짜 버전으로 확인하고 "최신"이라 더 묻지 않으며,
"v<from> → v<버전> 업데이트되었습니다" 토스트가 교체 성공을 알려 준다.

GitHub·토큰·네트워크·릴리스 업로드가 하나도 필요 없다. 같은 exe를 양쪽에 쓰므로
교체 전후 파일 내용은 같다 — 확인하는 것은 **흐름**(확인·받기·검사·교체·재시작)이다.
실제 새 빌드로 보고 싶으면 `--exe`에 새 exe를, `--from`에 지금 배포 버전을 준다.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from etreport import __version__


def make(exe: Path, out: Path, version: str) -> tuple[Path, Path]:
    app_dir, rel_dir = out / "app", out / "release"
    shutil.rmtree(out, ignore_errors=True)
    app_dir.mkdir(parents=True)
    rel_dir.mkdir()
    installed = app_dir / "ETReport.exe"
    shutil.copy2(exe, installed)
    asset = rel_dir / f"ETReport-{version}-win64.exe"
    shutil.copy2(exe, asset)
    asset.with_suffix(".md").write_text(
        f"### 시험 릴리스 v{version}\n\n- `tools/update_sandbox.py`가 만든 로컬 릴리스",
        encoding="utf-8")
    return installed, rel_dir


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--exe", type=Path,
                    default=ROOT / "dist" / f"ETReport-{__version__}-win64.exe",
                    help="시험할 exe (기본: 방금 빌드한 dist의 exe)")
    ap.add_argument("--version", default=__version__,
                    help="올라온 새 버전 번호 (기본: 소스의 __version__)")
    ap.add_argument("--from", dest="from_version", default="1.0.0",
                    help="설치된 옛 버전인 척할 번호 (기본 1.0.0)")
    ap.add_argument("--dir", type=Path,
                    default=Path(tempfile.gettempdir()) / "etreport_update_test")
    ap.add_argument("--no-launch", action="store_true")
    a = ap.parse_args()

    if not a.exe.is_file():
        raise SystemExit(f"exe가 없습니다: {a.exe}  (먼저 빌드하거나 --exe로 지정)")
    installed, rel_dir = make(a.exe, a.dir, a.version)
    cmd = [str(installed), "--as-version", a.from_version]
    print(f"설치본  {installed}\n릴리스  {rel_dir}")
    print(f"실행    set ETREPORT_UPDATE_SOURCE={rel_dir}\n        {' '.join(cmd)}")
    if a.no_launch:
        return 0
    # 소스는 **환경변수로** 넘긴다 — 교체 후 다시 뜬 exe도 같은 로컬 소스를 봐야
    # 진짜 GitHub를 보러 나가지 않는다. 버전 속이기는 인자라 재시작에 따라가지 않는다.
    env = {**os.environ, "ETREPORT_UPDATE_SOURCE": str(rel_dir)}
    subprocess.Popen(cmd, env=env, cwd=str(installed.parent))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
