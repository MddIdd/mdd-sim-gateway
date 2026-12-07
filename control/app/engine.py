"""
engine.py - Per-SIM engine container lifecycle via the Docker SDK.

Each instance runs one `mdd-sim-gateway/engine` container that owns its ePDG tunnel + Asterisk.
The manager renders instance.json, starts/stops/recreates the container with the right
mounts/caps/ports, and reads the engine's runtime status files (bind-mounted run dir):
the swu_ike daemon publishes swu_status.json {state: CONNECTED} for tunnel state.

PC/SC: engine containers are pcscd CLIENTS — they mount the HOST pcscd socket (/run/pcscd).
The pcsc-lite client library in the engine image is pinned to the SAME version as the host
pcscd (Dockerfile PCSC_VERSION == install.sh PCSC_VERSION) so client/server protocol matches.
"""
from __future__ import annotations

from datetime import datetime
import ipaddress
import json
import logging
import os
import re
import shutil
import threading
import time

import docker

from . import engine_retirement
from . import config as cfg, egress, media, rtp_forward, sysinfo
from .egress_contract import ENGINE_LABEL

log = logging.getLogger("mdd.engine")

# Bounded so a line that rebuilds every two minutes cannot fill a Pi's SD card. Only the
# recent tail is diagnostically useful.
DIAGNOSTIC_RECORDS = 200
LIFECYCLE_RECORDS = 500
LIFECYCLE_EVENTS = {
    "recovery_scheduled", "recovery_blocked", "recovery_started", "recovery_failed",
    "recovery_succeeded", "recovery_cancelled", "vowifi_disabled",
    # Docker's restart policy restarted the engine without the manager asking it to, i.e. the
    # engine process died on its own. reason_code carries how it left (engine_exit /
    # engine_signal / unknown) as reported by the entrypoint supervisor.
    "engine_restarted",
    # A start/reprovision refused by the PIN/identity preflight before the engine ran.
    # reason_code carries the closed code (no_card / pin_required / pin_invalid /
    # card_mismatch / card_unreadable); the ICCID itself never enters this public record.
    "preflight_blocked",
    # Rebuilt because the gateway's media mode changed; reason_code is the new mode.
    "media_mode_rebuild",
}
_LIFECYCLE_REASON = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LIFECYCLE_INSTANCE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_diagnostic_jsonl_lock = threading.Lock()
_lifecycle_jsonl_lock = threading.Lock()
# Asterisk writes colour escapes even when captured to a file; strip them so the stored
# record stays greppable.
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Lines worth keeping from a container that is about to be destroyed: the IMS registration
# exchange and the reasons Asterisk gives for not completing it. Matching on words such as
# "registration" or the endpoint name pulls in DEBUG chatter instead — nearly every debug
# line names res_pjsip_outbound_registration.c — which then crowds the real evidence out of
# the bounded tail. Match protocol lines and operator-visible failures only.
_SIP_EVIDENCE = re.compile(
    r"SIP/2\.0 \d{3}"                       # response status line
    r"|^(?:REGISTER|INVITE|MESSAGE|SUBSCRIBE) sip:"   # request line
    r"|No response received"                # the registration timed out with no answer
    r"|transport '[^']+' failed"            # the tunnel died under an established transport
    r"|Status: \w+"                         # Asterisk's own registration verdict
    r"|[Ff]atal response '\d{3}'"           # outbound registration rejection (legacy wording)
    r"|'\d{3}' [Ff]atal response"           # Asterisk res_pjsip_outbound_registration wording
    r"|Failed to authenticate"
    r"|[Uu]nable to register")
# A DEBUG line only earns its place when it carries an actual SIP status line.
_DEBUG_LINE = re.compile(r"\bDEBUG\b")
_DISPLAY_TIMESTAMP = re.compile(
    r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{4}\] ")
_DOCKER_TIMESTAMP = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2}) (.*)$")
_ASTERISK_TIMESTAMP = re.compile(r"^\[[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\]\s*")
# Enough to cover a full REGISTER exchange plus the failures around it.
SIP_EVIDENCE_LINES = 40

DATA_DIR = cfg.DATA_DIR
IMAGE = os.environ.get("MDD_ENGINE_IMAGE", "mdd-sim-gateway/engine")
PCSCD_SOCK = os.environ.get("MDD_PCSCD_DIR", "/run/pcscd")
# Absolute host path to the project data dir (needed for bind mounts when the manager
# itself runs in a container; defaults to DATA_DIR on the host).
HOST_DATA_DIR = os.environ.get("MDD_HOST_DATA", DATA_DIR)
# Container-native deployments share their own pcscd directory and Docker network.
# The mount source is a Docker-host path, distinct from Control's client socket path.
HOST_PCSCD_DIR = os.environ.get("MDD_HOST_PCSCD_DIR", PCSCD_SOCK)
PCSCD_VOLUME = os.environ.get("MDD_PCSCD_VOLUME", "").strip()
ENGINE_NETWORK = os.environ.get("MDD_ENGINE_NETWORK", "").strip()
DIRECT_NETWORK = os.environ.get("MDD_ENGINE_DIRECT_NETWORK", "").strip()
MANAGED_LABEL = "io.mdd-sim-gateway.managed"


