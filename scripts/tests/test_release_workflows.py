from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
BUILD_WORKFLOWS = (
    "ci.yml",
    "flutter-build.yml",
    "android-build.yml",
    "windows-build.yml",
    "broker-build.yml",
)


def _load(name: str) -> tuple[str, dict]:
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    return text, yaml.safe_load(text)


def test_build_workflows_run_on_every_main_sha_but_never_tags() -> None:
    for name in BUILD_WORKFLOWS:
        text, data = _load(name)
        trigger = data[True]["push"]
        assert trigger["branches"] == ["main"], name
        assert "tags" not in trigger, name
        assert "paths" not in trigger, name
        assert "action-gh-release" not in text, name
        assert data.get("permissions", {}).get("contents", "read") == "read", name


def test_windows_setup_embeds_player_version() -> None:
    workflow, _ = _load('windows-build.yml')
    installer = (ROOT / '.github/pyinstaller/installer.iss').read_text(encoding='utf-8')
    assert 'AppVersion={#PlayerVersion}' in installer
    assert 'VersionInfoVersion={#PlayerFileVersion}' in installer
    assert 'from windows_player.versioning import APP_VERSION, APP_VERSION_CODE' in workflow
    assert '/DPlayerVersion=' in workflow and '/DPlayerFileVersion=' in workflow
    assert "$info.ProductVersion.TrimEnd([char]' ')" in workflow
    assert "$numeric -ne $env:PLAYER_VERSION.Replace('+','.')" in workflow
    assert '$product -ne $env:PLAYER_VERSION' in workflow


def test_windows_installs_the_tested_mpv_runtime() -> None:
    text, data = _load('windows-build.yml')
    steps = data['jobs']['build']['steps']
    names = [s['name'] for s in steps]
    assert names.index('Stage verified Vulkan loader') < names.index('Run native Windows player tests')
    assert '--add-binary "mpv_runtime/vulkan-1.dll;."' in text
    assert '--upx-exclude "vulkan-1.dll"' in text
    assert '--add-data "mpv_runtime/Vulkan-Loader-LICENSE.txt;."' in text
    assert names.index('Build installer with Inno Setup') < names.index('Verify installed playback') < names.index('Upload installer artifact')
    verify = steps[names.index('Verify installed playback')]
    assert not verify.get('continue-on-error')
    assert 'test_bundled_mpv_prime_seek_play_stop' in verify['run']
    assert 'LMW_TEST_MPV_DIR' in verify['run']


def test_release_workflow_is_tag_only_and_contains_no_build_commands() -> None:
    text, data = _load("release-promote.yml")
    trigger = data[True]
    assert trigger == {"push": {"tags": ["v*"]}}
    assert data["permissions"] == {"actions": "read", "contents": "write"}
    for forbidden in (
        "flutter build",
        "./gradlew",
        "assembleRelease",
        "pyinstaller",
        "pip install",
    ):
        assert forbidden not in text


def test_release_workflow_publishes_current_changelog_only(tmp_path) -> None:
    import os
    import subprocess

    _, data = _load('release-promote.yml')
    steps = data['jobs']['promote']['steps']
    action = steps[-1]['with']
    assert action['body_path'] == 'release-notes.md'
    assert not action.get('generate_release_notes')
    command = steps[-2]['run']
    (tmp_path / 'CHANGELOG.md').write_text(
        '# Changelog\n\n## 2.0.1\n\n### Fixed\n- 回读\n\n## 2.0.0\n旧内容\n', encoding='utf-8')
    def run(tag):
        return subprocess.run(['bash', '-ec', command], cwd=tmp_path,
                              env=dict(os.environ, GITHUB_REF_NAME=tag))
    assert run('v2.0.2').returncode != 0
    assert run('v2.0.1').returncode == 0
    assert (tmp_path / action['body_path']).read_text(encoding='utf-8').strip() == '### Fixed\n- 回读'


def test_release_workflow_requires_all_five_verified_main_runs() -> None:
    text, _ = _load("release-promote.yml")
    for workflow in BUILD_WORKFLOWS:
        assert workflow in text
    assert "event: 'push'" in text
    assert "git rev-parse HEAD" in text
    assert "const sha = process.env.TARGET_SHA" in text
    assert "head_sha: sha" in text
    assert "TARGET_SHA: ${{ steps.target.outputs.sha }}" in text
    assert '--commit-sha "$TARGET_SHA"' in text
    assert 'CI_RUN_ID: ${{ steps.runs.outputs.ci }}' in text
    assert '--run "ci.yml=$CI_RUN_ID"' in text
    assert '--commit-sha "${{ steps.target.outputs.sha }}"' not in text
    assert '--commit-sha "${GITHUB_SHA}"' not in text
    assert "run.head_sha === sha" in text
    assert "run.head_branch === branch" in text
    assert "sha256sum --check SHA256SUMS" in text


