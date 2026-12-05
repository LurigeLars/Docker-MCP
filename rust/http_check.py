"""Compare the Python and Rust servers over streamable HTTP (test containers on 127.0.0.1 only)."""

from __future__ import annotations

import http.client
import json
import subprocess
import time

SERVERS = {
    "python": ("dockerlocal-py:local", 18811),
    "rust": ("dockerlocal-rs:local", 18812),
}
NETWORK = "dockerlocal_default"
API = "http://dockerlocal-socket-proxy:2375"
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def request(port: int, body: dict, host: str, session: str | None = None, path: str = "/mcp"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    headers = {**HEADERS, "Host": host}
    if session:
        headers["Mcp-Session-Id"] = session
        headers["MCP-Protocol-Version"] = "2025-06-18"
    conn.request("POST", path, json.dumps(body).encode(), headers)
    response = conn.getresponse()
    text = response.read().decode("utf-8", "replace")
    conn.close()
    data = None
    if response.status == 200 and "{" in text:
        if "text/event-stream" in (response.getheader("content-type") or ""):
            # One JSON-RPC message per SSE event; the reply carries our request id.
            events = []
            for block in text.split(chr(10) * 2):
                lines = [line[5:].strip() for line in block.splitlines() if line.startswith('data:')]
                if any(lines):
                    events.append(json.loads(chr(10).join(lines)))
            data = next((e for e in events if isinstance(e, dict) and e.get("id") == body.get("id")), None)
        else:
            data = json.loads(text)
    return response.status, response.getheader("mcp-session-id"), data


def start(kind: str) -> None:
    image, port = SERVERS[kind]
    subprocess.run(["docker", "rm", "-f", f"dockerlocal-http-check-{kind}"], capture_output=True)
    subprocess.run([
        "docker", "run", "-d", "--rm", "--name", f"dockerlocal-http-check-{kind}", "--network", NETWORK,
        "-p", f"127.0.0.1:{port}:8811", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,uid=65532,gid=65532,mode=1777",
        "-e", f"DOCKER_API_URL={API}", "-e", f"DOCKER_HOST=tcp://{API.split('//')[1]}",
        "-e", "DOCKERLOCAL_MCP_TRANSPORT=http", "-e", "DOCKERLOCAL_CONTROL_DIR=/tmp/control",
        "--tmpfs", "/var/lib/dockerlocal-tool-usage:rw,size=16m,uid=65532,gid=65532,mode=0700",
        image], check=True, capture_output=True)


def check(kind: str) -> dict:
    _, port = SERVERS[kind]
    out = {}
    status, sid = None, None
    for _ in range(50):
        try:
            status, sid, data = request(port, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "check", "version": "0"}}},
                "mcp:8811")
            if status == 200:
                break
        except (OSError, ValueError):
            # Server not ready yet; retry, the last status is reported below.
            pass
        time.sleep(0.2)
    out["initialize_status"] = status
    out["has_session"] = bool(sid)
    if sid:
        request(port, {"jsonrpc": "2.0", "method": "notifications/initialized"}, "mcp:8811", sid)
        _, _, data = request(port, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, "mcp:8811", sid)
        out["tools"] = len((data or {}).get("result", {}).get("tools", []))
        _, _, data = request(port, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "container_inspect", "arguments": {"container": "../x"}}}, "mcp:8811", sid)
        out["tool_error"] = (data or {}).get("result", {}).get("isError")
    out["evil_host"] = request(port, {"jsonrpc": "2.0", "id": 9, "method": "ping"}, "evil.example")[0]
    out["wrong_path"] = request(port, {"jsonrpc": "2.0", "id": 9, "method": "ping"}, "mcp:8811", path="/other")[0]
    return out


def main() -> None:
    report = {}
    for kind in SERVERS:
        start(kind)
    try:
        for kind in SERVERS:
            report[kind] = check(kind)
    finally:
        for kind in SERVERS:
            t = time.perf_counter()
            subprocess.run(["docker", "stop", "-t", "10", f"dockerlocal-http-check-{kind}"], capture_output=True)
            report.setdefault(kind, {})["stop_seconds"] = round(time.perf_counter() - t, 1)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