def _owned(container) -> bool:
    labels = (container.attrs.get("Config") or {}).get("Labels") or {}
    image = str((container.attrs.get("Config") or {}).get("Image") or "")
    return labels.get(MANAGED_LABEL) == "true" or image.startswith("mdd-sim-gateway/")


_docker_client = None
_docker_client_lock = threading.Lock()


def _client():
    """Reuse the Docker HTTP connection pool instead of rebuilding it on every status sample."""
    global _docker_client
    if _docker_client is None:
        with _docker_client_lock:
            if _docker_client is None:
                _docker_client = docker.from_env(timeout=30)
    return _docker_client


def close_client():
    """Release the shared Docker client during control-plane shutdown."""
    global _docker_client
    with _docker_client_lock:
        client, _docker_client = _docker_client, None
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


def container_name(iid: str) -> str:
    return f"mdd-sim-gateway-engine-{iid}"


_internal_networks: dict[str, bool] = {}


def _engine_network_is_internal(client) -> bool:
    """Whether the Engine network is internal (the container stack's is). Docker publishes no
    port of a container that is only on internal networks."""
    if not ENGINE_NETWORK:
        return False
    if ENGINE_NETWORK not in _internal_networks:
        attrs = client.networks.get(ENGINE_NETWORK).attrs or {}
        _internal_networks[ENGINE_NETWORK] = bool(attrs.get("Internal"))
    return _internal_networks[ENGINE_NETWORK]


def _engine_network_subnet(client) -> str:
    """The Engine network's IPv4 subnet, or "" when there is none or it cannot be read.

    The relay (softphone_ws) reaches each engine on this network, but a line going direct also
    joins the uplink, which then holds the default route, and the engine's own address probe
    lands there (#195). The engine binds its softphone listener inside this subnet instead."""
    if not ENGINE_NETWORK:
        return ""
    try:
        for entry in ((client.networks.get(ENGINE_NETWORK).attrs or {}).get("IPAM")
                      or {}).get("Config") or []:
            subnet = ipaddress.ip_network(entry.get("Subnet") or "")
            if subnet.version == 4:
                return str(subnet)
    except Exception as exc:  # noqa: BLE001 - the engine falls back to its probed address
        log.warning("engine network %s subnet unreadable: %s", ENGINE_NETWORK, exc)
    return ""


def reconcile_rtp_forward(client=None, exclude: str = "") -> None:
    """Keep the RTP forwarder (rtp_forward.py) in step with the lines behind an exit. Best
    effort: a line's registration and SMS never depend on it."""
    if not ENGINE_NETWORK:
        return
    try:
        client = client or _client()
        if not _engine_network_is_internal(client):
            return
        configured = {container_name(str(inst["id"])) for inst in cfg.list_instances()
                      if inst.get("id") is not None and inst.get("enabled", True)}
        rtp_forward.reconcile(client, ENGINE_NETWORK, configured, exclude)
    except Exception as exc:  # noqa: BLE001 - retried by the media supervisor
        log.warning("RTP forwarder not updated: %s", exc)


def _instance_paths(iid: str):
    base = os.path.join(DATA_DIR, "instances", str(iid))
    host_base = os.path.join(HOST_DATA_DIR, "instances", str(iid))
    os.makedirs(os.path.join(base, "run"), exist_ok=True)
    os.makedirs(os.path.join(base, "logs"), exist_ok=True)
    return base, host_base


def _clear_runtime_state(base: str):
    """Remove observations owned by the previous engine process.

    Runtime files are bind-mounted outside the container and therefore survive a container
    recreation.  Keeping an old CONNECTED marker makes the new process look online before it
    has completed IKE and IMS registration.
    """
    run_dir = os.path.join(base, "run")
    for name in ("swu_status.json", "pcscf", "pcscf.applied", "pin_status.json",
                 "usim_status.json", "engine.env", "swu.ctl", "media.json", "media.nft",
                 "media.iptables"):
        try:
            os.unlink(os.path.join(run_dir, name))
        except FileNotFoundError:
            pass


def _tail_lines(path: str, limit: int) -> list[str]:
    try:
        with open(path, errors="replace") as handle:
            return handle.read().splitlines()[-limit:]
    except OSError:
        return []


_IKE_RETRY = re.compile(r"\b(?:retransmit|retransmission)\s+\d+/\d+\b", re.IGNORECASE)


def ike_retry_count(log_text: str) -> int:
    """Count numbered transmissions, excluding configuration and failure summaries."""
    return len(_IKE_RETRY.findall(log_text))


