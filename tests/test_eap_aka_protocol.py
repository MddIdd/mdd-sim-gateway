"""RFC 4187 EAP-AKA protocol helpers and redaction-safe diagnostics in engine/swu_ike.py."""
import ast
from binascii import hexlify, unhexlify
import hashlib
import hmac as _stdlib_hmac
import struct
import types
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import hashes, hmac as crypto_hmac


SOURCE = Path(__file__).resolve().parent.parent / "engine" / "swu_ike.py"
WANTED_FUNCS = {
    "requests_permanent_eap_identity",
    "format_eap_summary",
    "compute_eap_aka_checkcode",
    "encode_eap_aka_checkcode_attr",
    "verify_eap_aka_mac",
    "verify_eap_aka_checkcode",
    "build_eap_aka_challenge_response",
    "build_eap_aka_notification_response",
}
WANTED_CONSTS = {
    "EAP_REQUEST",
    "EAP_RESPONSE",
    "EAP_SUCCESS",
    "EAP_FAILURE",
    "EAP_IDENTITY",
    "EAP_AKA",
    "AKA_Challenge",
    "AKA_Identity",
    "AKA_Notification",
    "AT_RAND",
    "AT_AUTN",
    "AT_RES",
    "AT_PERMANENT_ID_REQ",
    "AT_MAC",
    "AT_NOTIFICATION",
    "AT_ANY_ID_REQ",
    "AT_IDENTITY",
    "AT_FULLAUTH_ID_REQ",
    "AT_CHECKCODE",
    "AT_RESULT_IND",
    "_EAP_CODE_NAMES",
    "_EAP_TYPE_NAMES",
    "_EAP_AKA_SUBTYPE_NAMES",
    "_EAP_AKA_ATTR_NAMES",
}


def _load():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    assignments = [
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in WANTED_CONSTS
                for target in node.targets)
    ]
    functions = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in WANTED_FUNCS
    ]
    names = {"struct": struct, "hashlib": hashlib, "_stdlib_hmac": _stdlib_hmac}
    exec(compile(ast.Module(body=assignments + functions, type_ignores=[]), str(SOURCE), "exec"), names)  # noqa: S102
    return {name: names[name] for name in WANTED_FUNCS}, names, tree


FUNCS, CONSTS, TREE = _load()
K_AUT = bytes.fromhex("00112233445566778899aabbccddeeff")


def _make_aka_packet(code, identifier, subtype, attrs_bytes):
    total = 8 + len(attrs_bytes)
    return bytes([code, identifier]) + struct.pack("!H", total) + bytes([23, subtype, 0, 0]) + attrs_bytes


class EapAkaCheckcodeTests(unittest.TestCase):
    def test_checkcode_hashes_concatenated_identity_packets(self):
        req = _make_aka_packet(1, 1, 5, bytes([10, 1, 0, 0]))
        resp = _make_aka_packet(2, 1, 5, bytes([14, 3, 0, 6]) + b"045403" + b"\x00\x00")
        expected = hashlib.sha1(req + resp).digest()
        got = FUNCS["compute_eap_aka_checkcode"]([req, resp])
        self.assertEqual(got, expected)

        attr = FUNCS["encode_eap_aka_checkcode_attr"](got)
        self.assertEqual(len(attr), 24)
        self.assertEqual(attr[:4], bytes([134, 6, 0, 0]))
        self.assertEqual(attr[4:], expected)

        self.assertEqual(FUNCS["verify_eap_aka_checkcode"]([(134, expected)], [req, resp]), "ok")
        self.assertEqual(FUNCS["verify_eap_aka_checkcode"]([(134, b"\x00" * 20)], [req, resp]), "mismatch")
        self.assertEqual(FUNCS["verify_eap_aka_checkcode"]([(134, b"")], []), "ok_empty")
        self.assertEqual(FUNCS["verify_eap_aka_checkcode"]([(134, b"")], [req, resp]), "mismatch")
        self.assertEqual(FUNCS["verify_eap_aka_checkcode"]([], [req, resp]), "absent")


