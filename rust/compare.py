"""Compare the Python DockerLocal server with the Rust port over stdio.

Both run as `docker run -i` with the production stdio hardening flags on the
dockerlocal_default network, talking to the existing read-only socket proxy.
Read-only tools only. Usage: python compare.py [rounds]
"""

from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys
import time

NETWORK = "dockerlocal_default"
API = "http://dockerlocal-socket-proxy:2375"
SERVERS = {
    "python": "dockerlocal-py:local",
    "rust": "dockerlocal-rs:local",
}
CALLS = [
    ("containers_list", {"include_stopped": True}),
    ("container_inspect", {"container": "dockerlocal-socket-proxy"}),
    ("container_stats", {"container": "dockerlocal-socket-proxy"}),
    ("images_list", {}),
    ("image_inspect", {"image": "dockerlocal-socket-proxy:local"}),
    ("container_inspect", {"container": "../not-allowed"}),
    # An exited container: its log tail cannot change between the paired calls.
    ("container_logs", {"container": "firecrawl-rust-init-1", "tail": 50}),
    ("container_logs", {"container": "firecrawl-rust-init-1", "tail": 5000}),
    ("compose_status", {}),
    ("compose_status", {"project": "dockerlocal"}),
    ("compose_status", {"project": "bad name"}),
    # Batch 2: read-only runner/control-file tools. Write tools never run here.
    ("repo_status", {"repo": "docker-mcp"}),
    ("repo_status", {"repo": "../x"}),
    ("repo_status", {"repo": "no-such-repo"}),
    ("scheduled_task_status", {"task": "desktop-tradingview-http"}),
    ("port_registry_status", {}),
    ("host_disk_usage", {}),
    ("dev_maintenance_status", {}),
    ("maintenance_job_status", {"job_id": "9fe8d4e9c0af471fbd1b78501bebd78c"}),
    ("maintenance_job_status", {"job_id": "0" * 32}),
    ("maintenance_job_status", {"job_id": "../../etc"}),
    ("runtime_supervisor_status", {}),
    ("runtime_supervisor_status", {"log_tail": 5}),
    ("maintenance_runner_status", {}),
    ("maintenance_runner_status", {"include_host_checks": True}),
    # Batch 3: audits (read-only; one compose_desired_state runner read per call).
    ("mcp_deployment_audit", {}),
    ("mcp_deployment_audit", {"include_image_usage": True}),
    ("image_usage_audit", {}),
    # Batch 4 write tools: only inputs rejected before any API call or job write, plus one
    # harmless re-pull of a tag already present locally. No restart, prune, cleanup or redeploy runs.
    ("cleanup_superseded_images", {"image_refs": []}),
    ("cleanup_superseded_images", {"image_refs": ["host:5000/app"]}),
    ("cleanup_superseded_images", {"image_refs": ["../x:1"]}),
    ("compose_redeploy", {"project": "bad name"}),
    ("compose_redeploy", {"project": "firecrawl", "services": ["redis"], "operation": "update_stateless"}),
    ("compose_redeploy", {"project": "x", "services": ["svc"], "operation": "build_only"}),
    ("compose_redeploy", {"project": "x", "operation": "rm -rf"}),
    ("container_restart", {"container": "../x"}),
    ("image_pull", {"image": "-bad"}),
    ("image_pull", {"image": "node:26.13.1-alpine"}),
    # Batch 5 Scout: local indexing of a small image plus rejected inputs. scout_full_scan
    # queues a real host job and is never called here.
    ("scout_sbom", {"image": "dockerlocal-socket-proxy:local"}),
    ("scout_sbom", {"image": "dockerlocal-socket-proxy:local", "package_type": "apk"}),
    ("scout_sbom", {"image": "dockerlocal-socket-proxy:local", "package_type": "a b"}),
    ("scout_cves", {"image": "dockerlocal-socket-proxy:local", "severity": ["nope"]}),
    ("scout_quickview", {"image": "-bad"}),
    ("scout_compare", {"image": "dockerlocal-socket-proxy:local", "baseline": "../x"}),
    # additionalProperties: false must reject unknown arguments on both servers.
    ("container_logs", {"container": "firecrawl-rust-init-1", "bogus": 1}),
    ("repo_status", {"repo": "docker-mcp", "extra": "x"}),
    ("images_list", {"unexpected": True}),
]
# Fields that legitimately change between two reads of the same object.
VOLATILE = {"cpu_percent", "memory", "memory_percent", "network_rx", "network_tx", "pids",
            "age_seconds", "updated_unix", "measured_unix", "created_unix",
            "available_bytes", "used_bytes", "used_percent", "timestamp_unix"}
# Docker's human status text ("Up 5 minutes") changes between calls; runner status values do not.
DOCKER_STATUS = re.compile(r"(?:Up|Exited|Created|Restarting|Paused|Removing|Dead)(?= |$)")
SCOUT_LOG_TIME = re.compile(r'"time":"[^"]*"')
CONTROL_DIR = os.path.join(os.environ["LOCALAPPDATA"], "DockerLocalMCP", "control")


