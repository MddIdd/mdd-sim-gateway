"""Serialize line mutations across the manager, update helper and host installer."""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import select
import time

import docker
from requests.exceptions import RequestException


PREPARE_TIMEOUT = 100
DOCKER_TIMEOUT = 120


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


def prepare_engine(container, command):
    # docker-py's ordinary attached exec polls the stream without a deadline.
    # A tty combines the two short diagnostic streams without Docker frame headers.
    api = container.client.api
    exec_id = api.exec_create(container.id, command, tty=True)["Id"]
    deadline = time.monotonic() + PREPARE_TIMEOUT
    detail = bytearray()
    with closing(api.exec_start(exec_id, tty=True, socket=True)) as stream:
        read = getattr(stream, "recv", None) or stream.read
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([stream], [], [], left)[0]:
                raise RetirementError("Engine preparation timed out; inspect the line and retry.")
            block = read(4096)
            if not block:
                break
            detail.extend(block[:180 - len(detail)])
    status = api.exec_inspect(exec_id)
    # EOF can arrive just before the daemon publishes the final exec status.
    while status.get("Running") is True and time.monotonic() < deadline:
        time.sleep(0.1)
        status = api.exec_inspect(exec_id)
    if status.get("Running") is not False or status.get("ExitCode") != 0:
        reason = detail.decode(errors="replace").strip() or "no shutdown confirmation"
        raise RetirementError(f"Engine shutdown incomplete: {reason}")


@contextmanager
def docker_shutdown_errors():
    try:
        yield
    except (docker.errors.DockerException, RequestException, OSError) as exc:
        raise RetirementError(f"Docker could not confirm engine retirement ({type(exc).__name__}); "
                              "inspect the line before retrying.") from exc


def retire(container):
    """Use an independent Docker session so slow shutdown never changes polling timeouts."""
    with docker_shutdown_errors(), closing(docker.from_env(timeout=DOCKER_TIMEOUT)) as client:
        _retire(client.containers.get(container.id))


def _retire(container):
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
        prepare_engine(container, command)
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
    prefix = "mdd-sim-gateway-engine-"
    if not name.startswith(prefix) or not name[len(prefix):]:
        raise RetirementError("Invalid engine name.")
    with line_lock(data_dir, name[len(prefix):]), docker_shutdown_errors():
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
    client = docker.from_env()
    try:
        if sys.argv[1] == "--all":
            owned = {"label": ["io.mdd-sim-gateway.managed=true", "io.mdd-sim-gateway.component=engine"]}
            for engine in client.containers.list(all=True, filters=owned):
                retire_managed(client, engine.name, sys.argv[2], expected_id=engine.id)
        else:
            retire_managed(client, sys.argv[1], sys.argv[2])
    finally:
        client.close()
