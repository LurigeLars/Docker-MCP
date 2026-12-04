# DockerLocal MCP – Rust port

The production image `dockerlocal-mcp:local` is built from this directory. `server.py` is the
reference the port is compared with; its image is built as `dockerlocal-py:local`.

Why: measured on 2026-11-25 (`research/rust-prototype/README.md`), the Python server uses
69–93 MiB per instance and a 609 MB image; the Rust build uses 1.2–1.8 MiB and 4.5 MB.
Response times are set by the Docker API and do not change.

## Status

| Batch | Tools | State |
|---|---|---|
| 1. Read-only Docker API | `containers_list`, `container_inspect`, `container_logs`, `container_stats`, `compose_status`, `images_list`, `image_inspect` | Ported, 55/55 paired calls identical |
| 2. Host runner and control files | `maintenance_job_status`, `runtime_supervisor_status`, `maintenance_runner_status`, `repo_status`, `repo_pull_ff`, `port_registry_status`, `scheduled_task_status`, `scheduled_task_control`, `host_disk_usage`, `dev_maintenance_status` | Ported (`dev_maintenance_status` was added later on the same runner round trip; it is in the `compare.py` list but not in a recorded paired run yet). 72/72 paired calls identical with the real `/control` mount (read-only tools only). `repo_pull_ff` and `scheduled_task_control` share the unit-tested job protocol and are never run by the parity script. Accepted differences: a non-string runner `error` renders as JSON instead of Python repr; input schemas lack `additionalProperties: false` until batch 6 |
| 3. Audits | `mcp_deployment_audit`, `image_usage_audit` | Ported. Unit test requires full-structure equality with `server.py`'s own output on a fixture (`src/audit_golden.json`, produced by running the Python functions in the production image); 81/81 live paired calls equal |
| 4. Writes through the proxy | `image_pull`, `container_restart`, `image_prune_dangling`, `cleanup_superseded_images`, `cleanup_stale_mcp_containers`, `compose_redeploy` | Ported. Unit tests pin every validation rule and the exact proxy targets `urllib` builds (all accepted by `proxy.allowed`); a fake-proxy test checks POSTs carry no body and no chunked encoding. Live parity only on rejected inputs and one re-pull of a present tag; nothing is restarted, pruned, cleaned or redeployed |
| 5. Docker Scout | `scout_quickview`, `scout_cves`, `scout_full_scan`, `scout_recommendations`, `scout_sbom`, `scout_compare` | Ported. The static `docker-scout` (same pinned 1.30.0 digest as the Python image) and CA roots ship in the `FROM scratch` image (276 MB, almost all Scout). Hub credentials are read only from the tmpfs files and passed only to the subprocess; one scan at a time; optional per-job cache; merged stdout/stderr; timeout. Unit tests cover argument building, credential handling, output merging, errors and timeout; live parity runs real SBOM indexing on both servers. `scout_full_scan` queues a host job and is never run by the parity script |
| 6a. Tool-usage statistics | `tool_usage` | Ported. `usage.rs` keeps tool_usage.py's SQLite schema, buckets, codes, 30-day retention and report; `call_tool` times every call (rmcp has no middleware). Parity: identical reports after the same call sequence, and a Rust server reads the database Python wrote. Undecodable arguments count as VALIDATION, as pydantic errors do |
| 6b. HTTP, schemas, server info | streamable HTTP transport, input/output schemas, `additionalProperties`, server name | Ported. `schemas.rs` turns the schemars output into the pydantic form (no `$schema`/`$defs`/`format`, nullable `anyOf`, `additionalProperties: false`) and adds the same output schemas per return type; unknown arguments are rejected before the tool runs. HTTP uses the same env variables as server.py on `/mcp`; `http_check.py` compares both servers over HTTP. SIGTERM flushes the usage buffer (PID 1 ignores it without a handler) |
| 6c. Hardening tests | Rust equivalents for every hardening test that checks server behaviour (table below) | Ported. 41 unit tests; parity unchanged (94/94 calls, 32/32 definitions) |
| 6d. Side by side | `DOCKERLOCAL_SERVER=rust` makes `local-mcp/stdio-launcher.mjs` start `dockerlocal-rs:local` instead of `dockerlocal-mcp:local` (fixed pair, no free image string). Scout credentials reach a scratch image through `--write-secret`/`--secret-present`, limited to the two tmpfs files; `dockerlocal-scout-runtime.ps1` picks the subcommands by entrypoint. Verified with a real launcher run: credentials present, Scout quickview works, start 0.47 s (Python 1.5-1.7 s) | Ready to run |
| 6e. Behind the gateway | `gateway_check.py` runs both servers behind the unmodified `gateway.mjs` in the reviewed gateway image, on an isolated network with a test key. `runtime-supervisor.ps1` and `maintain-reviewed-runtime.ps1` work with the shell-less image (`--secret-present`, `--check-proxy`) | Verified |
| 6f. Switch | Every script that builds `dockerlocal-mcp:local` builds `rust/`; compose, tags and clients are unchanged. Not deployed by the change itself, see "Switching production" | Prepared |