class EapAkaChallengeResponseTests(unittest.TestCase):
    def test_baseline_response_matches_standard_layout_and_validates_mac(self):
        for res_len in (4, 8, 10, 16):
            res = bytes(range(1, res_len + 1))
            pkt = FUNCS["build_eap_aka_challenge_response"](7, res, K_AUT)
            self.assertEqual(pkt[0], 2)
            self.assertEqual(pkt[1], 7)
            self.assertEqual(struct.unpack("!H", pkt[2:4])[0], len(pkt))
            self.assertEqual(len(pkt) % 4, 0)
            self.assertEqual(pkt[4:8], bytes([23, 1, 0, 0]))
            self.assertTrue(FUNCS["verify_eap_aka_mac"](pkt, K_AUT))
            self.assertFalse(FUNCS["verify_eap_aka_mac"](pkt, b"\xff" * 16))
            tampered = bytearray(pkt)
            tampered[10] ^= 0x01
            self.assertFalse(FUNCS["verify_eap_aka_mac"](bytes(tampered), K_AUT))

    def test_response_includes_checkcode_and_result_ind_under_mac(self):
        res = bytes.fromhex("a1b2c3d4e5f60708")
        cc = hashlib.sha1(b"aka-identity-exchange").digest()
        pkt = FUNCS["build_eap_aka_challenge_response"](
            3, res, K_AUT, checkcode=cc, result_ind=True
        )
        self.assertEqual(len(pkt), 8 + 12 + 24 + 4 + 20)
        self.assertEqual(struct.unpack("!H", pkt[2:4])[0], len(pkt))
        self.assertTrue(FUNCS["verify_eap_aka_mac"](pkt, K_AUT))
        summary = FUNCS["format_eap_summary"](pkt)
        self.assertIn("AT_RES", summary)
        self.assertIn("AT_CHECKCODE(len=20)", summary)
        self.assertIn("AT_RESULT_IND", summary)
        self.assertIn("AT_MAC", summary)


class EapAkaNotificationResponseTests(unittest.TestCase):
    def test_protected_notification_includes_valid_mac(self):
        # S=1, P=0 (32768) => protected success notification
        pkt = FUNCS["build_eap_aka_notification_response"](9, 32768, K_AUT)
        self.assertEqual(len(pkt), 28)
        self.assertEqual(pkt[4:8], bytes([23, 12, 0, 0]))
        self.assertTrue(FUNCS["verify_eap_aka_mac"](pkt, K_AUT))

    def test_pre_challenge_notification_omits_mac(self):
        # S=0, P=1 (16384) => unprotected pre-challenge notification
        pkt = FUNCS["build_eap_aka_notification_response"](9, 16384, K_AUT)
        self.assertEqual(pkt, bytes([2, 9, 0, 8, 23, 12, 0, 0]))


class EapSummaryRedactionTests(unittest.TestCase):
    def test_summary_exposes_structure_without_leaking_secrets(self):
        imsi_nai = b"0454031234567890@nai.epc.mnc003.mcc454.3gppnetwork.org"
        id_pkt = bytes([2, 1]) + struct.pack("!H", 5 + len(imsi_nai)) + bytes([1]) + imsi_nai
        id_summary = FUNCS["format_eap_summary"](id_pkt)
        self.assertIn("type=1(Identity)", id_summary)
        self.assertNotIn("454031234567890", id_summary)

        rand_hex = "deadbeefcafebabe0123456789abcdef"
        attrs = (
            bytes([1, 5, 0, 0]) + bytes.fromhex(rand_hex)
            + bytes([134, 1, 0, 0])
            + bytes([12, 1]) + struct.pack("!H", 32768)
            + bytes([11, 5, 0, 0]) + b"\xaa" * 16
        )
        ch_pkt = _make_aka_packet(1, 2, 1, attrs)
        summary = FUNCS["format_eap_summary"](ch_pkt)
        self.assertIn("subtype=1(AKA-Challenge)", summary)
        self.assertIn("AT_RAND", summary)
        self.assertIn("AT_CHECKCODE(empty)", summary)
        self.assertIn("AT_NOTIFICATION(code=32768)", summary)
        self.assertIn("AT_MAC", summary)
        self.assertNotIn("deadbeef", summary)

    def test_malformed_packet_never_raises(self):
        self.assertIn("malformed", FUNCS["format_eap_summary"](b""))
        bad_attr = _make_aka_packet(1, 1, 1, bytes([1, 0, 0, 0]))
        self.assertIn("malformed", FUNCS["format_eap_summary"](bad_attr))


