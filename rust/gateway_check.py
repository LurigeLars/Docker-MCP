"""Run the Python and Rust servers behind the real public gateway and compare what a client sees.

Isolated: the unmodified public/gateway/gateway.mjs in the reviewed gateway image, on its own
network, with a test key. A preload answers only the certificate URL of a made-up Access domain,
so every JWT check is the real one. Production containers, gateway.env and Cloudflare are not used.

    docker build -t dockerlocal-rs:local rust && python rust/gateway_check.py
"""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import subprocess
import tempfile
import time
from pathlib import Path

import compare

ROOT = Path(__file__).resolve().parent.parent
GATEWAY_IMAGE = "dockerlocal-gateway:node-26.13.1-r2"
SERVERS = {"python": ("dockerlocal-py:local", 18881), "rust": ("dockerlocal-rs:local", 18882)}
DOMAIN, AUD, EMAIL = "gateway-check.cloudflareaccess.com", "gateway-check-aud", "user@example.com"
# One tool is left out on purpose: the gateway must block it in front of either server.
BLOCKED = "image_prune_dangling"
LEGACY, MODERN = "2025-06-18", "2026-07-28"
# compare.strip() drops rows that mention this prefix: both servers see the test containers.
PREFIX = "dockerlocal-compare-gw"

KEYS_JS = """
const c = require('node:crypto'), fs = require('node:fs');
const [dir, domain, aud, email] = process.argv.slice(1);
const pair = c.generateKeyPairSync('rsa', { modulusLength: 2048 });
const other = c.generateKeyPairSync('rsa', { modulusLength: 2048 });
fs.writeFileSync(dir + '/certs.json', JSON.stringify({ keys: [{ ...pair.publicKey.export({ format: 'jwk' }), kid: 'k1', alg: 'RS256' }] }));
fs.writeFileSync(dir + '/preload.mjs', `import { readFileSync } from 'node:fs';
const certs = readFileSync('/test/certs.json', 'utf8'); const real = globalThis.fetch;
globalThis.fetch = async (url, init) => String(url) === 'https://${domain}/cdn-cgi/access/certs' ? new Response(certs) : real(url, init);
`);
const now = Math.floor(Date.now() / 1000), b = v => Buffer.from(JSON.stringify(v)).toString('base64url');
const token = (claims, key = pair.privateKey) => {
  const head = b({ alg: 'RS256', kid: 'k1' }) + '.' + b({ iss: 'https://' + domain, aud: [aud], email, exp: now + 3600, ...claims });
  return head + '.' + c.sign('RSA-SHA256', Buffer.from(head), key).toString('base64url');
};
console.log(JSON.stringify({ valid: token({}), expired: token({ exp: now - 600 }), wrong_aud: token({ aud: ['other'] }),
  wrong_email: token({ email: 'other@example.com' }), wrong_key: token({}, other.privateKey) }));
"""


def docker(*args: str, check: bool = True) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {result.stderr[-400:]}")
    return result.stdout.strip()


class Client:
    def __init__(self, port: int, token: str | None):
        self.port, self.token, self.session, self.n = port, token, None, 0

    def http(self, method: str, body: dict | None, headers: dict | None = None, path: str = "/mcp", timeout: int = 60):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        head = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(headers or {})}
        if self.token:
            head["Cf-Access-Jwt-Assertion"] = self.token
        conn.request(method, path, json.dumps(body).encode() if body is not None else None, head)
        response = conn.getresponse()
        text = response.read().decode("utf-8", "replace")
        conn.close()
        message = None
        if "text/event-stream" in (response.getheader("content-type") or ""):
            for block in text.split("\n\n"):
                data = "\n".join(line[5:].strip() for line in block.splitlines() if line.startswith("data:"))
                if data and body and json.loads(data).get("id") == body.get("id"):
                    message = json.loads(data)
        elif text.startswith("{"):
            message = json.loads(text)
        return response.status, dict((k.lower(), v) for k, v in response.getheaders()), message

    def rpc(self, method: str, params: dict | None = None, timeout: int = 60):
        self.n += 1
        headers = {"MCP-Protocol-Version": LEGACY}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        return self.http("POST", {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}, headers, timeout=timeout)

    def modern(self, method: str, params: dict | None = None):
        self.n += 1
        meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": {"name": "gateway-check", "version": "0"}}
        headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
        if params and "name" in params:
            headers["Mcp-Name"] = params["name"]
        return self.http("POST", {"jsonrpc": "2.0", "id": self.n, "method": method, "params": {**(params or {}), "_meta": meta}}, headers)

    def initialize(self):
        self.session = None
        status, headers, message = self.rpc("initialize", {"protocolVersion": LEGACY, "capabilities": {},
                                                           "clientInfo": {"name": "gateway-check", "version": "0"}})
        self.session = headers.get("mcp-session-id")
        self.http("POST", {"jsonrpc": "2.0", "method": "notifications/initialized"},
                  {"MCP-Protocol-Version": LEGACY, "Mcp-Session-Id": self.session or ""})
        return status, headers, message


