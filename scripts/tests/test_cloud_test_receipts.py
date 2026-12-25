from collections import defaultdict
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_sdk_setup_does_not_install_obsolete_tools():
    count = 0
    for path in (ROOT/'.github/workflows').glob('*.yml'):
        workflow = yaml.safe_load(path.read_text())
        for job in workflow.get('jobs', {}).values():
            for step in job.get('steps', []):
                if step.get('uses', '').startswith('android-actions/setup-android@'):
                    count += 1
                    assert step.get('with', {}).get('packages') == 'platform-tools'
    assert count > 0


def workflows(name):
    return yaml.safe_load((ROOT/'.github/workflows'/name).read_text())


def test_native_test_steps_and_reports():
    cases = [('android-build.yml','testDebugUnitTest','junit'), ('flutter-build.yml','flutter test --machine','flutter'), ('windows-build.yml','python -m pytest','junit')]
    for file,command,fmt in cases:
        data=workflows(file); found=[]; reports=[]
        for job in data['jobs'].values():
            for step in job['steps']:
                if command in step.get('run',''): found.append(step)
                if step.get('uses')=='actions/upload-artifact@v4' and 'test' in step.get('with',{}).get('name',''):
                    reports.append(step)
        assert found, file
        assert any('check_test_report.py '+fmt in step.get('run','') for job in data['jobs'].values() for step in job['steps']), file
        assert reports, file
        for step in reports:
            assert step['if']=='always()'
            assert step['with']['retention-days']==7
            assert step['with']['if-no-files-found']=='error'
        if file=='windows-build.yml':
            assert found[0]['working-directory']=='windows_player'
            assert '$LASTEXITCODE' in found[0]['run']


def test_promotion_downloads_only_named_deliverables():
    steps=workflows('release-promote.yml')['jobs']['promote']['steps']
    downloads=[s['with'] for s in steps if s.get('uses')=='actions/download-artifact@v4']
    assert {d['name'] for d in downloads}=={'lan-media-wall-controller-android-release','lan-media-wall-player-android-release','lan-media-wall-qzx-update-tools','lan-media-wall-player-windows-setup','lan-media-wall-controller-windows','lmw-broker','lmw-broker.exe'}
    assert all(d['path']=='artifacts/'+d['name'] for d in downloads)


def write_receipt(lane, directory, ids):
    # Deliberately make declared counts consistent even when tests disappear.
    suites = defaultdict(list)
    for key in ids:
        suite, name = key.split('::', 1)
        suites[suite].append(name)
    if lane == 'flutter':
        events = []
        for index, (suite, names) in enumerate(suites.items()):
            events.append({'type': 'suite', 'suite': {'id': index, 'path': '/checkout/' + suite}})
            for name in names:
                number = len(events) + 1000
                events.append({'type': 'testStart', 'test': {'id': number, 'suiteID': index, 'name': name}})
                events.append({'type': 'testDone', 'testID': number, 'result': 'success'})
        events.append({'type': 'done', 'success': True})
        (directory / 'flutter.jsonl').write_text('\n'.join(map(json.dumps, events)), encoding='utf-8')
        return
    root = ET.Element('testsuite', tests=str(len(ids)))
    for suite, names in suites.items():
        if lane == 'android':
            root = ET.Element('testsuite', tests=str(len(names)))
        for name in names:
            ET.SubElement(root, 'testcase', classname=suite, name=name)
        if lane == 'android':
            ET.ElementTree(root).write(directory / f'TEST-{suite}.xml')
    if lane == 'windows':
        ET.ElementTree(root).write(directory / 'windows-player.xml')
    elif lane in ('broker', 'scripts'):
        ET.ElementTree(root).write(directory / f'{lane}.xml')


@pytest.mark.parametrize('lane,job', [('android', 'build'), ('windows', 'build'), ('flutter', 'analyze-test'),
                                      ('broker', 'test'), ('scripts', 'release-contract')])
