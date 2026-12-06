"""Serialize line mutations across the manager, update helper and host installer."""
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path


class RetirementError(RuntimeError):
    """The engine is still present; retain its configuration and diagnostic files."""


@contextmanager
def line_lock(data_dir, iid):
    root = Path(data_dir) / "engine-locks"
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    path = root / hashlib.sha256(str(iid).encode()).hexdigest()
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "rb+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RetirementError("Another operation is changing this line; retry once it finishes.") from exc
        yield


def private_namespace(container):
    """Only grant the fallback to a managed line with an exclusive Docker sandbox."""
    attrs = container.attrs
    labels = (attrs.get("Config") or {}).get("Labels") or {}
    sandbox = (attrs.get("NetworkSettings") or {}).get("SandboxKey")
    if (not sandbox or labels.get("io.mdd-sim-gateway.managed") != "true"
            or labels.get("io.mdd-sim-gateway.component") != "engine"):
        return False
    for item in container.client.containers.list():
        if item.id == container.id:
            continue
        info = item.attrs
        mode = (info.get("HostConfig") or {}).get("NetworkMode", "")
        if mode in ("container:" + container.id, "container:" + container.name):
            return False
        if (info.get("NetworkSettings") or {}).get("SandboxKey") == sandbox:
            return False
    return True


def retire(container):
    """Prepare while PID 1 is alive, let Docker stop it explicitly, then remove by ID."""
    container.reload()
    state = container.status
    if state == "running":
        entrypoint = (container.attrs.get("Config") or {}).get("Entrypoint")
        if entrypoint == ["python3", "/usr/local/bin/supervise.py"]:
            command = ["python3", "/usr/local/bin/supervise.py", "prepare"]
        elif entrypoint == ["/entrypoint.sh"]:
            command = ["python3", "-c", Path(__file__).with_name("legacy_engine_drain.py").read_text()]
        else:
            raise RetirementError("Unrecognized engine entrypoint; retained the running container.")
        config = container.attrs.get("HostConfig") or {}
        net = config.get("NetworkMode") or ""
        if net == "host" or net.startswith("container:") or config.get("PidMode") not in (None, "", "private"):
            raise RetirementError("Engine does not have its own namespaces; retained the container.")
        started = container.attrs["State"]["StartedAt"]
        if private_namespace(container):
            command.append("private")
        result = container.exec_run(command)
        if result.exit_code != 0:
            detail = (result.output or b"").decode(errors="replace").strip()[:180] or "no shutdown confirmation"
            raise RetirementError(f"Engine shutdown incomplete: {detail}")
        # Preparation already verified that no tunnel or kernel IPsec state remains.
        # A daemon-controlled stop also inhibits the engine's unless-stopped policy.
        container.reload()
        if container.attrs["State"]["StartedAt"] != started:
            raise RetirementError("Engine restarted during shutdown; recheck the new generation.")
        container.stop(timeout=-1)
        container.reload()
        state = container.status
    if state not in ("exited", "created"):
        raise RetirementError(f"Engine state {state!r} prevents removal.")
    container.remove()


def retire_managed(client, name, data_dir, expected_id=None):
    import docker

    prefix = "mdd-sim-gateway-engine-"
    if not name.startswith(prefix) or not name[len(prefix):]:
        raise RetirementError("Invalid engine name.")
    with line_lock(data_dir, name[len(prefix):]):
        try:
            c = client.containers.get(name)
        except docker.errors.NotFound:
            return
        config = c.attrs.get("Config") or {}
        labels = config.get("Labels") or {}
        owned = (labels.get("io.mdd-sim-gateway.managed") == "true"
                 or str(config.get("Image", "")).startswith("mdd-sim-gateway/"))
        if not owned or (expected_id is not None and c.id != expected_id):
            raise RetirementError("Engine ownership or generation changed; retained the container.")
        retire(c)


if __name__ == "__main__":
    import sys
    import docker
    client = docker.from_env()
    try:
        retire_managed(client, sys.argv[1], sys.argv[2])
    finally:
        client.close()