def start_backend(kind: str) -> None:
    image, _ = SERVERS[kind]
    docker("run", "-d", "--name", f"{PREFIX}-{kind}-mcp", "--network", f"{PREFIX}-{kind}", "--network-alias", "mcp",
           "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "128", "--memory", "4g",
           "--cpus", "1.0", "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m,uid=65532,gid=65532,mode=1777",
           "--tmpfs", "/var/lib/dockerlocal-tool-usage:rw,size=16m,uid=65532,gid=65532,mode=0700",
           "-e", "DOCKERLOCAL_MCP_TRANSPORT=http", "-e", "DOCKERLOCAL_MCP_HOST=0.0.0.0", "-e", "DOCKERLOCAL_MCP_PORT=8811",
           "-e", "DOCKERLOCAL_CONTROL_DIR=/tmp/control", "-e", f"DOCKER_API_URL={compare.API}",
           "-e", f"DOCKER_HOST=tcp://{compare.API.split('//')[1]}", "-e", "DOCKER_SCOUT_MAX_IMAGE_BYTES=1073741824",
           "-e", "DOCKER_SCOUT_EPHEMERAL_CACHE=1", image)
    docker("network", "connect", compare.NETWORK, f"{PREFIX}-{kind}-mcp")


def start(kind: str, test_dir: str, allowed: str) -> None:
    docker("network", "create", f"{PREFIX}-{kind}")
    start_backend(kind)
    docker("run", "-d", "--name", f"{PREFIX}-{kind}-gateway", "--network", f"{PREFIX}-{kind}",
           "-p", f"127.0.0.1:{SERVERS[kind][1]}:8080", "--user", "node", "--read-only", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges", "--pids-limit", "64", "--memory", "96m", "--cpus", "0.25",
           "--tmpfs", "/tmp:rw,nosuid,nodev,size=16m",
           "-v", f"{ROOT / 'public' / 'gateway'}:/app:ro", "-v", f"{test_dir}:/test:ro",
           "-e", "UPSTREAM_HOST=mcp", "-e", "UPSTREAM_PORT=8811", "-e", "UPSTREAM_PATH=/mcp", "-e", "PORT=8080",
           "-e", "RATE_PER_MIN=1000", "-e", f"ALLOWED_TOOLS={allowed}", "-e", f"ACCESS_TEAM_DOMAIN={DOMAIN}",
           "-e", f"ACCESS_AUD={AUD}", "-e", f"ACCESS_ALLOWED_EMAILS={EMAIL}",
           GATEWAY_IMAGE, "node", "--import", "/test/preload.mjs", "/app/gateway.mjs")


def stop(kind: str) -> None:
    docker("rm", "-f", f"{PREFIX}-{kind}-gateway", f"{PREFIX}-{kind}-mcp", check=False)
    docker("network", "rm", f"{PREFIX}-{kind}", check=False)


def wait_ready(client: Client) -> None:
    for _ in range(100):
        try:
            if client.initialize()[0] == 200:
                return
        except (OSError, http.client.HTTPException):
            # Gateway not listening yet; retry until the deadline below.
            pass
        time.sleep(0.2)
    raise RuntimeError("gateway did not become ready")


