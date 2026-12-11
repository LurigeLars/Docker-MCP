from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from itertools import chain
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from tool_usage import install_tool_usage

mcp = FastMCP("DockerLocal")

API = os.environ.get("DOCKER_API_URL", "http://host.docker.internal:23750").rstrip("/")
MAX_OUTPUT = 512_000
CONTROL_DIR = Path(os.environ.get("DOCKERLOCAL_CONTROL_DIR", "/control"))
JOB_ID = re.compile(r"^[a-f0-9]{32}$")

CONTAINER_REF = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}|[a-fA-F0-9]{12,64})$")
IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@:-]{0,511}$")
COMPOSE_PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HOST_MAINTENANCE_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SEVERITIES = {"critical", "high", "medium", "low", "unspecified"}
SCOUT_MAX_IMAGE_BYTES = max(0, int(os.environ.get("DOCKER_SCOUT_MAX_IMAGE_BYTES", "0") or 0))
SCOUT_EPHEMERAL_CACHE = os.environ.get("DOCKER_SCOUT_EPHEMERAL_CACHE", "").strip().lower() in {"1", "true", "yes"}
_SCOUT_LOCK = threading.Lock()
EXPECTED_MCP_PROJECTS = tuple(
    p.strip()
    for p in os.environ.get(
        "DOCKERLOCAL_EXPECTED_MCP_PROJECTS",
        "dockerlocal-public,dockerlocal",
    ).split(",")
    if p.strip()
)

READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
WRITE_SAFE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)
SCOUT_READ = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


def _container(value: str) -> str:
    if not CONTAINER_REF.fullmatch(value):
        raise ValueError("Invalid container name or ID")
    return value


def _image(value: str) -> str:
    if not IMAGE_REF.fullmatch(value):
        raise ValueError("Invalid image reference")
    return value


def _project(value: str) -> str:
    if not COMPOSE_PROJECT.fullmatch(value):
        raise ValueError("Invalid Compose project name")
    return value


def _maintenance_alias(value: str) -> str:
    if not HOST_MAINTENANCE_ALIAS.fullmatch(value):
        raise ValueError("Invalid maintenance alias")
    return value


