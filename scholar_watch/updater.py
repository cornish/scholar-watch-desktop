"""Self-update support: check GitHub Releases, download, verify, and swap the exe.

Flow (frozen app only for the install part):
  1. ``check_latest()`` asks the GitHub API for the newest published release.
  2. ``download_update()`` downloads this platform's asset next to the running
     executable and verifies it against the release's ``SHA256SUMS.txt``.
  3. ``launch_swap_helper()`` starts a small detached script that waits for the
     app to exit, swaps the new executable in (keeping the old one until the
     swap succeeds), relaunches it, and deletes itself. The caller then exits.

A running exe can't overwrite itself on Windows, hence the helper script.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import __version__

logger = logging.getLogger(__name__)

REPO = "cornish/scholar-watch-desktop"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
CHECKSUM_ASSET = "SHA256SUMS.txt"
USER_AGENT = f"ScholarWatch/{__version__}"


@dataclass
class ReleaseInfo:
    version: str
    notes: str
    page_url: str
    asset_name: str | None
    asset_url: str | None
    asset_size: int | None
    checksum_url: str | None


def parse_version(v: str) -> tuple[int, ...]:
    """'v1.2.10' -> (1, 2, 10). Non-numeric parts end the tuple."""
    parts = []
    for piece in v.strip().lstrip("vV").split("."):
        num = ""
        for ch in piece:
            if not ch.isdigit():
                break
            num += ch
        if not num:
            break
        parts.append(int(num))
    return tuple(parts)


def is_newer(candidate: str, current: str = __version__) -> bool:
    return parse_version(candidate) > parse_version(current)


def platform_asset_name() -> str | None:
    if sys.platform == "win32":
        return "ScholarWatch-windows.exe"
    if sys.platform == "darwin":
        return "ScholarWatch-macos"
    return None


def can_self_update() -> bool:
    """Only the packaged app can replace itself; from source, just link to the release."""
    return bool(getattr(sys, "frozen", False)) and platform_asset_name() is not None


def _get(url: str, timeout: float = 15):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json" if "api.github.com" in url else "*/*",
    })
    return urllib.request.urlopen(req, timeout=timeout)


def parse_release(data: dict) -> ReleaseInfo:
    want = platform_asset_name()
    asset = checksum = None
    for a in data.get("assets") or []:
        url = a.get("browser_download_url") or ""
        if not url.startswith(DOWNLOAD_PREFIX):
            continue  # only ever download from this repo's releases
        if a.get("name") == want:
            asset = a
        elif a.get("name") == CHECKSUM_ASSET:
            checksum = a
    return ReleaseInfo(
        version=(data.get("tag_name") or "").lstrip("vV"),
        notes=data.get("body") or "",
        page_url=data.get("html_url") or f"https://github.com/{REPO}/releases/latest",
        asset_name=asset["name"] if asset else None,
        asset_url=asset["browser_download_url"] if asset else None,
        asset_size=asset.get("size") if asset else None,
        checksum_url=checksum["browser_download_url"] if checksum else None,
    )


def check_latest() -> ReleaseInfo | None:
    """Return the latest published release, or None if it can't be reached."""
    try:
        with _get(LATEST_URL, timeout=10) as resp:
            data = json.load(resp)
    except Exception as e:  # offline, rate-limited, etc. — never fatal
        logger.info("Update check failed: %s", e)
        return None
    return parse_release(data)


def expected_sha256(checksums_text: str, asset_name: str) -> str | None:
    """Find *asset_name*'s hash in `sha256sum` output ('<hash>  <name>' lines)."""
    for line in checksums_text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == asset_name:
            return parts[0].lower()
    return None


def current_executable() -> Path:
    return Path(sys.executable).resolve()


def download_update(info: ReleaseInfo, progress=None) -> Path:
    """Download and verify the new executable; return its path.

    The file is written next to the running exe so the final swap is a
    same-folder rename. Raises RuntimeError with a user-readable message.
    """
    if not (info.asset_url and info.asset_name):
        raise RuntimeError("This release has no download for your system.")
    if not info.checksum_url:
        raise RuntimeError("This release has no checksum file, so it can't be verified. "
                           "Download it manually from the release page.")

    with _get(info.checksum_url) as resp:
        want = expected_sha256(resp.read().decode("utf-8", "replace"), info.asset_name)
    if not want:
        raise RuntimeError("The release checksum file doesn't list this download.")

    exe = current_executable()
    target = exe.with_name(exe.name + ".new")
    try:
        target.unlink(missing_ok=True)
        out = open(target, "wb")
    except OSError:
        raise RuntimeError(f"Can't write to {exe.parent}. Move Scholar Watch to a folder "
                           "you can write to, or download the update manually.")

    h = hashlib.sha256()
    done = 0
    try:
        with out, _get(info.asset_url, timeout=60) as resp:
            total = info.asset_size or int(resp.headers.get("Content-Length") or 0)
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except Exception:
        target.unlink(missing_ok=True)
        raise RuntimeError("Download failed. Check your connection and try again.")

    if h.hexdigest() != want:
        target.unlink(missing_ok=True)
        raise RuntimeError("The download didn't match its checksum and was discarded.")
    return target