CALLS = [
    ("containers_list", {"include_stopped": True}), ("container_inspect", {"container": "dockerlocal-socket-proxy"}),
    ("container_inspect", {"container": "../x"}), ("container_logs", {"container": "firecrawl-rust-init-1", "tail": 20}),
    ("compose_status", {}), ("images_list", {}), ("image_inspect", {"image": "dockerlocal-socket-proxy:local"}),
    ("image_usage_audit", {}), ("container_logs", {"container": "firecrawl-rust-init-1", "bogus": 1}),
    ("compose_redeploy", {"project": "x", "operation": "rm -rf"}), ("scout_cves", {"image": "a:1", "severity": ["nope"]}),
]


def paired_calls(tokens: dict) -> dict:
    """Same calls back to back through both gateways; a difference is retried once."""
    clients = {kind: Client(SERVERS[kind][1], tokens["valid"]) for kind in SERVERS}
    for client in clients.values():
        wait_ready(client)

    def pair(name: str, args: dict) -> list:
        out = []
        for client in clients.values():
            status, _, message = client.rpc("tools/call", {"name": name, "arguments": args}, timeout=120)
            out.append([status, compare.strip(compare.payload(message)), compare.text_shape(message)])
        return out

    different = []
    for name, args in CALLS:
        first, second = pair(name, args)
        if first != second and len(set(map(json.dumps, pair(name, args)))) > 1:
            different.append(f"{name}:{json.dumps(args)}")
    return {"compared": len(CALLS), "different": different}


