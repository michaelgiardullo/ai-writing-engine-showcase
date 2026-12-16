"""Read-only Codex usage monitoring; fail closed before frontier inference."""
import json
import math
import shutil
import time
from pathlib import Path

PRODUCTION_WEEKLY_RESERVE = 0.1

class BudgetPause(Exception):
    pass

class UsageRPCError(BudgetPause):
    """Retryable failure of the read-only usage transport."""

def parse_snapshot(result):
    if result.get("ordinaryUsageAllowed") is False:
        raise BudgetPause("Backend reports included usage unavailable")
    buckets=result.get("rateLimitsByLimitId") or {}
    data=buckets.get("codex") or result.get("rateLimits")
    if not isinstance(data,dict):
        raise BudgetPause("Codex usage data unavailable")
    if data.get("rateLimitReachedType"):
        raise BudgetPause("Backend reports a reached usage limit")
    windows={}
    for role in ("primary","secondary"):
        item=data.get(role)
        if item is None:
            continue
        used=item.get("usedPercent")
        duration=item.get("windowDurationMins")
        if type(used) not in (int,float) or not math.isfinite(used) or not 0<=used<=100:
            raise BudgetPause("Invalid usage percentage")
        if type(duration) is not int or duration<=0:
            raise BudgetPause("Unknown rate-limit window")
        windows[role]={"used":float(used),"duration":duration,"resets_at":item.get("resetsAt")}
    if not any(w["duration"]>=10080 for w in windows.values()):
        raise BudgetPause("Weekly allowance unavailable; no frontier calls permitted")
    return windows

def _read_limits_once():
    cli=shutil.which("codex")
    if not cli:
        raise BudgetPause("Codex CLI unavailable")
    from src.classification.rpc import AppServerRPC, RPCError
    try:
        with AppServerRPC(cli, "screenplay-budget") as rpc:
            return parse_snapshot(rpc.call("account/rateLimits/read", {}))
    except (OSError, RPCError) as exc:
        raise UsageRPCError("Codex usage transport interrupted: "+type(exc).__name__) from exc
    except (KeyError,TypeError,ValueError) as exc:
        raise BudgetPause("Cannot verify allowance: "+type(exc).__name__) from exc

def read_limits(read=_read_limits_once, sleep=time.sleep):
    # Only retry read-only transport errors. Never retry a confirmed limit,
    # invalid allowance or manual-reset pause as though it were a network error.
    # Allow longer service outages to recover while keeping inference blocked.
    # Twelve attempts, capped at two minutes between reads; no speculative usage.
    for attempt in range(12):
        try:
            return read()
        except UsageRPCError as exc:
            if attempt == 11:
                raise BudgetPause("Codex usage RPC failed after 12 attempts: "+str(exc)) from exc
            delay = min(120, 2 ** (attempt + 1))
            print("USAGE_RPC_RETRY", json.dumps({"attempt":attempt+1,"delay_seconds":delay,"reason":str(exc)}), flush=True)
            sleep(delay)