def _windows_script(exe: Path, new: Path, pids: list[int]) -> str:
    """Batch script (written with CRLF line endings by the caller)."""
    old = exe.with_name(exe.name + ".old")
    # `timeout` needs a console, which this detached script doesn't have, so
    # `ping -n 2` (~1 s) is the sleep. Waits are capped so a stuck PID can't hang it.
    sleep = "ping -n 2 127.0.0.1 >NUL"
    lines = ["@echo off"]
    for p in pids:
        lines += [
            "set n=0",
            f":wait{p}",
            f'tasklist /FI "PID eq {p}" 2>NUL | find "{p}" >NUL',
            f"if errorlevel 1 goto done{p}",
            "set /a n+=1",
            f"if %n% GEQ 120 goto done{p}",
            sleep,
            f"goto wait{p}",
            f":done{p}",
        ]
    # The exe can stay locked briefly after exit (antivirus scans etc.), so retry.
    # The old exe is kept as .old until the new one is in place, then removed.
    lines += [
        "set tries=0",
        ":swap",
        f'del /F /Q "{old}" >NUL 2>&1',
        f'move /Y "{exe}" "{old}" >NUL 2>&1',
        "if errorlevel 1 goto retry",
        f'move /Y "{new}" "{exe}" >NUL 2>&1',
        f'if errorlevel 1 (move /Y "{old}" "{exe}" >NUL 2>&1 & goto retry)',
        f'del /F /Q "{old}" >NUL 2>&1',
        "goto launch",
        ":retry",
        "set /a tries+=1",
        "if %tries% GEQ 60 goto launch",
        sleep,
        "goto swap",
        ":launch",
        f'start "" "{exe}"',
        'del "%~f0"',
    ]
    return "\n".join(lines) + "\n"


def _posix_script(exe: Path, new: Path, pids: list[int]) -> str:
    pid_list = " ".join(str(p) for p in pids)
    return f"""#!/bin/sh
for p in {pid_list}; do
  n=0
  while kill -0 "$p" 2>/dev/null && [ $n -lt 120 ]; do sleep 1; n=$((n+1)); done
done
chmod +x "{new}"
mv -f "{new}" "{exe}"
nohup "{exe}" >/dev/null 2>&1 &
rm -f "$0"
"""


def launch_swap_helper(new_exe: Path) -> None:
    """Start the detached helper that swaps *new_exe* in once this app exits."""
    exe = current_executable()
    pids = [os.getpid()]
    # In a PyInstaller one-file build the parent bootloader process also holds the
    # exe (and unpacks to a temp dir separate from the exe's folder). Otherwise the
    # parent is something unrelated, like Explorer, so don't wait on it.
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass and Path(meipass).resolve() != exe.parent:
        pids.append(os.getppid())
    env = dict(os.environ)
    # Make the relaunched app unpack fresh instead of reusing this run's temp dir.
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"

    if sys.platform == "win32":
        fd, script = tempfile.mkstemp(suffix=".cmd", prefix="scholarwatch-update-")
        with os.fdopen(fd, "w", newline="\r\n") as f:
            f.write(_windows_script(exe, new_exe, pids))
        # A hidden console (not DETACHED_PROCESS): the script's tasklist/find/ping
        # are console programs and misbehave without one.
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(["cmd.exe", "/c", script], env=env, creationflags=flags,
                         close_fds=True, cwd=str(exe.parent))
    else:
        fd, script = tempfile.mkstemp(suffix=".sh", prefix="scholarwatch-update-")
        with os.fdopen(fd, "w") as f:
            f.write(_posix_script(exe, new_exe, pids))
        os.chmod(script, 0o755)
        subprocess.Popen(["/bin/sh", script], env=env, start_new_session=True,
                         close_fds=True, cwd=str(exe.parent))
    logger.info("Update helper launched (%s); exiting for swap", script)