def _charon_evidence(base: str) -> dict:
    """Summarise IKE health from the tunnel log.

    Retransmits and outright IKE timeouts are the signature of a lossy country exit, which
    looks identical to a carrier problem from the status machine's point of view.
    """
    lines = _tail_lines(os.path.join(base, "run", "charon.log"), 400)
    last_state = ""
    for line in reversed(lines):
        bare = _DISPLAY_TIMESTAMP.sub("", line, count=1)
        if bare.startswith("STATE ") or "tunnel CONNECTED" in bare:
            last_state = line.strip()
            break
    return {"available": bool(lines),
            "retransmits": ike_retry_count("\n".join(lines)),
            "timeouts": sum(1 for line in lines if "TIMEOUT" in line),
            "last_state": last_state, "tail": lines[-40:]}


def ike_evidence(iid: str) -> dict:
    """Retransmit/timeout counts for one line, without building a whole diagnostic snapshot.

    The failover policy needs to know whether the tunnel's own signalling was answered; it
    runs on the freeze path, where reading the container's logs would be far too heavy.
    """
    base, _host_base = _instance_paths(str(iid))
    return _charon_evidence(base)


def registration_failure_evidence(log_tail: str) -> dict:
    """Classify the newest concrete REGISTER failure and retain its SIP response code.

    Asterisk reports both as "Rejected", but they are different events: a "Fatal response
    '403'" is the IMS refusing this line, while "No response received" is the IMS no longer
    hearing it — on this gateway almost always an ESP session the carrier aged out while
    the IKE side still answered keepalives. The newest marker in the log decides.
    """
    for line in reversed(log_tail.splitlines()):
        low = line.lower()
        # The real Asterisk message says "on registration attempt", not "on REGISTER
        # attempt".  ``registration`` does not contain the substring ``register``, so the
        # old extra guard made this production path unreachable.  This exact marker is emitted
        # by outbound registration's timeout path and is already the evidence retained by
        # _SIP_EVIDENCE.  A Docker log read failure is returned as "error: ...", which
        # deliberately does not match and therefore remains on the conservative slow path.
        if "no response received" in low:
            return {"kind": "unanswered"}
        match = re.search(r"(?:fatal response '(\d+)'|'(\d+)' fatal response)", low)
        if match:
            return {"kind": "rejected", "sip_status": int(match.group(1) or match.group(2))}
    return {"kind": "unknown"}


def _sip_evidence(raw: str) -> list[str]:
    """Keep the SIP protocol lines and registration failures from a container log."""
    kept = []
    for line in raw.splitlines():
        line = _ANSI.sub("", line).rstrip()
        bare = _DISPLAY_TIMESTAMP.sub("", line, count=1)
        if not _SIP_EVIDENCE.search(bare):
            continue
        if _DEBUG_LINE.search(bare) and "SIP/2.0" not in bare:
            continue
        kept.append(line)
    return kept[-SIP_EVIDENCE_LINES:]


def _egress_evidence(inst: dict) -> dict:
    """Which exit node this line was using when it failed."""
    try:
        country = egress.line_country(inst)
        current = (egress.status().get("exits") or {}).get(country) or {}
        return {"country": country, "node": current.get("node", ""),
                "selection": current.get("selection", ""),
                "candidate_count": current.get("candidate_count"),
                "ready": current.get("ready")}
    except Exception:
        return {}


def _host_evidence() -> dict:
    """The host conditions that can take every line down at once, plus what they mean."""
    try:
        snapshot = sysinfo.collect(DATA_DIR)
        return {"alerts": [item["code"] for item in sysinfo.alerts(snapshot)],
                "throttling": snapshot.get("throttling") or {},
                "undervoltage": snapshot.get("undervoltage") or {},
                "temperature_c": snapshot.get("temperature_c"),
                "load": (snapshot.get("load") or {}).get("per_core"),
                "memory": snapshot.get("memory") or {},
                "network": snapshot.get("network") or {}}
    except Exception:
        return {}


def _append_bounded_jsonl(path: str, record: dict, limit: int,
                          lock: threading.Lock, *, create_parent: bool = True) -> None:
    """Atomically append one record while retaining only a bounded tail."""
    if create_parent:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with lock:
        keep = max(0, int(limit) - 1)
        lines = _tail_lines(path, keep) if keep else []
        lines.append(json.dumps(record, ensure_ascii=False, sort_keys=True))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(tmp, path)


def _append_diagnostic(base: str, record: dict):
    _append_bounded_jsonl(
        os.path.join(base, "logs", "diagnostics.jsonl"), record, DIAGNOSTIC_RECORDS,
        _diagnostic_jsonl_lock)


def valid_lifecycle_reason(value: object) -> bool:
    """One shared validator for producers and the persistence boundary."""
    return bool(_LIFECYCLE_REASON.fullmatch(str(value or "")))


