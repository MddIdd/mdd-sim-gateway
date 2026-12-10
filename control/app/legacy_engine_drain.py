"""Run inside a pre-supervisor engine during a controlled replacement.

Its shell PID 1 exits when Asterisk exits. Keep Asterisk alive, unload its IMS
registration module, and verify the namespace before allowing Docker to stop it.
"""
from collections import namedtuple
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


Process = namedtuple("Process", "parent argv state started")


def processes():
    result = {}
    for path in Path("/proc").glob("[0-9]*"):
        try:
            argv = (path / "cmdline").read_bytes().split(b"\0")
            # comm is parenthesized and may contain spaces.
            fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
            if fields[0] != "Z" and argv[0]:
                result[int(path.name)] = Process(int(fields[1]), argv, fields[0], fields[19])
        except (FileNotFoundError, ProcessLookupError):
            continue
    return result


def run(*cmd, timeout=4):
    return subprocess.run(cmd, check=True, capture_output=True, timeout=timeout).stdout


def xfrm_clear():
    return (not run("ip", "xfrm", "state", "list", "nokeys").strip()
            and not run("ip", "xfrm", "policy", "list").strip())


def send(pid, original, sig):
    current = processes().get(pid)
    if not current or current.started != original.started:
        return
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def suspend(candidates, suspended):
    for pid, proc in candidates.items():
        send(pid, proc, signal.SIGSTOP)
        suspended[pid] = proc
    deadline = time.monotonic() + 2
    while candidates:
        current = processes()
        candidates = {pid: proc for pid, proc in candidates.items()
                      if pid in current and proc.started == current[pid].started
                      and current[pid].state not in ("T", "t")}
        if time.monotonic() >= deadline and candidates:
            raise RuntimeError("legacy supervisor did not pause")
        if candidates:
            time.sleep(0.05)


def drain():
    table = processes()
    if b"/entrypoint.sh" not in table[1].argv:
        raise RuntimeError("unrecognized legacy engine")
    ast = [pid for pid, proc in table.items()
           if proc.parent == 1 and os.path.basename(proc.argv[0]) == b"asterisk"]
    if len(ast) != 1:
        raise RuntimeError("Legacy Asterisk is not ready. Wait for PIN, tunnel and P-CSCF startup, "
                           "verify 'asterisk -rx \"core show uptime\"' in the engine, then retry.")
    ast_started = table[ast[0]].started
    shells = {pid: proc for pid, proc in table.items() if proc.parent == 1
              and b"/entrypoint.sh" in proc.argv and proc.argv[0] == table[1].argv[0]}
    suspended = {}
    try:
        suspend(shells, suspended)
        # Stop new IKE/P-CSCF work while leaving its TUN and Asterisk alive.
        table = processes()
        ike = {pid: proc for pid, proc in table.items()
               if b"/usr/local/bin/swu_ike.py" in proc.argv[:4]}
        parents = {pid: proc for pid, proc in ike.items() if proc.parent not in ike}
        suspend(parents, suspended)
        # An already dispatched P-CSCF CLI operation must finish before module unload.
        if any(os.path.basename(proc.argv[0]) == b"asterisk" and b"-rx" in proc.argv
               for proc in processes().values()):
            raise RuntimeError("legacy Asterisk CLI operation is still running")
        module = "res_pjsip_outbound_registration.so"
        if module.encode() in run("asterisk", "-rx", "module show like " + module):
            run("asterisk", "-rx", "module unload " + module, timeout=40)
        listing = run("asterisk", "-rx", "module show like " + module)
        if b"0 modules loaded" not in [line.strip().lower() for line in listing.splitlines()]:
            raise RuntimeError("legacy IMS registration module still active")
        if not xfrm_clear() and sys.argv[1:] == ["private"]:
            for kind in ("policy", "state"):
                run("ip", "xfrm", kind, "flush")
        if not xfrm_clear():
            raise RuntimeError("legacy IMS registration or XFRM still active")
        # With no registration module or supervisor there can be no new attach.
        for pid, proc in suspended.items():
            send(pid, proc, signal.SIGTERM)
        for pid, proc in suspended.items():
            send(pid, proc, signal.SIGCONT)
        suspended.clear()
        for pid in ike.keys() - parents.keys():
            send(pid, ike[pid], signal.SIGTERM)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            current = processes()
            interfaces = os.listdir("/sys/class/net")
            if "lo" not in interfaces:
                raise RuntimeError("legacy loopback interface unavailable")
            if (not any(pid in current and current[pid].started == proc.started
                        for pid, proc in {**shells, **ike}.items())
                    and os.environ.get("SWU_IFACE", "ipsec0") not in interfaces):
                if (ast[0] not in current or current[ast[0]].started != ast_started
                        or not xfrm_clear()):
                    raise RuntimeError("legacy namespace changed during shutdown")
                return
            time.sleep(0.15)
        raise RuntimeError("legacy tunnel is still in use")
    finally:
        for pid, proc in suspended.items():
            send(pid, proc, signal.SIGCONT)


if __name__ == "__main__":
    try:
        # A host timing out or disconnecting does not cancel an already running Docker exec.
        with open("/run/mdd-legacy-drain.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("A legacy drain is still running; retry when it finishes.")
            drain()
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        sys.exit(str(error) if isinstance(error, RuntimeError) else type(error).__name__)
