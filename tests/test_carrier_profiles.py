"""Declarative carrier profiles (engine/carrier_profiles.json), 3HK defaults, and diagnostic regressions."""
import asyncio
import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from control.app import carrier_profiles, config, engine, main, vowifi_support

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_render_module(render_path=None, mod_name="engine_render_carrier_test"):
    path = Path(render_path) if render_path is not None else (REPO_ROOT / "engine" / "render.py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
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
            if "idr_mode" in entry:
                self.assertIn(entry["idr_mode"], ("apn", "fqdn"))
            if "pani_country" in entry:
                self.assertRegex(entry["pani_country"], r"^[A-Z]{2}$")

    def test_single_source_of_truth_wired_into_all_images_and_fingerprints(self):
        render = _load_render_module()
        self.assertEqual(vowifi_support.CARRIER_EPDG_OVERRIDES, render.CARRIER_EPDG_OVERRIDES)
        self.assertEqual(vowifi_support.CARRIER_EPDG_OVERRIDES, carrier_profiles.epdg_overrides())
        self.assertFalse((REPO_ROOT / "control" / "app" / "data" / "carrier_profiles.json").exists())
        for rel, needle in (
            ("engine/Dockerfile", "COPY carrier_profiles.json /opt/mdd-sim-gateway/carrier_profiles.json"),
            ("engine/Dockerfile.overlay", "COPY carrier_profiles.json /opt/mdd-sim-gateway/carrier_profiles.json"),
            ("control/Dockerfile", "COPY engine/carrier_profiles.json /app/engine/carrier_profiles.json"),
            ("runtime/Dockerfile.control-overlay", "COPY engine/carrier_profiles.json /app/engine/carrier_profiles.json"),
            ("tools/container-runtime/upgrade_legacy_control.sh", 'profiles="$repo_dir/engine/carrier_profiles.json"'),
            ("tools/container-runtime/upgrade_legacy_control.sh", '"$profiles:/app/engine/carrier_profiles.json:ro"'),
            ("tools/engine-fingerprint.sh", "carrier_profiles.json"),
        ):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn(needle, text, f"missing carrier_profiles.json wiring in {rel}")

    def test_remote_overlay_builders_include_every_dockerfile_copy_source(self):
        def copy_sources(dockerfile_rel):
            sources = []
            for raw in (REPO_ROOT / dockerfile_rel).read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line.startswith("COPY ") or "--from=" in line:
                    continue
                src = line.split()[1].rstrip("/")
                sources.append(src)
            return sources

        control_script = (REPO_ROOT / "tools" / "container-runtime" / "build_remote_control.py").read_text(
            encoding="utf-8"
        )
        for src in copy_sources("runtime/Dockerfile.control-overlay"):
            self.assertIn(
                f'"{src}"',
                control_script,
                f"build_remote_control.py tar archive is missing COPY source {src!r}",
            )

        engine_spec = importlib.util.spec_from_file_location(
            "build_remote_engine_test",
            REPO_ROOT / "tools" / "container-runtime" / "build_remote_engine.py",
        )
        engine_mod = importlib.util.module_from_spec(engine_spec)
        engine_spec.loader.exec_module(engine_mod)
        archived_engine = set(engine_mod.ENGINE_FILES)
        for src in copy_sources("engine/Dockerfile.overlay"):
            self.assertIn(
                src,
                archived_engine,
                f"build_remote_engine.py ENGINE_FILES is missing COPY source {src!r}",
            )

    def test_installed_engine_layout_reads_single_json_without_hardcoded_fallback(self):
        # Simulate the built container layout: /usr/local/bin/render.py reading
        # /opt/mdd-sim-gateway/carrier_profiles.json with NO repo tree nearby.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            installed_render = tmp_path / "usr" / "local" / "bin" / "render.py"
            installed_profiles = tmp_path / "opt" / "mdd-sim-gateway" / "carrier_profiles.json"
            installed_render.parent.mkdir(parents=True)
            installed_profiles.parent.mkdir(parents=True)
            shutil.copy2(REPO_ROOT / "engine" / "render.py", installed_render)

            # Remove 454-003 ePDG and add a brand-new carrier ePDG in the single JSON.
            modified = {
                "version": 1,
                "profiles": {
                    "001-099": {"name": "Test Carrier", "epdg": "epdg.custom.example"},
                },
            }
            installed_profiles.write_text(json.dumps(modified), encoding="utf-8")

            render_mod = _load_render_module(installed_render, "engine_render_installed_test")
            carrier_profiles._load_cached.cache_clear()
            try:
                with patch.object(render_mod, "INSTALLED_CARRIER_PROFILES_PATH", str(installed_profiles)), \
                        patch.object(carrier_profiles, "DATA_PATH", installed_profiles), \
                        patch.object(config, "internal_event_token", return_value="test-token"):
                    # Deleted 454-003 ePDG must NOT linger from any hardcoded table.
                    self.assertEqual(
                        render_mod.default_epdg_fqdn("454", "03"),
                        "epdg.epc.mnc003.mcc454.pub.3gppnetwork.org",
                    )
                    self.assertEqual(
                        vowifi_support.epdg_fqdn("454", "03"),
                        "epdg.epc.mnc003.mcc454.pub.3gppnetwork.org",
                    )
                    # Newly added 001-099 ePDG must be picked up by both Control and Engine.
                    self.assertEqual(render_mod.default_epdg_fqdn("001", "99"), "epdg.custom.example")
                    self.assertEqual(vowifi_support.epdg_fqdn("001", "99"), "epdg.custom.example")
                    rendered = config.render_instance_json({
                        "id": "9", "mcc": "454", "mnc": "03", "imsi": "001010000000009",
                        "ami_secret": "test-ami-secret",
                        "sip": {"webrtc": {"enable": True, "password": "test-webrtc-password"}},
                    }, {})
                    self.assertEqual(rendered["epdg"], "")
            finally:
                carrier_profiles._load_cached.cache_clear()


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

    @patch.object(config, "internal_event_token", return_value="test-token")
    def test_3hk_render_instance_json_applies_all_defaults_and_respects_overrides(self, _token):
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


class ProfileUpgradeAndIdrModeTests(unittest.TestCase):
    @patch.object(config, "internal_event_token", return_value="test-token")
    def test_auto_line_follows_profile_changes_while_manual_and_legacy_lines_keep_overrides(self, _token):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            profiles_file = tmp_path / "carrier_profiles.json"
            data_dir = tmp_path / "data"
            config_yaml = data_dir / "config.yaml"

            # Version 1 of profiles: 454-003 has pani_country=HK and idr_mode=fqdn.
            profiles_file.write_text(json.dumps({
                "version": 1,
                "profiles": {
                    "454-003": {
                        "epdg": "wlan.three.com.hk",
                        "cp_mode": "dual",
                        "idr_mode": "fqdn",
                        "pani_country": "HK",
                    },
                },
            }), encoding="utf-8")

            carrier_profiles._load_cached.cache_clear()
            try:
                with patch.object(carrier_profiles, "DATA_PATH", profiles_file), \
                        patch.object(config, "DATA_DIR", str(data_dir)), \
                        patch.object(config, "CONFIG_PATH", str(config_yaml)), \
                        patch.object(main.egress, "publish"), \
                        patch.object(main, "_hardware_imei_for_card", return_value=("", "", "")), \
                        patch.object(main, "_next_instance_id", return_value="8"):
                    # Auto-created draft must NOT bake carrier SIP or idr_mode defaults into config.yaml.
                    draft = main._ensure_card_draft({
                        "iccid": "89001010000000000008",
                        "imsi": "001010000000008",
                        "mcc": "454",
                        "mnc": "03",
                        "index": 0,
                    })
                    self.assertNotIn("pani", draft["sip"])
                    self.assertNotIn("idr_mode", draft)

                    # Manual line with explicit PANI and explicit idr_mode='apn'.
                    manual = config.upsert_instance({
                        "id": "9",
                        "mcc": "454",
                        "mnc": "03",
                        "imsi": "001010000000009",
                        "iccid": "89001010000000000009",
                        "idr_mode": "apn",
                        "sip": {
                            "pani": r'IEEE-802.11\; i-wlan-node-id="acbc32a47e19"\;country=HK',
                            "webrtc": {"enable": True},
                        },
                    })

                    # Render against profile v1: auto line gets HK PANI + fqdn; manual keeps explicit values.
                    r_auto_v1 = config.render_instance_json(draft, {})
                    r_manual_v1 = config.render_instance_json(manual, {})
                    self.assertIn(r'\;country=HK', r_auto_v1["sip"]["pani"])
                    self.assertEqual(r_auto_v1["idr_mode"], "fqdn")
                    self.assertEqual(
                        r_manual_v1["sip"]["pani"],
                        r'IEEE-802.11\; i-wlan-node-id="acbc32a47e19"\;country=HK',
                    )
                    self.assertEqual(r_manual_v1["idr_mode"], "apn")

                    # Profile v2 removes pani_country and switches idr_mode off (falls back to 'apn').
                    profiles_file.write_text(json.dumps({
                        "version": 1,
                        "profiles": {
                            "454-003": {"epdg": "wlan.three.com.hk", "cp_mode": "dual"},
                        },
                    }), encoding="utf-8")
                    carrier_profiles._load_cached.cache_clear()

                    r_auto_v2 = config.render_instance_json(draft, {})
                    r_manual_v2 = config.render_instance_json(manual, {})
                    # Auto line follows updated profile: no stale PANI, idr_mode back to 'apn'.
                    self.assertEqual(r_auto_v2["sip"]["pani"], "")
                    self.assertEqual(r_auto_v2["idr_mode"], "apn")
                    # Manual / legacy line with persisted PANI retains its saved value.
                    self.assertEqual(
                        r_manual_v2["sip"]["pani"],
                        r'IEEE-802.11\; i-wlan-node-id="acbc32a47e19"\;country=HK',
                    )
                    self.assertEqual(r_manual_v2["idr_mode"], "apn")

                    # Clearing manual idr_mode back to 'auto' removes the persisted override.
                    cleared = config.upsert_instance({**manual, "idr_mode": "auto"})
                    self.assertNotIn("idr_mode", cleared)
            finally:
                carrier_profiles._load_cached.cache_clear()

    @patch.object(config, "internal_event_token", return_value="test-token")
    def test_api_provision_explicit_auto_clears_stored_idr_mode_while_omitted_preserves_it(self, _token):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            config_yaml = data_dir / "config.yaml"
            card = SimpleNamespace(
                error="",
                pin_tries=3,
                imsi="001010000000008",
                mcc="454",
                mnc="003",
                iccid="89001010000000000008",
                smsc="+85290000000",
                reader="USB Reader 0",
                reader_port="1-1",
                spn="3",
                gid1="",
                gid2="",
            )

            with patch.object(config, "DATA_DIR", str(data_dir)), \
                    patch.object(config, "CONFIG_PATH", str(config_yaml)), \
                    patch.object(main, "_resolve_reader_index", return_value=0), \
                    patch.object(main.sim, "list_readers", return_value=["USB Reader 0"]), \
                    patch.object(main.sim, "read_card", return_value=card), \
                    patch.object(main.hub, "cards_list", return_value=[]), \
                    patch.object(main.hub, "drop_ami", new=AsyncMock()), \
                    patch.object(main.hub, "broadcast", new=AsyncMock()), \
                    patch.object(main.hub, "reset_health"), \
                    patch.object(main, "_hardware_imei_for_card", return_value=("490154203237518", "hw1", "reader")), \
                    patch.object(main, "_start_engine_checked"), \
                    patch.object(main, "_refresh_card_matches"), \
                    patch.object(main, "_client_cards", return_value=[]):
                # Seed an existing 3HK line with stored idr_mode='fqdn'.
                config.upsert_instance({
                    "id": "8",
                    "name": "3HK",
                    "mcc": "454",
                    "mnc": "003",
                    "imsi": card.imsi,
                    "iccid": card.iccid,
                    "idr_mode": "fqdn",
                    "sip": {"webrtc": {"enable": True}},
                })

                # Re-provision omitting idr_mode -> preserves stored 'fqdn'.
                res_omitted = asyncio.run(main.api_provision({"id": "8", "reader_index": 0}))
                self.assertEqual(res_omitted["instance"].get("idr_mode"), "fqdn")
                reloaded_omitted = config.get_instance("8")
                self.assertEqual(reloaded_omitted.get("idr_mode"), "fqdn")
                self.assertEqual(config.render_instance_json(reloaded_omitted, {})["idr_mode"], "fqdn")

                # Re-provision with explicit idr_mode='auto' -> clears stored 'fqdn' back to auto ('apn').
                res_auto = asyncio.run(main.api_provision({"id": "8", "reader_index": 0, "idr_mode": "auto"}))
                self.assertNotIn("idr_mode", res_auto["instance"])
                reloaded_auto = config.get_instance("8")
                self.assertNotIn("idr_mode", reloaded_auto)
                self.assertEqual(config.render_instance_json(reloaded_auto, {})["idr_mode"], "apn")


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

    def test_mdd_trace_security_parses_both_array_security_client_and_string_security_server(self):
        src_path = REPO_ROOT / "engine" / "patches" / "asterisk" / "vowifi_diagnostics.c"
        src = src_path.read_text(encoding="utf-8")
        start = src.index("static void mdd_trace_security(")
        end = src.index("static void mdd_trace_sip(", start)
        fn_code = src[start:end]

        compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not compiler:
            self.skipTest("no C compiler available to run mdd_trace_security harness")

        harness = r"""
#define _GNU_SOURCE
#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct { char *ptr; int slen; } pj_str_t;
static pj_str_t pj_str(char *s) { pj_str_t r = { s, (int) strlen(s) }; return r; }

typedef struct pjsip_hdr {
    int is_array;
    const char *name;
    pj_str_t hvalue;
    unsigned count;
    pj_str_t values[8];
} pjsip_hdr;

typedef struct {
    pjsip_hdr *hdrs[4];
    int n;
} pjsip_msg;

static pjsip_hdr *pjsip_msg_find_hdr_by_name(pjsip_msg *msg, const pj_str_t *name, void *start) {
    (void) start;
    for (int i = 0; i < msg->n; ++i) {
        if (strcasecmp(msg->hdrs[i]->name, name->ptr) == 0) {
            return msg->hdrs[i];
        }
    }
    return NULL;
}

static int pjsip_hdr_print_on(void *vhdr, char *buf, size_t len) {
    pjsip_hdr *h = (pjsip_hdr *) vhdr;
    int pos = snprintf(buf, len, "%s: ", h->name);
    if (pos < 0 || (size_t) pos >= len) return -1;
    if (!h->is_array) {
        int w = snprintf(buf + pos, len - (size_t) pos, "%.*s", h->hvalue.slen, h->hvalue.ptr);
        return (w < 0 || (size_t) (pos + w) >= len) ? -1 : pos + w;
    }
    for (unsigned i = 0; i < h->count; ++i) {
        int w = snprintf(buf + pos, len - (size_t) pos, "%s%.*s",
                         i ? ", " : "", h->values[i].slen, h->values[i].ptr);
        if (w < 0 || (size_t) (pos + w) >= len) return -1;
        pos += w;
    }
    return pos;
}

struct ast_json {
    char buf[1024];
};

static struct ast_json *ast_json_object_create(void) {
    struct ast_json *o = calloc(1, sizeof(*o));
    strcpy(o->buf, "{");
    return o;
}

static void mdd_trace_int(struct ast_json *obj, const char *key, long long value) {
    if (strlen(obj->buf) > 1) strcat(obj->buf, ",");
    char item[64];
    snprintf(item, sizeof(item), "\"%s\":%lld", key, value);
    strcat(obj->buf, item);
}

static void ast_json_object_set(struct ast_json *obj, const char *key, struct ast_json *val) {
    if (strlen(obj->buf) > 1) strcat(obj->buf, ",");
    strcat(obj->buf, "\"");
    strcat(obj->buf, key);
    strcat(obj->buf, "\":");
    strcat(obj->buf, val->buf);
    strcat(obj->buf, "}");
    free(val);
}

""" + fn_code + r"""

int main(void) {
    pjsip_hdr sec_client = {
        .is_array = 1,
        .name = "Security-Client",
        .count = 2,
        .values = {
            { "ipsec-3gpp;prot=esp;mod=trans;alg=hmac-sha-1-96;ealg=aes-cbc;spi-c=111222333;spi-s=444555666;port-c=43308;port-s=54957", 118 },
            { "ipsec-3gpp;prot=esp;mod=trans;alg=hmac-md5-96;ealg=null;spi-c=111222333;spi-s=444555666;port-c=43308;port-s=54957", 114 },
        },
    };
    pjsip_hdr sec_server = {
        .is_array = 0,
        .name = "Security-Server",
        .hvalue = { "ipsec-3gpp;q=0.1;prot=esp;mod=trans;alg=hmac-sha-1-96;ealg=aes-cbc;spi-c=2443197329;spi-s=4003478417;port-c=9950;port-s=9900", 124 },
    };
    pjsip_msg msg = { .hdrs = { &sec_client, &sec_server }, .n = 2 };
    struct ast_json *root = ast_json_object_create();
    mdd_trace_security(root, &msg, "Security-Client", "security_client");
    mdd_trace_security(root, &msg, "Security-Server", "security_server");
    printf("%s}\n", root->buf);
    free(root);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            c_file = Path(tmp) / "test_sec.c"
            exe = Path(tmp) / "test_sec"
            c_file.write_text(harness, encoding="utf-8")
            subprocess.run([compiler, "-Wall", "-Wextra", "-Werror", str(c_file), "-o", str(exe)], check=True)
            out = subprocess.run([str(exe)], check=True, capture_output=True, text=True).stdout.strip()
            parsed = json.loads(out)
            self.assertEqual(
                parsed["security_client"],
                {"port_c": 43308, "port_s": 54957, "spi_c": 111222333, "spi_s": 444555666},
            )
            self.assertEqual(
                parsed["security_server"],
                {"port_c": 9950, "port_s": 9900, "spi_c": 2443197329, "spi_s": 4003478417},
            )


if __name__ == "__main__":
    unittest.main()