@pytest.mark.parametrize('fault', ['case', 'suite', 'replacement', 'all'])
def test_native_workflow_rejects_incomplete_receipt(tmp_path, lane, job, fault):
    file = 'ci.yml' if lane in ('broker', 'scripts') else lane + '-build.yml'
    steps = workflows(file)['jobs'][job]['steps']
    if lane in ('broker', 'scripts'):
        upload, = [s for s in steps if s.get('with', {}).get('name') == f'{lane}-test-receipts']
        assert upload['uses'] == 'actions/upload-artifact@v4'
        assert upload['with']['path'] == 'test-receipts/'
        assert upload['with']['if-no-files-found'] == 'error'
        assert upload['if'] == ("always() && matrix.component == 'broker'" if lane == 'broker' else 'always()')
    (step, command), = [(s, shlex.split(line)) for s in steps for line in s.get('run', '').splitlines()
                        if line.startswith(('python ', 'python3 ')) and 'check_test_report.py' in line]
    assert not step.get('continue-on-error')
    assert step.get('if') == {'android': "steps.detect.outputs.present == 'true'",
                              'broker': "matrix.component == 'broker'"}.get(lane)
    cwd = step.get('working-directory', '.')
    assert cwd == ('windows_player' if lane == 'windows' else '.')
    assert (ROOT / cwd / command[1]).resolve() == ROOT / 'scripts/check_test_report.py'
    report_path = {
        'android': 'android_apps/player/app/build/test-results/testDebugUnitTest/TEST-*.xml',
        'windows': '../test-receipts/windows-player.xml',
        'flutter': 'test-receipts/flutter.jsonl',
        'broker': 'test-receipts/broker.xml',
        'scripts': 'test-receipts/scripts.xml',
    }[lane]
    assert command[3] == report_path
    if lane == 'windows':
        assert step['run'].strip().endswith('if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }')
    manifest = ROOT / f'scripts/tests/expected-ids/{lane}.ids'
    ids = manifest.read_text(encoding='utf-8').splitlines()
    assert ids == sorted(set(ids)) and len(ids) > 1
    # Replay the workflow's actual arguments in a fresh checkout-shaped fixture.
    # Never add --expected-ids on behalf of a workflow that omitted it.
    sandbox = tmp_path / cwd
    sandbox.mkdir(exist_ok=True)
    target = tmp_path / manifest.relative_to(ROOT)
    target.parent.mkdir(parents=True)
    shutil.copyfile(manifest, target)
    shutil.copyfile(ROOT / 'scripts/check_test_report.py', tmp_path / 'scripts/check_test_report.py')
    output = (sandbox / command[command.index('--output') + 1]).resolve()
    assert output == tmp_path / f'test-receipts/{lane}-summary.json'
    report_dir = (sandbox / report_path).parent.resolve()
    report_dir.mkdir(parents=True, exist_ok=True)

    def check():
        return subprocess.run([sys.executable, *command[1:]], cwd=sandbox, capture_output=True, text=True)

    write_receipt(lane, report_dir, ids)
    good = check()
    assert good.returncode == 0, good.stderr
    assert sorted(json.loads(output.read_text(encoding='utf-8'))['test_ids']) == ids
    output.unlink()
    victim = ids[0]
    prefix = victim.split('::', 1)[0] + '::'
    if fault == 'all':
        for report in report_dir.glob('*.xml' if lane != 'flutter' else '*.jsonl'):
            report.unlink()
    elif fault == 'suite' and lane == 'android':
        (report_dir / f'TEST-{prefix[:-2]}.xml').unlink()
    elif fault == 'suite':
        write_receipt(lane, report_dir, [key for key in ids if not key.startswith(prefix)])
    else:
        altered = ids[1:] if fault == 'case' else [prefix + 'substituted', *ids[1:]]
        write_receipt(lane, report_dir, altered)
    bad = check()
    assert bad.returncode == 1, f'{lane} accepted {fault}'
    assert not output.exists()
    if fault == 'all':
        assert 'no test reports' in bad.stderr
    else:
        assert 'expected testcase IDs differ' in bad.stderr and victim in bad.stderr, bad.stderr
        if fault == 'replacement':
            assert 'substituted' in bad.stderr
    assert (ROOT / cwd / command[command.index('--expected-ids') + 1]).resolve() == manifest


def test_windows_lane_runs_native_pipe_and_validates_zero_skips():
    steps = workflows('windows-build.yml')['jobs']['build']['steps']
    run = next(s for s in steps if s.get('name') == 'Run native Windows player tests')['run']
    assert 'python -m pytest -q tests ' in run
    assert '../scripts/tests/test_windows_native_pipe.py' not in run
    assert 'check_test_report.py junit' in run
    assert 'windows-player.xml' in run


def test_cold_runners_install_tooling_before_first_use():
    win = workflows('windows-build.yml')['jobs']['controller']['steps']
    flutter = next(i for i, step in enumerate(win) if step.get('uses', '').startswith('subosito/flutter-action@'))
    assert any('choco install unzip' in step.get('run', '') for step in win[:flutter])
    android = workflows('android-build.yml')['jobs']['build']['steps']
    check = next(i for i, step in enumerate(android) if 'test_check_daemon_elf.sh' in step.get('run', ''))
    assert any('python3 -m pip install pytest' in step.get('run', '') for step in android[:check])