class Server:
    def __init__(self, kind: str, image: str, usage_volume: str | None = None, suffix: str = ""):
        self.name = f"dockerlocal-compare-{kind}{suffix}"
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        args = [
            "docker", "run", "-i", "--rm", "--name", self.name, "--network", NETWORK,
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "128", "--memory", "4g",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=3g,uid=65532,gid=65532,mode=1777",
            "-e", f"DOCKER_API_URL={API}", "-e", f"DOCKER_HOST=tcp://{API.split('//')[1]}",
            # The real control dir, as production stdio instances mount it.
            "-v", f"{CONTROL_DIR}:/control", "-e", "DOCKERLOCAL_CONTROL_DIR=/control",
            *(["-v", f"{usage_volume}:/var/lib/dockerlocal-tool-usage"] if usage_volume else []),
            image,
        ]
        self.started = time.perf_counter()
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.next_id = 0
        init = self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "compare", "version": "0"},
        })
        self.startup_ms = (time.perf_counter() - self.started) * 1000
        assert "result" in init, init
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, msg: dict) -> None:
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def request(self, method: str, params: dict) -> dict:
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError(f"{self.name} exited")
            msg = json.loads(line)
            if msg.get("id") == self.next_id:
                return msg

    def call(self, name: str, args: dict) -> tuple[float, dict]:
        t = time.perf_counter()
        msg = self.request("tools/call", {"name": name, "arguments": args})
        return (time.perf_counter() - t) * 1000, msg

    def stats(self) -> dict:
        out = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}|{{.CPUPerc}}", self.name],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        mem, cpu = out.split("|")
        anon = subprocess.run(
            ["docker", "exec", self.name, "cat", "/sys/fs/cgroup/memory.stat"],
            capture_output=True, text=True,
        ).stdout
        anon_mib = next((int(l.split()[1]) / 2**20 for l in anon.splitlines() if l.startswith("anon ")), None)
        cg = subprocess.run(["docker", "inspect", "--format", "{{.Id}}", self.name], capture_output=True, text=True).stdout
        return {"mem": mem.split(" / ")[0], "cpu": cpu, "anon_mib": anon_mib, "id": cg.strip()[:12]}

    def close(self) -> None:
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)


def payload(msg: dict):
    result = msg.get("result") or {}
    if result.get("isError") or "error" in msg:
        return ("error", bool(result.get("isError") or msg.get("error")))
    structured = result.get("structuredContent")
    if structured is not None:
        return structured.get("result", structured) if isinstance(structured, dict) and set(structured) == {"result"} else structured
    return json.loads(result["content"][0]["text"])


def strip(value):
    if isinstance(value, dict):
        return {k: strip(v) for k, v in value.items()
                if k not in VOLATILE and not (k == "status" and DOCKER_STATUS.match(str(v)))}
    if isinstance(value, str):
        # Scout's JSON log lines carry their own wall-clock "time" field.
        return SCOUT_LOG_TIME.sub('"time":""', value)
    if isinstance(value, list):
        # The comparison containers see themselves; Docker orders equal timestamps arbitrarily.
        rows = [strip(v) for v in value if "dockerlocal-compare-" not in json.dumps(v)]
        return sorted(rows, key=lambda v: json.dumps(v, sort_keys=True))
    return value


def text_shape(msg: dict) -> str:
    result = msg.get("result") or {}
    content = result.get("content") or [{}]
    try:
        return type(json.loads(content[0].get("text", "null"))).__name__
    except ValueError:
        return "text"


LATENCY_FIELDS = {"mean_ms", "p50_upper_ms", "p95_upper_ms", "max_ms"}
USAGE_VOLATILE = {"pending_calls", "recording_errors_since_start", "dropped_calls_since_start"}


def usage_report(server) -> dict:
    msg = server.call("tool_usage", {"days": 1, "limit": 100})[1]
    data = dict(payload(msg))
    data = {k: v for k, v in data.items() if k not in USAGE_VOLATILE}
    data["tools"] = [{k: v for k, v in t.items() if k not in LATENCY_FIELDS} for t in data.get("tools", [])]
    return data


def usage_diff(a: dict, b: dict) -> dict:
    out = {}
    for key in sorted(set(a) | set(b)):
        if key != "tools" and a.get(key) != b.get(key):
            out[key] = [a.get(key), b.get(key)]
    by = lambda r: {t["tool"]: t for t in r.get("tools", [])}
    for tool in sorted(set(by(a)) | set(by(b))):
        if by(a).get(tool) != by(b).get(tool):
            out[tool] = [by(a).get(tool), by(b).get(tool)]
    return out


