from pathlib import Path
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