def _api(
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    timeout: int = 30,
) -> tuple[bytes, dict[str, str]]:
    url = API + path
    if query:
        url += "?" + urllib.parse.urlencode(query)

    req = urllib.request.Request(
        url,
        method=method,
        headers={"Accept": "application/json", "User-Agent": "DockerLocal-MCP/1.0"},
        data=b"" if method in {"POST", "PUT", "PATCH"} else None,
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(MAX_OUTPUT + 1)
            if len(body) > MAX_OUTPUT:
                body = body[:MAX_OUTPUT] + b"\n...[output truncated]"
            return body, {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        body = exc.read(16_384).decode("utf-8", "replace")
        raise RuntimeError(f"Docker API HTTP {exc.code}: {body}") from exc
    except Exception as exc:
        raise RuntimeError(f"Docker API unavailable: {exc}") from exc


def _json(method: str, path: str, *, query: dict[str, Any] | None = None, timeout: int = 30) -> Any:
    body, _ = _api(method, path, query=query, timeout=timeout)
    return None if not body else json.loads(body.decode("utf-8", "replace"))


def _quote(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _redact(text: str) -> str:
    patterns = [
        (re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s]+"), r"\1[REDACTED]"),
        (
            re.compile(r"(?i)\b(password|passwd|token|secret|api[_-]?key)\b(\s*[:=]\s*)([^\s,;]+)"),
            r"\1\2[REDACTED]",
        ),
    ]
    for pattern, replacement in patterns:
        text = pattern.sub(replacement, text)
    return text


def _decode_logs(data: bytes) -> str:
    if len(data) >= 8 and data[0] in (0, 1, 2, 3) and data[1:4] == b"\x00\x00\x00":
        out: list[bytes] = []
        pos = 0
        while pos + 8 <= len(data):
            size = struct.unpack(">I", data[pos + 4:pos + 8])[0]
            pos += 8
            if pos + size > len(data):
                break
            out.append(data[pos:pos + size])
            pos += size
        return b"".join(out).decode("utf-8", "replace")
    return data.decode("utf-8", "replace")


def _bytes_human(value: float) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    v = float(value)
    for unit in units:
        if abs(v) < 1024.0 or unit == units[-1]:
            return f"{v:.1f} {unit}"
        v /= 1024.0
    return f"{v:.1f} TiB"


def _normalize_image_ref(value: str) -> str:
    value = str(value or "").strip()
    if not value or "@sha256:" in value:
        return value
    last = value.rsplit("/", 1)[-1]
    if ":" not in last:
        return value + ":latest"
    return value


def _repo_from_tag(tag: str) -> str:
    tag = str(tag or "")
    if "@" in tag:
        return tag.split("@", 1)[0]
    slash = tag.rfind("/")
    colon = tag.rfind(":")
    return tag[:colon] if colon > slash else tag


def _write_job(payload: dict[str, Any]) -> str:
    job_id = uuid.uuid4().hex
    requests = CONTROL_DIR / "requests"
    requests.mkdir(parents=True, exist_ok=True)
    target = requests / f"{job_id}.json"
    temp = requests / f".{job_id}.tmp"
    payload = {"job_id": job_id, "created_unix": int(time.time()), **payload}
    temp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    temp.replace(target)
    return job_id


def _read_job(job_id: str) -> dict[str, Any]:
    if not JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid job id")
    result = CONTROL_DIR / "results" / f"{job_id}.json"
    processing = CONTROL_DIR / "processing" / f"{job_id}.json"
    request = CONTROL_DIR / "requests" / f"{job_id}.json"
    if result.exists():
        data = json.loads(result.read_text(encoding="utf-8"))
        if isinstance(data.get("output"), str) and len(data["output"]) > 16000:
            data["output"] = data["output"][-16000:]
            data["output_truncated"] = True
        return data
    if processing.exists():
        return {"job_id": job_id, "status": "running"}
    if request.exists():
        return {"job_id": job_id, "status": "queued"}
    return {"job_id": job_id, "status": "unknown"}


def _runner_request(payload: dict[str, Any], timeout_seconds: float = 8.0) -> dict[str, Any]:
    """Send one internal maintenance-runner request and wait for its bounded result."""
    job_id = _write_job(payload)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        result = _read_job(job_id)
        if result.get("status") in {"succeeded", "failed"}:
            return result
        time.sleep(0.1)
    return {"job_id": job_id, "status": "timeout"}


def _compact_runner_request(
    payload: dict[str, Any],
    fields: tuple[str, ...],
    *,
    timeout_seconds: float = 8.0,
) -> str:
    raw = _runner_request(payload, timeout_seconds=timeout_seconds)
    result: dict[str, Any] = {"status": raw.get("status", "unknown")}
    for field in fields:
        if field in raw:
            result[field] = raw[field]
    if raw.get("error"):
        result["error"] = str(raw["error"])
    if result["status"] == "timeout" and raw.get("job_id"):
        result["job_id"] = raw["job_id"]
    return json.dumps(result, separators=(",", ":"))


def _read_runtime_secret(path: str) -> str | None:
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except (FileNotFoundError, PermissionError, OSError):
        return None
    return value or None


def _assert_scout_image_size(image: str, raw: dict[str, Any] | None = None) -> None:
    if SCOUT_MAX_IMAGE_BYTES <= 0:
        return
    if raw is None:
        raw = _json("GET", f"/images/{_quote(image)}/json") or {}
    size = int(raw.get("Size") or 0)
    if size > SCOUT_MAX_IMAGE_BYTES:
        raise ValueError(
            "Docker Scout remote scan refused: "
            f"{image} is {_bytes_human(size)}, above the configured "
            f"{_bytes_human(SCOUT_MAX_IMAGE_BYTES)} limit. "
            "Use scout_full_scan for host-based scanning instead."
        )


def _scout(args: list[str], timeout: int = 180) -> str:
    env = os.environ.copy()
    # Never inherit Docker Hub credentials from the long-lived MCP container.
    # The host supervisor materializes them into tmpfs files; only the short-lived
    # docker-scout subprocess receives the decrypted values.
    env.pop("DOCKER_SCOUT_HUB_USER", None)
    env.pop("DOCKER_SCOUT_HUB_PASSWORD", None)

    user_file = os.environ.get(
        "DOCKER_SCOUT_HUB_USER_FILE",
        "/run/dockerlocal-secrets/scout_hub_user",
    )
    password_file = os.environ.get(
        "DOCKER_SCOUT_HUB_PASSWORD_FILE",
        "/run/dockerlocal-secrets/scout_hub_password",
    )
    scout_user = _read_runtime_secret(user_file)
    scout_password = _read_runtime_secret(password_file)
    if scout_user:
        env["DOCKER_SCOUT_HUB_USER"] = scout_user
    if scout_password:
        env["DOCKER_SCOUT_HUB_PASSWORD"] = scout_password

    env.setdefault("DOCKER_HOST", "tcp://host.docker.internal:23750")
    env.setdefault("DOCKER_SCOUT_NEW_VERSION_WARN", "false")
    env.setdefault("NO_COLOR", "1")

    # Public MCP calls may use an ephemeral per-job cache so a scan cannot leave
    # persistent scratch data in the container tmpfs. The process lock also keeps
    # peak scratch usage bounded to one Scout job at a time.
    with _SCOUT_LOCK:
        if SCOUT_EPHEMERAL_CACHE:
            with tempfile.TemporaryDirectory(prefix="docker-scout-", dir="/tmp") as cache_dir:
                env["DOCKER_SCOUT_CACHE_DIR"] = cache_dir
                result = subprocess.run(
                    ["/usr/local/bin/docker-scout", *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    env=env,
                )
        else:
            env.setdefault("DOCKER_SCOUT_CACHE_DIR", "/tmp/docker-scout")
            result = subprocess.run(
                ["/usr/local/bin/docker-scout", *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
    output = result.stdout or ""
    if len(output) > MAX_OUTPUT:
        output = output[:MAX_OUTPUT] + "\n...[output truncated]"
    if result.returncode != 0:
        raise RuntimeError(f"Docker Scout failed ({result.returncode}):\n{output[-12000:]}")
    return output


@mcp.tool(annotations=READ_ONLY)
def containers_list(include_stopped: bool = True) -> list[dict[str, Any]]:
    """List local Docker containers without modifying them."""
    rows = _json("GET", "/containers/json", query={"all": "1" if include_stopped else "0"}) or []
    return [
        {
            "id": row.get("Id"),
            "names": row.get("Names"),
            "image": row.get("Image"),
            "image_id": row.get("ImageID"),
            "state": row.get("State"),
            "status": row.get("Status"),
            "ports": row.get("Ports"),
            "networks": list((row.get("NetworkSettings") or {}).get("Networks", {}).keys()),
        }
        for row in rows
    ]


@mcp.tool(annotations=READ_ONLY)
def container_inspect(container: str) -> dict[str, Any]:
    """Inspect one container without environment variables, command arguments or raw labels; include the recorded image manifest digest and OCI revision claim when available."""
    container = _container(container)
    raw = _json("GET", f"/containers/{_quote(container)}/json") or {}

    state = raw.get("State") or {}
    config = raw.get("Config") or {}
    host = raw.get("HostConfig") or {}
    network = raw.get("NetworkSettings") or {}
    health = state.get("Health") or {}
    descriptor = raw.get("ImageManifestDescriptor")
    manifest_digest = descriptor.get("digest") if isinstance(descriptor, dict) else None
    labels = config.get("Labels")
    revision = labels.get("org.opencontainers.image.revision") if isinstance(labels, dict) else None

    networks = {}
    for name, value in (network.get("Networks") or {}).items():
        networks[name] = {
            "ip_address": value.get("IPAddress"),
            "gateway": value.get("Gateway"),
            "aliases": value.get("Aliases"),
        }

    mounts = [
        {
            "type": m.get("Type"),
            "name": m.get("Name"),
            "source": m.get("Source"),
            "destination": m.get("Destination"),
            "rw": m.get("RW"),
        }
        for m in (raw.get("Mounts") or [])
    ]

    return {
        "id": raw.get("Id"),
        "name": (raw.get("Name") or "").lstrip("/"),
        "image": config.get("Image"),
        "image_id": raw.get("Image"),
        "image_manifest_digest": manifest_digest if isinstance(manifest_digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_digest) else None,
        # A container label is a recorded claim, not verified image provenance.
        "recorded_image_revision": revision if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision) else None,
        "created": raw.get("Created"),
        "platform": raw.get("Platform"),
        "configured_user": config.get("User") or "",
        "restart_count": raw.get("RestartCount"),
        "state": {
            "status": state.get("Status"),
            "running": state.get("Running"),
            "paused": state.get("Paused"),
            "restarting": state.get("Restarting"),
            "started_at": state.get("StartedAt"),
            "finished_at": state.get("FinishedAt"),
            "exit_code": state.get("ExitCode"),
            "oom_killed": state.get("OOMKilled") if isinstance(state.get("OOMKilled"), bool) else None,
            "health": health.get("Status"),
        },
        "restart_policy": (host.get("RestartPolicy") or {}).get("Name"),
        "ports": network.get("Ports"),
        "networks": networks,
        "mounts": mounts,
    }


@mcp.tool(annotations=READ_ONLY)
def container_logs(container: str, tail: int = 200) -> dict[str, Any]:
    """Read up to 1000 recent log lines from one container with basic secret redaction."""
    container = _container(container)
    tail = max(1, min(int(tail), 1000))
    body, _ = _api(
        "GET",
        f"/containers/{_quote(container)}/logs",
        query={"stdout": "1", "stderr": "1", "timestamps": "1", "tail": str(tail)},
        timeout=30,
    )
    return {"container": container, "tail": tail, "logs": _redact(_decode_logs(body))}


@mcp.tool(annotations=READ_ONLY)
def container_stats(container: str) -> dict[str, Any]:
    """Return one non-streaming CPU, memory, network and PID snapshot."""
    container = _container(container)
    s = _json("GET", f"/containers/{_quote(container)}/stats", query={"stream": "false"}, timeout=30) or {}

    cpu = s.get("cpu_stats") or {}
    precpu = s.get("precpu_stats") or {}
    cpu_delta = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (precpu.get("cpu_usage") or {}).get("total_usage", 0)
    sys_delta = cpu.get("system_cpu_usage", 0) - precpu.get("system_cpu_usage", 0)
    cpus = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    cpu_percent = (cpu_delta / sys_delta * cpus * 100.0) if cpu_delta > 0 and sys_delta > 0 else 0.0

    mem = s.get("memory_stats") or {}
    usage = float(mem.get("usage") or 0)
    limit = float(mem.get("limit") or 0)
    mem_percent = (usage / limit * 100.0) if limit else 0.0

    nets = s.get("networks") or {}
    rx = sum(float(v.get("rx_bytes") or 0) for v in nets.values())
    tx = sum(float(v.get("tx_bytes") or 0) for v in nets.values())

    return {
        "container": container,
        "cpu_percent": round(cpu_percent, 2),
        "memory": _bytes_human(usage),
        "memory_limit": _bytes_human(limit),
        "memory_percent": round(mem_percent, 2),
        "network_rx": _bytes_human(rx),
        "network_tx": _bytes_human(tx),
        "pids": (s.get("pids_stats") or {}).get("current"),
    }


@mcp.tool(annotations=READ_ONLY)
def compose_status(project: str | None = None) -> list[dict[str, Any]]:
    """Summarize Compose projects using Docker labels; no Compose files are opened."""
    if project is not None:
        project = _project(project)

    rows = _json("GET", "/containers/json", query={"all": "1"}) or []
    grouped: dict[str, dict[str, Any]] = {}

    for row in rows:
        labels = row.get("Labels") or {}
        name = labels.get("com.docker.compose.project")
        if not name or (project is not None and name != project):
            continue
        item = grouped.setdefault(
            name,
            {
                "project": name,
                "config_files": labels.get("com.docker.compose.project.config_files"),
                "working_dir": labels.get("com.docker.compose.project.working_dir"),
                "containers": [],
            },
        )
        item["containers"].append(
            {
                "name": (row.get("Names") or [None])[0],
                "service": labels.get("com.docker.compose.service"),
                "image": row.get("Image"),
                "state": row.get("State"),
                "status": row.get("Status"),
            }
        )
    return list(grouped.values())


def _running_manifest(row, inspect):
    return inspect.get("ImageManifestDescriptor") or row.get("ImageManifestDescriptor") or {}


def _is_image_index(image):
    return (image.get("Descriptor") or {}).get("mediaType") in (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    )


def _image_identity_match(row, inspect, image):
    """True/False only for comparable identities; None when evidence is incomplete."""
    image_id = str(image.get("Id") or "")
    running_id = str(inspect.get("Image") or row.get("ImageID") or "")
    manifest = _running_manifest(row, inspect).get("digest")
    manifests = image.get("Manifests") or []
    if not image_id:
        return None
    if manifest:
        if manifest in {image_id, (image.get("Descriptor") or {}).get("digest")}:
            return True
        if any(m.get("ID") == manifest for m in manifests):
            return True
        # A config ID is not a manifest ID; a missing manifest list is not proof of drift.
        return False if manifests else None
    if running_id and running_id == image_id:
        return True
    container_id = row.get("Id")
    if container_id and any(container_id in ((m.get("ImageData") or {}).get("Containers") or []) for m in manifests):
        return True
    target_id = _is_image_index(image) or any(
        ref.rsplit("@", 1)[-1] == image_id for ref in image.get("RepoDigests") or [] if "@" in ref
    )
    if manifests or not running_id or target_id:
        return None
    return False


def _inspect_running_image(image_id, descriptor, images):
    manifest = descriptor.get("digest")
    target = manifest or image_id
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", target):
        return None
    try:
        image = _json("GET", f"/images/{_quote(target)}/json") or {}
    except Exception:
        image = {}
    if image.get("Id") == target and not _is_image_index(image):
        return image

    platform = descriptor.get("platform") or {}
    if not manifest or not platform.get("os") or not platform.get("architecture"):
        return None
    selector = {key: platform[key] for key in ("os", "architecture", "variant") if platform.get(key)}
    candidates = (
        candidate.get("Id") or "" for candidate in images
        if any(entry.get("ID") == manifest for entry in candidate.get("Manifests") or [])
    )
    target_id = next((digest for digest in chain(candidates, (image_id,))
                      if digest != manifest and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)), None)
    if target_id is None:
        return None
    image = _json("GET", f"/images/{_quote(target_id)}/json", query={"platform": json.dumps(selector)}) or {}
    if image.get("Id") == manifest and (image.get("Descriptor") or {}).get("digest") == manifest and not _is_image_index(image):
        return image
    return None


def _audit_inventory():
    rows = _json("GET", "/containers/json", query={"all": "1"})
    images = _json("GET", "/images/json", query={"all": "0", "manifests": "1"})
    if not isinstance(rows, list) or not isinstance(images, list):
        raise RuntimeError("Docker inventory response is unavailable")
    inspections = {}
    failed = []
    for row in rows:
        container_id = str(row.get("Id") or "")
        try:
            if container_id and container_id not in inspections:
                inspect = _json("GET", f"/containers/{_quote(container_id)}/json") or {}
                if not isinstance(inspect, dict) or not inspect.get("Image"):
                    failed.append(container_id)
                if isinstance(inspect, dict):
                    inspections[container_id] = inspect
            elif not container_id:
                failed.append(None)
        except Exception:
            # The inventory still supports list-based fallback for this container.
            failed.append(container_id)
    return rows, images, inspections, failed


@mcp.tool(annotations=READ_ONLY)
def mcp_deployment_audit(include_image_usage: bool = False):
    """Audit health, desired Compose config, image drift and runtime source. Optionally include image usage and digests from the same inventory."""
    rows, images, inspections, failed = _audit_inventory()
    payload = _deployment_audit(rows, images, inspections)
    if include_image_usage:
        payload["image_usage"] = _image_usage_audit(rows, images, inspections)
        payload["container_inspect_failures"] = failed
    return json.dumps(payload, separators=(",", ":"))


def _deployment_audit(rows, images, inspections):
    try:
        desired_state = _runner_request({"action": "compose_desired_state"})
        if desired_state.get("status") != "succeeded":
            desired_state = {
                "status": desired_state.get("status", "unavailable"),
                "projects": {},
                "errors": [{"error": "maintenance_runner_unavailable"}],
            }
        else:
            desired_state.setdefault("projects", {})
            desired_state.setdefault("errors", [])
    except Exception as exc:
        desired_state = {
            "status": "unavailable",
            "projects": {},
            "errors": [{"error": type(exc).__name__}],
        }

    try:
        source_audit = _json("GET", "/dockerlocal/runtime-source-drift")
        if not isinstance(source_audit, dict) or not source_audit.get("status"):
            raise ValueError("Runtime source audit response is unavailable")
        source_audit.setdefault("checked_files", 0)
        source_audit.setdefault("drift", [])
        source_audit.setdefault("errors", [])
    except Exception as exc:
        source_audit = {
            "status": "unavailable",
            "checked_files": 0,
            "drift": [],
            "errors": [{"error": type(exc).__name__}],
        }

    images_by_ref: dict[str, dict] = {}
    for image in images:
        image_id = str(image.get("Id") or "")
        if not image_id:
            continue
        for ref in image.get("RepoTags") or []:
            images_by_ref[str(ref)] = image
        for ref in image.get("RepoDigests") or []:
            images_by_ref[str(ref)] = image

    projects: dict[str, dict[str, Any]] = {}
    unmanaged: list[dict[str, Any]] = []
    stopped_or_unhealthy: list[dict[str, Any]] = []
    retained_legacy: list[dict[str, Any]] = []
    image_drift: list[dict[str, Any]] = []
    image_identity_unknown: list[dict[str, Any]] = []
    compose_config_drift: list[dict[str, Any]] = []
    custom_running_images = {}
    for row in rows:
        labels = row.get("Labels") or {}
        name = ((row.get("Names") or [""])[0] or "").lstrip("/")
        project = labels.get("com.docker.compose.project")
        service = labels.get("com.docker.compose.service")
        state = row.get("State")
        status = row.get("Status")
        container_id = str(row.get("Id") or "")

        inspect = inspections.get(container_id, {})

        config = inspect.get("Config") or {}
        inspect_labels = config.get("Labels") or labels
        configured_image = str(config.get("Image") or row.get("Image") or "")
        running_image_id = str(inspect.get("Image") or row.get("ImageID") or "")
        # Restrict provenance reporting to images built specifically for this
        # local stack, not published third-party images with immutable digests.
        if configured_image.startswith(("dockerlocal-", "firecrawl-", "influencerresearch-")):
            descriptor = _running_manifest(row, inspect)
            manifest = descriptor.get("digest") or ""
            custom_running_images[running_image_id, manifest] = (configured_image, descriptor)
        running_config_hash = str(inspect_labels.get("com.docker.compose.config-hash") or "")

        desired_project = (desired_state.get("projects") or {}).get(str(project or ""), {})
        desired_service = (desired_project.get("services") or {}).get(str(service or ""), {})
        desired_image = str(desired_service.get("image") or "")
        desired_config_hash = str(desired_service.get("config_hash") or "")

        if project and service and desired_service:
            image_mismatch = bool(
                desired_image
                and _normalize_image_ref(desired_image)
                != _normalize_image_ref(configured_image)
            )
            hash_mismatch = bool(
                desired_config_hash
                and running_config_hash
                and desired_config_hash != running_config_hash
            )
            if image_mismatch or hash_mismatch:
                compose_config_drift.append(
                    {
                        "name": name,
                        "project": project,
                        "service": service,
                        "desired_image": desired_image or None,
                        "running_configured_image": configured_image or None,
                        "desired_config_hash": desired_config_hash or None,
                        "running_config_hash": running_config_hash or None,
                        "image_mismatch": image_mismatch,
                        "config_hash_mismatch": hash_mismatch,
                    }
                )

        if project:
            item = projects.setdefault(
                project,
                {"project": project, "containers": [], "running": 0, "non_running": 0},
            )
            item["containers"].append(
                {
                    "name": name,
                    "service": service,
                    "image": configured_image,
                    "state": state,
                    "status": status,
                }
            )
            if state == "running":
                item["running"] += 1
            else:
                item["non_running"] += 1
        else:
            unmanaged.append(
                {
                    "name": name,
                    "image": configured_image,
                    "state": state,
                    "status": status,
                    "created": row.get("Created"),
                }
            )

        # A running legacy service is unexpected with the verified Rust deployment.
        rust_firecrawl = project == "firecrawl" and desired_project.get("engine_mode") == "rust"
        desired_services = desired_project.get("services")
        in_desired = service in (desired_services or {})
        retained = (
            rust_firecrawl and service in {"redis", "rabbitmq", "nuq-postgres"}
            and not in_desired and state == "exited"
        )
        # The script-backed registration can verify Rust mode without a Compose service inventory.
        verified_rust_without_services = rust_firecrawl and desired_services == {}
        # These Firecrawl Compose dependencies explicitly require service_completed_successfully.
        init_job = (
            project == "firecrawl" and (in_desired or verified_rust_without_services)
            and (service in {"camofox-research-secrets-init", "public-proxy-metrics-init"}
                 or (rust_firecrawl and service == "rust-init"))
        )
        inspect_state = inspect.get("State") or {}
        exit_code = inspect_state.get("ExitCode")
        completed_init = (
            init_job and state == "exited" and type(exit_code) is int and exit_code == 0
            and inspect_state.get("OOMKilled") is not True
        )
        unexpected_legacy = (
            rust_firecrawl and service in {"redis", "rabbitmq", "nuq-postgres"}
            and state == "running"
        )
        if retained:
            retained_legacy.append({"name": name, "project": project, "service": service, "state": state})
        if not retained and not completed_init and (
            state != "running" or "unhealthy" in str(status or "").lower() or unexpected_legacy
        ):
            stopped_or_unhealthy.append(
                {
                    "name": name,
                    "project": project,
                    "service": service,
                    "state": state,
                    "status": status,
                }
            )

        normalized = _normalize_image_ref(configured_image)
        refs = [configured_image, normalized]
        current = next((images_by_ref[ref] for ref in refs if ref in images_by_ref), None)
        if current:
            match = _image_identity_match(row, inspect, current)
            if match is not True:
                findings = image_drift if match is False else image_identity_unknown
                findings.append({
                    "name": name,
                    "project": project,
                    "service": service,
                    "configured_image": configured_image,
                    "running_image_id": running_image_id,
                    "current_local_image_id": current["Id"],
                })

    # OCI image metadata is a recorded build claim, not a cryptographic
    # attestation. Keep unlabeled images explicitly UNKNOWN; never guess a SHA
    # from image creation timestamps, tags or a checkout's current HEAD.
    image_provenance: list[dict[str, Any]] = []
    for (image_id, manifest), (image, descriptor) in sorted(custom_running_images.items()):
        item: dict[str, Any] = {
            "image": image,
            "image_id": image_id or None,
            "status": "unknown",
            "source": None,
            "revision": None,
        }
        if any(re.fullmatch(r"sha256:[0-9a-f]{64}", digest) for digest in (image_id, manifest)):
            try:
                raw_image = _inspect_running_image(image_id, descriptor, images)
                if raw_image is None:
                    item["status"] = "unavailable"
                raw_image = raw_image or {}
                labels = (raw_image.get("Config") or {}).get("Labels") or {}
                revision = str(labels.get("org.opencontainers.image.revision") or "")
                source = str(labels.get("org.opencontainers.image.source") or "")
                if (
                    re.fullmatch(r"[0-9a-f]{40}", revision)
                    and re.fullmatch(r"https://github[.]com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source)
                ):
                    item.update(status="recorded", source=source, revision=revision)
            except Exception:
                item["status"] = "unavailable"
        image_provenance.append(item)

    seen_projects = set(projects)
    expected = set(EXPECTED_MCP_PROJECTS)
    missing_expected = sorted(expected - seen_projects)

    payload = {
        "timestamp_unix": int(time.time()),
        "expected_projects": list(EXPECTED_MCP_PROJECTS),
        "missing_expected_projects": missing_expected,
        "projects": sorted(projects.values(), key=lambda x: x["project"]),
        "unmanaged_containers": unmanaged,
        "stopped_or_unhealthy": stopped_or_unhealthy,
        "retained_legacy": retained_legacy,
        "local_image_drift": image_drift,
        "local_image_identity_unknown": image_identity_unknown,
        "image_provenance": image_provenance,
        "compose_desired_state": {
            "status": desired_state.get("status"),
            "errors": desired_state.get("errors") or [],
        },
        "compose_config_drift": compose_config_drift,
        "runtime_source_audit": {
            "status": source_audit.get("status"),
            "checked_files": int(source_audit.get("checked_files") or 0),
            "errors": source_audit.get("errors") or [],
        },
        "runtime_source_drift": source_audit.get("drift") or [],
        "summary": {
            "compose_projects": len(projects),
            "unmanaged_containers": len(unmanaged),
            "stopped_or_unhealthy": len(stopped_or_unhealthy),
            "retained_legacy": len(retained_legacy),
            "local_image_drift": len(image_drift),
            "local_image_identity_unknown": len(image_identity_unknown),
            "local_images_without_recorded_revision": sum(
                item["status"] != "recorded" for item in image_provenance
            ),
            "compose_config_drift": len(compose_config_drift),
            "runtime_source_drift": len(source_audit.get("drift") or []),
            "missing_expected_projects": len(missing_expected),
        },
    }
    return payload


@mcp.tool(annotations=READ_ONLY)
def image_usage_audit():
    """Classify local images by container use and report repository-level superseded hints.

    Hints are never declared safe for deletion because an unused local image may still
    be an active Dockerfile build-stage/base dependency.
    """
    rows, images, inspections, _ = _audit_inventory()
    payload = _image_usage_audit(rows, images, inspections)
    return json.dumps(payload, separators=(",", ":"))


def _image_usage_audit(rows, images, inspections):
    in_use_by: dict[str, list[str]] = {}
    unknown_by: dict[str, list[str]] = {}
    for image in images:
        image_id = str(image.get("Id") or "")
        for row in rows:
            container_id = str(row.get("Id") or "")
            name = ((row.get("Names") or [""])[0] or "").lstrip("/")
            match = _image_identity_match(row, inspections.get(container_id, {}), image)
            if match is True:
                in_use_by.setdefault(image_id, []).append(name)
            elif match is None:
                unknown_by.setdefault(image_id, []).append(name)

    used_repos: set[str] = set()
    for image in images:
        image_id = str(image.get("Id") or "")
        if image_id not in in_use_by:
            continue
        for tag in image.get("RepoTags") or []:
            used_repos.add(_repo_from_tag(str(tag)))

    items: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    protected_words = re.compile(r"(?i)(?:^|[:/._-])(backup|snapshot|archive|keep|rollback)(?:$|[:/._-])")

    for image in images:
        image_id = str(image.get("Id") or "")
        tags = [str(x) for x in (image.get("RepoTags") or [])]
        used_by = in_use_by.get(image_id, [])
        repos = {_repo_from_tag(tag) for tag in tags}
        protected = any(protected_words.search(tag) for tag in tags)
        unknown = unknown_by.get(image_id, [])
        superseded_hint = bool(tags) and not used_by and not unknown and bool(repos) and all(repo in used_repos for repo in repos)
        item = {
            "id": image_id,
            "tags": tags,
            "repo_digests": image.get("RepoDigests") or [],
            "created": image.get("Created"),
            "size": _bytes_human(float(image.get("Size") or 0)),
            "in_use_by": used_by,
            "usage_unknown_by": unknown,
            "protected_name": protected,
            "superseded_repository_hint": superseded_hint,
        }
        items.append(item)
        if superseded_hint and not protected:
            candidates.append(item)

    payload = {
        "images": items,
        # Compatibility field retained deliberately, but no heuristic-only image is
        # called safe. Deletion requires an explicit pinned ref through
        # cleanup_superseded_images.
        "safe_superseded_candidates": [],
        "repository_superseded_hints": candidates,
        "cleanup_requires_explicit_ref": True,
        "summary": {
            "images": len(items),
            "in_use": sum(1 for item in items if item["in_use_by"]),
            "unused": sum(1 for item in items if not item["in_use_by"] and not item["usage_unknown_by"]),
            "unknown": sum(1 for item in items if not item["in_use_by"] and item["usage_unknown_by"]),
            "safe_superseded_candidates": 0,
            "repository_superseded_hints": len(candidates),
        },
    }
    return payload


@mcp.tool(annotations=DESTRUCTIVE)
def cleanup_superseded_images(image_refs: list[str]):
    """Remove only explicitly requested local image refs that no container uses."""
    if not isinstance(image_refs, list) or not (1 <= len(image_refs) <= 20):
        raise ValueError("image_refs must contain 1-20 explicit image references")

    clean_refs: list[str] = []
    for raw_ref in image_refs:
        ref = _image(str(raw_ref or "").strip())
        last = ref.rsplit("/", 1)[-1]
        if not (ref.startswith("sha256:") or "@sha256:" in ref or ":" in last):
            raise ValueError("Cleanup requires an explicit tag or immutable digest")
        if ref not in clean_refs:
            clean_refs.append(ref)

    raw = _json(
        "POST",
        "/dockerlocal/cleanup-superseded-images",
        query={"refs": json.dumps(clean_refs, separators=(",", ":"))},
        timeout=180,
    ) or {}
    return json.dumps(raw, separators=(",", ":"))


@mcp.tool(annotations=DESTRUCTIVE)
def compose_redeploy(
    project: str,
    services: list[str] | None = None,
    operation: Literal["redeploy_current", "rebuild_and_redeploy", "sync_upstream", "build_only", "deploy_staged", "update_stateless"] = "rebuild_and_redeploy",
):
    """Queue a reviewed allowlisted project action; no paths, commands or image refs accepted."""
    project = _project(project)
    clean_services: list[str] = []
    for service in services or []:
        if not COMPOSE_PROJECT.fullmatch(service):
            raise ValueError("Invalid service name")
        clean_services.append(service)

    if operation not in {"redeploy_current", "rebuild_and_redeploy", "sync_upstream", "build_only", "deploy_staged", "update_stateless"}:
        raise ValueError("Unsupported maintenance operation")
    if operation in {"sync_upstream", "build_only", "deploy_staged"} and clean_services:
        raise ValueError("Restricted script-backed operations cannot accept services")
    # One operation per explicitly reviewed stateless Firecrawl service.
    if operation == "update_stateless":
        stateless = {
            "api", "mcp", "playwright-service", "browser-session-service",
            "playwright-public-proxy-service",
        }
        if project != "firecrawl" or len(clean_services) != 1 or clean_services[0] not in stateless:
            raise ValueError("Stateful or unreviewed service cannot use update_stateless")

    job_id = _write_job(
        {
            "action": "compose_redeploy",
            "project": project,
            "services": clean_services,
            "operation": operation,
        }
    )
    return json.dumps(
        {"job_id": job_id, "status": "queued", "operation": operation},
        separators=(",", ":"),
    )


@mcp.tool(annotations=READ_ONLY)
def repo_status(repo: str):
    """Read HEAD and pull eligibility for one allowlisted local repository alias."""
    repo = _maintenance_alias(repo)
    return _compact_runner_request(
        {"action": "repo_status", "repo": repo},
        ("repo", "branch", "head", "clean", "conflicts", "origin_ok", "eligible_for_pull"),
    )


@mcp.tool(annotations=WRITE_SAFE)
def repo_pull_ff(repo: str):
    """Fast-forward one allowlisted clean main checkout from its exact allowlisted origin."""
    repo = _maintenance_alias(repo)
    return _compact_runner_request(
        {"action": "repo_pull_ff", "repo": repo},
        ("action", "repo", "branch", "before_head", "after_head", "changed", "clean"),
        timeout_seconds=30.0,
    )


@mcp.tool(annotations=READ_ONLY)
def port_registry_status():
    """Read the persistent host MCP port registry and current listener ownership."""
    return _port_registry_status()


def _port_registry_status():
    return _compact_runner_request(
        {"action": "port_registry_status"},
        ("version", "range_start", "range_end", "services", "docker_reserved_ports", "unregistered_listeners"),
        timeout_seconds=12.0,
    )


@mcp.tool(annotations=READ_ONLY)
def scheduled_task_status(task: str):
    """Read state and execution principal for one allowlisted Windows Scheduled Task alias."""
    task = _maintenance_alias(task)
    return _compact_runner_request(
        {"action": "scheduled_task_status", "task": task},
        (
            "task", "state", "principal", "run_level", "last_run_time", "last_task_result",
            "next_run_time", "report_status", "report_header", "report_mtime",
        ),
        timeout_seconds=12.0,
    )


@mcp.tool(annotations=WRITE_SAFE)
def scheduled_task_control(
    task: str,
    operation: Literal["start", "stop", "restart"],
):
    """Start, stop, or restart one allowlisted Windows Scheduled Task alias."""
    task = _maintenance_alias(task)
    if operation not in {"start", "stop", "restart"}:
        raise ValueError("Unsupported Scheduled Task operation")
    return _compact_runner_request(
        {"action": "scheduled_task_control", "task": task, "operation": operation},
        ("action", "task", "operation", "before_state", "after_state", "last_task_result"),
        timeout_seconds=20.0,
    )


@mcp.tool(annotations=READ_ONLY)
def maintenance_job_status(job_id: str):
    """Read status and bounded output for a previously queued host maintenance job."""
    return json.dumps(_read_job(job_id), separators=(",", ":"))


@mcp.tool(annotations=READ_ONLY)
def runtime_supervisor_status(log_tail: int = 40):
    """Report host runtime-supervisor state and a bounded, redacted log tail."""
    log_tail = max(1, min(int(log_tail), 200))
    state_path = CONTROL_DIR / "runtime-supervisor-state.json"
    log_path = CONTROL_DIR / "runtime-supervisor.log"

    payload: dict[str, Any] = {"status": "missing", "state": None, "log_tail": []}

    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
            updated = int(state.get("updated_unix") or 0)
            age = max(0, int(time.time()) - updated) if updated else None
            payload["state"] = state
            payload["age_seconds"] = age
            payload["status"] = (
                "running"
                if age is not None
                and age <= 30
                and str(state.get("status") or "") not in {"stopped", "failed"}
                else "stale"
            )
        except Exception as exc:
            payload["status"] = "invalid"
            payload["state_error"] = str(exc)

    if log_path.exists():
        try:
            lines = log_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            payload["log_tail"] = [_redact(line) for line in lines[-log_tail:]]
        except Exception as exc:
            payload["log_error"] = str(exc)

    return json.dumps(payload, separators=(",", ":"))


@mcp.tool(annotations=READ_ONLY)
def host_disk_usage():
    """Read fixed-drive capacity and free space from Windows, without shell access or cleanup."""
    return _host_disk_usage()


def _host_disk_usage():
    return _compact_runner_request(
        {"action": "host_disk_usage"},
        ("measurement_status", "measured_unix", "drives"),
        timeout_seconds=12.0,
    )


DEV_MAINTENANCE_FIELDS = (
    "report_status", "reason", "report_mode", "started", "finished", "age_hours", "run_status",
    "agent_state", "updated", "available", "deferred", "failed", "needs_approval", "errors",
    "verification", "path_duplicates", "invalid_rows", "task_state", "next_run",
)


@mcp.tool(annotations=READ_ONLY)
def dev_maintenance_status():
    """Summarize the latest weekly Windows dev-toolchain maintenance report: run time, age, updates done, available, deferred or awaiting approval, errors, verification and next scheduled run."""
    return _compact_runner_request(
        {"action": "dev_maintenance_status"},
        DEV_MAINTENANCE_FIELDS,
        timeout_seconds=12.0,
    )


def _trade_alert_status():
    return _compact_runner_request(
        {"action": "trade_alert_status"},
        ("startup_status", "process_status", "process_count", "measured_unix"),
        timeout_seconds=12.0,
    )


@mcp.tool(annotations=READ_ONLY)
def maintenance_runner_status(include_host_checks: bool = False):
    """Read runner health and optionally disk capacity, MCP port registry and fixed read-only Trade Alert status, each with its own status."""
    payload = _runner_heartbeat()
    if include_host_checks:
        for name, read in (("disk", _host_disk_usage), ("ports", _port_registry_status), ("trade_alert", _trade_alert_status)):
            try:
                result = json.loads(read())
                result.pop("error", None)
                payload[name] = result
            except Exception:
                payload[name] = {"status": "unavailable"}
    return json.dumps(payload, separators=(",", ":"))


def _runner_heartbeat():
    heartbeat = CONTROL_DIR / "runner-heartbeat.json"
    if not heartbeat.exists():
        return {"status": "missing"}
    try:
        data = json.loads(heartbeat.read_text(encoding="utf-8"))
        updated = int(data.get("updated_unix") or 0)
    except Exception:
        return {"status": "invalid"}
    age = max(0, int(time.time()) - updated) if updated else None
    raw_status = str(data.get("status") or "")
    job_id = str(data.get("job_id") or "")
    processing = (
        bool(job_id)
        and JOB_ID.fullmatch(job_id) is not None
        and (CONTROL_DIR / "processing" / f"{job_id}.json").exists()
    )

    if raw_status == "busy" and processing and age is not None and age <= 3600:
        status = "busy"
    elif raw_status == "running" and age is not None and age <= 10:
        status = "running"
    else:
        status = "stale"

    payload = {
        "status": status,
        "age_seconds": age,
        "pid": data.get("pid"),
    }
    if status == "busy":
        payload["job_id"] = job_id
        payload["project"] = data.get("project")

    return payload


@mcp.tool(annotations=DESTRUCTIVE)
def cleanup_stale_mcp_containers(min_age_minutes: int = 15):
    """Remove only stale, unmanaged MCP discovery-probe containers proven by their probe log signature."""
    minutes = max(5, min(int(min_age_minutes), 24 * 60))
    raw = _json(
        "POST",
        "/dockerlocal/cleanup-stale-mcp-probes",
        query={"min_age_seconds": str(minutes * 60)},
        timeout=90,
    ) or {}
    raw["min_age_minutes"] = minutes
    return json.dumps(raw, separators=(",", ":"))


@mcp.tool(annotations=READ_ONLY)
def images_list() -> list[dict[str, Any]]:
    """List local Docker images."""
    rows = _json("GET", "/images/json", query={"all": "0"}) or []
    return [
        {
            "id": row.get("Id"),
            "repo_tags": row.get("RepoTags"),
            "repo_digests": row.get("RepoDigests"),
            "created": row.get("Created"),
            "size": _bytes_human(float(row.get("Size") or 0)),
        }
        for row in rows
    ]


@mcp.tool(annotations=READ_ONLY)
def image_inspect(image: str) -> dict[str, Any]:
    """Inspect local image metadata."""
    image = _image(image)
    raw = _json("GET", f"/images/{_quote(image)}/json") or {}
    return {
        "id": raw.get("Id"),
        "repo_tags": raw.get("RepoTags"),
        "repo_digests": raw.get("RepoDigests"),
        "created": raw.get("Created"),
        "architecture": raw.get("Architecture"),
        "os": raw.get("Os"),
        "size": _bytes_human(float(raw.get("Size") or 0)),
    }


@mcp.tool(annotations=WRITE_SAFE)
def image_pull(image: str) -> dict[str, Any]:
    """Pull a public image. Does not recreate running containers."""
    image = _image(image)
    body, _ = _api("POST", "/images/create", query={"fromImage": image}, timeout=180)

    messages: list[dict[str, Any]] = []
    for line in body.decode("utf-8", "replace").splitlines():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("error"):
            raise RuntimeError(msg["error"])
        if msg.get("status"):
            messages.append({"status": msg.get("status"), "id": msg.get("id")})

    return {"image": image, "status": messages[-20:]}


@mcp.tool(annotations=WRITE_SAFE)
def container_restart(container: str, timeout_seconds: int = 10) -> dict[str, Any]:
    """Restart an existing container without changing its image or configuration."""
    container = _container(container)
    timeout_seconds = max(0, min(int(timeout_seconds), 60))
    _api("POST", f"/containers/{_quote(container)}/restart", query={"t": str(timeout_seconds)}, timeout=90)
    return {"container": container, "restarted": True}


@mcp.tool(annotations=DESTRUCTIVE)
def image_prune_dangling() -> dict[str, Any]:
    """Delete only dangling unused image layers; tagged images are not targeted."""
    filters = json.dumps({"dangling": ["true"]}, separators=(",", ":"))
    raw = _json("POST", "/images/prune", query={"filters": filters}, timeout=90) or {}
    return {
        "images_deleted": raw.get("ImagesDeleted") or [],
        "space_reclaimed": _bytes_human(float(raw.get("SpaceReclaimed") or 0)),
    }


@mcp.tool(annotations=SCOUT_READ)
def scout_quickview(image: str) -> str:
    """Run Docker Scout quickview for a local image."""
    image = _image(image)
    _assert_scout_image_size(image)
    return _scout(["quickview", f"local://{image}"])


@mcp.tool(annotations=SCOUT_READ)
def scout_cves(
    image: str,
    severity: list[str] | None = None,
    only_fixed: bool = False,
    cisa_kev: bool = False,
) -> str:
    """Scan a local image for CVEs with optional severity, fixability and CISA KEV filters."""
    image = _image(image)
    _assert_scout_image_size(image)
    args = ["cves", "--format", "markdown"]
    if severity:
        normalized = [s.lower() for s in severity]
        bad = [s for s in normalized if s not in SEVERITIES]
        if bad:
            raise ValueError(f"Unsupported severity: {', '.join(bad)}")
        args += ["--only-severity", ",".join(normalized)]
    if only_fixed:
        args.append("--only-fixed")
    if cisa_kev:
        args.append("--only-cisa-kev")
    args.append(f"local://{image}")
    return _scout(args)


@mcp.tool(annotations=SCOUT_READ)
def scout_full_scan(
    image: str,
    severity: list[str] | None = None,
    only_fixed: bool = False,
    cisa_kev: bool = False,
) -> str:
    """Queue a host-based Docker Scout CVE scan for a local image, including images above the public 1 GiB limit."""
    image = _image(image)

    normalized: list[str] = []
    for item in severity or []:
        value = str(item).lower()
        if value not in SEVERITIES:
            raise ValueError(f"Unsupported severity: {value}")
        if value not in normalized:
            normalized.append(value)

    if not isinstance(only_fixed, bool) or not isinstance(cisa_kev, bool):
        raise ValueError("only_fixed and cisa_kev must be boolean")

    job_id = _write_job(
        {
            "action": "scout_full_scan",
            "image": image,
            "severity": normalized,
            "only_fixed": only_fixed,
            "cisa_kev": cisa_kev,
        }
    )
    return json.dumps({"job_id": job_id, "status": "queued"}, separators=(",", ":"))


@mcp.tool(annotations=SCOUT_READ)
def scout_recommendations(image: str) -> str:
    """Show Docker Scout remediation recommendations for a local image."""
    image = _image(image)
    _assert_scout_image_size(image)
    return _scout(["recommendations", f"local://{image}"])


@mcp.tool(annotations=SCOUT_READ)
def scout_sbom(image: str, package_type: str | None = None) -> str:
    """Return a package-list SBOM for a local image."""
    image = _image(image)
    raw = _json("GET", f"/images/{_quote(image)}/json") or {}
    _assert_scout_image_size(image, raw)
    image_id = raw.get("Id")
    if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Docker image inspection did not return an immutable image ID")
    args = ["sbom", "--format", "list"]
    if package_type:
        if not re.fullmatch(r"[A-Za-z0-9_.+-]{1,40}", package_type):
            raise ValueError("Invalid package type")
        args += ["--only-package-type", package_type]
    args.append(f"local://{image_id}")
    return _scout(args)


@mcp.tool(annotations=SCOUT_READ)
def scout_compare(image: str, baseline: str, only_fixed: bool = False) -> str:
    """Compare two local images with Docker Scout."""
    image = _image(image)
    baseline = _image(baseline)
    _assert_scout_image_size(image)
    _assert_scout_image_size(baseline)
    args = ["compare", "--format", "json"]
    if only_fixed:
        args.append("--only-fixed")
    args += [f"local://{image}", "--to", f"local://{baseline}"]
    return _scout(args)


if __name__ == "__main__":
    # Install only in runtime entry point; hardening tests import stub SDK modules.
    install_tool_usage(mcp, Path(os.environ.get("DOCKERLOCAL_TOOL_USAGE_DIR", "/var/lib/dockerlocal-tool-usage")) / "usage.sqlite3")
    transport = os.environ.get("DOCKERLOCAL_MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport in {"http", "streamable-http"}:
        host = os.environ.get("DOCKERLOCAL_MCP_HOST", "0.0.0.0")
        port = int(os.environ.get("DOCKERLOCAL_MCP_PORT", "8811"))
        mcp.run(
            transport="http",
            host=host,
            port=port,
            path="/mcp",
            host_origin_protection=False,
        )
    else:
        raise SystemExit(f"Unsupported DOCKERLOCAL_MCP_TRANSPORT: {transport}")