def definition(tool: dict) -> dict:
    """What a client relies on: annotations and arguments (names, required, defaults, enums)."""
    schema = tool.get("inputSchema") or {}
    props = {}
    for name, prop in (schema.get("properties") or {}).items():
        kinds = prop.get("anyOf") or [prop]
        enum = next((k.get("enum") for k in kinds if k.get("enum")), None)
        if enum is None and "$ref" in json.dumps(prop):
            ref = json.dumps(prop).split('"$ref": "#/$defs/')[1].split('"')[0]
            enum = (schema.get("$defs") or {}).get(ref, {}).get("enum")
        props[name] = {"default": prop.get("default"), "enum": sorted(enum) if enum else None}
    ann = tool.get("annotations") or {}
    return {
        "description": (tool.get("description") or "").strip(),
        "annotations": {k: ann.get(k) for k in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")},
        "required": sorted(schema.get("required") or []),
        "properties": props,
        "input_schema": schema,
        "output_schema": tool.get("outputSchema"),
    }


def compare_definitions(python_tools: list, rust_tools: list) -> dict:
    py = {t["name"]: definition(t) for t in python_tools}
    diffs = {}
    for tool in rust_tools:
        mine, theirs = definition(tool), py.get(tool["name"])
        if theirs is None:
            diffs[tool["name"]] = "missing in python"
            continue
        bad = [k for k in mine if mine[k] != theirs[k]]
        if bad:
            diffs[tool["name"]] = {k: {"python": theirs[k], "rust": mine[k]} for k in bad}
    return {"compared": len(rust_tools), "mismatches": diffs}


def main() -> None:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    # One usage database per server; the same calls must produce the same report.
    volumes = {kind: f"dockerlocal-compare-usage-{kind}" for kind in SERVERS}
    for volume in volumes.values():
        subprocess.run(["docker", "volume", "rm", "-f", volume], capture_output=True)
    servers = {kind: Server(kind, image, volumes[kind]) for kind, image in SERVERS.items()}
    try:
        report = {}
        lat: dict[str, dict[str, list[float]]] = {kind: {} for kind in servers}
        idle = {kind: s.stats() for kind, s in servers.items()}
        tools = {kind: s.request("tools/list", {})["result"]["tools"] for kind, s in servers.items()}
        mismatches, transient, compared = set(), set(), 0
        for _ in range(rounds):
            for name, args in CALLS:
                # Call both back to back so concurrent host activity rarely differs between them.
                got = {}
                for kind, server in servers.items():
                    ms, msg = server.call(name, args)
                    lat[kind].setdefault(f"{name}:{json.dumps(args, sort_keys=True)}", []).append(ms)
                    got[kind] = (strip(payload(msg)), text_shape(msg))
                compared += 1
                if got["python"] != got["rust"]:
                    # Host state can change between two calls (another chat's container
                    # starts, disk use moves). Repeat the pair once; report only what persists.
                    again = {}
                    for kind, server in servers.items():
                        msg = server.call(name, args)[1]
                        again[kind] = (strip(payload(msg)), text_shape(msg))
                    if again["python"] != again["rust"]:
                        mismatches.add(f"{name}:{json.dumps(args)}")
                    else:
                        transient.add(f"{name}:{json.dumps(args)}")
        for kind, server in servers.items():
            size = subprocess.run(["docker", "image", "inspect", "--format", "{{.Size}}", SERVERS[kind]],
                                  capture_output=True, text=True, check=True).stdout.strip()
            report[kind] = {
                "image_mb": round(int(size) / 1e6, 1),
                "startup_to_initialize_ms": round(server.startup_ms),
                "tools_listed": len(tools[kind]),
                "idle": idle[kind],
                "after_calls": server.stats(),
                "median_ms": {k: round(statistics.median(v), 1) for k, v in lat[kind].items()},
            }
        report["parity"] = {"paired_calls": compared, "tools_with_any_mismatch": sorted(mismatches),
                            "transient_then_equal": sorted(transient)}
        report["definitions"] = compare_definitions(tools["python"], tools["rust"])
        usage = {kind: usage_report(server) for kind, server in servers.items()}
        # A fresh server reading the other one's database proves the switch and its rollback keep the statistics.
        cross = {}
        for kind, other in (("rust", "python"), ("python", "rust")):
            servers[other].close()
            reader = Server(kind, SERVERS[kind], volumes[other], suffix="-reader")
            try:
                cross[kind] = usage_report(reader)
            finally:
                reader.close()
        report["usage"] = {
            "reports_equal": usage["python"] == usage["rust"],
            "rust_reads_python_database": cross["rust"] == usage["python"],
            "python_reads_rust_database": cross["python"] == usage["rust"],
            "differences": usage_diff(usage["python"], usage["rust"]),
            "recorded_calls": usage["python"].get("recorded_calls"),
            "recorded_errors": usage["python"].get("recorded_errors"),
        }
        print(json.dumps(report, indent=2))
    finally:
        for server in servers.values():
            server.close()


if __name__ == "__main__":
    main()