def record_lifecycle(iid: str, event: str, *, reason_code: str = "", **facts) -> None:
    """Persist one recovery decision without exporting identifiers or exception text.

    This is intentionally a closed schema.  Free-form exception strings, paths, hardware ids
    and subscriber identifiers must never enter a file intended for public support bundles.
    """
    event = str(event or "")
    reason_code = str(reason_code or "")
    iid = str(iid or "")
    if event not in LIFECYCLE_EVENTS:
        raise ValueError("invalid lifecycle event")
    if not _LIFECYCLE_INSTANCE.fullmatch(iid):
        raise ValueError("invalid lifecycle instance")
    if reason_code and not valid_lifecycle_reason(reason_code):
        raise ValueError("invalid lifecycle reason code")
    record = {"ts": int(time.time()), "instance": iid, "event": event}
    if reason_code:
        record["reason_code"] = reason_code
    for key in ("retry_count", "delay_seconds"):
        if key in facts and facts[key] is not None:
            record[key] = max(0, int(facts[key]))
    # The SIP response code behind a reg_rejected freeze (e.g. 403). A bare code is
    # support-safe and is exactly what distinguishes a carrier refusal from a dead tunnel.
    if facts.get("sip_status") is not None:
        record["sip_status"] = max(0, min(999, int(facts["sip_status"])))
    for key in ("card_present", "imei_valid", "imei_source_matches", "iccid_matches"):
        if key in facts and facts[key] is not None:
            record[key] = bool(facts[key])
    base = os.path.join(DATA_DIR, "instances", iid)
    # A lifecycle record may only extend an existing line directory.  Creating it here would
    # resurrect deleted/unknown ids and violate the API's "delete history" guarantee.
    if not os.path.isdir(base):
        return
    _append_bounded_jsonl(
        os.path.join(base, "logs", "lifecycle.jsonl"), record, LIFECYCLE_RECORDS,
        _lifecycle_jsonl_lock, create_parent=False)


def capture_diagnostics(iid: str, inst: dict, base: str, reason: str):
    """Persist the evidence that recreating the container is about to destroy.

    Container logs and Asterisk's live registration view disappear with ``remove()``. A line
    stuck in the health policy's rebuild loop destroys its own evidence every couple of
    minutes, which is precisely when that evidence is needed. Never raises: a failed capture
    must not block the rebuild it is documenting.
    """
    try:
        record = {"ts": int(time.time()), "instance": str(iid), "reason": reason,
                  "registration": registration_state(iid),
                  "pcscf": read_pcscf(iid) or "",
                  "charon": _charon_evidence(base),
                  "egress": _egress_evidence(inst),
                  # A brown-out takes out the USB-attached NIC, the modem and the reader at
                  # once, and reaches the status machine as a tunnel that simply stopped
                  # passing traffic. Recorded here so that cause is visible beside the effect
                  # instead of being reconstructed from a shell session days later.
                  "host": _host_evidence()}
        for name in ("swu_status.json", "usim_status.json", "pin_status.json"):
            record[name[:-5]] = read_run_json(iid, name) or {}
        tail = logs(iid, 600)
        record["sip"] = _sip_evidence(tail)
        # The bare "Rejected" registration string cannot say WHY (issue #33 shipped a bundle
        # whose SIP response code was already rotated away); keep the classified verdict and
        # its numeric status code beside it. Digits-only, so redaction passes it through.
        record["registration_evidence"] = registration_failure_evidence(tail)
        _append_diagnostic(base, record)
    except Exception as exc:  # noqa
        log.warning("diagnostic capture failed for instance %s: %s", iid, exc)


def _names_a_registry(reference: str) -> bool:
    """Whether pulling this reference would reach a registry rather than a local build.

    Docker treats the first segment as a registry host only when it contains a dot or a
    colon. ``mdd-sim-gateway/engine`` is the tag a host-assisted install builds locally;
    pulling it would ask Docker Hub for a repository that does not exist, turning a clear
    "the image was never built" into a confusing registry error.
    """
    head, _, rest = reference.partition("/")
    return bool(rest) and ("." in head or ":" in head or head == "localhost")


def ensure_image(client, reference: str = "") -> object:
    """The Engine image, fetched once when this deployment names a registry copy.

    Compose knows only the three base services. ``MDD_ENGINE_IMAGE`` is an environment
    variable of the Control service, so neither Compose nor the container manager ever
    fetches the Engine image, and nothing else does either: the container update helper
    imports release archives instead. Without this, a container deployment comes up with
    three healthy base services and every line failing on ImageNotFound.
    """
    reference = reference or IMAGE
    try:
        return client.images.get(reference)
    except docker.errors.ImageNotFound:
        if not _names_a_registry(reference):
            raise
    log.info("engine image %s is absent; fetching it once", reference)
    client.images.pull(reference)
    return client.images.get(reference)


