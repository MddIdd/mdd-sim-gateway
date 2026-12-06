"""Exercise line shutdown without a SIM, a carrier or a privileged host namespace."""
import ast
import multiprocessing
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

from control.app import engine, engine_retirement, status
from engine import supervise

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "engine" / "swu_ike.py"
TREE = ast.parse(SOURCE.read_text())
METHODS = {node.name: node for node in ast.walk(TREE) if isinstance(node, ast.FunctionDef)}


def compile_methods(names, env):
    module = ast.Module(body=[METHODS[name] for name in names], type_ignores=[])
    exec(compile(module, str(SOURCE), "exec"), env)


def worker(pipe):
    pipe.recv()


def stalled_worker(started):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    started.set()
    while True:
        signal.pause()


class TunnelShutdownTests(unittest.TestCase):
    def test_stop_pipe_interrupts_an_ike_request_waiting_for_a_reply(self):
        env = dict(ESP_PROTOCOL=1, select=select, time=time, socket=socket)
        compile_methods(["_send_request_await_response"], env)
        reader, writer = os.pipe()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as endpoint:
                tunnel = types.SimpleNamespace(userplane_mode=1, socket=endpoint, stop_fd=reader,
                                               _retrans_timeouts=[10], timeout=3,
                                               send_data=lambda _: os.write(writer, b"x"))
                with self.assertRaises(SystemExit):
                    env["_send_request_await_response"](tunnel, b"")
                self.assertEqual(endpoint.gettimeout(), 3)
        finally:
            os.close(reader)
            os.close(writer)

    def test_unresponsive_esp_child_is_reaped_and_cleanup_can_repeat(self):
        ctx = multiprocessing.get_context("spawn")
        started = ctx.Event()
        child = ctx.Process(target=stalled_worker, args=(started,), daemon=True)
        sender, receiver = ctx.Pipe()
        child.start()
        try:
            self.assertTrue(started.wait(5))
            tunnel = types.SimpleNamespace(esp_workers=[(child, sender)], tunnel=None)
            env = dict(os=os, INTER_PROCESS_DELETE_SA=1)
            compile_methods(["close_dataplane"], env)
            env["close_dataplane"](tunnel)
            env["close_dataplane"](tunnel)
            self.assertEqual(tunnel.esp_workers, [])
            self.assertNotIn(child, multiprocessing.active_children())
        finally:
            receiver.close()
            if child in multiprocessing.active_children():
                child.kill()
                child.join(2)

    def test_remote_delete_failure_still_reaps_workers_and_publishes_one_reason(self):
        down, events = [], []
        env = dict(os=os, IKE=1, INTER_PROCESS_DELETE_SA=1, swu_log=lambda text: None,
                   swu_notify=events.append, swu_write_status=lambda state, **kw: down.append((state, kw)),
                   _signal=Mock(), stopping=False)
        compile_methods(["_rekey_teardown", "close_dataplane", "state_delete"], env)
        tunnel = types.SimpleNamespace(message_id_request=0, esp_workers=[], tunnel=os.open(os.devnull, os.O_RDONLY),
                                       delete_routes=Mock(), reject_backoff_seconds=None,
                                       create_INFORMATIONAL_delete=Mock(return_value=b""),
                                       send_data=Mock(side_effect=OSError("simulated unavailable peer")))
        for name in ("state_delete", "_rekey_teardown", "close_dataplane"):
            setattr(tunnel, name, types.MethodType(env[name], tunnel))
        tunnel.start_ike = lambda: tunnel._rekey_teardown("rekey_timeout")
        env["a"] = tunnel
        tunnel.stop_fd, env["stop_writer"] = os.pipe()
        ctx = multiprocessing.get_context("spawn")
        workers = []
        try:
            for _ in range(2):
                sender, receiver = ctx.Pipe()
                process = ctx.Process(target=worker, args=(receiver,), daemon=True)
                process.start()
                receiver.close()
                workers.append(process)
                tunnel.esp_workers.append((process, sender))
            block = next(n for n in ast.walk(METHODS["main"]) if isinstance(n, ast.Try)
                         and n.finalbody and any("a.start_ike()" in ast.unparse(stmt) for stmt in n.body))
            with self.assertRaises(SystemExit):
                exec(compile(ast.Module(body=[block], type_ignores=[]), str(SOURCE), "exec"), env)
            self.assertEqual(events, ["tunnel_down"])
            self.assertEqual(down, [("CONNECTING", {}),
                                    ("DOWN", {"reason_code": "rekey_timeout", "reason_policy": "transient"})])
            self.assertEqual(tunnel.esp_workers, [])
            tunnel.delete_routes.assert_called_once()
            self.assertTrue(all(p not in multiprocessing.active_children() for p in workers))
        finally:
            for p in multiprocessing.active_children():
                if p in workers:
                    p.terminate()
                    p.join(2)

    def test_actual_retransmission_lines_and_liveness_reason(self):
        lines = ("proactive rekey unanswered in 10s; retransmission 2/3\n"
                 "proactive rekey unanswered in 10s; RETRANSMISSION 3/3\n"
                 "no response after 3 transmissions -> supervised re-establish")
        self.assertEqual(engine.ike_retry_count(lines), 2)
        with patch.object(status.engine, "read_run_json", return_value={"reason_code": "liveness_timeout"}), \
                patch.object(status.engine, "usim_status", return_value={}), \
                patch.object(status.engine, "charon_log", return_value=""):
            self.assertEqual(status.classify_ike("1")[0], "tunnel_network")


