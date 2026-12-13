#!/usr/bin/env python3
"""Fail closed on missing/empty/incomplete native test reports; retain counts/IDs."""
import argparse
import glob
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def junit_cases(path):
    root = ET.parse(path).getroot()
    if root.tag not in ('testsuite', 'testsuites'):
        raise ValueError(f'{path}: invalid JUnit root')
    cases = list(root.iter('testcase'))
    if not cases:
        raise ValueError(f'{path}: zero actual testcases')
    # Check each suite independently, including nested aggregate declarations.
    for suite in root.iter():
        if suite.tag not in ('testsuite', 'testsuites'):
            continue
        members = list(suite.iter('testcase'))
        counts = {'tests': len(members)}
        for field, tag in [('failures', 'failure'), ('errors', 'error'), ('skipped', 'skipped')]:
            counts[field] = sum(case.find(tag) is not None for case in members)
        for field, actual in counts.items():
            value = suite.get(field)
            if value is not None and (not value.isascii() or not value.isdecimal() or int(value) != actual):
                raise ValueError(f'{path}: {suite.get("name", suite.tag)} declared {field}={value}, actual={actual}')
    return cases


def inspect_reports(fmt, pattern, expected_ids=None):
    paths=sorted(glob.glob(pattern, recursive=True))
    if not paths: raise ValueError('no test reports: '+pattern)
    ids=[]; failures=[]; skipped=[]
    for path in paths:
        if fmt=='junit':
            for case in junit_cases(path):
                if not case.get('name', '').strip():
                    raise ValueError(f'{path}: missing testcase name')
                # A copy in a different XML file is still the same test.
                key=case.get('classname','')+'::'+case.get('name')
                ids.append(key)
                if case.find('failure') is not None or case.find('error') is not None: failures.append(key)
                if case.find('skipped') is not None: skipped.append(key)
        else:
            done = False
            initial_count = len(ids)
            for line in Path(path).read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                if done:
                    raise ValueError('events after terminal done event')
                event=json.loads(line)
                # Flutter multiplexes daemon notifications and Dart test events.
                if isinstance(event, list) and len(event) == 1 and isinstance(event[0], dict) and event[0].get('event') == 'test.startedProcess':
                    continue
                if not isinstance(event, dict) or not isinstance(event.get('type'), str):
                    raise ValueError('invalid Flutter event')
                if event.get('type')=='error': failures.append(str(event))
                if event.get('type')=='done':
                    done=event.get('success') is True
                    if not done: raise ValueError('flutter suite failed')
                if event.get('type')=='testDone':
                    if type(event.get('testID')) is not int:
                        raise ValueError('invalid Flutter testID')
                    if event.get('hidden', False):
                        if event.get('skipped') or event.get('result') != 'success':
                            raise ValueError('failed or skipped hidden Flutter test')
                        continue
                    key=str(event['testID']); ids.append(key)
                    if event.get('skipped'): skipped.append(key)
                    elif event.get('result')!='success': failures.append(key)
            if not done: raise ValueError('missing successful terminal done event')
            if len(ids) == initial_count: raise ValueError('zero actual testcases')
    if not ids: raise ValueError('zero actual testcases')
    if len(ids)!=len(set(ids)): raise ValueError('duplicate testcase IDs')
    if expected_ids is not None:
        expected = set(expected_ids)
        if len(expected) != len(expected_ids):
            raise ValueError('duplicate expected testcase IDs')
        actual = set(ids)
        if expected != actual:
            raise ValueError(f'expected testcase IDs differ: missing={sorted(expected-actual)}, unexpected={sorted(actual-expected)}')
    result={'format':fmt,'files':paths,'tests':len(ids),'passed':len(ids)-len(failures)-len(skipped),'failures':failures,'skipped':skipped,'test_ids':ids}
    return result


def read_expected_ids(path, fmt):
    text = path.read_text(encoding='utf-8-sig')
    if path.suffix.lower() != '.json':
        return text.splitlines()
    source = json.loads(text)
    files = []
    if isinstance(source, dict):
        files = source.get('files', [])
        ids = source.get('test_ids')
        if source.get('format', fmt) != fmt or not isinstance(ids, list) or source.get('tests', len(ids)) != len(ids):
            raise ValueError('invalid expected test summary')
    else:
        ids = source
    if not all(isinstance(values, list) and all(isinstance(v, str) for v in values) for values in (ids, files)):
        raise ValueError('invalid expected testcase IDs')
    if fmt == 'junit' and files:
        # Older summaries prefixed each ID with its source XML path.
        prefixes = sorted((f + ':' for f in files), key=len, reverse=True)
        return [next((key[len(p):] for p in prefixes if key.startswith(p)), key) for key in ids]
    return ids


def main():
    p=argparse.ArgumentParser(); p.add_argument('format',choices=['junit','flutter']); p.add_argument('pattern'); p.add_argument('--output')
    p.add_argument('--expected-ids', type=Path, help='one ID per line (classname::name for JUnit), or a .json list/summary')
    args=p.parse_args()
    try:
        expected = read_expected_ids(args.expected_ids, args.format) if args.expected_ids else None
        result=inspect_reports(args.format,args.pattern,expected)
        text=json.dumps(result,ensure_ascii=False,indent=2)
        if args.output:
            out=Path(args.output); out.parent.mkdir(parents=True,exist_ok=True); out.write_text(text+'\n',encoding='utf-8')
        print(text)
        return 1 if result['failures'] or result['skipped'] else 0
    except (ValueError,OSError,ET.ParseError) as e:
        print('TEST REPORT INVALID: '+str(e),file=sys.stderr); return 1


if __name__=='__main__': sys.exit(main())
