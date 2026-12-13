"""Real entrypoint regressions. No device/SDK; ARM fixtures are never executed."""
import importlib.util
import os
from pathlib import Path
import struct
import subprocess
import pytest
import shlex
import shutil
import zipfile


ROOT = Path(__file__).resolve().parents[2]


def run_gate(path):
    return subprocess.run(['bash', str(ROOT / 'scripts/check_daemon_elf.sh'), str(path)], capture_output=True, text=True)


def arm_elf(path, align=32, machine=40, kind=2):
    # Independent ELF32 encoding: PT_TLS is followed by a high-alignment STACK.
    hdr = struct.pack('<16sHHIIIIIHHHHHH', b'\x7fELF\x01\x01\x01' + bytes(9), kind, machine, 1, 0x10000, 52, 0, 0x5000200, 52, 32, 3, 0, 0, 0)
    ph = lambda typ, size, alignment: struct.pack('<IIIIIIII', typ, 0, 0x10000, 0x10000, size, size, 4, alignment)
    path.write_bytes(hdr + ph(1, 148, 4096) + ph(7, 4, align) + ph(0x6474e551, 0, 4096))


def test_ota01_nonelf_rejected(tmp_path):
    p = tmp_path / 'garbage'; p.write_text('not an executable')
    assert run_gate(p).returncode != 0


@pytest.mark.parametrize('align', [1, 8])
def test_ota01_arm32_underaligned_rejected(tmp_path, align):
    p = tmp_path / 'arm'; arm_elf(p, align)
    assert run_gate(p).returncode != 0


def test_ota01_arm32_tls32_accepted(tmp_path):
    p = tmp_path / 'arm'; arm_elf(p)
    assert run_gate(p).returncode == 0


def test_ota01_wrong_arch_and_type_rejected(tmp_path):
    p = tmp_path / 'arm'
    for machine, kind in [(62, 2), (40, 3), (40, 1)]:
        arm_elf(p, machine=machine, kind=kind)
        assert run_gate(p).returncode != 0


@pytest.fixture(scope='module')
def runtime(tmp_path_factory):
    binary = tmp_path_factory.mktemp('c-runtime') / 'runtime'
    flags = shlex.split(os.environ.get('CFLAGS', ''))
    # Minimal Linux hosts can have the zlib runtime and Node's bundled zlib
    # headers without the development package. CI uses the regular -lz link.
    zlib = ['-lz']
    node = shutil.which('node')
    if not Path('/usr/include/zlib.h').exists() and node:
        headers = Path(node).resolve().parents[1]/'include/node'
        if (headers/'zlib.h').exists():
            flags += ['-I', str(headers)]
            zlib = ['-l:libz.so.1']
    subprocess.run([*shlex.split(os.environ.get('CC', 'cc')), *flags,
                    str(ROOT/'scripts/tests/test_ota_recovery_runtime.c'), '-o', str(binary), *zlib], check=True)
    return binary


def test_ota02_rollback_mode(runtime):
    subprocess.run([runtime, 'rollback'], check=True, timeout=4)


def test_ota03_unadopted_second_stage(runtime):
    subprocess.run([runtime, 'legacy'], check=True, timeout=4)


def player_apk(path, code=43, package='com.jieoz.lanmediawall.player', method=zipfile.ZIP_DEFLATED):
    # Encode a binary manifest independently, like remote_flutter/test/apk_manifest_test.dart.
    pool = bytearray()
    offsets = bytearray()
    for value in ('manifest', 'package', package, 'versionCode', 'versionName', '1.2.3'):
        offsets += struct.pack('<I', len(pool))
        pool += struct.pack('<H', len(value)) + value.encode('utf-16-le') + bytes(2)
    pool += bytes(-len(pool) % 4)
    start = 28 + len(offsets)
    strings = struct.pack('<HH6I', 1, 28, start+len(pool), 6, 0, 0, start, 0) + offsets + pool
    null = 0xffffffff
    attrs = b''.join(struct.pack('<IIIHBBI', null, name, raw, 8, 0, kind, data)
                     for name, raw, kind, data in [(1, 2, 3, 2), (3, null, 16, code), (4, 5, 3, 5)])
    tag = struct.pack('<HH5I6H', 0x102, 16, 36+len(attrs), 1, null, null, 0, 20, 20, 3, 0, 0, 0)
    body = strings + tag + attrs + struct.pack('<HH5I', 0x103, 16, 24, 1, null, null, 0)
    with zipfile.ZipFile(path, 'w', compression=method) as archive:
        archive.writestr('other', 'versionCode=42')
        archive.writestr('AndroidManifest.xml', struct.pack('<HHI', 3, 8, 8+len(body)) + body)


