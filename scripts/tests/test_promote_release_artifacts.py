import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "promote_release_artifacts.py"
SPEC = importlib.util.spec_from_file_location("promote_release_artifacts", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _write(root: Path, relative: str, data: bytes = b"artifact") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _valid_qzx_zip() -> bytes:
    """A minimal QZX ZIP that satisfies verify_qzx_bundle (fail-closed gate)."""
    import io
    import zipfile

    bat = "﻿@echo off\r\nandroid_ota\\android_ota_diag.exe --human\r\npause\r\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("OTA检测.bat", bat.encode("utf-8"))
        archive.writestr("android_ota/android_ota_diag.exe", b"MZ" + b"\x00" * 64)
        archive.writestr("android_ota/android_ota_diag.py", b"# source\n")
        archive.writestr("qzx_control_plane_diag.sh", b"#!/bin/bash\n")
        archive.writestr("android_ota/profiles/standard-pm.json", b"{}\n")
        archive.writestr("android_ota/profiles/qzx-yunos-4.4.json", b"{}\n")
    return buffer.getvalue()


def _complete_artifacts(root: Path) -> None:
    _write(root, "lmw-broker/lmw-broker", b"broker-linux")
    _write(root, "lmw-broker.exe/lmw-broker.exe", b"broker-windows")
    _write(root, "lan-media-wall-player-android-release/app-release.apk", b"player")
    _write(root, "lan-media-wall-qzx-update-tools/LANMediaWall-QZX-Update-Tools.zip", _valid_qzx_zip())
    _write(root, "lan-media-wall-controller-android-release/app-arm64-v8a-release.apk", b"arm64")
    _write(root, "lan-media-wall-controller-android-release/app-armeabi-v7a-release.apk", b"armv7")
    _write(root, "lan-media-wall-controller-android-release/app-x86_64-release.apk", b"x86")
    _write(root, "lan-media-wall-player-windows-setup/lan-media-wall-player-setup.exe", b"windows-player")
    _write(root, "lan-media-wall-controller-windows/lan-media-wall-controller-windows-x64.zip", b"windows-controller")


def test_validate_tag_matches_pubspec_version(tmp_path: Path) -> None:
    pubspec = tmp_path / "pubspec.yaml"
    pubspec.write_text("name: remote_flutter\nversion: 1.13.10+42\n", encoding="utf-8")

    assert MODULE.validate_tag("v1.13.10", pubspec) == ("1.13.10", 42)

    with pytest.raises(ValueError, match="does not match pubspec"):
        MODULE.validate_tag("v1.13.9", pubspec)


def test_promote_maps_exact_nine_assets_and_writes_checksums(tmp_path: Path) -> None:
    source = tmp_path / "artifacts"
    output = tmp_path / "release"
    _complete_artifacts(source)

    promoted = MODULE.promote(source, output, "v1.13.10")

    names = sorted(path.name for path in promoted)
    assert names == sorted([
        "LANMediaWall-v1.13.10-Broker-Linux",
        "LANMediaWall-v1.13.10-Broker-Windows.exe",
        "LANMediaWall-v1.13.10-Controller-ARM64-v8a.apk",
        "LANMediaWall-v1.13.10-Controller-ARMv7.apk",
        "LANMediaWall-v1.13.10-Controller-x86_64.apk",
        "LANMediaWall-v1.13.10-Controller-Windows-x64.zip",
        "LANMediaWall-v1.13.10-Player-Android.apk",
        "LANMediaWall-v1.13.10-Player-Windows-Setup.exe",
        "LANMediaWall-v1.13.10-QZX-Update-Tools.zip",
    ])
    checksums = (output / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    assert len(checksums) == 9
    assert all("  LANMediaWall-v1.13.10-" in line for line in checksums)


def test_write_provenance_records_exact_commit_and_runs(tmp_path: Path) -> None:
    output = tmp_path / "release"
    output.mkdir()
    runs = {
        "ci.yml": 100,
        "flutter-build.yml": 101,
        "android-build.yml": 102,
        "windows-build.yml": 103,
        "broker-build.yml": 104,
    }

    path = MODULE.write_provenance(
        output,
        tag="v1.13.10",
        commit_sha="a" * 40,
        version="1.13.10",
        build=42,
        runs=runs,
    )

    first = path.read_bytes()
    MODULE.write_provenance(output, tag="v1.13.10", commit_sha="a" * 40,
                            version="1.13.10", build=42, runs=dict(reversed(list(runs.items()))))
    assert path.read_bytes() == first
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {
        "tag": "v1.13.10",
        "commit_sha": "a" * 40,
        "version": "1.13.10",
        "build": 42,
        "workflow_runs": runs,
    }

    with pytest.raises(ValueError, match="full 40-character"):
        MODULE.write_provenance(
            output,
            tag="v1.13.10",
            commit_sha="abc",
            version="1.13.10",
            build=42,
            runs=runs,
        )


def test_promote_rejects_controller_in_player_slot(tmp_path: Path) -> None:
    source = tmp_path / 'artifacts'
    _complete_artifacts(source)
    player = source / 'lan-media-wall-player-android-release'
    (player / 'app-release.apk').unlink()
    split = source / 'lan-media-wall-controller-android-release/app-arm64-v8a-release.apk'
    (player / split.name).write_bytes(split.read_bytes())
    for root in (source, player):
        with pytest.raises(ValueError, match='artifact role'):
            MODULE.verify_android_apks(root, version='1.19.17', build=1207,
                expected_cert_sha256=_CERT, aapt2='aapt2', apksigner='apksigner',
                runner=_FakeRunner("package: name='com.example.remote_flutter' "
                                   "versionCode='3207' versionName='1.19.17'\n"
                                   "native-code: 'arm64-v8a'\n", _certs(_CERT)))
    with pytest.raises(ValueError, match='app-release.apk|Player'):
        MODULE.promote(source, tmp_path / 'release', 'v1.19.17')
    assert not list((tmp_path / 'release').glob('*Player-Android.apk'))


def test_promote_rejects_unknown_artifact_directory(tmp_path: Path) -> None:
    source = tmp_path / "artifacts"
    output = tmp_path / "release"
    _complete_artifacts(source)
    _write(source, "unexpected-build/payload.bin", b"unknown")

    with pytest.raises(ValueError, match="unexpected artifact directories"):
        MODULE.promote(source, output, "v1.13.10")


def test_promote_rejects_unmapped_file(tmp_path: Path) -> None:
    source = tmp_path / "artifacts"
    output = tmp_path / "release"
    _complete_artifacts(source)
    _write(source, "lmw-broker/debug-symbols.txt", b"unknown")

    with pytest.raises(ValueError, match="unmapped artifact files"):
        MODULE.promote(source, output, "v1.13.10")


def test_promote_rejects_qzx_bundle_missing_detector_exe(tmp_path: Path) -> None:
    import io
    import zipfile

    source = tmp_path / "artifacts"
    output = tmp_path / "release"
    _complete_artifacts(source)
    # Rewrite the QZX ZIP without the standalone PE detector EXE.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("OTA检测.bat", "﻿@echo off\r\npause\r\n".encode("utf-8"))
        archive.writestr("android_ota/android_ota_diag.py", b"# source\n")
        archive.writestr("qzx_control_plane_diag.sh", b"#!/bin/bash\n")
        archive.writestr("android_ota/profiles/standard-pm.json", b"{}\n")
        archive.writestr("android_ota/profiles/qzx-yunos-4.4.json", b"{}\n")
    _write(
        source,
        "lan-media-wall-qzx-update-tools/LANMediaWall-QZX-Update-Tools.zip",
        buffer.getvalue(),
    )

    with pytest.raises(ValueError, match="android_ota_diag.exe"):
        MODULE.promote(source, output, "v1.13.10")


def test_promote_rejects_missing_artifact(tmp_path: Path) -> None:
    source = tmp_path / "artifacts"
    output = tmp_path / "release"
    _complete_artifacts(source)
    (source / "lmw-broker/lmw-broker").unlink()

    with pytest.raises(ValueError, match="missing artifact"):
        MODULE.promote(source, output, "v1.13.10")


def test_promote_rejects_ambiguous_artifact(tmp_path: Path) -> None:
    source = tmp_path / "artifacts"
    output = tmp_path / "release"
    _complete_artifacts(source)
    _write(source, "lmw-broker/copy/lmw-broker", b"duplicate")

    with pytest.raises(ValueError, match="expected exactly one"):
        MODULE.promote(source, output, "v1.13.10")


# --- verify_android_apks: internal APK version + signer gate (fail-closed) ----

_CERT = "AB" * 32  # 64 hex digits


class _FakeRunner:
    """Stand-in for subprocess.run: maps a tool basename to canned stdout."""

    def __init__(self, badging: str, certs: str):
        self._badging = badging
        self._certs = certs
        self.calls: list[list[str]] = []

    def __call__(self, args, check=True, text=True, capture_output=True):
        self.calls.append(args)
        tool = Path(args[0]).name
        out = self._badging if tool == "aapt2" else self._certs

        class _Result:
            stdout = out

        return _Result()


def _badging(version: str, code: int) -> str:
    return (
        f"package: name='com.jieoz.lanmediawall.player' versionCode='{code}' "
        f"versionName='{version}' compileSdkVersion='34'\n"
    )


def _certs(digest: str) -> str:
    # apksigner emits the digest in lowercase with no separators; the gate must
    # normalise case/separators before comparing.
    return f"Signer #1 certificate SHA-256 digest: {digest.lower()}\n"


def _one_apk(root: Path) -> Path:
    apk = root / "app-release.apk"
    apk.write_bytes(b"apk")
    return root


def test_verify_android_apks_accepts_matching_version_and_signer(tmp_path: Path) -> None:
    source = _one_apk(tmp_path)
    runner = _FakeRunner(_badging("1.14.13", 61), _certs(_CERT))

    # Must not raise.
    MODULE.verify_android_apks(
        source,
        version="1.14.13",
        build=61,
        expected_cert_sha256=f"{_CERT.lower()}",
        aapt2="aapt2",
        apksigner="apksigner",
        runner=runner,
    )
    assert any(Path(c[0]).name == "aapt2" for c in runner.calls)
    assert any(Path(c[0]).name == "apksigner" for c in runner.calls)


@pytest.mark.parametrize('filename,code,package,abi,problem', [
    ('app-release.apk', 61, 'com.example.remote_flutter', None, 'application ID'),
    ('app-arm64-v8a-release.apk', 2061, 'com.jieoz.lanmediawall.player', 'arm64-v8a', 'application ID'),
    ('app-armeabi-v7a-release.apk', 1061, 'com.example.remote_flutter', 'x86_64', 'ABI'),
    ('app-x86_64-release.apk', 4061, 'com.example.remote_flutter', None, 'ABI'),
    ('app-arm64-v8a-release.apk', 2061, 'com.example.remote_flutter', "arm64-v8a' 'armeabi-v7a", 'ABI'),
])
def test_reject_uninstallable_update_identity(tmp_path, filename, code, package, abi, problem):
    (tmp_path / filename).write_bytes(b'apk')
    badging = f"package: name='{package}' versionCode='{code}' versionName='1.14.13'\n"
    if abi:
        badging += f"native-code: '{abi}'\n"
    with pytest.raises(ValueError, match=problem):
        MODULE.verify_android_apks(
            tmp_path, version='1.14.13', build=61, expected_cert_sha256=_CERT,
            aapt2='aapt2', apksigner='apksigner', runner=_FakeRunner(badging, _certs(_CERT)),
        )


def test_verify_android_apks_rejects_version_mismatch(tmp_path: Path) -> None:
    source = _one_apk(tmp_path)
    runner = _FakeRunner(_badging("1.14.12", 60), _certs(_CERT))

    with pytest.raises(ValueError, match="versionName/versionCode mismatch"):
        MODULE.verify_android_apks(
            source, version="1.14.13", build=61,
            expected_cert_sha256=_CERT, aapt2="aapt2", apksigner="apksigner",
            runner=runner,
        )


def test_verify_android_apks_rejects_signer_mismatch(tmp_path: Path) -> None:
    source = _one_apk(tmp_path)
    runner = _FakeRunner(_badging("1.14.13", 61), _certs("CD" * 32))

    with pytest.raises(ValueError, match="signer certificate SHA-256 mismatch"):
        MODULE.verify_android_apks(
            source, version="1.14.13", build=61,
            expected_cert_sha256=_CERT, aapt2="aapt2", apksigner="apksigner",
            runner=runner,
        )


def test_verify_android_apks_rejects_multiple_signers(tmp_path: Path) -> None:
    source = _one_apk(tmp_path)
    two = _certs(_CERT) + _certs(_CERT)
    runner = _FakeRunner(_badging("1.14.13", 61), two)

    with pytest.raises(ValueError, match="signer certificate SHA-256 mismatch"):
        MODULE.verify_android_apks(
            source, version="1.14.13", build=61,
            expected_cert_sha256=_CERT, aapt2="aapt2", apksigner="apksigner",
            runner=runner,
        )


def test_verify_android_apks_requires_expected_cert() -> None:
    with pytest.raises(ValueError, match="expected signer certificate SHA-256 is required"):
        MODULE.verify_android_apks(
            Path("."), version="1.14.13", build=61,
            expected_cert_sha256="   ", aapt2="aapt2", apksigner="apksigner",
            runner=_FakeRunner("", ""),
        )


def test_verify_android_apks_rejects_short_cert(tmp_path: Path) -> None:
    source = _one_apk(tmp_path)
    with pytest.raises(ValueError, match="64 hex digits"):
        MODULE.verify_android_apks(
            source, version="1.14.13", build=61,
            expected_cert_sha256="ABCD", aapt2="aapt2", apksigner="apksigner",
            runner=_FakeRunner(_badging("1.14.13", 61), _certs(_CERT)),
        )


def test_verify_android_apks_requires_at_least_one_apk(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no Android APKs found"):
        MODULE.verify_android_apks(
            tmp_path, version="1.14.13", build=61,
            expected_cert_sha256=_CERT, aapt2="aapt2", apksigner="apksigner",
            runner=_FakeRunner(_badging("1.14.13", 61), _certs(_CERT)),
        )