def start(inst: dict, settings: dict, dev_mounts: bool = False, reason: str = "rebuild"):
    with engine_retirement.line_lock(DATA_DIR, inst["id"]):
        return start_locked(inst, settings, dev_mounts, reason)


def start_locked(inst, settings, dev_mounts, reason, expected_container_id=None):
    """(Re)create and start the engine container for an instance."""
    if ENGINE_NETWORK in {"host", "none"}:
        raise ValueError("MDD_ENGINE_NETWORK must be a Docker bridge network")
    if DIRECT_NETWORK in {"host", "none"} or (DIRECT_NETWORK and DIRECT_NETWORK == ENGINE_NETWORK):
        raise ValueError("MDD_ENGINE_DIRECT_NETWORK must be a separate Docker bridge network")
    network_options = {"network": ENGINE_NETWORK} if ENGINE_NETWORK else {}
    engine_sysctls = {
        # These six settings predate the full-container runtime and remain part of the native
        # Pi Engine isolation policy.
        "net.ipv6.conf.all.accept_ra": "0",
        "net.ipv6.conf.default.accept_ra": "0",
        "net.ipv6.conf.all.autoconf": "0",
        "net.ipv6.conf.default.autoconf": "0",
        "net.ipv6.conf.all.use_tempaddr": "0",
        "net.ipv6.conf.default.use_tempaddr": "0",
    }
    if ENGINE_NETWORK:
        # Docker disables IPv6 inside containers attached only to an IPv4 bridge. Many IMS
        # PDNs assign only an IPv6 inner address and P-CSCF, so container mode re-enables it.
        engine_sysctls.update({
            "net.ipv6.conf.all.disable_ipv6": "0",
            "net.ipv6.conf.default.disable_ipv6": "0",
        })
    iid = str(inst["id"])
    client = _client()
    # Check readiness before replacing a working container. Host mode requires the ePDG
    # route; container mode requires the current country's SOCKS listener and image support.
    selected_exit = egress.ensure_line(inst, settings) or {}
    proxy_environment = {}
    selected_image = IMAGE
    rendered_inst = inst
    if selected_exit.get("transport") == "socks5":
        if not ENGINE_NETWORK:
            raise egress.EgressError("SOCKS egress requires MDD_ENGINE_NETWORK")
        # Old images ignore unknown environment variables and would silently go direct.
        # Inspect before writing configuration or removing the previous container.
        image = ensure_image(client)
        supported = (image.attrs.get("Config", {}).get("Labels") or {}).get(ENGINE_LABEL, "")
        if "socks5" not in supported.split(","):
            raise egress.EgressError("engine image does not support SOCKS egress; rebuild required")
        selected_image = image.id
        proxy_environment["SWU_EGRESS_PROXY"] = selected_exit["proxy_url"]
        epdg = egress.epdg_for(inst)
        try:
            ipaddress.IPv4Address(epdg)
            is_literal = True
        except ValueError:
            is_literal = False
        # Both branches refuse loopback/unroutable peers (EpdgPlaceholderError): relayed
        # through the exit, IKE to 127.0.0.1 can never be answered and would read as a dead
        # exit. Checked before the old container is touched, so a running line survives.
        epdg_ip = (egress.require_usable_epdg_literal(epdg) if is_literal
                   else egress.resolve_ipv4_via_socks(selected_exit["proxy_url"], epdg))
        # The Engine network is internal and deliberately cannot query public DNS.
        # Render a one-run copy with the resolved peer; the saved line keeps its hostname.
        rendered_inst = {**inst, "epdg": epdg_ip}
    direct_network = None
    if not proxy_environment and DIRECT_NETWORK:
        # Resolve this before replacing an existing Engine. A missing deployment
        # network must not destroy a line which is already running.
        direct_network = client.networks.get(DIRECT_NETWORK)
    # Relay media mode: the line joins the media network and publishes nothing. None in
    # direct mode, which leaves everything below exactly as it was.
    media_attachment = media.engine_attachment(client)
    if media_attachment is not None:
        rendered_inst = {**rendered_inst, "media": media_attachment["instance"]}
    engine_subnet = _engine_network_subnet(client)
    if engine_subnet:
        rendered_inst = {**rendered_inst, "engine_subnet": engine_subnet}
    base, host_base = _instance_paths(iid)
    ports = inst.get("ports", {})
    # remove any existing container
    try:
        old = client.containers.get(container_name(iid))
    except docker.errors.NotFound:
        old = None
    if old is not None:
        if not _owned(old):
            raise RuntimeError(f"refusing to replace foreign container {old.name}")
        if expected_container_id is not None and old.id != expected_container_id:
            raise engine_retirement.RetirementError("Recovery belongs to an older engine.")
        # Only a replacement destroys evidence; a first start has none to keep.
        capture_diagnostics(iid, inst, base, reason)
        engine_retirement.retire(old)

    cfg.write_instance_json(rendered_inst, settings)
    _clear_runtime_state(base)

    volumes = {
        os.path.join(host_base, "instance.json"): {"bind": "/config/instance.json", "mode": "ro"},
        os.path.join(host_base, "logs"): {"bind": "/logs", "mode": "rw"},
        os.path.join(host_base, "run"): {"bind": "/run/mdd-sim-gateway", "mode": "rw"},
        (PCSCD_VOLUME or HOST_PCSCD_DIR): {"bind": "/run/pcscd", "mode": "rw"},
    }
    # The image has no timezone, so every engine log (IKE, Asterisk) was stamped in UTC while
    # the timeline, the WebUI and the operator's shell read local time. Correlating a rekey or
    # a teardown with an outage meant doing the offset in your head. Give the container the
    # host's zone; nothing parses these timestamps, so this is display only.
    if os.path.exists("/etc/localtime"):
        volumes["/etc/localtime"] = {"bind": "/etc/localtime", "mode": "ro"}
    if dev_mounts:
        eng = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "engine")
        for f in ["pin_keeper.py", "ami_usim.py", "render.py", "notify.py", "swu_ike.py",
                  "log_capture.py", "vowifi_trace.py", "supervise.py"]:
            volumes[os.path.join(eng, f)] = {"bind": f"/usr/local/bin/{f}", "mode": "ro"}
        volumes[os.path.join(eng, "entrypoint.sh")] = {"bind": "/entrypoint.sh", "mode": "ro"}
        volumes[os.path.join(eng, "templates")] = {"bind": "/opt/mdd-sim-gateway/templates", "mode": "ro"}

    # No SIP signalling is published to the host. The browser softphone's WebSocket reaches
    # Asterisk on the container's bridge address through the control surface relay
    # (softphone_ws), and standalone SIP UDP/TCP/TLS listeners are not published either.
    port_bindings = {}
    # AMI grants system/command/originate. The manager dials the container bridge directly, so a
    # host mapping is unnecessary in normal operation and costs another docker-proxy. Keep the
    # loopback-only mapping as an explicit diagnostic option.
    if (settings.get("debug") or {}).get("ami", False):
        port_bindings[f"{5038}/tcp"] = ("127.0.0.1", ports.get("ami", 5038))
    # RTP range. In relay mode media arrives through the relay on the media network instead.
    # A line behind a SOCKS exit on an internal Engine network cannot publish ports: the RTP
    # forwarder publishes its range and relays to it (rtp_forward.py).
    forwarded = (media_attachment is None and bool(proxy_environment)
                 and _engine_network_is_internal(client))
    rtp_start = ports.get("rtp_start", 10000)
    rtp_last = rtp_start + cfg.rtp_span(ports) - 1
    if media_attachment is None and not forwarded:
        for p in range(rtp_start, rtp_last + 1):
            port_bindings[f"{p}/udp"] = p
    labels = {MANAGED_LABEL: "true", "io.mdd-sim-gateway.component": "engine"}
    if forwarded:
        labels[rtp_forward.FORWARD_LABEL] = rtp_forward.label_value(rtp_start, rtp_last)
    elif ENGINE_NETWORK and port_bindings:
        # This line now publishes its own ports; the forwarder must let go of them first.
        reconcile_rtp_forward(client, exclude=container_name(iid))
    if media_attachment is not None:
        labels[media.MODE_LABEL] = (media.RELAY if media_attachment.get("network") is not None
                                    else media.RELAY_PENDING)

    options = dict(
        name=container_name(iid),
        cap_add=["NET_ADMIN"],
        devices=["/dev/net/tun:/dev/net/tun:rwm"],
        volumes=volumes,
        ports=port_bindings,
        restart_policy={"Name": "unless-stopped"},
        labels=labels,
        # Asterisk is started with -g, so if it is ever killed by a signal a core lands in the
        # container's working directory. The engine bounces observed so far report ExitCode=0
        # with no kernel crash record, which is not what a signal death looks like — this exists
        # so the other possibility is not silently unrecorded.
        ulimits=[{"name": "core", "soft": -1, "hard": -1}],
        environment={
            "MDD_ID": iid,
            "SWU_LIVENESS_PERIOD": str(inst.get("liveness_period", 0)),
            "SWU_TUN_MTU": str(cfg.vowifi_mtu(settings)),
            **proxy_environment,
            # How a new P-CSCF is pushed into Asterisk on reconnect: "restart" (default,
            # Asterisk-internal cold restart) or "reload" (the old path, which crashes — see
            # swu_apply_pcscf). Settable per line, then globally, so a line can be moved back
            # for comparison without touching the others.
            "SWU_PCSCF_APPLY_MODE": str(
                inst.get("pcscf_apply_mode")
                or (settings.get("engine") or {}).get("pcscf_apply_mode")
                or "restart"),
        },
        extra_hosts={"host.docker.internal": "host-gateway"},  # so notify.py can reach the manager
        sysctls=engine_sysctls,
        **network_options,
    )
    media_network = (media_attachment or {}).get("network")
    if media_network is None:
        c = client.containers.run(selected_image, detach=True, **options)
    else:
        # The media interface must exist when the entrypoint renders Asterisk's configuration
        # and loads its firewall, so attach it before the first start.
        c = client.containers.create(selected_image, **options)
        try:
            media_network.connect(c)
            c.start()
        except Exception:
            engine_retirement.retire(c)
            raise
    if direct_network is not None:
        try:
            direct_network.connect(c)
        except Exception:
            engine_retirement.retire(c)
            raise
    log.info("started engine container %s", c.name)
    if forwarded:
        reconcile_rtp_forward(client)
    return c.id


