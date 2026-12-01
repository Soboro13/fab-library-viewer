"""Build and verify the Windows ZIP without installing Python or dependencies."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import ProxyHandler, build_opener, urlopen
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "fab-library-viewer"
# Python.org release table, Windows embeddable package (64-bit):
# https://www.python.org/downloads/release/python-31410/#files
# To upgrade, update PYTHON_VERSION and PYTHON_SHA256 from that release's table and recheck PYTHON_URL.
PYTHON_VERSION = "3.14.10"
PYTHON_SHA256 = "90905e64a840557d8c1bc4f5b74db3d7ee85e3ffb217611cac1c7813acea4159"
PYTHON_URL = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip"
DOWNLOAD_LIMIT = 32 * 1024 * 1024
UNPACKED_LIMIT = 128 * 1024 * 1024
BANNER = "Fab 라이브러리 뷰어 주소"
BATCH_INTRO = "이 창을 닫으면 뷰어가 종료됩니다."
STOP_HINT = "종료하려면 Ctrl+C를 누르세요."
WINDOWS_DEVICES = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.IGNORECASE)


def download_runtime():
    with urlopen(PYTHON_URL, timeout=30) as response:
        data = response.read(DOWNLOAD_LIMIT + 1)
    if len(data) > DOWNLOAD_LIMIT:
        raise ValueError("The official Python download exceeded the size limit.")
    digest = hashlib.sha256(data).hexdigest()
    if digest != PYTHON_SHA256:
        raise ValueError(f"Python SHA-256 mismatch: got {digest}, expected {PYTHON_SHA256}.")
    print(f"Python {PYTHON_VERSION} | {PYTHON_URL} | SHA-256 {digest}", flush=True)
    return data


def extract_zip(archive, destination):
    """Check all ZIP paths before extracting regular files to a fresh directory."""
    base = destination.absolute()
    if base.exists() or base.resolve() != base:
        raise ValueError("ZIP extraction requires a fresh directory without links.")
    entries = archive.infolist()
    if sum(info.file_size for info in entries) > UNPACKED_LIMIT:
        raise ValueError("ZIP contents exceed the extraction size limit.")
    seen = set()
    paths = {}
    for info in entries:
        raw = info.orig_filename
        parts = raw.removesuffix("/").split("/")
        is_dir = raw.endswith("/")
        file_type = stat.S_IFMT(info.external_attr >> 16)
        allowed_type = stat.S_IFDIR if is_dir else stat.S_IFREG
        if (not all(parts) or info.filename != raw or file_type not in (0, allowed_type)
                or any(part.endswith((" ", ".")) or re.search(r'[\\:<>*"|?\x00-\x1f]', part)
                       or WINDOWS_DEVICES.fullmatch(part.split(".", 1)[0].rstrip()) for part in parts)):
            raise ValueError(f"Unsafe ZIP member: {raw!r}")
        target = base.joinpath(*parts)
        if target in seen or not target.resolve().is_relative_to(base):
            raise ValueError(f"Duplicate or escaping ZIP member: {raw!r}")
        seen.add(target)
        for count in range(1, len(parts) + 1):
            names = tuple(parts[:count])
            key = tuple(name.casefold() for name in names)
            entry = (names, is_dir or count < len(parts))
            if paths.setdefault(key, entry) != entry:
                raise ValueError(f"Conflicting ZIP member: {raw!r}")

    base.mkdir(parents=True, exist_ok=False)
    for info in entries:
        target = base.joinpath(*info.filename.removesuffix("/").split("/"))
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)


def copy_viewer(destination):
    files = [Path(path) for path in (
        "open-viewer.bat", "README.md", "LICENSE", "SECURITY.md",
        "docs/guide.md", "docs/security.md", "fab_library_viewer/web/index.html",
    )]
    files.extend(path.relative_to(ROOT) for path in (ROOT / "fab_library_viewer").glob("*.py"))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    images = set(re.findall(r"docs/images/[\w.-]+\.(?:gif|jpeg|jpg|png|svg|webp)\b", readme, re.IGNORECASE))
    files.extend(Path(path) for path in sorted(images))
    for relative in files:
        source = ROOT / relative
        if source.resolve() != source or not source.is_file():
            raise ValueError(f"Expected a regular project file: {relative}")
        target = destination / relative
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(source, target)
    batch = (destination / "open-viewer.bat").read_bytes()
    batch.decode("utf-8")
    if batch.startswith(b"\xef\xbb\xbf") or b"\n" not in batch or b"\n" in batch.replace(b"\r\n", b""):
        raise ValueError("open-viewer.bat must be UTF-8 without BOM and use CRLF.")


def build(tag, output):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", tag):
        raise ValueError("Use a tag of 1–100 letters, digits, dots, underscores or hyphens.")
    runtime = download_runtime()
    output.mkdir(parents=True, exist_ok=True)
    filename = f"{PACKAGE}-{tag}-windows.zip"
    with tempfile.TemporaryDirectory(prefix="portable-", dir=output) as scratch:
        stage = Path(scratch)
        viewer = stage / PACKAGE
        with ZipFile(io.BytesIO(runtime)) as archive:
            extract_zip(archive, viewer / "python")
        python = viewer / "python"
        pth_name = "python" + "".join(PYTHON_VERSION.split(".")[:2]) + "._pth"
        pth = python / pth_name
        for expected in (python / "python.exe", python / "LICENSE.txt", pth):
            if not expected.is_file():
                raise ValueError(f"Missing required file in the official Python package: {expected.name}")
        pth.write_bytes(pth.read_bytes().rstrip(b"\r\n") + b"\r\n..\r\n")
        copy_viewer(viewer)

        archive_path = stage / filename
        with ZipFile(archive_path, "w", compression=ZIP_DEFLATED) as archive:
            for file in sorted(path for path in viewer.rglob("*") if path.is_file()):
                # Fixed metadata keeps repeat builds of the same source byte-for-byte equal.
                entry = ZipInfo(file.relative_to(stage).as_posix())
                archive.writestr(entry, file.read_bytes(),
                                 compress_type=ZIP_DEFLATED if file.suffix != ".zip" else ZIP_STORED)
        checksum = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        checksum_path = stage / f"{filename}.sha256"
        checksum_path.write_bytes(f"{checksum}  {filename}\n".encode("ascii"))
        notes = stage / f"{PACKAGE}-{tag}-release-notes.md"
        notes.write_bytes((
            "에픽게임즈 런처에 쌓인 내 Fab 에셋을 걸러 보고 정리하는 Windows용 로컬 뷰어입니다. "
            "파이썬이 들어 있어 따로 설치하지 않아도 됩니다.\n\n"
            f"1. 아래 Assets에서 **{filename}**을 받습니다. Source code 파일이 아닙니다.\n"
            "2. 받은 ZIP의 압축을 모두 풉니다. 압축 파일 안에서 바로 실행하지 마세요.\n"
            "3. `fab-library-viewer` 폴더의 `open-viewer.bat`을 더블클릭합니다. "
            "브라우저에 뷰어가 열리면 오른쪽 위 **동기화**를 누릅니다.\n"
            "4. 다 쓰면 함께 열린 검은 터미널 창을 닫습니다.\n\n"
            "필요한 것: Windows 64비트, 에픽게임즈 런처(Fab 에셋을 보유한 계정)\n\n"
            f"- 받은 파일 확인: PowerShell에서 `Get-FileHash .\\{filename}`의 값이 아래와 같으면 됩니다(대소문자 무관).\n"
            f"  SHA-256 `{checksum}`\n"
            f"- 함께 든 파이썬: python.org 공식 Windows용 배포판 {PYTHON_VERSION}(64비트, [원본]({PYTHON_URL}))\n"
            f"- 자세한 사용법: [사용 안내](https://github.com/Soboro13/fab-library-viewer/blob/{tag}/docs/guide.md)\n"
            f"- [보안 안내](https://github.com/Soboro13/fab-library-viewer/blob/{tag}/docs/security.md)\n"
        ).encode("utf-8"))
        for file in (archive_path, checksum_path, notes):
            file.replace(output / file.name)
    print(f"Built {output / filename} ({(output / filename).stat().st_size:,} bytes)")
    print(f"Release ZIP SHA-256 {checksum}", flush=True)


def restricted_environment(home, system32):
    environment = dict(os.environ)
    for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONIOENCODING", "PYTHONOPTIMIZE"):
        environment.pop(key, None)
    environment.update(
        PATH=str(system32), PATHEXT=".COM;.EXE;.BAT;.CMD",
        HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "Roaming"),
        LOCALAPPDATA=str(home / "Local"), FAB_LIBRARY_VIEWER_CATALOG=str(home / "catalog.json"),
    )
    return environment


def launch_batch(viewer, environment, system32):
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    return subprocess.Popen(
        [str(system32 / "cmd.exe"), "/d", "/c", "open-viewer.bat --no-browser --port 0"],
        cwd=viewer, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="strict", startupinfo=startup, creationflags=subprocess.CREATE_NEW_CONSOLE,
    )


def batch_output(process):
    lines = queue.Queue()

    def read_lines():
        try:
            for line in process.stdout:
                lines.put(line.rstrip())
        finally:
            lines.put(None)

    thread = threading.Thread(target=read_lines, daemon=True)
    thread.start()
    return lines


def stop_batch(process, system32):
    if process.poll() is None:
        subprocess.run([str(system32 / "taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=True)
    process.wait(timeout=10)
    process.stdout.close()


def verify(archive_path):
    if os.name != "nt":
        raise ValueError("Portable viewer verification requires Windows.")
    system32 = Path(os.environ["SystemRoot"]) / "System32"
    with tempfile.TemporaryDirectory(prefix="portable-viewer-") as scratch:
        # Windows TEMP may spell this directory with an 8.3 alias.
        base = Path(scratch).resolve(strict=True)
        unpacked = base / "한글 테스트 경로"
        with ZipFile(archive_path) as archive:
            extract_zip(archive, unpacked)
        if sorted(path.name for path in unpacked.iterdir()) != [PACKAGE]:
            raise ValueError("The release ZIP must contain exactly one top-level folder.")
        viewer = unpacked / PACKAGE
        home = base / "empty profile"
        home.mkdir()
        environment = restricted_environment(home, system32)
        for command in ("python", "py"):
            lookup = subprocess.run([str(system32 / "where.exe"), command], cwd=viewer, env=environment,
                                    capture_output=True, timeout=10)
            if lookup.returncode != 1 or lookup.stdout.strip():
                raise RuntimeError(f"Expected {command} to be absent from the restricted PATH: {lookup.stdout!r}")
        print("Restricted PATH: python and py are both absent.", flush=True)
        python = viewer / "python/python.exe"
        probe = (
            "import ctypes, pathlib, sqlite3, ssl, sys, fab_library_viewer; "
            "assert pathlib.Path(fab_library_viewer.__file__).parent.parent == pathlib.Path.cwd(); "
            "assert ctypes.WinDLL('kernel32').GetCurrentProcessId(); "
            "assert sqlite3.connect(':memory:').execute('SELECT 1').fetchone() == (1,); "
            "assert ssl.create_default_context().get_ca_certs(); "
            "print(sys.version.split()[0], ssl.OPENSSL_VERSION, 'sqlite3 and ctypes OK')"
        )
        subprocess.run([python, "-B", "-c", probe], cwd=viewer, env=environment, timeout=15, check=True)

        process = launch_batch(viewer, environment, system32)
        try:
            lines = batch_output(process)
            deadline = time.monotonic() + 20
            startup = []
            while STOP_HINT not in startup:
                try:
                    line = lines.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    raise RuntimeError(f"Timed out waiting for the viewer: {startup}") from None
                if line is None:
                    raise RuntimeError(f"Viewer exited before startup: {startup}")
                startup.append(line)
                print(line, flush=True)
            addresses = [re.fullmatch(rf"{BANNER} (http://127\.0\.0\.1:(\d+)/)", line) for line in startup]
            ready = next((match for match in addresses if match), None)
            if BATCH_INTRO not in startup or ready is None or int(ready[2]) in {8765, 38765}:
                raise RuntimeError(f"Unexpected startup output: {startup}")
            client = build_opener(ProxyHandler({}))
            for route in ("", "api/catalog"):
                with client.open(ready[1] + route, timeout=5) as response:
                    body = response.read()
                    headers = response.headers
                    expected = {
                        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                        "Cross-Origin-Resource-Policy": "same-origin",
                    }
                    policy = headers.get("Content-Security-Policy", "")
                    if (response.status != 200 or "connect-src 'self'" not in policy
                            or any(headers.get(key) != value for key, value in expected.items())):
                        raise RuntimeError(f"Unexpected viewer status or security headers: {headers}")
                    if route:
                        catalog = json.loads(body)
                        if catalog["items"] != [] or catalog["collections"] != []:
                            raise RuntimeError("The temporary catalog was not empty.")
                    elif body != (viewer / "fab_library_viewer/web/index.html").read_bytes():
                        raise RuntimeError("The start page does not match the packaged viewer.")
                    print(f"GET /{route}: 200; 6 security headers checked", flush=True)
        finally:
            stop_batch(process, system32)

        subprocess.run([python, "-B", "-m", "unittest", "discover", "-s", str(ROOT / "tests")],
                       cwd=viewer, env=environment, timeout=120, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--tag", required=True)
    builder.add_argument("--output", type=Path, default=ROOT / "dist")
    checker = commands.add_parser("verify")
    checker.add_argument("archive", type=Path)
    args = parser.parse_args()
    if args.command == "build":
        build(args.tag, args.output.resolve())
    else:
        verify(args.archive)


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(encoding="utf-8", errors="backslashreplace")
    main()