def check(kind: str, tokens: dict) -> dict:
    port = SERVERS[kind][1]
    client = Client(port, tokens["valid"])
    wait_ready(client)
    out: dict = {"healthz": client.http("GET", None, path="/healthz")[0]}
    for name in ("expired", "wrong_aud", "wrong_email", "wrong_key"):
        out[f"auth_{name}"] = Client(port, tokens[name]).rpc("tools/list")[0]
    out["auth_missing"] = Client(port, None).rpc("tools/list")[0]

    status, headers, message = client.initialize()
    result = message["result"]
    out["initialize"] = {"status": status, "content_type": headers.get("content-type"), "session": bool(client.session),
                         "protocol": result["protocolVersion"], "server": result["serverInfo"]["name"],
                         "instructions": result.get("instructions"), "capabilities": sorted(result["capabilities"])}
    status, headers, message = client.rpc("tools/list")
    if message is None:
        raise RuntimeError(f"{kind} tools/list: HTTP {status} {headers}")
    tools = message["result"]["tools"]
    out["tools"] = {t["name"]: compare.definition(t) for t in tools}
    out["blocked_tool"] = client.rpc("tools/call", {"name": BLOCKED, "arguments": {}})[2].get("error", {}).get("code")
    out["unknown_session"] = client.http("POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                                         {"MCP-Protocol-Version": LEGACY, "Mcp-Session-Id": "0" * 32})[0]
    out["no_session"] = client.http("POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                                    {"MCP-Protocol-Version": LEGACY})[0]
    out["ping"] = client.rpc("ping")[0]
    # Not what a correct client does: initialize while still sending the old session id.
    again = client.rpc("initialize", {"protocolVersion": LEGACY, "capabilities": {}, "clientInfo": {"name": "again", "version": "0"}})
    out["initialize_with_old_session"] = [again[0], "result" in (again[2] or {})]
    client.initialize()

    status, _, message = client.modern("server/discover")
    out["modern_discover"] = [status, sorted((message or {}).get("result", {}).get("supportedVersions", [])),
                              (message or {}).get("result", {}).get("instructions"), (message or {}).get("error", {}).get("code")]
    status, _, message = client.modern("tools/list")
    out["modern_tools"] = [status, len((message or {}).get("result", {}).get("tools", []))]
    status, _, message = client.modern("tools/call", {"name": "image_inspect", "arguments": {"image": "dockerlocal-socket-proxy:local"}})
    out["modern_call"] = [status, compare.strip(compare.payload(message)) if message and "result" in message else message]

    # The exact readiness request maintain-reviewed-runtime.ps1 sends from the gateway container.
    probe = ("fetch('http://mcp:8811/mcp',{method:'POST',headers:{'Content-Type':'application/json','Accept':'application/json, text/event-stream'},"
             "body:JSON.stringify({jsonrpc:'2.0',id:1,method:'initialize',params:{protocolVersion:'2025-03-26',capabilities:{},"
             "clientInfo:{name:'maintenance',version:'1'}}})}).then(async r=>{const id=r.headers.get('mcp-session-id');await r.body?.cancel();"
             "const d=id?await fetch('http://mcp:8811/mcp',{method:'DELETE',headers:{'Mcp-Session-Id':id}}):null;"
             "console.log(r.status+' '+(d?d.ok:null))})")
    out["maintenance_probe"] = docker("exec", f"{PREFIX}-{kind}-gateway", "node", "-e", probe)

    # Parallel slow calls must not serialize behind each other.
    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        names = [f"{PREFIX}-{kind}-mcp", f"{PREFIX}-{kind}-gateway", "dockerlocal-socket-proxy", "dockerlocal-gateway"] * 2
        statuses = list(pool.map(lambda a: Client.http(client, "POST", {"jsonrpc": "2.0", "id": 900 + a[0], "method": "tools/call",
            "params": {"name": "container_stats", "arguments": {"container": a[1]}}},
            {"MCP-Protocol-Version": LEGACY, "Mcp-Session-Id": client.session})[0], enumerate(names)))
    out["parallel_ok"] = statuses.count(200)
    timing = {"parallel_seconds": round(time.perf_counter() - started, 1)}
    latencies = []
    for _ in range(20):
        t = time.perf_counter()
        client.rpc("tools/call", {"name": "image_inspect", "arguments": {"image": "dockerlocal-socket-proxy:local"}})
        latencies.append((time.perf_counter() - t) * 1000)
    timing["image_inspect_median_ms"] = round(sorted(latencies)[10], 1)
    timing["memory"] = docker("stats", "--no-stream", "--format", "{{.MemUsage}}", f"{PREFIX}-{kind}-mcp").split(" / ")[0]

    out["delete_session"] = client.http("DELETE", None, {"Mcp-Session-Id": client.session, "MCP-Protocol-Version": LEGACY})[0]
    out["after_delete"] = client.rpc("tools/list")[0]

    # A replaced backend: the old session is gone and a new initialize works through the same gateway.
    client.initialize()
    docker("rm", "-f", f"{PREFIX}-{kind}-mcp")
    out["backend_down"] = client.rpc("tools/list")[0]
    start_backend(kind)
    old = client.session
    for _ in range(100):
        status = client.rpc("tools/list")[0]
        if status != 502:
            break
        time.sleep(0.2)
    out["old_session_after_restart"] = status
    out["reinitialize_after_restart"] = [client.initialize()[0], client.session != old]
    return {"result": out, "timing": timing}


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="dockerlocal-gwtest-") as test_dir:
        keys = subprocess.run(["node", "-e", KEYS_JS, test_dir, DOMAIN, AUD, EMAIL], capture_output=True, text=True, check=True)
        tokens = json.loads(keys.stdout)
        allowed = next(line.split(":", 1)[1].strip() for line in (ROOT / "compose.public.yaml").read_text(encoding="utf-8").splitlines()
                       if line.strip().startswith("ALLOWED_TOOLS:"))
        allowed = ",".join(t for t in allowed.split(",") if t != BLOCKED)
        runs = {}
        for kind in SERVERS:
            stop(kind)
        try:
            for kind in SERVERS:
                start(kind, test_dir, allowed)
            calls = paired_calls(tokens)
            for kind in SERVERS:
                runs[kind] = check(kind, tokens)
        finally:
            for kind in SERVERS:
                stop(kind)
    py, rs = runs["python"]["result"], runs["rust"]["result"]
    report = {"checks": len(py), "tools": [len(py["tools"]), len(rs["tools"])], "calls": calls, "differences": {}}
    for key in py:
        if py[key] == rs[key]:
            continue
        if isinstance(py[key], dict):
            report["differences"][key] = {k: [py[key].get(k), rs[key].get(k)] for k in {**py[key], **rs[key]} if py[key].get(k) != rs[key].get(k)}
        else:
            report["differences"][key] = [py[key], rs[key]]
    report["shared"] = {k: v for k, v in py.items() if k not in ("tools", "modern_call") and v == rs[k]}
    report["timing"] = {kind: run["timing"] for kind, run in runs.items()}
    print(json.dumps(report, indent=1)[:9000])


if __name__ == "__main__":
    main()