class RetirementTests(unittest.TestCase):
    def container(self, state="running"):
        c = Mock()
        c.status = state
        c.attrs = {"Config": {"Entrypoint": ["python3", "/usr/local/bin/supervise.py"]},
                   "HostConfig": {"NetworkMode": "bridge"}, "State": {"StartedAt": "first"}}
        c.exec_run.return_value = types.SimpleNamespace(exit_code=0, output=b"")
        c.stop.side_effect = lambda timeout: setattr(c, "status", "exited")
        return c

    def test_success_requires_prepare_and_explicit_stop(self):
        c = self.container()
        engine_retirement.retire(c)
        c.exec_run.assert_called_once_with(["python3", "/usr/local/bin/supervise.py", "prepare"])
        c.stop.assert_called_once_with(timeout=-1)
        c.remove.assert_called_once_with()

    def test_failed_or_restarted_engine_is_preserved(self):
        for failure in ("pending", "unknown", "restarted", "shared"):
            with self.subTest(failure=failure):
                c = self.container()
                if failure == "pending":
                    c.exec_run.return_value.exit_code = 1
                elif failure == "unknown":
                    c.exec_run.return_value.exit_code = None
                elif failure == "shared":
                    c.attrs["HostConfig"]["NetworkMode"] = "host"
                else:
                    def restart(*_):
                        c.attrs["State"]["StartedAt"] = "second"
                        return types.SimpleNamespace(exit_code=0, output=b"")
                    c.exec_run.side_effect = restart
                with self.assertRaises(engine_retirement.RetirementError):
                    engine_retirement.retire(c)
                c.stop.assert_not_called()
                c.remove.assert_not_called()

    def test_never_started_engine_needs_no_exec(self):
        c = self.container("created")
        engine_retirement.retire(c)
        c.exec_run.assert_not_called()
        c.remove.assert_called_once_with()

    def test_busy_line_does_not_lock_another_line(self):
        with tempfile.TemporaryDirectory() as data, engine_retirement.line_lock(data, "1"):
            with self.assertRaises(engine_retirement.RetirementError), engine_retirement.line_lock(data, "1"):
                self.fail("second writer acquired the same line")
            with engine_retirement.line_lock(data, "2"):
                pass

    def test_residual_policy_requires_private_namespace_and_recheck(self):
        present = subprocess.CompletedProcess([], 0, stdout=b"existing policy")
        empty = subprocess.CompletedProcess([], 0, stdout=b"")
        with patch.object(supervise.subprocess, "run", return_value=present) as run:
            with self.assertRaisesRegex(RuntimeError, "remaining XFRM policy"):
                supervise.release_ims(False)
            self.assertEqual(run.call_count, 1)
        with patch.object(supervise.subprocess, "run", side_effect=[present, empty, empty, empty]) as run:
            supervise.release_ims(True)
            self.assertEqual(run.call_args_list[1].args[0], ["ip", "xfrm", "policy", "flush"])
