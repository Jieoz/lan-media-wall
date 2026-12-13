#!/usr/bin/env python3
"""Fail closed on missing/empty/incomplete native test reports; retain counts/IDs."""
import argparse
import glob
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def inspect_reports(fmt, pattern):
    paths=sorted(glob.glob(pattern, recursive=True))
    if not paths: raise ValueError('no test reports: '+pattern)
    ids=[]; failures=[]; skipped=[]; done=False
    for path in paths:
        if fmt=='junit':
            root=ET.parse(path).getroot()
            for case in root.iter('testcase'):
                key=path+':'+case.get('classname','')+'::'+case.get('name','')
                ids.append(key)
                if case.find('failure') is not None or case.find('error') is not None: failures.append(key)
                if case.find('skipped') is not None: skipped.append(key)
        else:
            for line in Path(path).read_text(encoding='utf-8').splitlines():
                event=json.loads(line)
                if event.get('type')=='error': failures.append(str(event))
                if event.get('type')=='done':
                    done=event.get('success') is True
                    if not done: failures.append('flutter suite failed')
                if event.get('type')=='testDone' and not event.get('hidden',False):
                    key=str(event.get('testID')); ids.append(key)
                    if event.get('skipped'): skipped.append(key)
                    elif event.get('result')!='success': failures.append(key)
    if fmt=='flutter' and not done: raise ValueError('missing successful terminal done event')
    if not ids: raise ValueError('zero actual testcases')
    if len(ids)!=len(set(ids)): raise ValueError('duplicate testcase IDs')
    result={'format':fmt,'files':paths,'tests':len(ids),'passed':len(ids)-len(failures)-len(skipped),'failures':failures,'skipped':skipped,'test_ids':ids}
    return result


def main():
    p=argparse.ArgumentParser(); p.add_argument('format',choices=['junit','flutter']); p.add_argument('pattern'); p.add_argument('--output')
    args=p.parse_args()
    try:
        result=inspect_reports(args.format,args.pattern)
        text=json.dumps(result,ensure_ascii=False,indent=2)
        if args.output:
            out=Path(args.output); out.parent.mkdir(parents=True,exist_ok=True); out.write_text(text+'\n',encoding='utf-8')
        print(text)
        return 1 if result['failures'] or result['skipped'] else 0
    except (ValueError,OSError,ET.ParseError) as e:
        print('TEST REPORT INVALID: '+str(e),file=sys.stderr); return 1


if __name__=='__main__': sys.exit(main())