def stop(iid: str, expected_container_id: str | None = None):
    with engine_retirement.line_lock(DATA_DIR, iid):
        return _stop_locked(iid, expected_container_id)


def _stop_locked(iid, expected_container_id=None):
    with engine_retirement.docker_shutdown_errors():
        try:
            c = _client().containers.get(container_name(iid))
        except docker.errors.NotFound:
            return False
    if not _owned(c):
        raise RuntimeError(f"refusing to remove foreign container {c.name}")
    if expected_container_id and str(c.id) != str(expected_container_id):
        log.info("not stopping replacement engine %s (expected generation %s, found %s)",
                 iid, expected_container_id, c.id)
        return False
    engine_retirement.retire(c)
    return True


def capture_and_stop(iid: str, inst: dict, reason: str,
                     expected_container_id: str | None = None) -> bool:
    """Snapshot a failing line, then remove its container.

    The health policy gives up by stopping the container and only rebuilds it after a
    cooldown, so by the time ``start()`` runs there is nothing left to read. This is the
    path that destroys the evidence in practice, and it is also the exact moment worth
    recording: the policy has just concluded the line cannot register.

    Blocking (Docker exec + log read); callers on the event loop must use a worker thread.
    """
    with engine_retirement.line_lock(DATA_DIR, iid):
        if expected_container_id is not None:
            try:
                current = _client().containers.get(container_name(iid))
                if not _owned(current):
                    raise RuntimeError(f"refusing to inspect foreign container {current.name}")
                if str(current.id) != str(expected_container_id):
                    return False
            except docker.errors.NotFound:
                return False
        base, _ = _instance_paths(iid)
        capture_diagnostics(iid, inst, base, reason)
        return _stop_locked(iid, expected_container_id)