@pytest.mark.parametrize('version,scenario,adopted', [
    ('versionCode=42', 'stale', False), ('versionCode=44', 'other', False), ('', 'missing', False),
    ('versionCode=43bad', 'malformed', False), ('versionCode=43\nversionCode=42', 'ambiguous', False),
    ('versionCode=43', 'wrong-name', False), ('versionCode=43', 'wrong-path', False),
    ('versionCode=43', 'pm-failed', False), ('versionCode=43', 'corrupt', False),
    ('versionCode=44', 'replaced', False), ('versionCode=43', 'wrong-package', False),
    ('versionCode=43', 'lost-proof', False), ('versionCode=43', 'proof-corrupt', False),
    ('versionCode=43', 'replaced-during-query', False), ('versionCode=43', 'bad-xml', False),
    ('versionCode=43', 'extra-path', False),
    ('  versionCode=43 targetSdk=34\r', 'deflated', True), ('versionCode=43', 'stored', True),
])
def test_reboot_adoption_requires_staged_manifest_version(runtime, tmp_path, version, scenario, adopted):
    incoming = tmp_path/'incoming.apk'
    player_apk(incoming, method=zipfile.ZIP_STORED if scenario=='stored' else zipfile.ZIP_DEFLATED)
    if scenario == 'wrong-package':
        player_apk(incoming, package='wrong.package')
    if scenario == 'corrupt':
        incoming.write_bytes(b'broken')
    if scenario == 'bad-xml':
        with zipfile.ZipFile(incoming, 'w') as archive:
            archive.writestr('AndroidManifest.xml', b'\x03\0\x08\0\xff\xff\xff\xff')
    (tmp_path/'live.apk').write_bytes(b'known good')
    version += '\nversionName=' + ('1.2.2' if scenario=='wrong-name' else '1.2.3')
    env = {**os.environ, 'PATH': str(tmp_path), 'TEST_APK_DIR': str(tmp_path), 'VERSION': version}
    pm_path = 'package:other.apk' if scenario=='wrong-path' else 'package:live.apk'
    if scenario == 'extra-path':
        pm_path += '\npackage:other.apk'
    for command, output in [('pm', pm_path), ('dumpsys', '$VERSION')]:
        exe = tmp_path/command
        status = int(command=='dumpsys' and scenario=='pm-failed')
        replace = 'echo replaced > live.apk' if command=='dumpsys' and scenario=='replaced-during-query' else ''
        exe.write_text(f'#!/bin/sh\n{replace}\necho "{output}"\nexit {status}\n')
        exe.chmod(0o755)
    subprocess.run([runtime, 'stage'], env=env, check=True, timeout=4)
    (tmp_path/'incoming.apk').unlink()
    if scenario == 'replaced':
        player_apk(tmp_path/'live.apk', code=44)
    proof = tmp_path/'live.apk.lmw-proof'
    if scenario == 'lost-proof':
        proof.unlink(missing_ok=True)
    if scenario == 'proof-corrupt':
        proof.write_text('invalid')
    backup = tmp_path/'backup'
    assert backup.read_bytes() == b'known good'
    subprocess.run([runtime, 'adoption'], env=env, check=True, timeout=4)
    if adopted:
        assert not backup.exists()
        assert not proof.exists()
    else:
        assert backup.exists(), 'path-only acceptance discarded the rollback APK'
        assert backup.read_bytes() == b'known good'