class Budget:
    def __init__(self, root, max_increase=3, max_calls=8, reserve=5, read=read_limits, weekly_reserve=None):
        self.root=Path(root)
        self.max_increase=max_increase
        self.max_calls=max_calls
        self.reserve=reserve
        self.weekly_reserve=weekly_reserve
        if weekly_reserve is not None and not 0 <= weekly_reserve < 100:
            raise ValueError('Invalid weekly reserve')
        self.read=read
        self.calls=0
        self.baseline=None
        self.last=None
        self.max_delta=0
        self.events=[]
    def save(self, status, reason=None):
        self.root.mkdir(parents=True,exist_ok=True)
        data={"status":status,"reason":reason,"baseline":self.baseline,"latest":self.last,
              "new_calls":self.calls,"max_calls":self.max_calls,
              "max_increase_percentage_points":self.max_increase,"reserve_percent":self.reserve,
              "weekly_reserve_percent":self.weekly_reserve if self.weekly_reserve is not None else self.reserve,
              "largest_observed_call_delta":self.max_delta,"events":self.events}
        p=self.root/"usage-guard.json"
        tmp=p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data,indent=2));tmp.replace(p)
        return data
    def pause(self, reason):
        self.save("paused",reason)
        raise BudgetPause(reason)
    def refresh(self):
        try: snapshot=self.read()
        except BudgetPause as exc: self.pause(str(exc))
        # Production is governed by the currently verified allowance, not the
        # allowance at the start of a run. A refill is not a reason to stop.
        # Keep bounded calibration behavior separate and preserve backend limits.
        if self.max_increase == 100 and self.weekly_reserve is not None:
            if not any(w["duration"] >= 10080 for w in snapshot.values()):
                self.pause("Weekly allowance unavailable; no frontier calls permitted")
            if self.last is not None:
                for k,w in snapshot.items():
                    old=self.last.get(k)
                    if old is None or old["duration"]!=w["duration"] or old["resets_at"]!=w["resets_at"] or w["used"]<old["used"]:
                        print("QUOTA_WINDOW_UPDATE",json.dumps({"window":k,"previous":old,"observed":w}),flush=True)
                    elif w["duration"]<10080:
                        self.max_delta=max(self.max_delta,w["used"]-old["used"])
            # Rebase on each valid snapshot, including role swaps and replenishment.
            # The actual remaining allowance is still checked before every call.
            self.baseline=snapshot
            self.last=snapshot
            self.events.append({"calls":self.calls,"windows":snapshot})
            return snapshot
        if self.baseline is None:
            self.baseline=snapshot
        if self.last is not None:
            for k,w in snapshot.items():
                old=self.last.get(k)
                if old and old["resets_at"]==w["resets_at"]:
                    self.max_delta=max(self.max_delta,w["used"]-old["used"])
        if set(snapshot) != set(self.baseline):
            self.pause("Quota window identity changed")
        for k,w in snapshot.items():
            start=self.baseline[k]
            if start["duration"]!=w["duration"]:
                self.pause("Quota window duration changed")
            if start["resets_at"]!=w["resets_at"]:
                self.pause("Quota window changed; start a fresh bounded run")
        self.last=snapshot
        self.events.append({"calls":self.calls,"windows":snapshot})
        return snapshot
    def before_call(self):
        if self.calls>=self.max_calls:
            self.pause("Calibration call budget reached")
        windows=self.refresh()
        # Guard ahead of reserve, allowing headroom for a single call and rounding.
        headroom=max(1,self.max_delta+1)
        for k,w in windows.items():
            increase=w["used"]-self.baseline[k]["used"]
            if w["duration"] >= 10080 and self.weekly_reserve is not None:
                # Explicit weekly near-exhaustion mode: use reported usage directly.
                # No speculative headroom; the backend may round or reject a call.
                if w["used"] >= 100-self.weekly_reserve:
                    self.pause("Weekly allowance reserve reached: "+k)
            elif w["used"]+headroom>=100-self.reserve:
                self.pause("Allowance reserve reached: "+k)
            if not (self.max_increase == 100 and self.weekly_reserve is not None) and (increase>=self.max_increase or increase+headroom>self.max_increase):
                self.pause("Bounded usage increase reached: "+k)
        self.calls+=1
        self.save("running")
        print("USAGE_GUARD",json.dumps({"new_calls":self.calls,"windows":windows}),flush=True)
    def after_call(self):
        # The result must be durably stored before this read. A failed telemetry
        # check prevents the next call, but never discards a completed answer.
        try:
            self.refresh()
            self.save("running")
        except BudgetPause:
            raise

