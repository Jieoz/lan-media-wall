"""Real entrypoint regressions. No device/SDK; ARM fixtures are never executed."""
import importlib.util
import os
from pathlib import Path
import struct
import subprocess
import pytest
import shlex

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
    subprocess.run([*shlex.split(os.environ.get('CC', 'cc')), *shlex.split(os.environ.get('CFLAGS', '')), str(ROOT/'scripts/tests/test_ota_recovery_runtime.c'), '-o', str(binary)], check=True)
    return binary


def test_ota02_rollback_mode(runtime):
    subprocess.run([runtime, 'rollback'], check=True, timeout=4)


def test_ota03_unadopted_second_stage(runtime):
    subprocess.run([runtime, 'legacy'], check=True, timeout=4)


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


@pytest.mark.parametrize('scenario,expected', [('unchanged', 1), ('missing', 1), ('substring', 1), ('wrongtarget', 1), ('reboot', 1), ('success', 0)])
def test_ota07_verification_needs_activation_evidence(tmp_path, scenario, expected):
    mock = tmp_path/'bin'; mock.mkdir()
    adb = mock/'adb'
    adb.write_text('''#!/usr/bin/env python3
import os,sys
from pathlib import Path
s=' '.join(sys.argv); mode=os.environ['SCENARIO']; state=Path(os.environ['STATE'])
if 'dumpsys package' in s:
 n=int(state.read_text()) if state.exists() else 0; state.write_text(str(n+1))
 if mode!='missing': print('versionCode='+('42' if n==0 or mode=='unchanged' else '43' if mode!='wrongtarget' else '44'))
elif '/proc/uptime' in s:
 if mode!='missing': print('100.50 20.2' if not state.exists() or state.read_text()=='1' else '1.5 0.2' if mode=='reboot' else '104.50 20.2')
elif 'pm install' in s: print('Failure [mentions Success]' if mode=='substring' else 'Success')
'''); adb.chmod(0o755)
    for name, content in [('aapt', "#!/bin/sh\necho \"package: name='com.jieoz.lanmediawall.player' versionCode='43' versionName='x'\"\n"), ('sleep', '#!/bin/sh\nexit 0\n')]:
        p=mock/name; p.write_text(content); p.chmod(0o755)
    apk=tmp_path/'new.apk'; apk.write_text('fixture')
    p=subprocess.run(['bash',ROOT/'scripts/qzx_verify_update.sh',apk,'offline'], env={**os.environ,'PATH':str(mock)+os.pathsep+os.environ['PATH'],'SCENARIO':scenario,'STATE':str(tmp_path/'state')}, capture_output=True, text=True, timeout=3)
    assert (p.returncode==0) == (expected==0), p.stdout+p.stderr
    if expected: assert 'contract verified' not in p.stdout


def readiness():
    spec=importlib.util.spec_from_file_location('review',ROOT/'scripts/release_readiness_review.py')
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); return module


def test_ota08_dart_tool_failure_not_clean(tmp_path, monkeypatch):
    m=readiness(); monkeypatch.setattr(m,'sh',lambda cmd,**kw: (0,'','') if cmd[0]=='which' else (999,'','startup failed'))
    assert not m.gate_dart(str(tmp_path), {'dart_dirs':['remote']}).ok


@pytest.mark.parametrize('files', [[], ['a','b']])
def test_ota08_missing_contract_fails(tmp_path, files):
    assert not readiness().gate_contract(str(tmp_path), {'contract_keys':[{'key':'required','files':files}]}).ok