def test_legacy_manifest_reader_linked_in_daemon_and_simulator():
    import yaml
    workflow = yaml.safe_load((ROOT/'.github/workflows/android-build.yml').read_text())
    commands = [line for step in workflow['jobs']['build']['steps']
                for line in step.get('run', '').splitlines()
                if '-o scripts/lmw_root_daemon ' in line or '-o /tmp/android-ota-simulator ' in line]
    assert len(commands) == 3 and all('-lz' in line.split() for line in commands)


@pytest.mark.parametrize('matches,pending', [(False, False), (True, False), (True, True), ('hang', False)])
def test_setup_checks_staged_apk_before_configuration(tmp_path, matches, pending):
    source = (ROOT/'scripts/lmw_setup.sh').read_text()
    body = source.split('\ninstalled)\n', 1)[1].split('\n  ;;', 1)[0]
    helper = shell_function('verify_setup_apk') if 'verify_setup_apk() {' in source else ''
    (tmp_path/'uploaded').write_bytes(b'new')
    (tmp_path/'installed').write_bytes(b'new')
    rollback = tmp_path/'installed.lmw-backup'
    rollback.write_bytes(b'old')
    if pending:
        (tmp_path/'installed.lmw-proof').write_bytes(b'unresolved OTA')
    daemon = tmp_path/'daemon'
    daemon.write_text('''#!/bin/sh
[ "$1" = -verify-apk ] || exit 1
if [ "$MATCHES" = hang ]; then
  echo verified
  exec /bin/sleep 1
fi
[ "$MATCHES" = True ] && echo verified
''')
    daemon.chmod(0o755)
    script = tmp_path/'setup.sh'
    script.write_text('''PKG=test; PHASE=phase; COMPLETE=complete; BEFORE_FILE=before
APK_SRC=uploaded; DST=installed; DAEMON_SRC=./daemon; DO_CLEAN=0
pkg_present() { return 0; }
pkg_version() { echo old; }
install_daemon() { touch configured; }
am() { :; }
sleep() { /bin/sleep 0.15; }
''' + helper + '\n' + body)
    p = subprocess.run(['sh', script], cwd=tmp_path, capture_output=True, text=True,
                       env={**os.environ, 'MATCHES': str(matches)}, timeout=3)
    expected = matches is True and not pending
    assert (p.returncode == 0) == expected, p.stdout + p.stderr
    assert (tmp_path/'configured').exists() == expected
    assert (tmp_path/'complete').exists() == expected
    assert rollback.exists() != expected


def test_ota04_silent_client_and_partial_line(runtime):
    subprocess.run([runtime, 'read'], check=True, timeout=2)


@pytest.mark.parametrize('fault', ['nobind', 'silent', 'replyhang'])
def test_ota05_candidate_total_deadline_and_reaped(runtime, fault):
    subprocess.run([runtime, 'candidate'], env={**os.environ, 'CANDIDATE_FAULT': fault}, check=True, timeout=2)


def shell_function(name):
    source = (ROOT/'scripts/lmw_setup.sh').read_text()
    start = source.index(name + '() {')
    end = source.index('\n}', start) + 2
    return source[start:end]


def test_ota05_setup_candidate_hang_bounded(tmp_path):
    candidate = tmp_path/'candidate'
    candidate.write_text('#!/bin/sh\nexec /bin/sleep 20\n'); candidate.chmod(0o755)
    body = (ROOT/'scripts/lmw_setup.sh').read_text()
    helpers = ''
    if 'check_daemon_candidate() {' in body:
        helpers = shell_function('check_daemon_candidate')
    script = tmp_path/'check.sh'
    script.write_text('pkg_uid() { echo 10001; }\nmount() { return 1; }\nsleep() { /bin/sleep 0.05; }\nPKG=test\nDAEMON_SRC='+str(candidate)+'\n'+helpers+'\n'+shell_function('install_daemon')+'\ninstall_daemon\n')
    p = subprocess.run(['sh', script], capture_output=True, text=True, timeout=3)
    assert p.returncode != 0
    assert 'candidate' in p.stderr