def delete_instance_data(iid: str) -> bool:
    """Remove one deleted line's rendered config, runtime markers and bounded logs."""
    root = os.path.realpath(os.path.join(DATA_DIR, "instances"))
    target = os.path.realpath(os.path.join(root, str(iid)))
    if os.path.dirname(target) != root:
        raise ValueError("invalid instance id")
    if not os.path.isdir(target):
        return False
    shutil.rmtree(target)
    return True


def is_running(iid: str) -> bool:
    return container_runtime(iid)["running"]


def container_runtime(iid: str) -> dict:
    """Return running state and bridge address from one Docker inspect operation."""
    try:
        c = _client().containers.get(container_name(iid))
        running = c.status == "running"
        ip = None
        if running:
            networks = c.attrs.get("NetworkSettings", {}).get("Networks", {})
            # Never the media network: the engine accepts only call media there.
            candidates = ([networks.get(ENGINE_NETWORK, {})] if ENGINE_NETWORK
                          else [v for k, v in networks.items() if k != media.NETWORK])
            for network in candidates:
                if network.get("IPAddress"):
                    ip = network["IPAddress"]
                    break
        # Docker's restart policy bounces the container on its own when the engine process
        # exits. Those bounces never reached the timeline: they resolve faster than the health
        # policy's threshold, so no recovery is scheduled and lifecycle.jsonl stays silent while
        # the line is in fact dropping calls for ~40s. Carry the counter so the caller can spot
        # a bounce it did not perform itself.
        return {"running": running, "ip": ip, "container_id": getattr(c, "id", None),
                "restart_count": int(c.attrs.get("RestartCount") or 0),
                "started_at": str((c.attrs.get("State") or {}).get("StartedAt") or "")}
    except docker.errors.NotFound:
        return {"running": False, "ip": None, "container_id": None,
                "restart_count": 0, "started_at": ""}


def media_mode_of(iid: str) -> str | None:
    """The media mode a running engine was created in, or None when it is not running.
    Containers from before relay mode existed carry no label and run in direct mode."""
    try:
        c = _client().containers.get(container_name(iid))
    except docker.errors.NotFound:
        return None
    if c.status != "running":
        return None
    labels = (c.attrs.get("Config") or {}).get("Labels") or {}
    return labels.get(media.MODE_LABEL) or media.DIRECT


