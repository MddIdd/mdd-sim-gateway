import importlib.util
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from control.app import config, egress, main, vowifi_support


def _load_render_module():
    path = Path(__file__).resolve().parent.parent / "engine" / "render.py"
    spec = importlib.util.spec_from_file_location("engine_render_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _addrinfo(*addresses):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]


class EpdgPlaceholderDetectionTests(unittest.TestCase):
    def test_all_loopback_answers_are_a_placeholder(self):
        with patch.object(socket, "getaddrinfo", return_value=_addrinfo("127.0.0.1")):
            self.assertEqual(vowifi_support.lookup("epdg.example"), "placeholder")

    def test_mixed_loopback_and_real_answer_counts_as_ok(self):
        with patch.object(socket, "getaddrinfo",
                          return_value=_addrinfo("127.0.0.1", "203.0.113.7")):
            self.assertEqual(vowifi_support.lookup("epdg.example"), "ok")

    def test_ipv6_loopback_only_is_a_placeholder(self):
        with patch.object(socket, "getaddrinfo", return_value=_addrinfo("::1")):
            self.assertEqual(vowifi_support.lookup("epdg.example"), "placeholder")

    def test_placeholder_assessment_is_unsupported(self):
        out = vowifi_support.assess("001", "01", "epdg.example", dns="placeholder")
        self.assertEqual(out["status"], vowifi_support.UNSUPPORTED)
        self.assertEqual(out["source"], "dns")
        self.assertIn("placeholder", out["reason"])


class CarrierEpdgOverrideTests(unittest.TestCase):
    def test_3hk_resolves_to_wlan_three_com_hk_everywhere(self):
        render = _load_render_module()
        self.assertEqual(vowifi_support.CARRIER_EPDG_OVERRIDES, render.CARRIER_EPDG_OVERRIDES)
        for mnc in ("03", "003", "3"):
            with self.subTest(mnc=mnc):
                self.assertEqual(vowifi_support.epdg_fqdn("454", mnc), "wlan.three.com.hk")
                self.assertEqual(egress.epdg_for({"mcc": "454", "mnc": mnc}), "wlan.three.com.hk")
                self.assertEqual(render.default_epdg_fqdn("454", mnc), "wlan.three.com.hk")

    def test_explicit_epdg_override_wins_and_is_normalized(self):
        self.assertEqual(config.normalize_epdg("  WLAN.Three.com.hk. "), "wlan.three.com.hk")
        self.assertEqual(config.normalize_epdg("203.145.92.49"), "203.145.92.49")
        self.assertEqual(config.normalize_epdg("bad host;rm -rf /"), "")
        self.assertEqual(egress.epdg_for({"mcc": "454", "mnc": "03", "epdg": "custom.epdg.test"}), "custom.epdg.test")

    def test_clearing_epdg_removes_key_on_upsert(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(config, "DATA_DIR", temp), \
                patch.object(config, "CONFIG_PATH", str(Path(temp) / "config.yaml")):
            saved = config.upsert_instance({"id": "1", "mcc": "454", "mnc": "003", "imsi": "001010000000001", "epdg": "wlan.three.com.hk"})
            self.assertEqual(saved.get("epdg"), "wlan.three.com.hk")
            cleared = config.upsert_instance({"id": "1", "epdg": ""})
            self.assertNotIn("epdg", cleared)

    def test_blank_epdg_on_rename_does_not_trigger_operational_restart(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(config, "DATA_DIR", temp), \
                patch.object(config, "CONFIG_PATH", str(Path(temp) / "config.yaml")):
            before = config.upsert_instance({"id": "1", "name": "Old", "mcc": "454", "mnc": "03", "imsi": "001010000000001"})
            after = config.upsert_instance({**before, "name": "New", "epdg": ""})
            self.assertTrue(main._only_instance_name_changed(before, after))
            after_epdg = config.upsert_instance({**after, "epdg": "custom.epdg.test"})
            self.assertFalse(main._only_instance_name_changed(after, after_epdg))


if __name__ == "__main__":
    unittest.main()