Scout stays inside the server image: it is a static binary, so the image becomes roughly
210 MB instead of 609 MB without a new service, without letting the socket proxy create
containers, and without moving the Hub credentials.

## Build and check

```powershell
docker build -t dockerlocal-py:local .
docker build -t dockerlocal-rs:local rust
python rust/compare.py 3
```

The image build runs `cargo test --locked`. `compare.py` starts the Python image
(`dockerlocal-py:local`) and the Rust image side by side with the production stdio
hardening flags on `dockerlocal_default`, calls every listed tool on both back to back
through the read-only socket proxy, and reports memory, startup, latency and any
mismatch (volatile counters and the comparison containers themselves excluded).
Only read-only tools, inputs rejected before any API call, and harmless re-pulls belong in
its call list. It mounts the real `/control` dir and gives `/tmp` the production 3 GB tmpfs
(Scout exports the image there; 64 MB made Scout fail identically on both servers).

It also compares the definition of every ported tool with `server.py`'s: description,
annotations, required arguments, defaults and enum values (32/32 equal at batch 6b, including the full input and output schemas).
Host state can change between the two calls of a pair (another chat starts a container,
disk use moves): live measurements are listed in `VOLATILE`, Docker's human status text is
ignored, and a mismatching pair is retried once and only reported if it persists.

## Switching production

The image tag and `compose.public.yaml` do not change, so the existing reviewed refresh performs the
switch: it builds the candidate, requires the non-regression CVE scan, recreates only `mcp`, restores
the Scout secrets, checks readiness and goes back to the previous image if any step fails.

1. Reinstall the host scripts: run `install-runtime-supervisor.ps1` and copy
   `dockerlocal-scout-runtime.ps1` to `%LOCALAPPDATA%\DockerLocalMCP`. Both work with either image.
   Until this is done the refresh refuses to start, so merging alone switches nothing.
2. `compose_redeploy(project="dockerlocal-backend-refresh", operation="redeploy_current", services=[])`.
3. Verify: the container entrypoint is `/dockerlocal-rs`, `dockerlocal-scout-runtime.ps1 Status` passes,
   the supervisor reports `dockerlocal-scout-secrets` healthy, and a remote client can call a tool.

New stdio sessions use the same tag and therefore also get the Rust server; running ones keep theirs.

The refresh retains an exact prior image only while applying and verifying a promotion. On success,
it releases the transaction rollback tag and retired review aliases when no running or stopped
container uses the image. If older stdio sessions still use it, it is retained for explicit local cleanup
once those sessions end. Failed promotion preserves or restores the previous runtime. For recovery
following a completed switch without a retained image, rebuild the reviewed previous Git revision
and apply the existing security checks; do not bypass the CVE gate. Both servers read each other's
usage database.

Rehearsed on 2026-11-29 without touching production: reviewed build 2 min 54 s (limit 15 min), fixable
High findings 5 to 3 with none new, and Python, Rust, Python in turn on the `mcp` service of
`compose.public.yaml` (isolated project, same usage volume). The refresh itself cannot run from a branch
and has not been executed.

## Behind the gateway

`gateway_check.py` (2026-11-28): all authentication cases, the allowlist block, 30 tool definitions,
11 paired tool calls, sessions, the modern `2026-07-28` requests, 8 parallel slow calls, the maintenance
readiness request and a replaced backend are equal. It uses no production container, `gateway.env` or
Cloudflare. Accepted differences:

- `initialize` advertises only `tools`; FastMCP also lists empty `logging`, `prompts` and `resources`.
- `server/discover` lists every protocol version rmcp speaks; FastMCP lists only `2026-07-28`.
- `DELETE` of a session answers 202 instead of 200.

