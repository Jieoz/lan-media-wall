"""Exercise only the offline report block with synthetic collected logs."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("bash"), reason="Bash report formatter")
@pytest.mark.parametrize("log", ["", "UPDATE_STAGE=pm_install daemon_send\n", "update_app received\n"])
def test_missing_signals_do_not_prove_missing_actions(tmp_path: Path, log: str) -> None:
    script = Path(__file__).resolve().parents[1] / "qzx_control_plane_diag.sh"
    text = script.read_text(encoding="utf-8")
    body = text[text.index("# --- distill"):text.index("# --- zip it up")]
    (tmp_path / "log").write_text(log, encoding="utf-8")
    subprocess.run(
        ["bash", "-c", "set -euo pipefail\nSERIAL=test PKG=fixture CORPUS=log REPORT=report\n" + body],
        cwd=tmp_path, check=True, timeout=5,
    )
    report = (tmp_path / "report").read_text(encoding="utf-8")
    assert "controller never" not in report
    assert "no synced start executed" not in report
    assert "only replace pushes" not in report
    assert "sync_start: NOT SEEN" in report and "append: NOT SEEN" in report
    assert ("update_app: DISPATCH SEEN" if "update_app" in log else "update_app: NOT SEEN") in report
    if log:
        assert log in report
