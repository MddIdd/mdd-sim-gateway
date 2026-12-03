"""RFC 4187 EAP-AKA protocol helpers and redaction-safe diagnostics in engine/swu_ike.py."""
import ast
from binascii import hexlify, unhexlify
import hashlib
import hmac as _stdlib_hmac
import random
import struct
import types
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import hashes, hmac as crypto_hmac
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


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
    "build_eap_aka_client_error",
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
    "AKA_Client_Error",
    "AT_RAND",
    "AT_AUTN",
    "AT_RES",
    "AT_PERMANENT_ID_REQ",
    "AT_MAC",
    "AT_NOTIFICATION",
    "AT_ANY_ID_REQ",
    "AT_IDENTITY",
    "AT_FULLAUTH_ID_REQ",
    "AT_CLIENT_ERROR_CODE",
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
        "_send_eap_client_error_and_abort",
        "_prepare_aka_challenge_response",
        "_handle_aka_notification",
        "state_2",
        "state_3",
        "decode_payload_type_eap",
        "decode_eap_attributes",
        "encode_eap_at_identity",
        "encode_payload_type_eap",
        "get_eap_aka_attribute_value",
        "eap_keys_calculation",
        "eap_keys_calculation_fast_reauth",
        "return_random_bytes",
    }
    wanted_top = WANTED_FUNCS | {"build_eap_identity_response", "sha1_dss", "fromHex", "toHex"}
    ns = {
        "struct": struct,
        "hashlib": hashlib,
        "hexlify": hexlify,
        "unhexlify": unhexlify,
        "random": random,
        "_stdlib_hmac": _stdlib_hmac,
        "hashes": hashes,
        "hmac": crypto_hmac,
        "Cipher": Cipher,
        "algorithms": algorithms,
        "modes": modes,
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


def _make_server_reauth(
    identifier,
    k_encr,
    k_aut,
    counter,
    nonce_s,
    iv=None,
    mac_key=None,
    next_reauth_id=None,
    checkcode=None,
):
    iv = iv if iv is not None else b"\x5a" * 16
    inner_parts = [
        bytes([19, 1]) + struct.pack("!H", counter),
        bytes([21, 5, 0, 0]) + nonce_s,
    ]
    if next_reauth_id is not None:
        id_bytes = next_reauth_id.encode("utf-8")
        full_len = 4 + len(id_bytes)
        pad = (4 - (full_len % 4)) % 4
        at_len = (full_len + pad) // 4
        inner_parts.append(
            bytes([133, at_len]) + struct.pack("!H", len(id_bytes)) + id_bytes + (b"\x00" * pad)
        )
    inner = b"".join(inner_parts)
    rem = len(inner) % 16
    if rem != 0:
        pad_total = 16 - rem
        inner += bytes([6, pad_total // 4]) + b"\x00" * (pad_total - 2)
    enc = Cipher(algorithms.AES(k_encr), modes.CBC(iv)).encryptor()
    encr_data = enc.update(inner) + enc.finalize()
    attrs = (
        bytes([129, 5, 0, 0]) + iv
        + bytes([130, 1 + len(encr_data) // 4, 0, 0]) + encr_data
    )
    if checkcode is not None:
        attrs += FUNCS["encode_eap_aka_checkcode_attr"](checkcode)
    return _sign_server_aka(1, identifier, 13, attrs, mac_key if mac_key is not None else k_aut)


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
        h.current_counter = None
        h.KENCR = b""
        h.KAUT = b""
        h.MK = b""
        h._last_raw_eap = b""
        h._aka_identity_packets = []
        h._aka_identity_ids = set()
        h._aka_authenticated = False
        h._protected_success_expected = False
        h._protected_success_received = False
        h._aka_notification_failed = False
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
        self.assertTrue(any("EAP AKA-Notification (state_3): code=32768 success=True protected=True server_mac=True" in m for m in logs))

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

    def test_mismatched_server_mac_sends_client_error_without_res_or_auth(self):
        rand = b"\x14" * 16
        autn = b"\x25" * 16
        step = {"n": 0}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn
                return _sign_server_aka(1, 5, 1, attrs, b"\x99" * 16)
            return bytes([4, 5, 0, 4])

        h, k_aut, sent_eap, logs = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["OTHER_ERROR"], "EAP CHALLENGE MAC INVALID"))
        self.assertEqual(len(sent_eap), 1)
        self.assertEqual(sent_eap[0], FUNCS["build_eap_aka_client_error"](5, 0))
        self.assertNotIn("AT_RES", FUNCS["format_eap_summary"](sent_eap[0]))
        self.assertNotIn(bytes.fromhex(self.RES_HEX), sent_eap[0])
        self.assertFalse(h._aka_authenticated)
        self.assertEqual(h.AUTH_payload, b"")
        joined = "\n".join(logs)
        self.assertIn("server_mac=False", joined)
        self.assertNotIn(self.IMSI, joined)
        self.assertNotIn(self.RES_HEX, joined)

    def test_checkcode_mismatch_rejects_with_client_error_while_absent_checkcode_succeeds(self):
        rand = b"\x15" * 16
        autn = b"\x26" * 16
        id_req = _make_aka_packet(1, 1, 5, bytes([10, 1, 0, 0]))

        # Case A: server sends AT_CHECKCODE with wrong digest -> must send AKA-Client-Error(0), no RES, no AUTH
        step_a = {"n": 0}

        def responder_bad_cc(kind, eap_bytes):
            step_a["n"] += 1
            if step_a["n"] == 1:
                return id_req
            if step_a["n"] == 2:
                attrs = (
                    bytes([1, 5, 0, 0]) + rand
                    + bytes([2, 5, 0, 0]) + autn
                    + bytes([134, 6, 0, 0]) + (b"\xaa" * 20)
                )
                return _sign_server_aka(1, 2, 1, attrs, k_aut_a)
            return bytes([4, 2, 0, 4])

        ha, k_aut_a, sent_a, _ = self._make_harness(responder_bad_cc)
        self.assertEqual(ha.state_2(retry=False), (SM_NS["REPEAT_STATE"], "EAP IDENTITY REQUESTED"))
        self.assertEqual(ha.state_2(retry=True), (SM_NS["OTHER_ERROR"], "EAP CHALLENGE CHECKCODE MISMATCH"))
        self.assertEqual(sent_a[-1], FUNCS["build_eap_aka_client_error"](2, 0))
        self.assertNotIn("AT_RES", FUNCS["format_eap_summary"](sent_a[-1]))
        self.assertEqual(ha.AUTH_payload, b"")

        # Case B: server omits AT_CHECKCODE after AKA-Identity -> allowed per RFC 4187 §10.13
        step_b = {"n": 0}

        def responder_no_cc(kind, eap_bytes):
            step_b["n"] += 1
            if step_b["n"] == 1:
                return id_req
            if step_b["n"] == 2:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn
                return _sign_server_aka(1, 2, 1, attrs, k_aut_b)
            self.assertIn("AT_RES", FUNCS["format_eap_summary"](eap_bytes))
            self.assertNotIn("AT_CHECKCODE", FUNCS["format_eap_summary"](eap_bytes))
            return bytes([3, 2, 0, 4])

        hb, k_aut_b, _, logs_b = self._make_harness(responder_no_cc)
        self.assertEqual(hb.state_2(retry=False), (SM_NS["REPEAT_STATE"], "EAP IDENTITY REQUESTED"))
        self.assertEqual(hb.state_2(retry=True), (SM_NS["OK"], ""))
        self.assertEqual(hb.state_3(), (SM_NS["OK"], ""))
        self.assertEqual(len(hb.AUTH_payload), 32)
        self.assertTrue(any("server_checkcode=absent echo_checkcode=False" in m for m in logs_b))

    def test_result_ind_negotiated_rejects_plain_eap_success_without_protected_notification(self):
        rand = b"\x16" * 16
        autn = b"\x27" * 16
        step = {"n": 0}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn + bytes([135, 1, 0, 0])
                return _sign_server_aka(1, 1, 1, attrs, k_aut)
            # Server skips protected AKA-Notification(32768) and sends plain EAP-Success
            return bytes([3, 1, 0, 4])

        h, k_aut, _, _ = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["OTHER_ERROR"], "EAP SUCCESS WITHOUT PROTECTED NOTIFICATION"))
        self.assertEqual(h.AUTH_payload, b"")

    def test_protected_notification_with_bad_mac_sends_client_error_and_blocks_auth(self):
        rand = b"\x17" * 16
        autn = b"\x28" * 16
        step = {"n": 0}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn + bytes([135, 1, 0, 0])
                return _sign_server_aka(1, 1, 1, attrs, k_aut)
            if step["n"] == 2:
                notif_attrs = bytes([12, 1]) + struct.pack("!H", 32768)
                return _sign_server_aka(1, 2, 12, notif_attrs, b"\x77" * 16)
            return bytes([4, 2, 0, 4])

        h, k_aut, sent_eap, _ = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["OTHER_ERROR"], "EAP NOTIFICATION MAC INVALID"))
        self.assertEqual(sent_eap[-1], FUNCS["build_eap_aka_client_error"](2, 0))
        self.assertFalse(h._protected_success_received)
        self.assertEqual(h.AUTH_payload, b"")

    def test_state_2_and_state_3_share_notification_phase_and_integrity_rules(self):
        # Pre-challenge protected notification in state_2 must be rejected with AKA-Client-Error(0)
        step = {"n": 0}

        def responder_early_protected(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                notif_attrs = bytes([12, 1]) + struct.pack("!H", 32768)
                return _sign_server_aka(1, 4, 12, notif_attrs, b"\x55" * 16)
            return bytes([4, 4, 0, 4])

        h1, _, sent_1, _ = self._make_harness(responder_early_protected)
        self.assertEqual(h1.state_2(retry=False), (SM_NS["OTHER_ERROR"], "EAP NOTIFICATION UNEXPECTED PROTECTED"))
        self.assertEqual(sent_1[-1], FUNCS["build_eap_aka_client_error"](4, 0))
        self.assertEqual(h1.AUTH_payload, b"")

        # Unprotected pre-challenge failure notification (P=1, S=0, 16384):
        # production start_ike loops back into state_2(retry=True).
        # 1) Server follows with EAP-Failure -> cleanly terminates with OTHER_ERROR.
        step2a = {"n": 0}

        def responder_pre_fail_eap_failure(kind, eap_bytes):
            step2a["n"] += 1
            if step2a["n"] == 1:
                return _make_aka_packet(1, 6, 12, bytes([12, 1]) + struct.pack("!H", 16384))
            self.assertEqual(eap_bytes, bytes([2, 6, 0, 8, 23, 12, 0, 0]))
            return bytes([4, 6, 0, 4])

        h2a, _, _, _ = self._make_harness(responder_pre_fail_eap_failure)
        self.assertEqual(h2a.state_2(retry=False), (SM_NS["REPEAT_STATE"], "AKA_Notification(16384)"))
        self.assertTrue(h2a._aka_notification_failed)
        self.assertEqual(h2a.state_2(retry=True), (SM_NS["OTHER_ERROR"], "EAP FAILURE"))
        self.assertEqual(h2a.AUTH_payload, b"")

        # 2) Server illegally tries to continue with AKA-Challenge after failure notification ->
        # state_2(retry=True) MUST reject without sending AT_RES or clearing failure state.
        step2b = {"n": 0}

        def responder_pre_fail_then_challenge(kind, eap_bytes):
            step2b["n"] += 1
            if step2b["n"] == 1:
                return _make_aka_packet(1, 6, 12, bytes([12, 1]) + struct.pack("!H", 16384))
            attrs = bytes([1, 5, 0, 0]) + (b"\x19" * 16) + bytes([2, 5, 0, 0]) + (b"\x2a" * 16)
            return _sign_server_aka(1, 7, 1, attrs, k_aut_2b)

        h2b, k_aut_2b, sent_2b, _ = self._make_harness(responder_pre_fail_then_challenge)
        self.assertEqual(h2b.state_2(retry=False), (SM_NS["REPEAT_STATE"], "AKA_Notification(16384)"))
        self.assertEqual(h2b.state_2(retry=True), (SM_NS["OTHER_ERROR"], "EAP MESSAGE AFTER FAILURE NOTIFICATION"))
        self.assertTrue(h2b._aka_notification_failed)
        self.assertFalse(h2b._aka_authenticated)
        self.assertEqual(len(sent_2b), 1)  # only the 8B notification response was sent, never AT_RES
        self.assertEqual(h2b.AUTH_payload, b"")

        # Protected success notification when AT_RESULT_IND was NOT negotiated must be rejected
        rand = b"\x18" * 16
        autn = b"\x29" * 16
        step3 = {"n": 0}

        def responder_unsolicited_success_notif(kind, eap_bytes):
            step3["n"] += 1
            if step3["n"] == 1:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn
                return _sign_server_aka(1, 1, 1, attrs, k_aut_3)
            if step3["n"] == 2:
                notif_attrs = bytes([12, 1]) + struct.pack("!H", 32768)
                return _sign_server_aka(1, 2, 12, notif_attrs, k_aut_3)
            return bytes([4, 2, 0, 4])

        h3, k_aut_3, sent_3, _ = self._make_harness(responder_unsolicited_success_notif)
        self.assertEqual(h3.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertEqual(h3.state_3(), (SM_NS["OTHER_ERROR"], "EAP NOTIFICATION INVALID SUCCESS"))
        self.assertEqual(sent_3[-1], FUNCS["build_eap_aka_client_error"](2, 0))
        self.assertEqual(h3.AUTH_payload, b"")

    def test_post_auth_unprotected_p1_notification_is_rejected_with_client_error(self):
        rand = b"\x1a" * 16
        autn = b"\x2b" * 16
        step = {"n": 0}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn
                return _sign_server_aka(1, 1, 1, attrs, k_aut)
            if step["n"] == 2:
                # RFC 4187 §6.1 / §10.19: P=1 (16384) is forbidden after AKA authentication
                return _make_aka_packet(1, 2, 12, bytes([12, 1]) + struct.pack("!H", 16384))
            return bytes([4, 2, 0, 4])

        h, k_aut, sent_eap, _ = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["OTHER_ERROR"], "EAP NOTIFICATION UNPROTECTED AFTER AUTH"))
        self.assertEqual(sent_eap[-1], FUNCS["build_eap_aka_client_error"](2, 0))
        self.assertEqual(h.AUTH_payload, b"")

    def test_state_3_unhandled_aka_subtype_never_returns_ok(self):
        rand = b"\x1b" * 16
        autn = b"\x2c" * 16
        for bad_subtype in (5, 99):
            step = {"n": 0}

            def responder(kind, eap_bytes, subtype=bad_subtype):
                step["n"] += 1
                if step["n"] == 1:
                    attrs = bytes([1, 5, 0, 0]) + rand + bytes([2, 5, 0, 0]) + autn
                    return _sign_server_aka(1, 1, 1, attrs, k_aut)
                return _make_aka_packet(1, 2, subtype, bytes([10, 1, 0, 0]))

            h, k_aut, _, _ = self._make_harness(responder)
            self.assertEqual(h.state_2(retry=False), (SM_NS["OK"], ""))
            rc, msg = h.state_3()
            self.assertEqual(rc, SM_NS["MANDATORY_INFORMATION_MISSING"])
            self.assertIn("UNHANDLED EAP PAYLOAD", msg)
            self.assertEqual(h.AUTH_payload, b"")

    def test_fast_reauth_mac_verification_and_counter_too_small_handling(self):
        nonce_s = b"\x77" * 16

        # Case A: Bad AT_MAC on AKA-Reauthentication -> sends AKA-Client-Error(0), never authenticates
        step_a = {"n": 0}

        def responder_bad_mac(kind, eap_bytes):
            step_a["n"] += 1
            if step_a["n"] == 1:
                return _make_server_reauth(
                    3, k_encr_a, k_aut_a, counter=2, nonce_s=nonce_s, mac_key=b"\x88" * 16
                )
            return bytes([4, 3, 0, 4])

        ha, k_aut_a, sent_a, _ = self._make_harness(responder_bad_mac)
        k_encr_a, _, _, _, mk_a = ha.eap_keys_calculation(
            bytes.fromhex(self.CK_HEX), bytes.fromhex(self.IK_HEX)
        )
        ha.KENCR, ha.KAUT, ha.MK = k_encr_a, k_aut_a, mk_a
        self.assertEqual(ha.state_2(retry=False), (SM_NS["OTHER_ERROR"], "EAP REAUTH MAC INVALID"))
        self.assertEqual(sent_a[-1], FUNCS["build_eap_aka_client_error"](3, 0))
        self.assertFalse(ha._aka_authenticated)
        self.assertEqual(ha.AUTH_payload, b"")

        # Case B: Valid AT_MAC, COUNTER <= current_counter with new AT_NEXT_REAUTH_ID ->
        # sends AT_COUNTER_TOO_SMALL, stays unauthenticated, and MUST NOT overwrite
        # next_reauth_id, current_counter, or session keys (RFC 4187 §5.5).
        step_b = {"n": 0}

        def responder_counter_small(kind, eap_bytes):
            step_b["n"] += 1
            if step_b["n"] == 1:
                return _make_server_reauth(
                    4,
                    k_encr_b,
                    k_aut_b,
                    counter=5,
                    nonce_s=nonce_s,
                    next_reauth_id="4reauth-new@nai.epc.mnc003.mcc454.3gppnetwork.org",
                )
            # Server illegally sends EAP-Success despite AT_COUNTER_TOO_SMALL
            return bytes([3, 4, 0, 4])

        hb, k_aut_b, _, _ = self._make_harness(responder_counter_small)
        k_encr_b, _, msk_b, emsk_b, mk_b = hb.eap_keys_calculation(
            bytes.fromhex(self.CK_HEX), bytes.fromhex(self.IK_HEX)
        )
        hb.KENCR, hb.KAUT, hb.MSK, hb.EMSK, hb.MK = k_encr_b, k_aut_b, msk_b, emsk_b, mk_b
        hb.XKEY = b"\xaa" * 20
        hb.current_counter = 5
        hb.next_reauth_id = "4reauth-old@nai.epc.mnc003.mcc454.3gppnetwork.org"
        self.assertEqual(hb.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertFalse(hb._aka_authenticated)
        self.assertEqual(hb.current_counter, 5)
        self.assertEqual(hb.next_reauth_id, "4reauth-old@nai.epc.mnc003.mcc454.3gppnetwork.org")
        self.assertEqual(hb.MSK, msk_b)
        self.assertEqual(hb.EMSK, emsk_b)
        self.assertEqual(hb.XKEY, b"\xaa" * 20)
        self.assertEqual(hb.state_3(), (SM_NS["OTHER_ERROR"], "EAP SUCCESS BEFORE AKA AUTH"))
        self.assertEqual(hb.AUTH_payload, b"")

        # Case B2: First fast re-authentication (current_counter is None) with COUNTER=0
        # MUST be rejected as AT_COUNTER_TOO_SMALL per RFC 4187 §5.1 (first counter >= 1).
        step_b2 = {"n": 0}

        def responder_counter_zero(kind, eap_bytes):
            step_b2["n"] += 1
            if step_b2["n"] == 1:
                return _make_server_reauth(
                    6,
                    k_encr_b2,
                    k_aut_b2,
                    counter=0,
                    nonce_s=nonce_s,
                    next_reauth_id="4reauth-zero@nai.epc.mnc003.mcc454.3gppnetwork.org",
                )
            return bytes([3, 6, 0, 4])

        hb2, k_aut_b2, _, _ = self._make_harness(responder_counter_zero)
        k_encr_b2, _, msk_b2, emsk_b2, mk_b2 = hb2.eap_keys_calculation(
            bytes.fromhex(self.CK_HEX), bytes.fromhex(self.IK_HEX)
        )
        hb2.KENCR, hb2.KAUT, hb2.MSK, hb2.EMSK, hb2.MK = k_encr_b2, k_aut_b2, msk_b2, emsk_b2, mk_b2
        hb2.current_counter = None
        hb2.next_reauth_id = "4reauth-init@nai.epc.mnc003.mcc454.3gppnetwork.org"
        self.assertEqual(hb2.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertFalse(hb2._aka_authenticated)
        self.assertIsNone(hb2.current_counter)
        self.assertEqual(hb2.next_reauth_id, "4reauth-init@nai.epc.mnc003.mcc454.3gppnetwork.org")
        self.assertEqual(hb2.MSK, msk_b2)
        self.assertEqual(hb2.EMSK, emsk_b2)
        self.assertEqual(hb2.state_3(), (SM_NS["OTHER_ERROR"], "EAP SUCCESS BEFORE AKA AUTH"))
        self.assertEqual(hb2.AUTH_payload, b"")

        # Case B3: Fast re-authentication with mismatched AT_CHECKCODE MUST send AKA-Client-Error(0)
        # before decrypting or updating any state (RFC 4187 §9.7 / §10.13).
        step_b3 = {"n": 0}

        def responder_bad_reauth_cc(kind, eap_bytes):
            step_b3["n"] += 1
            if step_b3["n"] == 1:
                return _make_server_reauth(
                    7,
                    k_encr_b3,
                    k_aut_b3,
                    counter=6,
                    nonce_s=nonce_s,
                    next_reauth_id="4reauth-tampered@nai.epc.mnc003.mcc454.3gppnetwork.org",
                    checkcode=b"\xbb" * 20,
                )
            return bytes([4, 7, 0, 4])

        hb3, k_aut_b3, sent_b3, _ = self._make_harness(responder_bad_reauth_cc)
        k_encr_b3, _, msk_b3, emsk_b3, mk_b3 = hb3.eap_keys_calculation(
            bytes.fromhex(self.CK_HEX), bytes.fromhex(self.IK_HEX)
        )
        hb3.KENCR, hb3.KAUT, hb3.MSK, hb3.EMSK, hb3.MK = k_encr_b3, k_aut_b3, msk_b3, emsk_b3, mk_b3
        hb3.current_counter = 5
        hb3.next_reauth_id = "4reauth-keep@nai.epc.mnc003.mcc454.3gppnetwork.org"
        self.assertEqual(hb3.state_2(retry=False), (SM_NS["OTHER_ERROR"], "EAP REAUTH CHECKCODE MISMATCH"))
        self.assertEqual(sent_b3[-1], FUNCS["build_eap_aka_client_error"](7, 0))
        self.assertFalse(hb3._aka_authenticated)
        self.assertEqual(hb3.current_counter, 5)
        self.assertEqual(hb3.next_reauth_id, "4reauth-keep@nai.epc.mnc003.mcc454.3gppnetwork.org")
        self.assertEqual(hb3.MSK, msk_b3)
        self.assertEqual(hb3.AUTH_payload, b"")

        # Case C: Valid AT_MAC, absent AT_CHECKCODE, and COUNTER > current_counter ->
        # updates next_reauth_id/counter/keys, marks authenticated, and accepts EAP-Success
        step_c = {"n": 0}

        def responder_reauth_ok(kind, eap_bytes):
            step_c["n"] += 1
            if step_c["n"] == 1:
                return _make_server_reauth(
                    5,
                    k_encr_c,
                    k_aut_c,
                    counter=6,
                    nonce_s=nonce_s,
                    next_reauth_id="4reauth-next@nai.epc.mnc003.mcc454.3gppnetwork.org",
                )
            return bytes([3, 5, 0, 4])

        hc, k_aut_c, _, _ = self._make_harness(responder_reauth_ok)
        k_encr_c, _, _, _, mk_c = hc.eap_keys_calculation(
            bytes.fromhex(self.CK_HEX), bytes.fromhex(self.IK_HEX)
        )
        hc.KENCR, hc.KAUT, hc.MK = k_encr_c, k_aut_c, mk_c
        hc.current_counter = 5
        self.assertEqual(hc.state_2(retry=False), (SM_NS["OK"], ""))
        self.assertTrue(hc._aka_authenticated)
        self.assertEqual(hc.current_counter, 6)
        self.assertEqual(hc.next_reauth_id, "4reauth-next@nai.epc.mnc003.mcc454.3gppnetwork.org")
        self.assertEqual(hc.state_3(), (SM_NS["OK"], ""))
        self.assertEqual(len(hc.AUTH_payload), 32)

    def test_retransmitted_aka_identity_not_double_counted_in_checkcode(self):
        rand = b"\x1c" * 16
        autn = b"\x2d" * 16
        id_req = _make_aka_packet(1, 1, 5, bytes([10, 1, 0, 0]))
        step = {"n": 0}
        first_id_resp = {}

        def responder(kind, eap_bytes):
            step["n"] += 1
            if step["n"] == 1:
                return id_req
            if step["n"] == 2:
                first_id_resp["pkt"] = eap_bytes
                # Retransmit the exact same AKA-Identity request (same EAP Identifier=1)
                return id_req
            if step["n"] == 3:
                # Server computes AT_CHECKCODE over a single (req, resp) round per RFC 4187 §10.13
                cc = hashlib.sha1(id_req + first_id_resp["pkt"]).digest()
                attrs = (
                    bytes([1, 5, 0, 0]) + rand
                    + bytes([2, 5, 0, 0]) + autn
                    + bytes([134, 6, 0, 0]) + cc
                )
                return _sign_server_aka(1, 2, 1, attrs, k_aut)
            self.assertIn("AT_CHECKCODE(len=20)", FUNCS["format_eap_summary"](eap_bytes))
            self.assertTrue(FUNCS["verify_eap_aka_mac"](eap_bytes, k_aut))
            return bytes([3, 2, 0, 4])

        h, k_aut, _, logs = self._make_harness(responder)
        self.assertEqual(h.state_2(retry=False), (SM_NS["REPEAT_STATE"], "EAP IDENTITY REQUESTED"))
        self.assertEqual(h.state_2(retry=True), (SM_NS["REPEAT_STATE"], "EAP IDENTITY REQUESTED"))
        self.assertEqual(len(h._aka_identity_packets), 2)  # NOT 4
        self.assertEqual(h.state_2(retry=True), (SM_NS["OK"], ""))
        self.assertEqual(h.state_3(), (SM_NS["OK"], ""))
        self.assertEqual(len(h.AUTH_payload), 32)
        self.assertTrue(any("server_checkcode=ok echo_checkcode=True" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
