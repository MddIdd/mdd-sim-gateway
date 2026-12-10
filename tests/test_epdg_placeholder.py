"""Issue #277: a carrier ePDG name that resolves only to a placeholder (3HK: 127.0.0.1).

The engine used to be handed that address and sent IKE_SA_INIT into loopback, which timed
out and surfaced as "the carrier ePDG did not answer" — which in turn reads as a dead country
exit. The placeholder must be refused before IKE, reported as the carrier's, never retried on a
timer and never counted against the exit.
"""
import ast
import asyncio
import copy
import socket
import struct
import time
import unittest
import ipaddress
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from control.app import egress, failover, main, status, vowifi_support
from control.app.egress_contract import proxy_fingerprint

ROOT = Path(__file__).resolve().parents[1]
TXID = b"\x12\x34"


def dns_answer(*addresses: str) -> bytes:
    header = TXID + b"\x81\x80" + struct.pack("!HHHH", 1, len(addresses), 0, 0)
    question = b"\x04epdg\x00" + struct.pack("!HH", 1, 1)
    answers = b"".join(b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton(a)
                       for a in addresses)
    return header + question + answers


class AddressClassificationTests(unittest.TestCase):
    def test_placeholders_are_unusable_and_real_or_lab_addresses_are_not(self):
        for address in ("127.0.0.1", "127.1.2.3", "0.0.0.0", "0.1.2.3", "169.254.1.1",
                        "224.0.0.1", "255.255.255.255", "240.0.0.1", "::1", "::",
                        "::ffff:127.0.0.1", "not-an-ip"):
            with self.subTest(address=address):
                self.assertTrue(vowifi_support.unusable_epdg_address(address))
        for address in ("124.217.186.49", "8.8.8.8", "10.0.0.5", "192.168.1.10",
                        "2001:4860:4860::8888"):
            with self.subTest(address=address):
                self.assertFalse(vowifi_support.unusable_epdg_address(address))

    def test_support_lookup_treats_unspecified_answers_as_placeholder_too(self):
        infos = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("0.0.0.0", 0))]
        with patch.object(vowifi_support.socket, "getaddrinfo", return_value=infos):
            self.assertEqual(vowifi_support.lookup("epdg.example"), "placeholder")