It found one real defect: without `TCP_NODELAY` the small SSE writes waited for delayed ACKs
(median `image_inspect` 48 ms, 23 ms after the fix, Python 26 ms).

Absent secrets answer with exit code 10, because `docker exec` itself exits 1 for a missing container
and 126/127 for a missing command. The maintenance guard refuses anything but 0 or 10.

## Hardening test coverage

The Python hardening tests (`tests/test_*_hardening.py`) fall into two groups. Runner, installer,
compose, gateway, proxy and PowerShell tests do not involve the server language and stay as they are.
The ones that check server behaviour have a Rust counterpart:

| Python test file | What it protects | Rust counterpart |
|---|---|---|
| `test_container_inspect_hardening` | no environment, command or labels in the output; empty user kept | `inspect_exposes_the_user_but_never_environment_command_or_labels` |
| `test_deployment_audit_hardening` | manifest identity, one inventory per audit, failed inspection keeps the list fallback and hides error text, drift, provenance only from complete labels, only verified Rust mode retains stopped legacy services | `matches_python_golden_output`, `failed_inspection_keeps_the_list_fallback_and_hides_error_details`, `revision_is_recorded_only_from_complete_labels`, `only_verified_rust_mode_retains_stopped_legacy_services`, `manifest_identity_prevents_false_drift_and_unused_hints` |
| `test_dockerlocal_scout_hardening` (server part) | credentials only from files, scans serialized, size limit, ephemeral cache | `hub_credentials_come_only_from_files`, `scans_are_serialized_around_the_shared_cache`, `large_images_are_refused_with_the_full_scan_hint`, `ephemeral_cache_is_private_and_removed_after_the_run` |
| `test_host_disk_hardening` (server part) | no inputs, only whitelisted metrics | schema equality in `compare.py`; `compact_keeps_whitelist_error_and_timeout_id` |
| `test_host_maintenance_hardening` (server part) | alias only, fixed operations, no path or arguments in the payload, timeout keeps only the job id | `aliases_reject_path_like_or_spaced_input`, `task_operation_rejects_arbitrary_values_and_repo_args_are_strict`, `job_files_round_trip_and_truncate` (exact payload keys), `compact_keeps_whitelist_error_and_timeout_id` |
| `test_dev_maintenance_status_hardening` (server part) | one fixed request, no input | schema equality in `compare.py` (empty input); `compact_keeps_whitelist_error_and_timeout_id` |
| `test_scout_fullscan_hardening` (server part) | declarative job payload, invalid reference and severity rejected before the job is written | `full_scan_job_contains_only_declarative_inputs`, `argument_builders_match_python` |

`compare.py` also runs the read-only tools against the live proxy and the tools with rejected
inputs on both servers, so these rules hold at the MCP boundary too.

## Keeping the port in sync

`rust/port_sync.json` holds a fingerprint of every `server.py` function and constant the Rust
port mirrors. `tests/test_rust_port_sync_hardening.py` (run by CI whenever `server.py` changes)
fails when one of them changes, when a new tool is neither ported nor listed as not ported,
or when the ported list and the Rust tools differ. Update `rust/` to match, then run
`python rust/port_sync.py --write`.

## Contract rules for every port

- Same tool names, descriptions, annotations, argument names and defaults as `server.py`.
- Same validation regexes and error conditions; error text may differ, error-ness may not.
- List results follow FastMCP: text is the bare array, `structuredContent` is `{"result": [...]}`.
- Security helpers (`_redact`, `_decode_logs`, reference regexes) get unit tests that pin
  Python's behaviour, including Unicode `\b`/`\s` semantics.
- Tools that return a pre-serialized JSON string in Python (no return annotation) return
  plain text only in Rust too: no `structuredContent`, no `outputSchema`.
- `http_check.py` starts both servers in HTTP mode on 127.0.0.1-only ports and compares session,
  tool count, an error result, Host handling, the wrong path and stop time. Known difference: server.py
  answers a foreign Host with 400 (missing session); the Rust server rejects it with 403 because only
  `mcp`, `dockerlocal-mcp-http`, loopback and their :8811 forms are allowed. server.py turns Host
  checks off.
- `tool_usage` reports come from per-server usage volumes in the parity run; `compare.py` removes
  those volumes first and compares reports with latency fields ignored.
- Known, accepted differences: a runner `error` that is not a string is rendered as JSON
  instead of Python's repr; input schemas do not yet carry `additionalProperties: false`
  (batch 6).
