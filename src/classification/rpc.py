"""Small bounded, synchronous transport for read-only Codex app-server RPC.

The application runs on macOS/Linux. Selector-based reads avoid a background
reader thread and notification queue surviving each model/allowance check.
"""
import json
import os
import selectors
import signal
import subprocess
import time


class RPCError(RuntimeError):
    pass


class AppServerRPC:
    def __init__(self, cli, client_name, *, timeout=30, max_message_bytes=1024*1024):
        self.cli=cli
        self.client_name=client_name
        self.timeout=timeout
        self.max_message_bytes=max_message_bytes
        self.proc=None
        self.selector=None
        self.buffer=bytearray()
        self.next_id=1

    def __enter__(self):
        try:
            self.proc=subprocess.Popen([self.cli,"app-server"],stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True)
            os.set_blocking(self.proc.stdout.fileno(),False)
            self.selector=selectors.DefaultSelector()
            self.selector.register(self.proc.stdout,selectors.EVENT_READ)
            self.call("initialize",{"clientInfo":{"name":self.client_name,"version":"1.0.0"},
                "capabilities":{"experimentalApi":True}})
            self.notify("initialized")
            return self
        except BaseException:
            self.close()
            raise

    def _send(self, message):
        self.proc.stdin.write((json.dumps(message,separators=(",",":"))+"\n").encode())
        self.proc.stdin.flush()

    def notify(self, method):
        self._send({"method":method})

    def call(self, method, params):
        request_id=self.next_id
        self.next_id+=1
        self._send({"id":request_id,"method":method,"params":params})
        deadline=time.monotonic()+self.timeout
        ignored=0
        while True:
            while b"\n" in self.buffer:
                line,_,rest=self.buffer.partition(b"\n")
                self.buffer=bytearray(rest)
                if len(line)>self.max_message_bytes:
                    raise RPCError("Codex RPC response exceeded the byte limit")
                try:
                    reply=json.loads(line)
                except (ValueError,UnicodeError):
                    reply=None
                if isinstance(reply,dict) and reply.get("id")==request_id:
                    if "error" in reply:
                        error=reply["error"]
                        code=error.get("code","unknown") if isinstance(error,dict) else "unknown"
                        raise RPCError("Codex RPC request rejected (code "+str(code)+")")
                    if "result" not in reply:
                        raise RPCError("Codex RPC result unavailable")
                    return reply["result"]
                ignored+=1
                if ignored>1024:
                    raise RPCError("Codex RPC notification limit reached")
            if len(self.buffer)>self.max_message_bytes:
                raise RPCError("Codex RPC response exceeded the byte limit")
            remaining=deadline-time.monotonic()
            if remaining<=0 or not self.selector.select(remaining):
                raise RPCError("Codex RPC timed out")
            chunk=os.read(self.proc.stdout.fileno(),min(65536,self.max_message_bytes+1))
            if not chunk:
                raise RPCError("Codex RPC transport closed before its reply")
            self.buffer.extend(chunk)

    def close(self):
        if self.selector is not None:
            self.selector.close()
            self.selector=None
        proc=self.proc
        if proc is not None:
            # The session belongs to this short-lived read-only RPC, never a
            # user's existing Codex/model server. Reap it on every exit path.
            try:
                os.killpg(proc.pid,signal.SIGTERM)
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid,signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)
            except ProcessLookupError:
                proc.wait(timeout=5)
            finally:
                # A helper can outlive the session leader or ignore TERM.
                # Finish cleanup of this owned group before closing its pipes.
                try:
                    os.killpg(proc.pid,signal.SIGKILL)
                except ProcessLookupError:
                    pass
                for pipe in (proc.stdin,proc.stdout,proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
                self.proc=None
        self.buffer.clear()

    def __exit__(self, *_):
        self.close()