class SocksResolveTests(unittest.TestCase):
    def test_a_loopback_only_answer_is_a_placeholder_not_an_address(self):
        with self.assertRaises(egress.EpdgPlaceholderError) as raised:
            egress._dns_ipv4_answer(dns_answer("127.0.0.1"), TXID)
        self.assertEqual(raised.exception.code, "epdg_placeholder")
        self.assertIn("not a problem with the country exit", str(raised.exception))

    def test_a_usable_address_wins_over_a_placeholder_in_the_same_answer(self):
        self.assertEqual(egress._dns_ipv4_answer(dns_answer("127.0.0.1", "203.0.113.9"), TXID),
                         "203.0.113.9")

    def test_a_normal_answer_still_passes(self):
        self.assertEqual(egress._dns_ipv4_answer(dns_answer("124.217.186.49"), TXID),
                         "124.217.186.49")

    def test_resolve_via_socks_rejects_127_0_0_1_with_the_specific_reason(self):
        probe = Mock(side_effect=egress.EpdgPlaceholderError())
        with patch.object(egress, "udp_probe_targets", return_value=["8.8.8.8", "1.1.1.1"]), \
                patch.object(egress, "_udp_probe_once", probe):
            with self.assertRaises(egress.EpdgPlaceholderError):
                egress.resolve_ipv4_via_socks(
                    "socks5://u:p@mdd-egress:22538",
                    "epdg.epc.mnc003.mcc454.pub.3gppnetwork.org")
        # Every resolver is asked; none of their answers is ever returned.
        self.assertEqual(probe.call_count, 2)

    def test_resolve_via_socks_returns_a_normal_ip(self):
        with patch.object(egress, "udp_probe_targets", return_value=["8.8.8.8"]), \
                patch.object(egress, "_udp_probe_once", return_value="203.0.113.9"):
            self.assertEqual(egress.resolve_ipv4_via_socks(
                "socks5://mdd-egress:22538", "epdg.example"), "203.0.113.9")

    def test_transport_failures_keep_the_generic_egress_error(self):
        with patch.object(egress, "udp_probe_targets", return_value=["8.8.8.8"]), \
                patch.object(egress, "_udp_probe_once",
                             side_effect=egress.EgressError("timed out")):
            with self.assertRaises(egress.EgressError) as raised:
                egress.resolve_ipv4_via_socks("socks5://mdd-egress:22538", "epdg.example")
        self.assertNotIsInstance(raised.exception, egress.EpdgPlaceholderError)

    def test_a_user_literal_is_honoured_unless_it_is_unroutable(self):
        self.assertEqual(egress.require_usable_epdg_literal("10.0.0.5"), "10.0.0.5")
        with self.assertRaises(egress.EpdgPlaceholderError) as raised:
            egress.require_usable_epdg_literal("127.0.0.1")
        self.assertEqual(str(raised.exception), egress.EPDG_UNROUTABLE_MESSAGE)

    def test_host_routing_refusal_maps_to_the_placeholder_error(self):
        settings = {"proxy": {"enabled": True, "exits": {"hk": {"enabled": True}}}}
        state = {"lines": {"7": {"ready": False, "terminal": True,
                                 "error_code": "epdg_placeholder", "error": "x"}}}
        with patch.object(egress, "transport", return_value="tun"), \
                patch.object(egress, "publish"), \
                patch.object(egress, "line_country", return_value="hk"), \
                patch.object(egress, "status", return_value=state):
            with self.assertRaises(egress.EpdgPlaceholderError):
                egress.ensure_line({"id": "7", "mcc": "454", "mnc": "03"}, settings)


class FailoverAttributionTests(unittest.TestCase):
    def test_a_placeholder_epdg_never_blames_the_exit(self):
        for swu_state in ("CONNECTING", "DOWN", "DISCONNECTED", None):
            with self.subTest(swu_state=swu_state):
                self.assertEqual(failover.classify(swu_state, 12, reason_code="epdg_placeholder"),
                                 failover.BLAMES_ELSEWHERE)
        # The symptom it used to produce is, by contrast, exit evidence.
        self.assertEqual(failover.classify("CONNECTING", 12, reason_code="tunnel_network"),
                         failover.BLAMES_EXIT)


class StatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.inst = {"id": "1", "enabled": True, "mcc": "454", "mnc": "03"}

    def test_epdg_answer_distinguishes_placeholder(self):
        loop = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("127.0.0.1", 0))]
        real = loop + [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("203.0.113.9", 0))]
        with patch.object(status.socket, "getaddrinfo", return_value=loop):
            self.assertEqual(status.epdg_answer("x"), "placeholder")
        with patch.object(status.socket, "getaddrinfo", return_value=real):
            self.assertEqual(status.epdg_answer("x"), "ok")
        with patch.object(status.socket, "getaddrinfo", side_effect=socket.gaierror):
            self.assertEqual(status.epdg_answer("x"), "unresolved")

    async def test_status_reports_the_carrier_not_an_unanswered_epdg(self):
        with patch.multiple(status.engine, is_running=lambda _iid: True,
                            read_run_json=lambda _iid, _name: {"state": "PIN_DISABLED"},
                            tunnel_installed=lambda _iid: False,
                            charon_log=lambda _iid, _n=400: "retransmit TIMEOUT"), \
                patch.object(status, "epdg_answer", return_value="placeholder"):
            result = await status.compute(self.inst, None)
        self.assertEqual(result["reason_code"], "epdg_placeholder")
        self.assertEqual(result["reason"], egress.EPDG_PLACEHOLDER_MESSAGE)

    def test_engine_refusal_beats_generic_timeout_words(self):
        with patch.multiple(status.engine,
                            charon_log=lambda _iid, _n=400: "retransmit ... TIMEOUT",
                            usim_status=lambda _iid: {},
                            read_run_json=lambda _iid, _name: {
                                "state": "DOWN", "reason_code": "epdg_placeholder"}):
            self.assertEqual(status.classify_ike("1")[0], "epdg_placeholder")

    def test_outage_evidence_names_the_placeholder(self):
        detail = main._outage_detail({"reason_code": "epdg_placeholder",
                                      "detail": {"epdg_fqdn": "epdg.x"}})
        self.assertIn('"code":"server_epdg_placeholder"', detail)


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_placeholder_freezes_without_a_timer_or_an_exit_judgement(self):
        st = {"state": "EPDG_UNRESOLVED", "label": "Cannot resolve ePDG",
              "reason_code": "epdg_placeholder", "reason": egress.EPDG_PLACEHOLDER_MESSAGE,
              "detail": {}}
        inst = {"id": "277", "enabled": True, "mcc": "454", "mnc": "03",
                "retry": {"max": 3, "interval": 30}}
        main.hub.reset_health("277", None)
        with patch.object(main.engine, "capture_and_stop") as capture_and_stop, \
                patch.object(main, "_record_lifecycle") as lifecycle, \
                patch.object(main, "_judge_exit_failure") as judge, \
                patch.object(main.hub, "drop_ami", new=AsyncMock()):
            result = main.apply_health("277", inst, st, "generation-1")
            for _ in range(20):
                await asyncio.sleep(0.01)
                if capture_and_stop.called:
                    break
            again = main.apply_health("277", inst, st, "generation-1")
        self.assertTrue(result["frozen"])
        self.assertIsNone(result["automatic_retry_in"])
        self.assertEqual(result["reason_code"], "epdg_placeholder")
        self.assertTrue(again["frozen"])
        self.assertTrue(capture_and_stop.called)
        judge.assert_not_called()
        self.assertEqual(lifecycle.call_args.args[1:3], ("recovery_cancelled", "epdg_placeholder"))
        self.assertIsNone(main.hub.health_for("277")["next_retry_at"])

    def test_start_failure_is_carrier_coded_and_freezes_the_line(self):
        inst = {"id": "278", "enabled": True, "mcc": "454", "mnc": "03"}
        main.hub.reset_health("278", None)
        with patch.object(main.cfg, "line_allowed", return_value=True), \
                patch.object(main, "_live_modem_binding_for_instance", return_value={}), \
                patch.object(main, "_live_reader_binding_for_instance", return_value={}), \
                patch.object(main, "_apply_current_hardware_imei", side_effect=lambda i: i), \
                patch.object(main.engine, "start_locked", side_effect=egress.EpdgPlaceholderError()):
            with self.assertRaises(main.HTTPException) as raised:
                main._start_engine_checked(inst, {})
        self.assertEqual(raised.exception.detail["code"], "epdg_placeholder")
        self.assertEqual(main._recovery_failure_code(raised.exception), "epdg_placeholder")
        health = main.hub.health_for("278")
        self.assertEqual(health["frozen_code"], "epdg_placeholder")
        self.assertIsNone(health["next_retry_at"])


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Auto-recovery that hits the placeholder must stop, and must not probe or move the exit."""

    def setUp(self):
        self.inst = {"id": "hk-line", "enabled": True, "mcc": "454", "mnc": "03"}
        settings = {"proxy": {"enabled": True, "exits": {"hk": {"enabled": True,
                                                                  "mode": "subscription"}}}}
        state = {"version": 1, "enabled": True, "transport": "socks5", "updated_at": time.time(),
                 "config_fingerprint": proxy_fingerprint(settings["proxy"]),
                 "exits": {"hk": {"ready": True, "mode": "subscription", "selection": "managed",
                                  "transport": "socks5", "node": "node-a",
                                  "candidates": ["node-a", "node-b"],
                                  "proxy_host": "mdd-egress", "proxy_port": 22538}}}
        self.reselect = Mock()
        self.probe = Mock(side_effect=egress.EgressError("probe failed"))
        failure = main.HTTPException(422, {"code": "epdg_placeholder",
                                           "message": egress.EPDG_PLACEHOLDER_MESSAGE})
        patches = [
            patch.object(main, "hub", main.Hub()),
            patch.object(main.cfg, "get_settings", return_value=settings),
            patch.object(main.cfg, "get_instance", return_value=self.inst),
            patch.object(main.cfg, "list_instances", return_value=[self.inst]),
            patch.object(main, "_line_auto_start_allowed", return_value=(True, "")),
            patch.object(main, "_save_exit_ledgers"),
            patch.object(main, "_record_lifecycle"),
            patch.object(main, "_start_engine_checked", side_effect=failure),
            patch.object(main.egress, "transport", return_value="socks5"),
            patch.object(main.egress, "status", side_effect=lambda: copy.deepcopy(state)),
            patch.object(main.egress, "test_udp_proxy", self.probe),
            patch.object(main.egress, "request_reselect", self.reselect),
            patch.object(main.egress, "report_stalled_exit"),
            patch.object(main.notify_push, "dispatch"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.health = main.hub.health_for(self.inst["id"])
        self.health.update({"frozen_code": "tunnel_network", "retry_count": 3,
                            "auto_retrying": True})
        main.hub.broadcast = AsyncMock()

    async def test_no_retry_timer_no_probe_no_reselect(self):
        await main._auto_recover_instance(self.inst["id"], self.inst, 120)
        self.assertIsNone(self.health["next_retry_at"])
        self.assertEqual(self.health["frozen_code"], "epdg_placeholder")
        self.assertEqual(self.health["frozen_reason"], egress.EPDG_PLACEHOLDER_MESSAGE)
        self.probe.assert_not_called()
        self.reselect.assert_not_called()
        self.assertNotIn(self.inst["id"], main.hub.exit_ledgers)


def swu_functions():
    source = ROOT / "engine" / "swu_ike.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    wanted = {"unusable_epdg_address", "resolve_epdg_destination"}
    nodes = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name in wanted]
    namespace = {"socket": socket, "ipaddress": ipaddress}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
    return namespace


class SwuIkeGuardTests(unittest.TestCase):
    def test_direct_mode_resolution_refuses_loopback(self):
        ns = swu_functions()
        loop = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("127.0.0.1", 0))]
        with patch.object(socket, "getaddrinfo", return_value=loop):
            self.assertEqual(ns["resolve_epdg_destination"]("epdg.x"), (None, ["127.0.0.1"]))

    def test_direct_mode_resolution_picks_the_first_usable_answer(self):
        ns = swu_functions()
        answers = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("127.0.0.1", 0)),
                   (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("203.0.113.9", 0))]
        with patch.object(socket, "getaddrinfo", return_value=answers):
            self.assertEqual(ns["resolve_epdg_destination"]("epdg.x")[0], "203.0.113.9")

    def test_engine_and_control_agree_on_what_is_unusable(self):
        ns = swu_functions()
        for address in ("127.0.0.1", "0.0.0.0", "169.254.0.1", "10.0.0.5", "8.8.8.8"):
            self.assertEqual(ns["unusable_epdg_address"](address),
                             vowifi_support.unusable_epdg_address(address), address)

    def test_main_writes_a_distinguishable_terminal_reason(self):
        text = (ROOT / "engine" / "swu_ike.py").read_text(encoding="utf-8")
        self.assertIn('swu_write_status("DOWN", reason_code="epdg_placeholder"', text)
        self.assertNotIn("socket.gethostbyname(options.destination_addr)", text)


if __name__ == "__main__":
    unittest.main()
