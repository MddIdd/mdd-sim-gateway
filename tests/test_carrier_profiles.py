"""Declarative carrier profiles (carrier_profiles.json), 3HK defaults, and diagnostic regressions."""
import importlib.util
import json
import re
import unittest
from pathlib import Path

from control.app import carrier_profiles, config, engine, vowifi_support


def _load_render_module():
    path = Path(__file__).resolve().parent.parent / "engine" / "render.py"
    spec = importlib.util.spec_from_file_location("engine_render_carrier_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CarrierProfilesSchemaTests(unittest.TestCase):
    def test_profiles_json_is_valid_and_uses_canonical_keys(self):
        raw = json.loads(carrier_profiles.DATA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw.get("version"), 1)
        profiles = raw.get("profiles")
        self.assertIsInstance(profiles, dict)
        self.assertGreaterEqual(len(profiles), 7)
        for key, entry in profiles.items():
            self.assertRegex(key, r"^\d{3}-\d{3}$")
            self.assertIsInstance(entry, dict)
            if "cp_mode" in entry:
                self.assertIn(entry["cp_mode"], ("v6", "v4", "dual"))
            if "pani_country" in entry:
                self.assertRegex(entry["pani_country"], r"^[A-Z]{2}$")

    def test_control_and_engine_epdg_overrides_stay_in_sync(self):
        render = _load_render_module()
        self.assertEqual(vowifi_support.CARRIER_EPDG_OVERRIDES, render.CARRIER_EPDG_OVERRIDES)
        self.assertEqual(vowifi_support.CARRIER_EPDG_OVERRIDES, carrier_profiles.epdg_overrides())


class ThreeHongKongDefaultsTests(unittest.TestCase):
    def test_3hk_out_of_the_box_defaults_match_verified_profile(self):
        for mnc in ("03", "003", "3"):
            with self.subTest(mnc=mnc):
                self.assertEqual(vowifi_support.epdg_fqdn("454", mnc), "wlan.three.com.hk")
                self.assertEqual(config.cp_mode_order_for("454", mnc), "dual,v6,v4")
                sip = config.carrier_sip_defaults("454", mnc, "test-card-3hk")
                self.assertIn("pani", sip)
                self.assertNotIn("access_type", sip)
                self.assertNotIn("user_agent", sip)
                m = re.fullmatch(
                    r'IEEE-802\.11\\; i-wlan-node-id="([0-9a-f]{12})"\\;country=HK',
                    sip["pani"],
                )
                self.assertIsNotNone(m, f"unexpected 3HK PANI: {sip['pani']!r}")
                first_octet = int(m.group(1)[:2], 16)
                self.assertEqual(first_octet & 0x01, 0, "BSSID must be unicast")
                self.assertEqual(first_octet & 0x02, 0x02, "BSSID must be locally administered")

    def test_3hk_render_instance_json_applies_all_defaults_and_respects_overrides(self):
        inst = {
            "id": "8",
            "mcc": "454",
            "mnc": "03",
            "imsi": "001010000000008",
            "iccid": "89001010000000000008",
            "ami_secret": "test-ami-secret",
            "sip": {"webrtc": {"enable": True, "password": "test-webrtc-password"}},
        }
        rendered = config.render_instance_json(inst, {})
        self.assertEqual(rendered["epdg"], "wlan.three.com.hk")
        self.assertEqual(rendered["cp_mode"], "auto")
        self.assertEqual(rendered["cp_mode_order"], "dual,v6,v4")
        self.assertEqual(rendered["idr_mode"], "apn")
        self.assertIn(r'\;country=HK', rendered["sip"]["pani"])
        self.assertEqual(rendered["sip"]["access_type"], "")
        self.assertEqual(rendered["sip"]["user_agent"], config.DEFAULT_USER_AGENT)

        # Explicit user overrides always win over carrier defaults.
        custom = {
            **inst,
            "epdg": "custom.epdg.test",
            "sip": {
                **inst["sip"],
                "pani": r'IEEE-802.11\; i-wlan-node-id="acbc32a47e19"\;country=HK',
                "user_agent": "CustomPhone/1.0",
            },
        }
        rendered_custom = config.render_instance_json(custom, {})
        self.assertEqual(rendered_custom["epdg"], "custom.epdg.test")
        self.assertEqual(
            rendered_custom["sip"]["pani"],
            r'IEEE-802.11\; i-wlan-node-id="acbc32a47e19"\;country=HK',
        )
        self.assertEqual(rendered_custom["sip"]["user_agent"], "CustomPhone/1.0")

    def test_existing_carrier_profiles_preserved(self):
        self.assertEqual(config.cp_mode_order_for("302", "220"), "v6,dual,v4")
        self.assertEqual(config.cp_mode_order_for("234", "15"), "dual,v6,v4")
        self.assertEqual(config.cp_mode_order_for("234", "30"), "v6,dual,v4")
        self.assertEqual(config.cp_mode_order_for("234", "33"), "v6,dual,v4")
        o2 = config.carrier_sip_defaults("234", "10", "test-card")
        self.assertEqual(o2["access_type"], "wlan1")
        self.assertTrue(o2["user_eq_phone"])
        self.assertEqual(o2["invite_uri_params"], "user=phone")
        self.assertIn(r'\;country=GB', o2["pani"])
        tmo = config.carrier_sip_defaults("310", "240", "test-card")
        self.assertEqual(tmo, {"invite_uri_params_enable": True, "invite_uri_params": "user=phone"})


class DiagnosticRegressionTests(unittest.TestCase):
    def test_registration_failure_evidence_matches_real_asterisk_403_wording(self):
        real_line = (
            "[Dec  3 14:53:46] WARNING[116] res_pjsip_outbound_registration.c: "
            "'403' fatal response received from 'sip:ims.mnc003.mcc454.3gppnetwork.org' "
            "on registration attempt to 'sip:001010000000001@ims.mnc003.mcc454.3gppnetwork.org', "
            "retrying in '30' seconds"
        )
        self.assertEqual(
            engine.registration_failure_evidence(real_line),
            {"kind": "rejected", "sip_status": 403},
        )
        self.assertEqual(engine._sip_evidence(real_line), [real_line])

        legacy_line = "WARNING: Fatal response '403' received from 'sip:x' on register attempt"
        self.assertEqual(
            engine.registration_failure_evidence(legacy_line),
            {"kind": "rejected", "sip_status": 403},
        )

    def test_vowifi_diagnostics_prints_generic_headers_for_array_security_client(self):
        src = (
            Path(__file__).resolve().parent.parent
            / "engine" / "patches" / "asterisk" / "vowifi_diagnostics.c"
        ).read_text(encoding="utf-8")
        self.assertIn("pjsip_hdr_print_on(header, text", src)
        self.assertNotIn("pjsip_generic_string_hdr *header = pjsip_msg_find_hdr_by_name", src)


if __name__ == "__main__":
    unittest.main()
