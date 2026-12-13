"""Run report validators against independently encoded tool reports."""
import json
from pathlib import Path
import subprocess
import sys
import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT/'scripts/check_test_report.py'


@pytest.mark.parametrize('fmt,data,valid', [
    ('junit', '<testsuite tests="1"><testcase classname="x" name="ok"/></testsuite>', True),
    ('junit', '<testsuite tests="0"/>', False),
    ('junit', '<testsuite><testcase name="bad"><failure/></testcase></testsuite>', False),
    ('junit', '<testsuite><testcase name="skip"><skipped/></testcase></testsuite>', False),
    ('junit', '<broken>', False),
    ('flutter', '\n'.join(json.dumps(x) for x in [{'type':'testDone','testID':1,'hidden':False,'skipped':False,'result':'success'},{'type':'done','success':True}]), True),
    ('flutter', '{"type":"done","success":true}', False),
    ('flutter', '{"type":"error","error":"boom"}\n{"type":"done","success":true}', False),
    ('flutter', '{"type":"testDone","hidden":false,"skipped":false,"result":"success"}', False),
    ('flutter', '\n[{"event":"test.startedProcess","params":{"vmServiceUri":null}}]\n\n{"type":"testDone","testID":1,"result":"success"}\n{"type":"done","success":true}', True),
    ('flutter', '[{"event":"test.startedProcess"}]\n{"type":"done","success":true}', False),
    ('flutter', '[{"event":"error"}]\n{"type":"testDone","testID":1,"result":"success"}\n{"type":"done","success":true}', False),
    ('flutter', '{"type":"testDone","testID":1,"hidden":true,"result":"failure"}\n{"type":"testDone","testID":2,"result":"success"}\n{"type":"done","success":true}', False),
])
def test_report_fail_closed(tmp_path, fmt, data, valid):
    p=tmp_path/'report'; p.write_text(data)
    out=tmp_path/'summary.json'
    result=subprocess.run([sys.executable,SCRIPT,fmt,str(p),'--output',out],capture_output=True,text=True)
    assert (result.returncode==0)==valid, result.stdout+result.stderr
    if valid:
        summary=json.loads(out.read_text()); assert summary['tests']>0; assert summary['passed']==summary['tests']


@pytest.mark.parametrize('declaration', [
    'tests="2" failures="0" errors="0" skipped="0"',
    'tests="1" failures="1" errors="0" skipped="0"',
    'tests="1" failures="0" errors="1" skipped="0"',
    'tests="1" failures="0" errors="0" skipped="1"',
])
def test_junit_suite_totals_must_match_actual_cases(tmp_path, declaration):
    p=tmp_path/'report'
    p.write_text(f'<testsuite {declaration}><testcase classname="x" name="ok"/></testsuite>')
    result=subprocess.run([sys.executable,SCRIPT,'junit',str(p)],capture_output=True,text=True)
    assert result.returncode != 0, result.stdout+result.stderr
    assert 'declared' in result.stderr


def test_junit_checks_nested_totals_without_double_counting(tmp_path):
    report = tmp_path/'report.xml'
    data = ('<testsuites tests="2"><testsuite tests="1"><testcase classname="x" name="ok"/>'
            '</testsuite><testsuite tests="1"><testcase classname="y" name="ok"/></testsuite></testsuites>')
    for declaration in (data.replace('tests="2"', 'tests="3"'), data.replace('tests="1"', 'tests="0"', 1), data):
        report.write_text(declaration)
        result = subprocess.run([sys.executable, SCRIPT, 'junit', report], capture_output=True, text=True)
        assert (result.returncode == 0) == (declaration == data), result.stdout + result.stderr
    assert json.loads(result.stdout)['tests'] == 2


def test_junit_duplicate_case_in_another_file_is_not_new_coverage(tmp_path):
    for name in ('one.xml', 'two.xml'):
        (tmp_path/name).write_text('<testsuite tests="1"><testcase classname="x" name="ok"/></testsuite>')
    result = subprocess.run([sys.executable, SCRIPT, 'junit', str(tmp_path/'*.xml')], capture_output=True, text=True)
    assert result.returncode == 1 and 'duplicate' in result.stderr, result.stdout + result.stderr


def test_junit_expected_ids_are_compared(tmp_path):
    report=tmp_path/'report.xml'
    report.write_text('<testsuite tests="1"><testcase classname="x" name="ok"/></testsuite>')
    expected=tmp_path/'expected.ids'; expected.write_text('x::ok\n')
    good=subprocess.run([sys.executable,SCRIPT,'junit',str(report),'--expected-ids',str(expected)],capture_output=True,text=True)
    assert good.returncode == 0, good.stdout+good.stderr
    expected.write_text('x::missing\n')
    bad=subprocess.run([sys.executable,SCRIPT,'junit',str(report),'--expected-ids',str(expected)],capture_output=True,text=True)
    assert bad.returncode != 0
    assert 'expected' in bad.stderr and 'x::missing' in bad.stderr and 'x::ok' in bad.stderr
    expected.write_text('x::ok\nx::ok\n')
    duplicate = subprocess.run([sys.executable,SCRIPT,'junit',str(report),'--expected-ids',str(expected)],capture_output=True,text=True)
    assert duplicate.returncode == 1 and 'duplicate' in duplicate.stderr


def test_missing_report_fails(tmp_path):
    assert subprocess.run([sys.executable,SCRIPT,'junit',str(tmp_path/'absent')],capture_output=True).returncode != 0


def test_expected_ids_from_prior_junit_summary(tmp_path):
    report = tmp_path/'new.xml'
    report.write_text('<testsuite tests="1"><testcase classname="suite" name="one"/></testsuite>')
    expected = tmp_path/'summary.json'
    for case, ok in [('one', True), ('replacement', False)]:
        expected.write_text(json.dumps({'format': 'junit', 'files': ['old.xml'], 'tests': 1,
                                        'test_ids': ['old.xml:suite::'+case]}))
        result = subprocess.run([sys.executable, SCRIPT, 'junit', report, '--expected-ids', expected],
                                capture_output=True, text=True)
        assert (result.returncode == 0) == ok, result.stderr
        if not ok:
            assert 'suite::replacement' in result.stderr and 'suite::one' in result.stderr
