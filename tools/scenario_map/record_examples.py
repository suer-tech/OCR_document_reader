"""Record source locations from the real offline OCR suite for one immutable Git revision."""
import argparse
import gzip
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
import tempfile

import pytest

ROOT=Path(__file__).resolve().parents[2]


class Recorder:
    def __init__(self,src):
        self.project=src.parent.resolve()
        self.src=str(src.resolve())+os.sep
        self.locations=[]
        self.ids={}
        self.cases={}
        self.names={}
        self.active=None
        self.passed=set()
        self.bad=set()
        self.stats={}
        self.mon=sys.monitoring
        self.slot=next(i for i in range(6) if self.mon.get_tool(i) is None)
        self.mon.use_tool_id(self.slot,"OCR atlas locations")
        self.mon.register_callback(self.slot,self.mon.events.PY_START,self.enter)
        self.mon.register_callback(self.slot,self.mon.events.LINE,self.line)
        self.mon.set_events(self.slot,self.mon.events.PY_START)

    def enter(self,code,offset):
        if not code.co_filename.startswith(self.src):
            return self.mon.DISABLE
        self.mon.set_local_events(self.slot,code,self.mon.events.LINE)

    def line(self,code,line):
        if self.active is None or line<1:
            return
        key=(code,line)
        idx=self.ids.get(key)
        if idx is None:
            idx=len(self.locations)
            self.ids[key]=idx
            self.locations.append([Path(code.co_filename[len(self.src):]).as_posix(),code.co_qualname,line])
        self.active.append(idx)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self,item):
        self.names[item.nodeid]=Path(item.path).resolve().relative_to(self.project).as_posix()+"::"+item.nodeid.partition("::")[2]
        self.active=self.cases.setdefault(item.nodeid,[])
        try:
            yield
        finally:
            self.active=None

    def pytest_runtest_logreport(self,report):
        if not report.passed or hasattr(report,"wasxfail"):
            self.bad.add(report.nodeid)
        elif report.when=="call":
            self.passed.add(report.nodeid)

    def pytest_terminal_summary(self,terminalreporter):
        self.stats={k:len(terminalreporter.stats.get(k,())) for k in ("passed","failed","error","skipped","xfailed","xpassed")}

    def close(self):
        self.mon.set_events(self.slot,0)
        self.mon.free_tool_id(self.slot)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref",default="origin/main")
    args=parser.parse_args()
    sha=subprocess.check_output(["git","rev-parse","--verify",args.ref+"^{commit}"],cwd=ROOT,text=True).strip()
    outdir=Path(subprocess.check_output(["git","rev-parse","--path-format=absolute","--git-common-dir"],cwd=ROOT,text=True).strip())/"ocr-atlas"
    paths=["OCR-document-parser/"+p for p in ("src","tests","pyproject.toml","docs","scripts")]
    raw=subprocess.check_output(["git","archive",sha,*paths],cwd=ROOT)
    with tempfile.TemporaryDirectory(prefix="ocr-atlas-examples-") as temp:
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            archive.extractall(temp,filter="data")
        project=Path(temp)/"OCR-document-parser"
        recorder=Recorder(project/"src")
        runner=ROOT/".agents/skills/ocr-testing/scripts/run_tests.py"
        original=pytest.main
        def observed(argv,plugins=None):
            # The offline runner has already installed its network audit hook.
            # The mocked RTK client still requires a nonempty initialization value.
            os.environ["OCR_ROUTER_AI_API_KEY"]="offline-test-placeholder"
            return original(argv,plugins=[*(plugins or []),recorder])
        try:
            pytest.main=observed
            sys.path.insert(0,str(runner.parent))
            sys.argv=[str(runner),"--project-dir",str(project),"tests"]
            exitcode=runpy.run_path(str(runner))["main"]()
        finally:
            pytest.main=original
            recorder.close()
        cases={recorder.names[k]:v for k,v in recorder.cases.items() if k in recorder.passed-recorder.bad and v}
        if not cases:
            raise RuntimeError("No passing cases with OCR source locations")
        obj=dict(sha=sha,python=sys.version.split()[0],locations=recorder.locations,cases=cases,
                 suiteExit=int(exitcode),suiteStats=recorder.stats)
        outdir.mkdir(parents=True,exist_ok=True)
        dest=outdir/("examples-"+sha+".json.gz")
        with tempfile.NamedTemporaryFile(dir=outdir,delete=False) as tmp:
            tmp.write(gzip.compress(json.dumps(obj,separators=(",",":")).encode(),mtime=0))
        os.replace(tmp.name,dest)
        print(f"Recorded {len(cases)} passing examples, {sum(map(len,cases.values()))} source visits; suite exit {exitcode}.")
        return int(exitcode)


if __name__=="__main__":
    sys.exit(main())
