"""Real short-lived fake processes check resource cleanup without Codex inference."""
import os
from pathlib import Path
import sys
import subprocess
import threading
import time

import pytest

from src.classification.rpc import AppServerRPC, RPCError


def fake_cli(tmp_path, mode="normal"):
    script=tmp_path/("fake-codex-"+mode)
    script.write_text("#!"+sys.executable+"\n"+f"mode={mode!r}\n"+'''
import json,os,sys,time,subprocess
for line in sys.stdin:
    request=json.loads(line)
    if "id" not in request:
        continue
    method=request["method"]
    if method=="initialize":
        if mode=="init_error":
            print(json.dumps({"id":request["id"],"error":{"code":-32600}}),flush=True)
            continue
        result={}
    elif mode=="timeout":
        time.sleep(30)
    elif mode=="oversized":
        print(json.dumps({"id":request["id"],"result":"x"*100000}),flush=True)
        continue
    elif mode=="flood":
        for _ in range(2000):
            print('{"method":"notification"}',flush=True)
        continue
    elif mode=="child":
        child=subprocess.Popen([sys.executable,"-c",
            "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('ready',flush=True); time.sleep(30)"],
            stdout=subprocess.PIPE,text=True)
        child.stdout.readline()
        result={"pid":os.getpid(),"child_pid":child.pid}
    elif method=="model/list":
        result={"data":[{"model":"test-model","supportedReasoningEfforts":[{"reasoningEffort":"low"}]}],"nextCursor":None}
    elif method=="account/rateLimits/read":
        result={"rateLimits":{"secondary":{"usedPercent":1,"windowDurationMins":10080,"resetsAt":2}}}
    else:
        result={"pid":os.getpid()}
    print(json.dumps({"id":request["id"],"result":result}),flush=True)
''')
    script.chmod(0o755)
    return str(script)


def descriptors():
    folder="/dev/fd" if sys.platform=="darwin" else "/proc/self/fd"
    return len(os.listdir(folder))


@pytest.mark.skipif(os.name!="posix",reason="The Mac/Linux RPC transport uses selectors on pipes")
def test_repeated_rpc_reaps_children_and_closes_pipes(tmp_path):
    cli=fake_cli(tmp_path)
    threads=threading.active_count()
    fds=descriptors()
    for _ in range(25):
        with AppServerRPC(cli,"cleanup-test",timeout=2) as rpc:
            proc=rpc.proc
            assert rpc.call("inspect",{})["pid"]==proc.pid
        assert proc.poll() is not None
        assert proc.stdin.closed and proc.stdout.closed
        assert rpc.selector is None and not rpc.buffer
    assert threading.active_count()==threads
    assert descriptors()<=fds


@pytest.mark.parametrize("mode,match",[("timeout","timed out"),("oversized","byte limit"),("flood","notification limit")])
def test_rpc_failure_paths_reap_and_close(tmp_path,mode,match):
    cli=fake_cli(tmp_path,mode)
    rpc=AppServerRPC(cli,"cleanup-test",timeout=5,max_message_bytes=4096)
    # The failure under test starts after initialization. Cold interpreter startup
    # on the Mac runner must not consume the deliberately short request timeout.
    with rpc:
        proc=rpc.proc
        assert proc is not None, "RPC initialization did not retain its child process"
        if mode=="timeout":
            rpc.timeout=0.2
        with pytest.raises(RPCError,match=match):
            rpc.call("inspect",{})
    assert proc.poll() is not None
    assert proc.stdin.closed and proc.stdout.closed
    assert rpc.selector is None and not rpc.buffer


def test_rpc_initialization_failure_reaps_spawned_process(tmp_path,monkeypatch):
    import src.classification.rpc as module
    real_popen=subprocess.Popen
    spawned=[]
    def capture(*args,**kwargs):
        proc=real_popen(*args,**kwargs)
        spawned.append(proc)
        return proc
    monkeypatch.setattr(module.subprocess,"Popen",capture)
    rpc=AppServerRPC(fake_cli(tmp_path,"init_error"),"cleanup-test",timeout=5)
    with pytest.raises(RPCError,match="request rejected"):
        with rpc:
            pytest.fail("A rejected initialization unexpectedly entered the RPC session")
    assert len(spawned)==1, "Initialization did not start the expected test process"
    proc=spawned[0]
    assert proc.poll() is not None
    assert proc.stdin.closed and proc.stdout.closed
    assert rpc.proc is None and rpc.selector is None and not rpc.buffer


def test_model_and_budget_lookups_use_bounded_rpc(tmp_path,monkeypatch):
    from src.classification.models import discover_models
    from src.classification.budget import _read_limits_once
    cli=fake_cli(tmp_path)
    monkeypatch.setattr("shutil.which",lambda _:cli)
    assert discover_models()==[{"model":"test-model","efforts":["low"],"default":False}]
    assert _read_limits_once()["secondary"]["used"]==1


def test_rpc_cleanup_kills_helper_that_ignores_terminate(tmp_path):
    with AppServerRPC(fake_cli(tmp_path,"child"),"cleanup-test",timeout=2) as rpc:
        child_pid=rpc.call("inspect",{})["child_pid"]
    deadline=time.monotonic()+2
    while True:
        status=subprocess.run(["ps","-o","stat=","-p",str(child_pid)],
            capture_output=True,text=True,check=False).stdout.strip()
        # An orphan zombie has already exited and is awaiting the OS reaper;
        # this caller cannot waitpid another process's child.
        if not status or status.startswith("Z"):
            break
        if time.monotonic()>deadline:
            pytest.fail("The RPC helper survived process-group cleanup")
        time.sleep(0.01)