# --- android-build: detector fail-closed but APK lane survives ---------------
_QZX_ONLY_STEPS = (
    "Download standalone OTA detector EXE",
    "Package QZX updater tools",
    "Verify QZX restart and package contracts",
    "Upload QZX updater tools",
)


def _android_jobs() -> dict:
    _text, data = _load("android-build.yml")
    return data["jobs"]


def _steps_by_name(job: dict) -> dict:
    return {s["name"]: s for s in job["steps"] if isinstance(s, dict) and "name" in s}


def test_detector_honesty_check_joins_output_before_matching() -> None:
    """PowerShell ``$array -notmatch <re>`` returns the FILTERED ARRAY, not a
    bool, so ``if ($out -notmatch ...)`` is truthy whenever any single line
    fails to match — the honesty gate then throws on every run. The output must
    be joined to ONE string (Out-String) before the ``-notmatch`` test."""
    text, _ = _load("android-build.yml")
    # The raw array form must be gone.
    assert "if ($out -notmatch" not in text, \
        "detector must not run -notmatch against the raw Tee-Object array"
    # The joined-string form must drive the honesty test.
    assert "$out | Out-String" in text
    assert "$joined -notmatch" in text


def test_build_job_runs_even_when_detector_fails() -> None:
    """The Android APK lane must not be washed out by a Windows/PyInstaller
    detector failure: `build` still depends on `ota-detector` (ordering + EXE
    artifact), but a `needs` job has an implicit `success()` condition unless
    it uses a status function. `always() && !cancelled()` therefore lets a
    detector failure through while respecting a cancelled workflow."""
    jobs = _android_jobs()
    build = jobs["build"]
    assert build.get("needs") == "ota-detector"
    cond = str(build.get("if", "")).replace(" ", "")
    assert "always()" in cond, f"build job must override implicit success(); got {build.get('if')!r}"
    assert "!cancelled()" in cond, f"build job must remain cancellable; got {build.get('if')!r}"


def test_apk_lane_steps_are_not_gated_on_detector_result() -> None:
    """APK build/test/upload steps gate ONLY on the Gradle-project presence —
    never on the detector job — so a detector outage still ships the APK."""
    build = _android_jobs()["build"]
    steps = _steps_by_name(build)
    for name in ("Build release APK", "Run Android JVM unit tests", "Upload release APK"):
        cond = str(steps[name].get("if", ""))
        assert cond.strip() == "steps.detect.outputs.present == 'true'", \
            f"APK step {name!r} must gate only on gradle presence; got {cond!r}"
        assert "ota-detector" not in cond


def test_qzx_steps_are_fail_closed_on_detector_success() -> None:
    """The QZX ZIP is fail-closed: every QZX-specific step (download the EXE,
    package, verify contracts, upload) runs ONLY when the detector job
    succeeded AND the gradle project is present. A detector failure must skip
    all four so no stale/missing QZX package can be produced or uploaded."""
    build = _android_jobs()["build"]
    steps = _steps_by_name(build)
    for name in _QZX_ONLY_STEPS:
        cond = str(steps[name]["if"]).replace(" ", "")
        assert "steps.detect.outputs.present=='true'" in cond, f"{name}: missing gradle gate"
        assert "needs.ota-detector.result=='success'" in cond, \
            f"QZX step {name!r} must require detector success; got {steps[name]['if']!r}"


def test_missing_gradle_wrapper_fails_the_workflow() -> None:
    """A missing ``android_apps/player/gradlew`` must FAIL the workflow, never
    green-skip every APK/QZX artifact. The Gradle project has landed; the old
    ``present=false`` warn-and-continue escape hatch would let a run where the
    wrapper vanished (or was never committed at a tag) pass with zero artifacts
    and get promoted. The detect step must fail closed (``::error::`` + a
    nonzero exit) when the wrapper is absent."""
    text, _ = _load("android-build.yml")
    steps = _steps_by_name(_android_jobs()["build"])
    detect = steps["Detect Gradle project"]
    run = detect["run"]
    # Must still record presence for the APK lane's downstream gate.
    assert 'echo "present=true" >> "$GITHUB_OUTPUT"' in run
    # The absent branch must NOT green-skip by declaring present=false.
    assert 'present=false' not in run, \
        "missing gradlew must fail the workflow, not set present=false and continue"
    # The absent branch must error and exit nonzero.
    assert "::error::" in run, "missing gradlew must emit a workflow error"
    assert "exit 1" in run, "missing gradlew must exit nonzero (fail closed)"


def test_workflow_stays_red_when_detector_fails() -> None:
    """No job/step may swallow the detector failure: the whole android-build run
    must stay failed (so promotion, which requires a successful run, is gated)."""
    text, data = _load("android-build.yml")
    assert "continue-on-error" not in text, \
        "android-build must not use continue-on-error (would wash a detector failure green)"
    # ota-detector is a real job that fails closed on a bad build.
    assert "ota-detector" in data["jobs"]