def last_engine_exit(iid: str) -> dict:
    """The entrypoint supervisor's last record of how Asterisk left, if any.

    ``docker inspect`` reports ExitCode=0 for the engine bounces seen in the field, and the
    kernel logged no crash — so the exit code alone cannot say whether Asterisk shut down
    cleanly or died some other way. The supervisor writes the disposition it observed directly;
    this reads it back.
    """
    base, _ = _instance_paths(iid)
    path = os.path.join(base, "logs", "asterisk", "supervisor.jsonl")
    try:
        for line in reversed(_tail_lines(path, 40)):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("event") == "asterisk_exited":
                return record
    except OSError:
        pass
    return {}


def container_ip(iid: str) -> str | None:
    return container_runtime(iid)["ip"]


def read_run_json(iid: str, name: str) -> dict | None:
    path = os.path.join(DATA_DIR, "instances", str(iid), "run", name)
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def read_pcscf(iid: str) -> str | None:
    path = os.path.join(DATA_DIR, "instances", str(iid), "run", "pcscf")
    try:
        with open(path) as f:
            v = f.read().strip()
            return v or None
    except Exception:
        return None


def tunnel_installed(iid: str) -> bool:
    """True if the ims tunnel is up: the swu_ike daemon writes run/swu_status.json
    {state: CONNECTED} once the SWu (ePDG) IPsec tunnel is established."""
    st = read_run_json(iid, "swu_status.json")
    return st is not None and st.get("state") == "CONNECTED"


def exec_cli(iid: str, command: str) -> str:
    try:
        c = _client().containers.get(container_name(iid))
        rc, out = c.exec_run(["asterisk", "-rx", command])
        return out.decode(errors="replace") if isinstance(out, bytes) else str(out)
    except Exception as e:  # noqa
        return f"error: {e}"


def registration_state(iid: str) -> str:
    """Read IMS registration through the local Asterisk CLI.

    Some IMS-patched Asterisk builds accept AMI's PJSIPShowRegistrationsDetailed action but
    never complete it. Treating that management timeout as a carrier failure eventually stops
    an otherwise healthy line. The CLI is the authoritative local view and has proven reliable
    on those same builds.
    """
    client = None
    try:
        # Use a short-lived client with an HTTP read timeout. Asterisk's remote CLI can block
        # behind an IMS TCP connect; the normal shared helper intentionally has no global Docker
        # timeout, so using it here would leave one worker thread behind on every status poll.
        client = docker.from_env(timeout=5)
        container = client.containers.get(container_name(iid))
        rc, raw = container.exec_run(["asterisk", "-rx", "pjsip show registrations"])
        output = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
    except Exception:
        return "unknown"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    if re.search(r"\bRejected\b", output, re.I):
        return "Rejected"
    if re.search(r"\bUnregistered\b", output, re.I):
        return "Unregistered"
    if re.search(r"\bRegistered\b", output):
        return "Registered"
    return "unknown"


def _format_docker_logs(raw: str, local_tz=None) -> str:
    """Render Docker's per-record UTC time in the same local format as the IKE log."""
    rendered = []
    for line in raw.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        ending = line[len(content):]
        match = _DOCKER_TIMESTAMP.match(content)
        if not match:
            rendered.append(line)
            continue
        zone = "+00:00" if match.group(2) == "Z" else match.group(2)
        event_time = datetime.fromisoformat(match.group(1) + zone)
        event_time = event_time.astimezone(local_tz) if local_tz else event_time.astimezone()
        message = _ASTERISK_TIMESTAMP.sub("", match.group(3), count=1)
        rendered.append("[%s] %s%s" % (
            event_time.strftime("%Y-%m-%d %H:%M:%S%z"), message, ending))
    return "".join(rendered)


def logs(iid: str, tail: int = 200, since=None) -> str:
    try:
        c = _client().containers.get(container_name(iid))
        # Docker records the emission time for every physical stdout/stderr line. Request that
        # source timestamp rather than stamping at page-refresh time, then normalize it to the
        # same local display format as charon.log.
        kwargs = {"tail": tail, "timestamps": True}
        if since is not None:
            # docker SDK accepts an int (unix ts) or datetime; used by the SMS delivery
            # watcher to read only the lines emitted after a send.
            kwargs["since"] = since
        raw = c.logs(**kwargs).decode(errors="replace")
        return _format_docker_logs(raw)
    except Exception as e:  # noqa
        return f"error: {e}"


def charon_log(iid: str, tail: int = 200) -> str:
    """Recent SWu tunnel (IKE) log lines from the instance run dir. The file is named
    charon.log for control-plane/WebUI compatibility (the log-view key is 'charon')."""
    path = os.path.join(DATA_DIR, "instances", str(iid), "run", "charon.log")
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-tail:])
    except Exception:
        return ""


def usim_status(iid: str) -> dict:
    return read_run_json(iid, "usim_status.json") or {}