def self_test():
    sample=lambda used:{"primary":{"used":float(used),"duration":300,"resets_at":1},
                         "secondary":{"used":float(used),"duration":10080,"resets_at":2}}
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,read=lambda:sample(68))
        b.before_call();assert b.calls==1
        b.read=lambda:sample(71)
        try:b.before_call()
        except BudgetPause:pass
        else:raise AssertionError("Usage cap not enforced")
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,read=lambda:sample(94))
        try:b.before_call()
        except BudgetPause:pass
        else:raise AssertionError("Reserve not enforced")
    try:parse_snapshot({"rateLimits":{"primary":{"usedPercent":20,"windowDurationMins":300}}})
    except BudgetPause:pass
    else:raise AssertionError("Missing weekly window accepted")
    # Weekly near-exhaustion mode must not weaken the short-term guard.
    def limits(short, weekly):
        return {"primary":{"used":float(short),"duration":300,"resets_at":1},
                "secondary":{"used":float(weekly),"duration":10080,"resets_at":2}}
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,read=lambda:limits(20,99.89))
        b.before_call()
        assert b.calls==1
        b.read=lambda:limits(20,99.9)
        try:b.before_call()
        except BudgetPause:pass
        else:raise AssertionError("Weekly 0.1 percent reserve not enforced")
        assert b.calls==1
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,read=lambda:limits(94,80))
        try:b.before_call()
        except BudgetPause:pass
        else:raise AssertionError("Short-term reserve weakened")
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,read=lambda:limits(80,81))
        b.before_call()
        def rolled():
            s=limits(0,81)
            s["primary"]["resets_at"]=3
            return s
        b.read=rolled
        b.before_call()
        assert b.calls==2 and b.baseline["primary"]["used"]==0
        assert b.baseline["secondary"]["used"]==81
        def weekly_changed():
            s=rolled()
            s["secondary"]["resets_at"]=4
            return s
        b.read=weekly_changed
        b.before_call()
        assert b.calls==3 and b.last["secondary"]["resets_at"]==4
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,read=lambda:limits(20,81))
        b.before_call()
        def calibration_rollover():
            s=limits(0,81)
            s["primary"]["resets_at"]=3
            return s
        b.read=calibration_rollover
        try:b.before_call()
        except BudgetPause:pass
        else:raise AssertionError("Bounded calibration rollover accepted")
    # Reproduce the production one-window response, not only the two-window fixture.
    future = int(time.time()) + 3600
    def weekly(used, reset):
        return {"primary":{"used":float(used),"duration":10080,"resets_at":reset}}
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,read=lambda:weekly(91,future))
        b.before_call()
        b.read=lambda:weekly(91,future+60)
        b.after_call()
        b.read=lambda:weekly(92,future+120)
        b.before_call()
        assert b.calls==2 and b.baseline["primary"]["used"]==92
        assert b.baseline["primary"]["resets_at"]==future+120
        b.read=lambda:weekly(99.9,future+180)
        try:b.before_call()
        except BudgetPause as exc:assert "Weekly allowance reserve reached" in str(exc)
        else:raise AssertionError("Timestamp correction bypassed weekly cutoff")
        assert b.calls==2
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,read=lambda:weekly(91,future))
        b.before_call()
        b.read=lambda:weekly(0,future+604800)
        b.before_call()
        assert b.calls==2 and b.last["primary"]["used"]==0
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,read=lambda:weekly(91,future))
        b.before_call()
        b.read=lambda:weekly(91,None)
        b.before_call()
        assert b.calls==2 and b.last["primary"]["resets_at"] is None
    # Transport failures must not consume frontier allowance or bypass validation.
    calls=[]
    waits=[]
    def flaky_rpc():
        calls.append(1)
        if len(calls)<3:
            raise UsageRPCError("temporary")
        return weekly(91,future)
    assert read_limits(read=flaky_rpc,sleep=waits.append)==weekly(91,future)
    assert len(calls)==3 and waits==[2,4]
    calls.clear()
    waits.clear()
    def unavailable_rpc():
        calls.append(1)
        raise UsageRPCError("temporary")
    try:read_limits(read=unavailable_rpc,sleep=waits.append)
    except BudgetPause as exc:assert "after 12 attempts" in str(exc)
    else:raise AssertionError("Unverified allowance accepted")
    assert len(calls)==12 and waits==[2,4,8,16,32,64,120,120,120,120,120]
    calls.clear()
    waits.clear()
    def limit_reached():
        calls.append(1)
        raise BudgetPause("Backend reports a reached usage limit")
    try:read_limits(read=limit_reached,sleep=waits.append)
    except BudgetPause:pass
    else:raise AssertionError("Reached limit ignored")
    assert len(calls)==1 and not waits
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,
                 read=lambda:read_limits(read=unavailable_rpc,sleep=lambda _:None))
        try:b.before_call()
        except BudgetPause:pass
        else:raise AssertionError("Frontier call permitted without verified budget")
        assert b.calls==0
    calls.clear()
    waits.clear()
    def extended_outage():
        calls.append(1)
        if len(calls)<10:
            raise UsageRPCError("temporary extended outage")
        return weekly(91,future)
    assert read_limits(read=extended_outage,sleep=waits.append)==weekly(91,future)
    assert len(calls)==10 and waits==[2,4,8,16,32,64,120,120,120]
    # Exact recurring incident: allowance goes from 96% to 100%, then declines.
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,read=lambda:weekly(4,future))
        b.before_call()
        b.read=lambda:weekly(0,future+33672)
        b.after_call()
        b.before_call()
        b.read=lambda:weekly(6,future+33672)
        b.before_call()
        b.read=lambda:weekly(0,future+53973)
        b.before_call()
        assert b.calls==4
        b.read=lambda:weekly(99.89,future+53973)
        b.before_call()
        b.read=lambda:weekly(99.9,future+53973)
        try:b.before_call()
        except BudgetPause as exc:assert "Weekly allowance reserve reached" in str(exc)
        else:raise AssertionError("Weekly cutoff bypassed after replenishment")
        assert b.calls==5
    # A provider role change is not exhaustion; an absent weekly reading is.
    with tempfile.TemporaryDirectory() as tmp:
        b=Budget(tmp,max_increase=100,weekly_reserve=PRODUCTION_WEEKLY_RESERVE,read=lambda:weekly(4,future))
        b.before_call()
        b.read=lambda:limits(20,5)
        b.before_call()
        assert b.calls==2
        b.read=lambda:{"primary":{"used":20.0,"duration":300,"resets_at":1}}
        try:b.before_call()
        except BudgetPause as exc:assert "Weekly allowance unavailable" in str(exc)
        else:raise AssertionError("Missing weekly allowance accepted")
        assert b.calls==2
    print("BUDGET_TESTS passed=17",flush=True)