class StateMachineWiringTests(unittest.TestCase):
    def test_requests_permanent_eap_identity_scans_all_attributes(self):
        self.assertTrue(FUNCS["requests_permanent_eap_identity"]([(136, 0), (10, 0)]))

    def test_start_ike_allows_multiple_repeat_rounds(self):
        start_ike = next(
            node for cls in TREE.body if isinstance(cls, ast.ClassDef)
            for node in cls.body
            if isinstance(node, ast.FunctionDef) and node.name == "start_ike"
        )
        while_nodes = [n for n in ast.walk(start_ike) if isinstance(n, ast.While)]
        self.assertGreaterEqual(len(while_nodes), 4)


def _load_state_machine():
    wanted_methods = {
        "state_2",
        "state_3",
        "decode_payload_type_eap",
        "decode_eap_attributes",
        "encode_eap_at_identity",
        "encode_payload_type_eap",
        "get_eap_aka_attribute_value",
        "eap_keys_calculation",
    }
    wanted_top = WANTED_FUNCS | {"build_eap_identity_response", "sha1_dss", "fromHex", "toHex"}
    ns = {
        "struct": struct,
        "hashlib": hashlib,
        "hexlify": hexlify,
        "unhexlify": unhexlify,
        "_stdlib_hmac": _stdlib_hmac,
        "hashes": hashes,
        "hmac": crypto_hmac,
    }
    for node in TREE.body:
        if isinstance(node, ast.Assign):
            try:
                value = ast.literal_eval(node.value)
            except (TypeError, ValueError):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    ns[target.id] = value
    top_defs = [
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted_top
    ]
    cls = next(n for n in TREE.body if isinstance(n, ast.ClassDef) and n.name == "swu")
    method_defs = [
        node for node in cls.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted_methods
    ]
    exec(compile(ast.Module(body=top_defs + method_defs, type_ignores=[]), str(SOURCE), "exec"), ns)  # noqa: S102
    return ns, wanted_methods


SM_NS, SM_METHODS = _load_state_machine()


def _sign_server_aka(code, identifier, subtype, attrs_without_mac, k_aut):
    attrs = attrs_without_mac + bytes([11, 5, 0, 0]) + bytes(16)
    pkt = _make_aka_packet(code, identifier, subtype, attrs)
    mac = _stdlib_hmac.new(k_aut, pkt, hashlib.sha1).digest()[:16]
    return pkt[:-16] + mac


