"""A real signal exercises cleanup of fake subprocesses, never model inference."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest


@pytest.mark.skipif(os.name!="posix",reason="Writer service process groups run on macOS/Linux")
def test_sigterm_unwinds_and_reaps_owned_frontier_helper(tmp_path):
    parent_code='''
import json,os,signal,subprocess,sys
from pathlib import Path
import src.classification.frontier as frontier
from src.writer.worker import _graceful_shutdown

signal.signal(signal.SIGTERM,_graceful_shutdown)
root=Path(sys.argv[1])
real_popen=subprocess.Popen
children=[]
def capture(*args,**kwargs):
    child=real_popen(*args,**kwargs)
    children.append(child)
    (root/"child-pid").write_text(str(child.pid))
    return child
frontier.subprocess.Popen=capture
helper_code="from pathlib import Path; import time; Path('helper-ready').write_text('ready'); time.sleep(60)"
try:
    with (root/"stdout").open("w") as stdout,(root/"stderr").open("w") as stderr:
        frontier._run_frontier([sys.executable,"-c",helper_code],cwd=root,
            prompt="fake scene request",stdout=stdout,stderr=stderr,timeout=60)
finally:
    child=children[0]
    try:
        os.waitpid(child.pid,os.WNOHANG)
        reaped=False
    except ChildProcessError:
        reaped=True
    (root/"cleanup.json").write_text(json.dumps({
        "returncode":child.returncode,"stdin_closed":child.stdin.closed,"reaped":reaped}))
'''
    repo=Path(__file__).resolve().parents[1]
    parent=subprocess.Popen([sys.executable,"-c",parent_code,str(tmp_path)],
        cwd=repo,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
    try:
        # Readiness, rather than a fixed startup sleep, accommodates cold Mac CI.
        deadline=time.monotonic()+15
        while not (tmp_path/"helper-ready").exists():
            if parent.poll() is not None:
                stdout,stderr=parent.communicate()
                pytest.fail("Fake Writer exited before helper readiness: "+stderr)
            if time.monotonic()>deadline:
                pytest.fail("Fake Writer helper did not become ready")
            time.sleep(0.01)
        parent.send_signal(signal.SIGTERM)
        stdout,stderr=parent.communicate(timeout=10)
        assert parent.returncode==0, stderr
        cleanup=json.loads((tmp_path/"cleanup.json").read_text())
        assert cleanup=={"returncode":-signal.SIGKILL,"stdin_closed":True,"reaped":True}
    finally:
        if parent.poll() is None:
            parent.terminate()
            try:
                parent.wait(timeout=5)
            except subprocess.TimeoutExpired:
                parent.kill()
                parent.wait(timeout=5)
        for pipe in (parent.stdout,parent.stderr):
            pipe.close()
        # Leave no fake helper behind even when an assertion exposes a regression.
        child_pid=tmp_path/"child-pid"
        if child_pid.exists():
            try:
                os.killpg(int(child_pid.read_text()),signal.SIGKILL)
            except ProcessLookupError:
                pass
