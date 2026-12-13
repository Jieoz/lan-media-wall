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