class EapAkaStateMachineEndToEndTests(unittest.TestCase):
    IMSI = "001010123456789"
    MCC = "454"
    MNC = "003"
    RES_HEX = "a1b2c3d4e5f60708"
    CK_HEX = "11223344556677889900aabbccddeeff"
    IK_HEX = "ffeeddccbbaa00998877665544332211"

    def _make_harness(self, responder, sim_answers=None):
        logs = []
        sent_eap = []
        sim_queue = list(sim_answers) if sim_answers is not None else [
            (self.RES_HEX, self.CK_HEX, self.IK_HEX)
        ]

        def fake_return_res_ck_ik(_port, _rand, _autn):
            return sim_queue.pop(0)

        SM_NS["swu_log"] = lambda msg: logs.append(str(msg))
        SM_NS["return_res_ck_ik"] = fake_return_res_ck_ik

        class Harness:
            pass

        h = Harness()
        for name in SM_METHODS:
            setattr(h, name, types.MethodType(SM_NS[name], h))

        nai = "0" + self.IMSI + "@nai.epc.mnc" + self.MNC + ".mcc" + self.MCC + ".3gppnetwork.org"
        h.imsi = self.IMSI
        h.mcc = self.MCC
        h.mnc = self.MNC
        h.com_port = "0"
        h.message_id_request = 0
        h.identification_initiator = (SM_NS["ID_RFC822_ADDR"], nai)
        h.device_identity_requested = False
        h.device_identity_type = None
        h.next_reauth_id = None
        h._last_raw_eap = b""
        h._aka_identity_packets = []
        h._protected_success_expected = False
        h.eap_payload_response = b""
        h.negotiated_prf = SM_NS["PRF_HMAC_SHA2_256"]
        h.prf_function = {SM_NS["PRF_HMAC_SHA2_256"]: hashes.SHA256()}
        h.SK_PI = b"\x33" * 32
        h.AUTH_SA_INIT_packet = b"init-bytes"
        h.nounce_received = b"\x44" * 16
        h.AUTH_payload = b""

        h.create_IKE_AUTH = lambda: ("IKE_AUTH_INIT", None)
        h.create_IKE_AUTH_EAP_IDENTITY = lambda: ("IKE_AUTH_EAP", h.encode_payload_type_eap())
        h.create_IKE_AUTH_2 = lambda: ("IKE_AUTH_2", h.encode_payload_type_eap())

        def fake_send_await(packet):
            kind, eap_bytes = packet
            if eap_bytes is not None:
                sent_eap.append(eap_bytes)
            reply_raw_eap = responder(kind, eap_bytes)
            decoded_eap = h.decode_payload_type_eap(reply_raw_eap)
            h.ike_decoded_header = {"exchange_type": SM_NS["IKE_AUTH"]}
            h.decoded_payload = [[SM_NS["SK"], [[SM_NS["EAP"], decoded_eap]]]]
            return True

        h._send_request_await_response = fake_send_await
        _, k_aut, _, _, _ = h.eap_keys_calculation(
            bytes.fromhex(self.CK_HEX), bytes.fromhex(self.IK_HEX)
        )
        return h, k_aut, sent_eap, logs

    def test_standard_carrier_flow_without_checkcode_or_result_ind(self):
        rand = b"\x10" * 16
        autn = b"\x20" * 16
        step = {"n": 0}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn
                return _sign_server_aka(1, 1, 1, attrs, k_aut)
            self.assertEqual(kind, "IKE_AUTH_2")
            self.assertTrue(FUNCS["verify_eap_aka_mac"](eap_bytes, k_aut))
            summary = FUNCS["format_eap_summary"](eap_bytes)
            self.assertNotIn("AT_CHECKCODE", summary)
            self.assertNotIn("AT_RESULT_IND", summary)
            return bytes([3, 1, 0, 4])

        h, k_aut, sent_eap, logs = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["OK"], ""))
        self.assertEqual(len(h.AUTH_payload), 32)
        self.assertTrue(any("server_mac=True server_checkcode=absent echo_checkcode=False echo_result_ind=False" in m for m in logs))

    def test_aka_identity_checkcode_and_protected_success_notification_end_to_end(self):
        rand = b"\x11" * 16
        autn = b"\x22" * 16
        id_req = _make_aka_packet(1, 1, 5, bytes([10, 1, 0, 0]))
        step = {"n": 0}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                return id_req
            if step["n"] == 2:
                self.assertEqual(kind, "IKE_AUTH_EAP")
                cc = hashlib.sha1(id_req + eap_bytes).digest()
                attrs = (
                    bytes([1, 5, 0, 0]) + rand
                    + bytes([2, 5, 0, 0]) + autn
                    + bytes([134, 6, 0, 0]) + cc
                    + bytes([135, 1, 0, 0])
                )
                return _sign_server_aka(1, 2, 1, attrs, k_aut)
            if step["n"] == 3:
                self.assertEqual(kind, "IKE_AUTH_2")
                self.assertTrue(FUNCS["verify_eap_aka_mac"](eap_bytes, k_aut))
                summary = FUNCS["format_eap_summary"](eap_bytes)
                self.assertIn("AT_CHECKCODE(len=20)", summary)
                self.assertIn("AT_RESULT_IND", summary)
                notif_attrs = bytes([12, 1]) + struct.pack("!H", 32768)
                return _sign_server_aka(1, 3, 12, notif_attrs, k_aut)
            # step 4: client answered protected AKA-Notification with AT_MAC
            self.assertEqual(len(eap_bytes), 28)
            self.assertTrue(FUNCS["verify_eap_aka_mac"](eap_bytes, k_aut))
            return bytes([3, 3, 0, 4])

        h, k_aut, sent_eap, logs = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["REPEAT_STATE"], "EAP IDENTITY REQUESTED"))
        self.assertEqual(h.state_2(retry=True), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["REPEAT_STATE"], "AKA_Notification_Success"))
        self.assertEqual(h.state_3(), (SM_NS["OK"], ""))
        self.assertEqual(len(h.AUTH_payload), 32)
        self.assertTrue(any("server_mac=True server_checkcode=ok echo_checkcode=True echo_result_ind=True" in m for m in logs))
        self.assertTrue(any("EAP AKA-Notification: code=32768 success=True protected=True server_mac=True" in m for m in logs))

    def test_bare_rfc3748_identity_does_not_pollute_checkcode_packets(self):
        rand = b"\x12" * 16
        autn = b"\x23" * 16
        step = {"n": 0}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                return bytes([1, 1, 0, 5, 1])
            if step["n"] == 2:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn + bytes([134, 1, 0, 0])
                return _sign_server_aka(1, 2, 1, attrs, k_aut)
            self.assertTrue(FUNCS["verify_eap_aka_mac"](eap_bytes, k_aut))
            self.assertNotIn("AT_CHECKCODE", FUNCS["format_eap_summary"](eap_bytes))
            return bytes([3, 2, 0, 4])

        h, k_aut, sent_eap, logs = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["REPEAT_STATE"], "EAP IDENTITY REQUESTED"))
        self.assertEqual(h._aka_identity_packets, [])
        self.assertEqual(h.state_2(retry=True), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["OK"], ""))
        self.assertTrue(any("server_checkcode=ok_empty echo_checkcode=False" in m for m in logs))

    def test_identity_followed_by_sync_failure_then_challenge_preserves_checkcode(self):
        rand = b"\x13" * 16
        autn = b"\x24" * 16
        auts_hex = "0102030405060708090a0b0c0d0e"
        id_req = _make_aka_packet(1, 1, 5, bytes([13, 1, 0, 0]))
        step = {"n": 0}
        saved_cc = {}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                return id_req
            if step["n"] == 2:
                saved_cc["val"] = hashlib.sha1(id_req + eap_bytes).digest()
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn
                return _sign_server_aka(1, 2, 1, attrs, k_aut)
            if step["n"] == 3:
                self.assertIn("AKA-Sync-Failure", FUNCS["format_eap_summary"](eap_bytes))
                attrs = (
                    bytes([1, 5, 0, 0]) + rand
                    + bytes([2, 5, 0, 0]) + autn
                    + bytes([134, 6, 0, 0]) + saved_cc["val"]
                )
                return _sign_server_aka(1, 3, 1, attrs, k_aut)
            self.assertIn("AT_CHECKCODE(len=20)", FUNCS["format_eap_summary"](eap_bytes))
            self.assertTrue(FUNCS["verify_eap_aka_mac"](eap_bytes, k_aut))
            return bytes([3, 3, 0, 4])

        h, k_aut, sent_eap, logs = self._make_harness(
            responder,
            sim_answers=[(auts_hex, None, None), (self.RES_HEX, self.CK_HEX, self.IK_HEX)],
        )
        self.assertEqual(h.state_2(retry=False), (SM_NS["REPEAT_STATE"], "EAP IDENTITY REQUESTED"))
        self.assertEqual(h.state_2(retry=True), (SM_NS["REPEAT_STATE"], "SYNC FAILURE"))
        self.assertEqual(h.state_2(retry=True), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["OK"], ""))

    def test_mismatched_server_mac_and_eap_failure_are_logged_cleanly(self):
        rand = b"\x14" * 16
        autn = b"\x25" * 16
        step = {"n": 0}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn
                return _sign_server_aka(1, 1, 1, attrs, b"\x99" * 16)
            return bytes([4, 1, 0, 4])

        h, k_aut, sent_eap, logs = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["OTHER_ERROR"], "EAP FAILURE"))
        self.assertTrue(any("server_mac=False" in m for m in logs))
        self.assertTrue(any("received EAP: code=4(Failure)" in m for m in logs))
        joined = "\n".join(logs)
        self.assertNotIn(self.IMSI, joined)
        self.assertNotIn(self.RES_HEX, joined)


if __name__ == "__main__":
    unittest.main()
