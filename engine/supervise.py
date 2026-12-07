#!/usr/bin/env python3
"""Keep the engine's network namespace alive until the line has finished shutting down."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

SOCKET = "/run/mdd-engine-stop.sock"
DRAINING = Path("/run/mdd-engine-draining")


def release_ims(private_namespace):
    # Authorization to clear remaining IMS transforms comes from the manager's
    # Docker namespace ownership check. A directly signalled PID 1 only inspects.
    for kind in ("policy", "state"):
        query = ["ip", "xfrm", kind, "list"] + (["nokeys"] if kind == "state" else [])
        result = subprocess.run(query, capture_output=True, timeout=3, check=True)
        if result.stdout.strip() and private_namespace:
            subprocess.run(["ip", "xfrm", kind, "flush"], capture_output=True, timeout=3, check=True)
            result = subprocess.run(query, capture_output=True, timeout=3, check=True)
        if result.stdout.strip():
            raise RuntimeError("remaining XFRM " + kind)


def prepare(private_namespace):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(65)
        client.connect(SOCKET)
        client.sendall(b"private\n" if private_namespace else b"prepare\n")
        with client.makefile("rb") as reply:
            result = reply.readline(160)
    if result != b"ready\n":
        raise RuntimeError(result.decode(errors="replace").strip() or "shutdown incomplete")


def reap_children(child):
    # PID 1 also adopts short-lived grandchildren during ordinary operation.
    while True:
        try:
            dead = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return
        if dead is None:
            return
        if dead.si_pid == child.pid:
            child.poll()
        else:
            os.waitpid(dead.si_pid, 0)


def stop_asterisk(group):
    # TERM can arrive between spawning Asterisk and installing the shell's trap.
    # In that window the shell can exit first, leaving a live IMS socket owner.
    deadline = time.monotonic() + 6
    signalled = set()
    while True:
        found = False
        for entry in Path("/proc").glob("[0-9]*/stat"):
            try:
                pid = int(entry.parent.name)
                name, fields = entry.read_text().rsplit(")", 1)
                state, _, pgid = fields.split()[:3]
                if name.split("(", 1)[1] != "asterisk" or int(pgid) != group or state == "Z":
                    continue
                found = True
                if pid not in signalled:
                    os.kill(pid, signal.SIGTERM)
                    signalled.add(pid)
            except (FileNotFoundError, ProcessLookupError):
                continue
        if not found:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Asterisk is still running")
        time.sleep(0.1)


def supervise():
    stop_requested = False

    def request_stop(signum, frame):
        nonlocal stop_requested
        stop_requested = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)
    Path(SOCKET).unlink(missing_ok=True)
    DRAINING.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(SOCKET)
        os.chmod(SOCKET, 0o600)
        server.listen(4)
        server.settimeout(0.25)
        child = subprocess.Popen(["/entrypoint.sh"], start_new_session=True)
        signal.signal(signal.SIGHUP, lambda *_: child.send_signal(signal.SIGHUP))
        result = None
        ready = False
        requested_prepare = False
        private_namespace = False
        next_attempt = 0.0
        while True:
            client = None
            try:
                client, _ = server.accept()
            except TimeoutError:
                pass
            if client:
                try:
                    client.settimeout(1)
                    with client.makefile("rb") as request:
                        command = request.readline(16)
                        valid = command in (b"prepare\n", b"private\n")
                except OSError:
                    valid = False
                if not valid:
                    client.close()
                    continue
                requested_prepare = True
                private_namespace = command == b"private\n"
            reap_children(child)
            natural_exit = child.poll() is not None
            if client is None and not stop_requested and not natural_exit:
                continue
            if not ready and (client is not None or time.monotonic() >= next_attempt):
                DRAINING.touch(mode=0o600)
                try:
                    if child.poll() is None:
                        # The shell forwards TERM to Asterisk and waits for its registration
                        # destructor; the PID 1 supervisor remains alive throughout.
                        child.terminate()
                        child.wait(timeout=18)
                    stop_asterisk(child.pid)
                    release_ims(private_namespace)
                    try:
                        os.killpg(child.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    deadline = time.monotonic() + 10
                    while True:
                        # Reap orphaned grandchildren. All members of the engine process
                        # group must exit before it is safe to release their shared TUN.
                        reap_children(child)
                        try:
                            os.killpg(child.pid, 0)
                        except ProcessLookupError:
                            break
                        if time.monotonic() >= deadline:
                            raise RuntimeError("engine children still running")
                        time.sleep(0.1)
                    release_ims(False)
                    interfaces = os.listdir("/sys/class/net")
                    if "lo" not in interfaces:
                        raise RuntimeError("loopback interface unavailable")
                    if os.environ.get("SWU_IFACE", "ipsec0") in interfaces:
                        raise RuntimeError("tunnel interface still present")
                    ready = True
                    result = "ready"
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    result = str(error) if isinstance(error, RuntimeError) else type(error).__name__
                    print("engine shutdown pending:", result, flush=True)
                    next_attempt = time.monotonic() + 5
            if client:
                try:
                    client.sendall((result + "\n").encode())
                except OSError:
                    pass
                finally:
                    client.close()
            # An explicitly prepared container waits for Docker's stop so unless-stopped
            # does not restart it. On an unrequested shell exit preserve its restart policy.
            if ready and (stop_requested or not requested_prepare):
                return child.returncode if child.returncode >= 0 else 128 - child.returncode


if __name__ == "__main__":
    if sys.argv[1:2] == ["prepare"]:
        try:
            prepare(sys.argv[2:] == ["private"])
        except (OSError, RuntimeError) as exc:
            sys.exit(str(exc))
    else:
        sys.exit(supervise())
