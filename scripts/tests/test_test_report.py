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
])
def test_report_fail_closed(tmp_path, fmt, data, valid):
    p=tmp_path/'report'; p.write_text(data)
    out=tmp_path/'summary.json'
    result=subprocess.run([sys.executable,SCRIPT,fmt,str(p),'--output',out],capture_output=True,text=True)
    assert (result.returncode==0)==valid, result.stdout+result.stderr
    if valid:
        summary=json.loads(out.read_text()); assert summary['tests']>0; assert summary['passed']==summary['tests']


def test_missing_report_fails(tmp_path):
    assert subprocess.run([sys.executable,SCRIPT,'junit',str(tmp_path/'absent')],capture_output=True).returncode != 0
