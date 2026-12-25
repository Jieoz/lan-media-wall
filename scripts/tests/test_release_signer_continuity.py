"""Pinned shipped APK continuity; tool mocks are contracts, not real APK proof."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import hashlib
import io
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('promote_continuity', ROOT/'scripts/promote_release_artifacts.py')
assert SPEC and SPEC.loader
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)
CERT = 'AB' * 32


def runner(args, **kwargs):
    name = Path(args[-1]).name
    if args[0] == 'aapt2':
        code = 3206 if 'arm64' in name else 1206
        package = 'com.example.remote_flutter' if 'arm64' in name else 'com.jieoz.lanmediawall.player'
        native = "native-code: 'arm64-v8a'\n" if 'arm64' in name else ''
        return SimpleNamespace(stdout=f"package: name='{package}' versionCode='{code}' versionName='1.19.16'\n{native}")
    return SimpleNamespace(stdout=f'Signer #1 certificate SHA-256 digest: {CERT}\n')


def baseline(root):
    for name in ('app-release.apk', 'app-arm64-v8a-release.apk'):
        (root/name).write_bytes(b'contract fixture, not a real APK')
    return root


def test_previous_release_is_last_shipped_version():
    assert all('/download/v1.19.16/LANMediaWall-v1.19.16-' in url
               for url, _ in M.PREVIOUS_RELEASE_APKS.values())


def test_previous_release_matching_signer_and_increasing_build(tmp_path):
    receipt = M.verify_previous_release(baseline(tmp_path), build=1207, candidate_version='1.19.17',
        expected_cert_sha256=CERT, aapt2='aapt2', apksigner='apksigner', runner=runner)
    assert receipt['tag'] == 'v1.19.16'
    assert receipt['build'] == 1206
    assert receipt['signer_sha256'] == CERT.lower()


@pytest.mark.parametrize('build', [1203, 1204, 1205, 1206])
def test_previous_release_rejects_nonincreasing_build(tmp_path, build):
    with pytest.raises(ValueError, match='strictly greater'):
        M.verify_previous_release(baseline(tmp_path), build=build, candidate_version='1.19.17',
            expected_cert_sha256=CERT, aapt2='aapt2', apksigner='apksigner', runner=runner)


@pytest.mark.parametrize('role', ['player', 'controller'])
def test_previous_release_rejects_rotated_signer_for_either_role(tmp_path, role):
    def bad_runner(args, **kwargs):
        out = runner(args, **kwargs)
        is_controller = 'arm64' in args[-1]
        if args[0] == 'apksigner' and is_controller == (role == 'controller'):
            out.stdout = out.stdout.replace(CERT, 'CD'*32)
        return out
    with pytest.raises(ValueError, match='signer certificate'):
        M.verify_previous_release(baseline(tmp_path), build=1207, candidate_version='1.19.17',
            expected_cert_sha256=CERT, aapt2='aapt2', apksigner='apksigner', runner=bad_runner)


@pytest.mark.parametrize('version', ['1.19.16', '1.19.15', '1.19.14', '1.19.13'])
def test_previous_release_rejects_nonincreasing_version(tmp_path, version):
    with pytest.raises(ValueError, match='newer than v1.19.16'):
        M.verify_previous_release(baseline(tmp_path), build=1207, candidate_version=version,
            expected_cert_sha256=CERT, aapt2='aapt2', apksigner='apksigner', runner=runner)

def test_previous_release_rejects_missing_apk(tmp_path):
    with pytest.raises(ValueError, match='previous release APK set'):
        M.verify_previous_release(tmp_path, build=1207, candidate_version='1.19.17',
            expected_cert_sha256=CERT, aapt2='aapt2', apksigner='apksigner', runner=runner)


def test_previous_release_rejects_wrong_internal_version(tmp_path):
    def bad(args, **kwargs):
        out = runner(args, **kwargs)
        out.stdout = out.stdout.replace("versionName='1.19.16'", "versionName='1.19.15'")
        return out
    with pytest.raises(ValueError, match='versionName/versionCode'):
        M.verify_previous_release(baseline(tmp_path), build=1207, candidate_version='1.19.17',
            expected_cert_sha256=CERT, aapt2='aapt2', apksigner='apksigner', runner=bad)


def test_public_download_checks_pinned_bytes_and_passes_no_credentials(tmp_path, monkeypatch):
    body = b'fixture download'
    pins = {name: (f'https://github.com/Jieoz/lan-media-wall/releases/download/v1.19.16/{name}', hashlib.sha256(body).hexdigest())
            for name in ('app-release.apk', 'app-arm64-v8a-release.apk')}
    monkeypatch.setattr(M, 'PREVIOUS_RELEASE_APKS', pins)
    class Opener:
        def open(self, request, timeout):
            assert request.header_items() == []
            assert request.full_url.startswith('https://')
            assert timeout == 60
            return io.BytesIO(body)
    monkeypatch.setattr(M.urllib.request, 'build_opener', lambda *args: Opener())
    M.fetch_previous_release(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(pins)
    monkeypatch.setattr(M, 'PREVIOUS_RELEASE_APKS', {name:(url,'0'*64) for name,(url,_) in pins.items()})
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        M.fetch_previous_release(tmp_path)


def test_public_download_refuses_https_downgrade():
    with pytest.raises(ValueError, match='HTTPS'):
        M._HTTPSOnlyRedirect().redirect_request(None, None, 302, '', {}, 'http://example.com/file')


def test_promotion_cli_calls_continuity_before_promotion():
    text = (ROOT/'scripts/promote_release_artifacts.py').read_text().split('def main()', 1)[1]
    assert text.index('fetch_previous_release(') < text.index('verify_previous_release(') < text.index('promote(args.source')
    assert 'CONTINUITY_RECEIPT.json' in text


def test_android_jvm_before_daemon_and_anchor_in_both_builds():
    data = yaml.safe_load((ROOT/'.github/workflows/android-build.yml').read_text())
    steps = data['jobs']['build']['steps']
    names = [s.get('name') for s in steps]
    assert names.index('Run Android JVM unit tests') < names.index('Build API19-compatible daemon asset before APK') < names.index('Build release APK')
    builds = [s['run'] for s in steps if '-o scripts/lmw_root_daemon ' in s.get('run','')]
    assert len(builds) == 2
    assert all('scripts/lmw_tls_alignment_anchor.S' in s for s in builds)
    assert 'bash scripts/tests/test_tls_alignment_anchor.sh "$CC" "$LLVM_READELF"' in next(s['run'] for s in steps if s.get('name') == 'Build API19-compatible daemon asset before APK')
    anchor = (ROOT/'scripts/lmw_tls_alignment_anchor.S').read_text()
    assert '.balign 64' in anchor and '"awT"' in anchor
