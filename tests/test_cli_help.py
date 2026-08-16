"""CLI smoke tests (no network, no secrets)."""

import subprocess
import sys


def test_module_help_exits_zero():
    proc = subprocess.run(
        [sys.executable, "-m", "youtube_bulk_uploader", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "auth" in proc.stdout
    assert "inventory" in proc.stdout
    assert "run" in proc.stdout


def test_status_help():
    proc = subprocess.run(
        [sys.executable, "-m", "youtube_bulk_uploader", "status", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
