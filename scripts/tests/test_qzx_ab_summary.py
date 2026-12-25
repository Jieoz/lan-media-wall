"""Offline A/B report tests: never run the device script or its startup code."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("bash"), reason="Bash report formatter")
def test_summary_prints_single_zero_for_absent_events(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "qzx_ab_backend.sh"
    text = script.read_text(encoding="utf-8")
    start = text.index("\nsummarize_kernel() {")
    formatter = text[start:text.index("\n}", start) + 2]
    (tmp_path / "player.log").write_text("state READY\nstate READY\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", formatter + '\nsummarize_kernel "$1" mediaplayer', "summary", str(tmp_path)],
        capture_output=True, text=True, timeout=5,
    )
    assert result.stdout.splitlines() == [
        "  mediaplayer  first_frames=0 prepares=2 buffering_events=0 dropped_lines=0"
    ]
    assert result.returncode == 0, result.stderr