@pytest.mark.parametrize('fault', ['copy', 'rename', 'none'])
def test_ota06_setup_preserves_old_on_failure(tmp_path, fault):
    source = (ROOT/'scripts/lmw_setup.sh').read_text()
    phase = source.split('case "$phase" in\nstart)\n', 1)[1].split('\n  ;;', 1)[0]
    app = tmp_path/'app'; app.mkdir()
    old = app/'test-1.apk'; old.write_text('old-good')
    apk = tmp_path/'new.apk'; apk.write_text('new-good')
    phase = phase.replace('/data/app', str(app)).replace('/data/dalvik-cache', str(tmp_path/'dex')).replace('/data/data', str(tmp_path/'data'))
    script = tmp_path/'phase.sh'
    script.write_text('PKG=test\nAPK_SRC='+str(apk)+'\nDST='+str(old)+'\nPHASE='+str(tmp_path/'phase')+'\nBEFORE_FILE='+str(tmp_path/'before')+'\nDO_FORCE=0\npkg_version() { echo old; }\npkg_present() { return 0; }\nchown() { return 0; }\nsync() { :; }\nreboot() { :; }\n'+('cp() { return 1; }\n' if fault=='copy' else '')+('mv() { return 1; }\n' if fault=='rename' else '')+phase)
    p = subprocess.run(['sh', script], capture_output=True, text=True, timeout=3)
    if fault=='none':
        assert p.returncode == 0; assert old.read_text() == 'new-good'
        assert (app/'test-1.apk.lmw-backup').read_text() == 'old-good'
    else:
        assert p.returncode != 0; assert old.read_text() == 'old-good'
        assert not (tmp_path/'phase').exists()


@pytest.mark.parametrize('scenario,expected', [('unchanged', 1), ('missing', 1), ('substring', 1), ('wrongtarget', 1), ('reboot', 1), ('equal_uptime', 1), ('wrongname', 1), ('malformed', 1), ('success', 0)])
def test_ota07_verification_needs_activation_evidence(tmp_path, scenario, expected):
    mock = tmp_path/'bin'; mock.mkdir()
    adb = mock/'adb'
    adb.write_text('''#!/usr/bin/env python3
import os,sys
from pathlib import Path
s=' '.join(sys.argv); mode=os.environ['SCENARIO']; state=Path(os.environ['STATE'])
if 'dumpsys package' in s:
 n=int(state.read_text()) if state.exists() else 0; state.write_text(str(n+1))
 if mode!='missing':
  code = '42' if n==0 or mode=='unchanged' else {'wrongtarget':'44', 'malformed':'43x'}.get(mode,'43')
  print('  versionCode='+code+' targetSdk=34')
  print('  versionName='+('old' if n==0 or mode=='wrongname' else 'x'))
elif '/proc/uptime' in s:
 if mode!='missing': print('100.50 20.2' if not state.exists() or state.read_text()=='1' else '1.5 0.2' if mode=='reboot' else '100.50 20.2' if mode=='equal_uptime' else '104.50 20.2')
elif 'pm install' in s: print('Failure [mentions Success]' if mode=='substring' else 'Success')
'''); adb.chmod(0o755)
    for name, content in [('aapt', "#!/bin/sh\necho \"package: name='com.jieoz.lanmediawall.player' versionCode='43' versionName='x'\"\n"), ('sleep', '#!/bin/sh\nexit 0\n')]:
        p=mock/name; p.write_text(content); p.chmod(0o755)
    apk=tmp_path/'new.apk'; apk.write_text('fixture')
    p=subprocess.run(['bash',ROOT/'scripts/qzx_verify_update.sh',apk,'offline'], env={**os.environ,'PATH':str(mock)+os.pathsep+os.environ['PATH'],'SCENARIO':scenario,'STATE':str(tmp_path/'state')}, capture_output=True, text=True, timeout=3)
    assert (p.returncode==0) == (expected==0), p.stdout+p.stderr
    if expected: assert 'contract verified' not in p.stdout
    if scenario=='equal_uptime': assert 'uptime advanced' not in p.stdout


def test_windows_verify_checks_name_and_requires_strict_uptime_progress():
    bat = (ROOT/'scripts/qzx_verify_update.bat').read_text()
    assert 'if !A! LEQ !B!' in bat
    assert 'if not "%AFTER_VN%"=="%TARGET_VN%" set "OK=0"' in bat


