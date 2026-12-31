"""Tests for the self-updater (no network)."""

import hashlib
import io
import sys
from pathlib import Path

import pytest

from scholar_watch import updater


def test_parse_and_compare_versions():
    assert updater.parse_version("v1.2.10") == (1, 2, 10)
    assert updater.parse_version("1.3.0-beta") == (1, 3, 0)
    assert updater.is_newer("1.10.0", "1.9.9")
    assert updater.is_newer("v1.3.0", "1.2.0")
    assert not updater.is_newer("1.2.0", "1.2.0")
    assert not updater.is_newer("1.1.9", "1.2.0")


def _release(assets):
    return {"tag_name": "v9.0.0", "body": "notes", "html_url": "https://example/rel",
            "assets": assets}


def _asset(name, url=None, size=3):
    return {"name": name, "size": size,
            "browser_download_url": url or updater.DOWNLOAD_PREFIX + "v9.0.0/" + name}


def test_parse_release_picks_platform_asset_and_checksum(monkeypatch):
    monkeypatch.setattr(updater, "platform_asset_name", lambda: "ScholarWatch-windows.exe")
    info = updater.parse_release(_release([
        _asset("ScholarWatch-macos"),
        _asset("ScholarWatch-windows.exe"),
        _asset("SHA256SUMS.txt"),
    ]))
    assert info.version == "9.0.0"
    assert info.asset_name == "ScholarWatch-windows.exe"
    assert info.checksum_url.endswith("SHA256SUMS.txt")


def test_parse_release_ignores_assets_hosted_elsewhere(monkeypatch):
    monkeypatch.setattr(updater, "platform_asset_name", lambda: "ScholarWatch-windows.exe")
    info = updater.parse_release(_release([
        _asset("ScholarWatch-windows.exe", url="https://evil.example/ScholarWatch-windows.exe"),
    ]))
    assert info.asset_url is None


def test_expected_sha256():
    text = "abc123  ScholarWatch-windows.exe\ndef456 *ScholarWatch-macos\n"
    assert updater.expected_sha256(text, "ScholarWatch-windows.exe") == "abc123"
    assert updater.expected_sha256(text, "ScholarWatch-macos") == "def456"
    assert updater.expected_sha256(text, "other") is None


class _Resp(io.BytesIO):
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _setup_download(monkeypatch, tmp_path, payload, listed_hash):
    exe = tmp_path / "ScholarWatch.exe"
    exe.write_bytes(b"old")
    monkeypatch.setattr(updater, "current_executable", lambda: exe)
    sums = f"{listed_hash}  ScholarWatch-windows.exe\n".encode()
    monkeypatch.setattr(updater, "_get",
                        lambda url, timeout=15: _Resp(sums if url.endswith(".txt") else payload))
    info = updater.ReleaseInfo("9.0.0", "", "", "ScholarWatch-windows.exe",
                               updater.DOWNLOAD_PREFIX + "x.exe", len(payload),
                               updater.DOWNLOAD_PREFIX + "SHA256SUMS.txt")
    return exe, info


def test_download_verifies_checksum(monkeypatch, tmp_path):
    payload = b"new exe bytes"
    exe, info = _setup_download(monkeypatch, tmp_path, payload,
                                hashlib.sha256(payload).hexdigest())
    seen = []
    path = updater.download_update(info, lambda d, t: seen.append((d, t)))
    assert path == exe.with_name("ScholarWatch.exe.new")
    assert path.read_bytes() == payload
    assert seen[-1] == (len(payload), len(payload))


def test_download_rejects_bad_checksum(monkeypatch, tmp_path):
    exe, info = _setup_download(monkeypatch, tmp_path, b"tampered", "0" * 64)
    with pytest.raises(RuntimeError, match="checksum"):
        updater.download_update(info)
    assert not exe.with_name("ScholarWatch.exe.new").exists()
    assert exe.read_bytes() == b"old"


def test_download_requires_checksum_file():
    info = updater.ReleaseInfo("9.0.0", "", "", "a.exe", updater.DOWNLOAD_PREFIX + "a.exe",
                               1, None)
    with pytest.raises(RuntimeError, match="checksum"):
        updater.download_update(info)


def test_windows_script_waits_swaps_and_relaunches():
    exe = Path(r"C:\Apps\ScholarWatch.exe")
    script = updater._windows_script(exe, exe.with_name("ScholarWatch.exe.new"), [111, 222])
    assert 'PID eq 111' in script and 'PID eq 222' in script
    assert "timeout" not in script  # needs a console the helper doesn't have
    assert f'move /Y "{exe}" "{exe}.old"' in script
    assert f'move /Y "{exe}.new" "{exe}"' in script
    assert f'start "" "{exe}"' in script


def test_can_self_update_only_when_frozen(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert updater.can_self_update() is False
