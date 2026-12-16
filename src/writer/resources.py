"""Read-only memory diagnostics. Never load a model or declare a scene will fit."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import resource
import subprocess
import threading
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import urlopen


class MemoryPressurePause(RuntimeError):
    """The OS is already reporting critical memory pressure before a local call."""


def _command(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=3, check=False)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _integer(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _proc_memory(path):
    try:
        with Path(path).open() as source:
            return {match[1]: int(match[2]) * 1024 for line in source
                    if (match := re.fullmatch(r"([A-Za-z_()]+):\s+(\d+)\s+kB\s*", line))}
    except OSError:
        return {}


def _mac_pressure():
    # This sysctl returns dispatch NOTE_MEMORYSTATUS_PRESSURE_* values (1/2/4),
    # not the kernel's internal 0/1/2/3 pressure enum. Unknown is never 'normal'.
    # Source: apple-oss-distributions/xnu, bsd/kern/kern_memorystatus_notify.c,
    # sysctl_memorystatus_vm_pressure_level and its dispatch-level conversion.
    raw = _integer(_command(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]))
    return {1: "normal", 2: "warning", 4: "critical"}.get(raw, "unknown"), raw


def require_local_headroom(host):
    """A narrow guard, not a RAM forecast; a remote server needs its own monitoring."""
    if urlparse(host).hostname in {"localhost", "127.0.0.1", "::1"} and platform.system() == "Darwin":
        pressure, _ = _mac_pressure()
        if pressure == "critical":
            raise MemoryPressurePause(
                "Local generation paused: macOS reports critical memory pressure. "
                "Free memory before resuming; saved drafts and reviews are retained.")


def host_snapshot():
    system = platform.system()
    result = {"platform": system, "total_ram_bytes": None, "available_ram_bytes": None,
              "worker_rss_bytes": None, "worker_peak_rss_bytes": None, "swap_used_bytes": None,
              "memory_pressure": "unknown", "memory_pressure_raw": None,
              "python_threads": threading.active_count(), "open_file_descriptors": None}
    if system == "Darwin":
        result["total_ram_bytes"] = _integer(_command(["sysctl", "-n", "hw.memsize"]))
        result["memory_pressure"], result["memory_pressure_raw"] = _mac_pressure()
        rss = _integer(_command(["ps", "-o", "rss=", "-p", str(os.getpid())]))
        result["worker_rss_bytes"] = None if rss is None else rss * 1024
        swap = _command(["sysctl", "-n", "vm.swapusage"]) or ""
        match = re.search(r"used\s*=\s*([\d.]+)([KMG])", swap)
        if match:
            result["swap_used_bytes"] = int(float(match[1]) * 1024 ** ("KMG".index(match[2]) + 1))
        # Darwin has no MemAvailable-equivalent scalar here; do not call free
        # pages available RAM or conflate the pressure level with a byte count.
    elif system == "Linux":
        memory = _proc_memory("/proc/meminfo")
        result["total_ram_bytes"] = memory.get("MemTotal")
        result["available_ram_bytes"] = memory.get("MemAvailable")
        result["worker_rss_bytes"] = _proc_memory("/proc/self/status").get("VmRSS")
        if "SwapTotal" in memory and "SwapFree" in memory:
            result["swap_used_bytes"] = memory["SwapTotal"] - memory["SwapFree"]
    try:
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        result["worker_peak_rss_bytes"] = int(peak * (1 if system == "Darwin" else 1024))
    except (OSError, ValueError):
        pass
    try:
        result["open_file_descriptors"] = len(os.listdir("/dev/fd" if system == "Darwin" else "/proc/self/fd"))
    except OSError:
        pass
    return result


def model_snapshot(host="http://127.0.0.1:11434"):
    """Only GET /api/ps: inspecting resident models must never start inference."""
    result = {"available": False, "models": [], "error": None}
    try:
        with urlopen(host.rstrip("/") + "/api/ps", timeout=3) as response:
            raw = response.read(262145)
        if len(raw) > 262144:
            raise ValueError("Oversized model inventory")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            raise ValueError("Invalid model inventory")
        result["available"] = True
        for model in data["models"][:32]:
            if not isinstance(model, dict):
                continue
            result["models"].append({
                "name": str(model.get("name") or model.get("model") or "")[:200],
                "size_bytes": _integer(model.get("size")),
                "size_vram_bytes": _integer(model.get("size_vram")),
                "context_length": _integer(model.get("context_length")),
            })
    except HTTPError as error:
        error.close()
        result["error"] = "HTTP " + str(error.code)
    except (OSError, ValueError, TypeError) as error:
        result["error"] = type(error).__name__
    return result


def snapshot(host="http://127.0.0.1:11434"):
    return {"captured_at": datetime.now(timezone.utc).isoformat(), "host": host_snapshot(),
            "local_model_server": model_snapshot(host),
            "interpretation": "Point-in-time measurements, not a guarantee that a model or context will fit. "
                              "Resident model/cache allocations belong to the model server, not this worker."}


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))