def test_windows_verify_guards_both_snapshots_before_using_them():
    bat = (ROOT/'scripts/qzx_verify_update.bat').read_text()
    assert bat.count('shell dumpsys package') == 1, 'read code and name once per phase through a shared parser'
    assert bat.index('call :read_pm_version BEFORE') < bat.index(' push ') < bat.index('call :read_pm_version AFTER')
    assert bat.index('call :read_pm_version AFTER') < bat.index('if not "%AFTER_VN%"')
    assert 'if errorlevel 1 goto invalid_version' in bat
    for field in ('versionCode', 'versionName'):
        assert rf"[regex]::Matches($dump,'\b{field}\b').Count -ne 1" in bat


def test_windows_verify_runs_real_cmd_in_ota_job():
    import yaml
    job = yaml.safe_load((ROOT/'.github/workflows/android-build.yml').read_text())['jobs']['ota-detector']
    assert job['runs-on'].startswith('windows-')
    fixture = 'scripts/tests/test_qzx_verify_update_cmd.ps1'
    assert (ROOT / fixture).is_file()
    step, = [s for s in job['steps'] if s.get('run', '').strip() == './' + fixture]
    assert step['shell'] == 'powershell' and not step.get('continue-on-error') and not step.get('if')


@pytest.mark.parametrize('installed_code,installed_name,expected', [
    ('42', '1.2.3', 1),
    ('', '1.2.3', 1),
    ('43', '', 1),
    ('43', '1.2.2', 1),
    ('43', '1.2.3', 0),
])
def test_deploy_player_requires_target_version_after_reboot(tmp_path, installed_code, installed_name, expected):
    mock=tmp_path/'bin'; mock.mkdir()
    adb=mock/'adb'
    adb.write_text('''#!/usr/bin/env python3
import os,sys
args=sys.argv[1:]
if args == ['devices']:
 print('List of devices attached')
elif 'shell' in args:
 command=' '.join(args[args.index('shell')+1:])
 if command == 'id -u': print('0')
 elif command == 'getprop sys.boot_completed': print('1')
 elif command == 'pm list packages': print('package:com.jieoz.lanmediawall.player')
 elif command.startswith('dumpsys package'):
  print('versionCode='+os.environ['INSTALLED_CODE'])
  print('versionName='+os.environ['INSTALLED_NAME'])
''')
    adb.chmod(0o755)
    aapt=mock/'aapt'; aapt.write_text("#!/bin/sh\necho \"package: name='com.jieoz.lanmediawall.player' versionCode='43' versionName='1.2.3'\"\n"); aapt.chmod(0o755)
    sleep=mock/'sleep'; sleep.write_text('#!/bin/sh\nexit 0\n'); sleep.chmod(0o755)
    apk=tmp_path/'player.apk'; apk.write_bytes(b'fixture')
    p=subprocess.run(['bash',ROOT/'scripts/deploy_player.sh',apk,'offline'],
        env={**os.environ,'PATH':str(mock)+os.pathsep+os.environ['PATH'],'BOOT_TIMEOUT':'3',
             'INSTALLED_CODE':installed_code,'INSTALLED_NAME':installed_name},
        capture_output=True,text=True,timeout=5)
    assert (p.returncode==0) == (expected==0), p.stdout+p.stderr
    assert ('DEPLOY SUMMARY' in p.stdout)
    if expected:
        assert 'OK: installed' not in p.stdout
    else:
        assert 'OK: installed' in p.stdout


def readiness():
    spec=importlib.util.spec_from_file_location('review',ROOT/'scripts/release_readiness_review.py')
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); return module


def test_ota08_dart_tool_failure_not_clean(tmp_path, monkeypatch):
    m=readiness(); monkeypatch.setattr(m,'sh',lambda cmd,**kw: (0,'','') if cmd[0]=='which' else (999,'','startup failed'))
    assert not m.gate_dart(str(tmp_path), {'dart_dirs':['remote']}).ok


@pytest.mark.parametrize('files', [[], ['a','b']])
def test_ota08_missing_contract_fails(tmp_path, files):
    assert not readiness().gate_contract(str(tmp_path), {'contract_keys':[{'key':'required','files':files}]}).ok
