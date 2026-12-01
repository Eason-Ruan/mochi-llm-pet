"""Exercise the Intro exporter with the same entry point as the signed app."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from PIL import Image
import pytest


def test_intro_exports_distinct_transparent_scenes(tmp_path):
    pytest.importorskip("PyQt6.QtWidgets")
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "intro-screenshots"
    command = [sys.executable, "-m", "deskpet.intro", "--language", "zh", "--export", str(output)]
    environment = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}

    exported = subprocess.run(command, cwd=root, env=environment, capture_output=True, text=True, timeout=60)
    assert exported.returncode == 0, exported.stdout + exported.stderr
    files = sorted(output.glob("*.png"))
    assert {path.stem for path in files} >= {
        "desktop-home", "reminders-list", "reminder-details", "reminder-add", "focus-timer", "break-timer",
        "focus-review", "chat-receipt", "settings", "settings-delivery", "settings-observation", "model-setup",
        "thinking-live", "thinking-review",
        "reminder-bubble", "focus-proposal-bubble", "proposal-badge", "enhanced-reminder", "native-notification-preview",
    }

    signatures = set()
    for path in files:
        with Image.open(path) as image:
            assert image.mode == "RGBA", path
            assert min(image.size) >= 64, path
            alpha = image.getchannel("A")
            assert alpha.getextrema() == (0, 255), path
            assert alpha.getbbox() is not None, path
            signatures.add(path.read_bytes())
    assert len(signatures) == len(files)

    original = files[0].read_bytes()
    repeated = subprocess.run(command, cwd=root, env=environment, capture_output=True, text=True, timeout=60)
    assert repeated.returncode != 0
    assert files[0].read_bytes() == original
