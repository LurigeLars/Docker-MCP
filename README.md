# Docker MCP

[![PowerShell syntax](https://github.com/LurigeLars/Docker-MCP/actions/workflows/powershell-syntax.yml/badge.svg)](https://github.com/LurigeLars/Docker-MCP/actions/workflows/powershell-syntax.yml)
[![Static analysis](https://github.com/LurigeLars/Docker-MCP/actions/workflows/static-analysis.yml/badge.svg)](https://github.com/LurigeLars/Docker-MCP/actions/workflows/static-analysis.yml)
[![CodeQL](https://github.com/LurigeLars/Docker-MCP/actions/workflows/codeql.yml/badge.svg)](https://github.com/LurigeLars/Docker-MCP/actions/workflows/codeql.yml)
![License](https://img.shields.io/badge/license-MIT-green)

A deliberately restricted Model Context Protocol (MCP) server for **inspecting and
maintaining a local Docker Desktop environment without giving the MCP client the raw
Docker socket or a general host shell**.

It is intended for an AI-assisted local infrastructure stack where the model should be
able to answer questions such as:

- Which containers are running?
- Which image or Compose deployment is stale?
- Does this container run as root?
- Is a newer image available?
- Which known repository checkout is behind its remote?
- Can this one allowlisted service be safely restarted or redeployed?

The answer should not require handing the model arbitrary Docker administrator access.

> **Independent project.** This repository is not a fork of `docker/hub-mcp` or
> `docker/mcp-gateway`. It can integrate with Docker MCP Toolkit/Gateway, but the
> restricted local maintenance layer in this repository is its own implementation.

## Why this project exists

Mounting `/var/run/docker.sock` into a model-facing service is effectively equivalent
to granting broad Docker administrator capability. From there, generic container
creation or host mounts can become host compromise.

Docker MCP inserts explicit policy boundaries between the MCP client and that socket.

```text
MCP client
   |
   v
Docker MCP server
   |
   v
restricted Docker API proxy
   |
   v
Docker Engine
```

Only the restricted socket proxy receives the Docker socket. The model-facing MCP
container does not.

Windows host operations that cannot safely happen inside the container use a second,
separate boundary:

```text
MCP client
   |
   v
Docker MCP
   |
   v
host Maintenance Runner
   |
   +--> exact allowlisted repository alias
   +--> exact allowlisted Scheduled Task alias
   +--> exact allowlisted Compose project/service
```

The caller supplies an alias or a bounded operation — not an arbitrary path, branch,
remote, command line or PowerShell expression.

## What it can do

The tool surface has three main jobs.

| Area | Examples |
|---|---|
| Inspection | containers, logs, stats, images, Compose state, deployment drift |
| Narrow maintenance | fast-forward an allowlisted repo, restart an allowlisted task/container, redeploy an allowlisted Compose target, clean known stale resources |
| Docker Scout | CVEs, recommendations, SBOM and image comparisons |

The repository also includes a small host-side MCP port registry so local services can
reserve stable ports instead of independently guessing from the same range.

For runtimes that genuinely require host-side recovery after Docker restarts — for
example because credentials live only in tmpfs — an optional event-driven runtime
supervisor can invoke **preconfigured local recovery scripts**. The supervisor itself is
not exposed as a generic MCP command surface.

## Proposed secure repository tests (not enabled)

A future fixed-profile regression-test tool must not become generic command
execution. Its threat model, local-only default, sandbox requirements,
source/commit allowlist and negative test gates are specified in
[the secure test-runner contract](docs/SECURE-REPO-TEST-RUNNER.md).
The current server still has **no** `repo_run_tests` tool. The public
MCP gateway must continue to reject any test-execution tool.

## What it deliberately does not expose

The following are intentionally outside the MCP contract:

- arbitrary `docker exec`.
- arbitrary `docker run`.
- a general shell or PowerShell runner.
- raw Docker socket access.
- arbitrary host filesystem paths.
- arbitrary Git remotes or branches.
- arbitrary Compose files/build contexts.
- generic container deletion.
- arbitrary Scheduled Task names.
- arbitrary process arguments.

This is the core design constraint, not an accidental limitation.

## Security model

The maintained deployment uses several layers rather than trusting one gateway:

- the MCP server runs non-root.
- the model-facing container never receives the raw Docker socket.
- the restricted proxy exposes only the Docker API operations required by the reviewed
  tools;
- `container_inspect` deliberately omits environment variables and command lines while
  still exposing fields needed for privilege audits;
- repository maintenance is fail-closed: exact local root, clean checkout, expected
  HTTPS GitHub origin, explicitly allowlisted `main` or `master` branch, and fast-forward-only update;
  each branch is pinned in host-only configuration and must match the local checkout;
- host maintenance resolves aliases from ignored local configuration.
- public access, when enabled, is authenticated through Cloudflare Access and a reviewed
  gateway;
- machine paths, identities, allowlists, Access configuration and credentials remain
  outside Git.

## Local and remote architecture

Local use:

```text
local MCP client
      |
      v
Docker MCP Toolkit / profile
      |
      v
Docker MCP server
      |
      v
restricted socket proxy
      |
      v
Docker Desktop Engine
```

Optional remote use:

```text
ChatGPT / remote MCP client
      |
      v
Cloudflare Access
      |
      v
authenticated MCP gateway
      |
      v
Docker MCP server
      |
      v
restricted socket proxy
      |
      v
Docker Desktop Engine
```

The public edge does not replace the local policy boundary; it adds authentication in
front of it.

## Quick start

Requirements:

- Windows with Docker Desktop.
- Docker MCP Toolkit.
- PowerShell.
- Docker Engine running.

Install the local profile from the repository root:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\install.ps1
.\test.ps1
```

The default profile is `dockerlocal`.

Run the profile locally with Docker MCP Gateway:

```powershell
docker mcp gateway run --profile dockerlocal
```

The detailed sections below document the exact tool surface, optional Cloudflare path,
host maintenance runner, port registry and runtime supervisor.

## Scope

Read-only inspection:

- `containers_list`
- `container_inspect` — includes the configured container user and `state.oom_killed` (`true`/`false` only when Docker supplies a Boolean, otherwise `null`), without exposing environment variables or command lines
- `container_logs`
- `container_stats`
- `compose_status`
- `images_list`
- `image_inspect`
- `mcp_deployment_audit` — checks deployment health, local image drift, runtime source drift and desired Compose hashes/images for allowlisted projects. Pass `include_image_usage=true` to also get image use and repository digests from the same inventory, plus any incomplete container inspections. For a pre/post maintenance sequence, call it once before and once after the cleanup steps. Each call takes a fresh inventory.
- `image_usage_audit` — reports container usage plus repository-level superseded hints; hints are not deletion-safe because unused images can still be Dockerfile build-stage inputs
- Image audits compare the actual platform manifest against the configured image's manifest list on the containerd store, with legacy image-ID comparison only when appropriate. `local_image_identity_unknown` and `usage_unknown_by` distinguish missing evidence from confirmed drift or unused images. Explicit cleanup also blocks unknown usage and protects rollback tags.
- `maintenance_job_status`
- `maintenance_runner_status`
- `port_registry_status` — persistent host MCP port reservations plus listeners in the managed range that are not registered. `maintenance_runner_status(include_host_checks=true)` combines this with runner health and fixed-drive capacity, with separate results for disk, ports and fixed Trade Alert status.
- `dev_maintenance_status` — summary of the newest weekly Windows dev-toolchain report (`dev-maintenance.ps1`, see [docs/dev-maintenance.md](docs/dev-maintenance.md)): run time and age, updates done, available, deferred and awaiting approval, errors, verification and the next scheduled run. No arguments; the runner reads one fixed folder and returns validated fields only, never paths or notes.

Narrow maintenance:

- `repo_status` — HEAD/branch/clean/conflict/origin eligibility for one local allowlisted repository alias
- `repo_pull_ff` — exact `git pull --ff-only origin main` semantics for a clean allowlisted main checkout
- `compose_redeploy(project, operation="sync_upstream")` — generic **script-backed only** action for a separately allowlisted pinned-upstream sync; never calls Docker Compose, does not rebuild or restart anything. The operator must configure `handler.operations.sync_upstream: ["-Action", "sync-upstream"]` for that project in the host-only `maintenance-projects.local.json`. For Firecrawl the pre-existing `fc.ps1 sync-upstream` independently validates a clean checkout, official origin and exact reviewed tag/SHA from `upstream/firecrawl.json`. No client-supplied tag, branch, Git command, path or script is accepted.

One-time local opt-in for an existing Firecrawl script-backed project (no Git shell access or open-ended command parameters):

```powershell
# From the Docker-MCP repository after the reviewed update is installed:
.\enable-project-upstream-sync.ps1 -Project firecrawl
```

This adds only `sync_upstream: ["-Action", "sync-upstream"]` to the host-only allowlist and refreshes the Maintenance Runner. The caller can then invoke `compose_redeploy(project="firecrawl", operation="sync_upstream", services=[])`; the existing Firecrawl launcher performs all pin, origin and dirty-tree checks. The operation never calls Compose or restarts Firecrawl. If the host project is not script-backed or its handler lacks a fixed sync action, the opt-in fails closed.

**Recommended: one-command, service-only maintenance for Firecrawl**

After the one-time local review/opt-in:

```powershell
.\enable-project-staged-rollout.ps1 -Project firecrawl
```

ChatGPT can do a bounded, reusable build → Scout security check → stage →
deploy → rollback-on-failure operation for a single stateless service in one call:

```text
compose_redeploy(project="firecrawl", operation="update_stateless", services=["api"])
```

The same action accepts only `mcp`, `playwright-service`,
`browser-session-service`, or `playwright-public-proxy-service` instead
of `api`. Service lists of zero or multiple entries are rejected. The host
runner checks a fixed allowlist, uses an exact reviewed `fc.ps1` action,
and gives image builds a bounded extended time window. Redis, RabbitMQ,
PostgreSQL, SearXNG, and non-Firecrawl projects are **never** eligible.
Version bumps still need to enter reviewed GitHub source, and data-bearing
upgrades require verified backups and a separate migration plan. No new
GitHub PR is needed to rerun this workflow for a newly approved version.

**Opt-in isolated staged builds and deployment (script-backed projects only):**

`compose_redeploy(project="firecrawl", operation="build_only", services=[])`
queues the reviewed `fc.ps1 build-mcp` action. It builds **only** the Firecrawl
MCP image, verifies its immutable image ID and runs Docker Scout's
critical/high vulnerability gate before writing a short-lived local receipt.
Builds do **not** recreate containers.

`compose_redeploy(project="firecrawl", operation="deploy_staged", services=[])`
queues the reviewed `fc.ps1 redeploy-mcp` action, which fails closed unless
the exact image has a fresh (24-hour) scan receipt, reviewed source file hashes
still match, and a second critical/high scan passes. It preserves the previous
image for rollback, recreates **only** the MCP service with
`--no-deps --no-build --force-recreate`, verifies its image/running state,
and attempts an MCP-only rollback if verification fails.

Neither new operation accepts caller-supplied service names, image references,
shell commands, paths, branches or Compose files. **No project receives these
permissions by default.** For the existing reviewed Firecrawl script-backed
project, enable the exact two mappings once on Windows after refreshing the
DockerLocal runtime and updating the Firecrawl wrapper:

```powershell
cd C:\ClaudeCode\Docker-MCP
.\refresh-public-runtime.ps1 -Apply
.\enable-project-staged-rollout.ps1 -Project firecrawl
```

This updates the host-only allowlist and runner, but **does not** build or deploy
a Firecrawl image. The old whole-stack `rebuild_and_redeploy` remains separate
and is not used for a scoped MCP patch. Docker Scout must be available on the
Windows host; a scan error, High/Critical CVE or missing receipt blocks release.

- `scheduled_task_status` — state for one allowlisted Windows Scheduled Task alias
- `scheduled_task_control` — start/stop/restart one allowlisted Windows Scheduled Task alias
- `image_pull`
- `container_restart`
- `image_prune_dangling`
- `cleanup_stale_mcp_containers`
- `cleanup_superseded_images` — deletes only explicitly supplied local image refs after verifying that no running or stopped container uses the resolved image; multiple aliases must be supplied explicitly and are untagged one by one without force
- `compose_redeploy`

## Trade Spine daily report (read-only)

For the local Trade Spine daily report, set `trade_spine_daily_task_name` in the
host-only `host-maintenance.local.json` to the exact registered name of the
root-folder task, then reload the Maintenance Runner through the normal
deployment workflow. `scheduled_task_status(task="trade-spine")` returns its
state, last result, last and next run times, and the report header and mtime
when available. The runner reads the fixed daily report under its user
profile. The `trade-spine` alias and the configured report task are read-only.

## Trade Alert status (read-only)

`maintenance_runner_status(include_host_checks=true)` includes a separate
`trade_alert` result for the runner's current interactive Windows user.
The host runner checks only the fixed Trade Alert Startup shortcut and the
current user's matching `pythonw.exe -m trade_alert` processes, without
accepting any path, executable, command or process filter from the client.
It returns startup status, process status, matching process count (null if
unverified), and measurement time. Process presence is not feed or application
health; an inaccessible or non-interactive process check is unknown.
No process start/stop/restart, shortcut changes, general process listing,
command lines, paths or identities are exposed.

## Host disk capacity (read-only)

`host_disk_usage` queries the existing allowlisted Windows maintenance runner for
local fixed-volume capacity and available space. The result includes volume
letters, total/available/used bytes, used percent and an observation timestamp.
It takes no user-controlled path or command, does not inspect file names or
credentials, and cannot clean up or resize disks. The MCP gateway and runtime
socket-proxy retain their existing restrictions.

Treat `measurement_status=unknown` or a runner timeout as **UNKNOWN**, not
0% utilization. The host drive measurement is not the same as Docker's internal
WSL2 virtual-disk usage. The daily watch alerts at roughly 80% used only when
valid host capacity and available bytes were measured.

Docker Scout:

- `scout_quickview`
- `scout_cves`
- `scout_recommendations`
- `scout_sbom`
- `scout_compare`

`scout_sbom` resolves a local image reference to its immutable engine image ID
through the existing inspect endpoint. Scout then reads that ID using the
proxy's existing inspect and single-image export rules. This supports
namespaced image tags while preserving the public size limit. Use
`scout_full_scan` for a host-side CVE scan and check `scan_complete` in the
maintenance job result.

The project intentionally does **not** expose arbitrary `docker exec`, `docker run`, shell access, generic container deletion, arbitrary Compose paths, arbitrary builds, or the raw Docker socket.

## Requirements

- Windows with Docker Desktop
- Docker MCP Toolkit
- PowerShell
- Docker Engine running

## Local installation

Clone or download the repository, open PowerShell in the repository root, and run:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\install.ps1
```

The default Docker MCP profile is `dockerlocal`. To use another profile:

```powershell
.\install.ps1 -Profile my-profile
```

The installer:

1. builds the restricted Docker API proxy and publishes it on `127.0.0.1:23750`
   (`compose.proxy.toolkit.yaml`), because Toolkit-started servers cannot join the
   proxy's Docker network;
2. verifies the proxy on loopback;
3. builds the Docker MCP server image;
4. installs the local Docker MCP catalog entry, adding the Maintenance Runner control
   directory bind mount (`%LOCALAPPDATA%\DockerLocalMCP\control` → `/control`) to the
   installed copy only;
5. adds the server to the selected Docker MCP profile;
6. enables the server tools and performs tool discovery.

Verify the installation:

```powershell
.\test.ps1
```

To run the Docker MCP Gateway locally with this profile:

```powershell
docker mcp gateway run --profile dockerlocal
```

For supported local MCP clients, Docker MCP Toolkit can also connect a client to the profile:

```powershell
docker mcp client connect <client-name> --profile dockerlocal
```

The exact client names supported by Docker MCP Toolkit depend on the installed Docker Desktop version.

Because of the control-directory mount, every process that runs the gateway for this
profile must set `MCP_GATEWAY_DOCKER_BIND_ALLOW_WRITABLE_PATHS` to that directory;
otherwise Docker MCP Gateway refuses to start the server. See
[docs/CONNECTING.md](docs/CONNECTING.md#maintenance-runner-control-directory).

**Host port trade-off.** The proxy publishes no host port by default: a published port is
reachable from every container through `host.docker.internal`, including containers that
fetch untrusted web content. The stdio launcher and the public compose reach the proxy on
the `dockerlocal_default` network instead. Only the Toolkit route above opts in to the port;
prefer the stdio launcher when you do not need Docker MCP Toolkit.

Gateway-started containers get random Docker names. For stdio clients that should show up
under an identifying name (`dockerlocal-stdio-<client>-<pid>`), use
`local-mcp/stdio-launcher.mjs` instead; see
[docs/CONNECTING.md](docs/CONNECTING.md#named-containers-for-stdio-clients).

## Remote connection through Cloudflare Access

The remote path is optional. It is intended for an MCP client that cannot directly reach the local Docker MCP profile.

Use placeholders such as:

```text
Public hostname: docker-mcp.example.com
MCP endpoint:    https://docker-mcp.example.com/mcp
Access team:     team-name.cloudflareaccess.com
Origin target:   http://dockerlocal-gateway:8080
```

No real hostname, tunnel identifier, account identifier, email address, audience tag, token, or credential belongs in this repository.

### 1. Start the remote stack

Run:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\install-public.ps1
```

The installer prompts at runtime for:

- Cloudflare Access team domain.
- Access application audience tag.
- allowed identity email.

Those values are written only to the ignored local file:

```text
public/gateway.env
```

### 2. Create the Cloudflare side

In Cloudflare:

1. create a Tunnel or use an existing Tunnel;
2. create a public hostname such as `docker-mcp.example.com`;
3. point the origin to `http://dockerlocal-gateway:8080`;
4. protect the hostname with a Cloudflare Access self-hosted application;
5. configure the Access policy for the identity that is allowed to use the MCP endpoint.

If `cloudflared` runs as a Docker container, attach it to the Docker MCP edge network:

```powershell
docker network connect dockerlocal-public_edge <cloudflared-container>
```

The public MCP client should then connect to:

```text
https://docker-mcp.example.com/mcp
```

The included gateway verifies the Cloudflare Access JWT, the configured audience, and the configured identity before forwarding MCP traffic.

See [docs/CONNECTING.md](docs/CONNECTING.md) for the full local and remote connection flow.

## Host-side Compose maintenance runner

The Docker MCP container deliberately does not receive arbitrary host filesystem access. Narrow Compose redeploy operations are therefore delegated to a small Windows runner.

Install it with:

```powershell
.\install-maintenance-runner.ps1
```

The runner accepts only:

- an allowlisted project.
- an allowlisted service for direct Compose projects.
- `redeploy_current`.
- `rebuild_and_redeploy`.

By default only this project's own Compose services are allowlisted.

Additional host projects can be configured locally in:

```text
%LOCALAPPDATA%\DockerLocalMCP\maintenance-projects.local.json
```

Start from `maintenance-projects.example.json`. The local file is ignored by Git and should not contain secrets. The example includes an `avanza-mcp-public` entry; replace its placeholder with the local Avanza checkout path to allow safe gateway-only redeploys.

The allowlist is the source of truth for exact desired Compose hash checks and write maintenance. `mcp_deployment_audit` reads inventory and checks drift on demand.

Two execution modes are supported:

- **Compose mode**: the runner executes only the configured Compose files and allowlisted services.
- **Script-backed mode**: the runner invokes one absolute, allowlisted PowerShell `.ps1` wrapper with a fixed argument array for the requested operation. This is intended for projects whose wrapper owns required runtime setup such as DPAPI-backed or tmpfs secret injection.

Script-backed projects are whole-project operations: callers must omit the `services` argument. The local config contains the script path and fixed arguments only; credentials and secret values must remain in the project-specific secret store and must not be copied into the maintenance config. An operation may use an empty argument array when the allowlisted wrapper itself requires no parameters.

### Standard deployment and recovery policy

For custom MCP stateless services, prefer a clean reviewed source revision, a scoped build, the existing required security gates, service-specific recreation and a bounded live smoke test. Preserve the previous image under a rollback tag before rebuilding when available. A confirmed missing old image alone need not prevent a stateless deployment; explicitly report the lack of fast rollback and use the reviewed previous source/configuration to recover if needed. Never reconstruct an image automatically or copy a running container to capture credentials. Docker inventory failures and unexpected identity changes are not proof of absence.

This policy is not a generic override: preserve project-specific authentication, allowlists, secret restoration, active-job checks, persistent volumes and configuration backups. Database, queue and state-bearing migration/backup checks remain mandatory. A rollback tag is not a backup of a bind mount or a data volume. Do not rewrite unrelated working deployment wrappers just to make implementations identical; apply the policy during their next reviewed maintenance change.

## Reviewed source-to-runtime promotions (GitHub MCP, Cloudflared, DockerLocal)

The original Compose maintenance tool recreates containers from the **installed**
Compose files. Some locally installed runtimes are *copies* of the source repo,
so a successful `repo_pull_ff` alone does not update the running image.

One-time host-only registration, under the normal logged-in Windows user:

```powershell
& 'C:\ClaudeCode\Docker-MCP\enable-runtime-promotions.ps1' -DryRun
& 'C:\ClaudeCode\Docker-MCP\enable-runtime-promotions.ps1'
```

This extends three **exact** existing aliases; it preserves all other project
allowlists and the built-in DockerLocal project. It does **not** deploy anything.
Stop if an active maintenance job is reported. After registration, ChatGPT
can use existing `compose_redeploy` with `operation="redeploy_current"`
and **without** `services` for these script-backed actions:

- `github-mcp-local` — runs the already reviewed `github-mcp-server/deploy/local-gateway/deploy-runtime.ps1`, syncing tracked runtime files and reimporting DPAPI-backed secrets, with backup/rollback.
- `mcp-edge` — promotes only the pinned cloudflared tag in `dependency-watch/edge-images/Dockerfile`, keeps the existing tunnel secret holder and edge network mapping, and calls the secret-aware `mcp-edge-runtime.ps1 Up`.
- `dockerlocal-runtime-promotion` — promotes only the installed DockerLocal public gateway's Node image and tracked JavaScript; never rebuilds or restarts the MCP backend or socket-proxy. **Also refreshes the host Maintenance Runner when its trusted source files have changed**, without requiring another local installer command.
  The shared gateway uses the locally built `dockerlocal-gateway:node-26.15.0-r3` image (Node 26.15.0, Alpine 3.25). `build-gateway-runtime.ps1` owns the build, source provenance and mandatory Critical/High scan of the exact candidate. Keep downstream Compose files pinned to their reviewed revision until each gateway has passed its own rollout checks. Keep the previous local tag available for rollback during rollout. The builder never overwrites an existing release tag.
  For an approved host-local gateway-only rollout, run `./promote-mcp-runtime.ps1 -Target DockerLocal -GatewayOnly -ExpectedGatewayImageId <reviewed-sha256>` from the canonical checkout. This requires the pre-reviewed local image and runs its security gate again before recreation. The normal promotion mode is still used for maintenance-runner or policy updates.
- `dockerlocal-backend-refresh` builds the Rust server (`rust/`) and refuses while the installed `runtime-supervisor.ps1` or `dockerlocal-scout-runtime.ps1` predates the shell-less image; see `rust/README.md`.
- Fixed reviewed image refresh aliases: `dtv-cdp-guard-refresh`, `firecrawl-camofox-refresh`, `dockerlocal-backend-refresh`, and `dockerlocal-proxy-refresh`. After the reviewed main checkout has been synchronized, invoke `compose_redeploy` with that exact project, `redeploy_current`, and an empty service list. The existing DockerLocal runtime promotion registers these bindings through its reviewed host-runner handoff; callers never supply script paths, commands, image references, or promotion digests.
- The DTV and socket-proxy actions require their exact product-scoped VEX-aware Scout gate to pass. The backend and Camofox actions stage the exact candidate and perform fresh host-based Critical/High fixable-CVE scans. A candidate with any fixable Critical, new High CVE, increased High count, incomplete scan, or unidentifiable finding is rejected. Existing High findings must be present in a freshly scanned baseline and remain reported in the receipt; this is a non-regression check, not a vulnerability dismissal. The host runner derives immutable digests itself. Only the target services are recreated; rollback image, existing config, DPAPI Scout/proxy secret restoration, and functional checks are preserved. No stateful service or broad engine cutover is authorized by these aliases.


To update the resident Maintenance Runner after a reviewed source change:
fast-forward the clean `Docker-MCP` checkout with `repo_pull_ff`, then invoke
`compose_redeploy` with `project="dockerlocal-runtime-promotion"`,
`operation="redeploy_current"`, and **no service list**. This uses the
**existing** local allowlist entry; it does not create a new remote permission.
The script skips gateway recreation if its image and JavaScript already match.
For verified Rust Firecrawl production, the policy migration removes only the two exact retired queue refresh aliases, after confirming that no legacy queue containers remain. It never removes queue data or containers. Completed version-specific GitHub stdio migrations are no longer called by routine promotion; current GitHub stdio lifecycle remains with its own launcher.
It requires exactly its own active dispatched maintenance job and no queued
or concurrent processing jobs, backs up the currently installed runner files,
checks PowerShell syntax, invokes the existing host-only installer, then
verifies a new resident runner PID and exact installed source file hashes.
The new runner adopts the still-active dispatched worker and retains its
result receipt. If installation fails, old runner files are restored and the
existing Windows host launcher is invoked. Do not start a second update
while the first is running; check its job receipt and runner heartbeat first.

The client cannot provide a path, a version, or a shell command. The host wrapper
rejects an unexpected source origin, dirty checkout or non-`main` branch.
The local-only allowlist is backed up before registration, while deployment
backups live under `%LOCALAPPDATA%\DockerLocalMCP\runtime-promotion-backups`.
Data-bearing Firecrawl services remain excluded.

## Allowlisted Windows host maintenance

The same host-side Maintenance Runner can expose a small Windows maintenance surface without exposing PowerShell or a generic process runner.

The MCP client supplies only an alias. Repository paths, the exact `origin` URL, the fixed `main` branch, Scheduled Task names and Task Scheduler paths are resolved from the local-only file:

```text
%LOCALAPPDATA%\DockerLocalMCP\host-maintenance.local.json
```

Start from `host-maintenance.example.json`. The real file is covered by `*.local.json` in `.gitignore` and must not be committed.

Example shape:

```json
{
  "repositories": {
    "example-repo": {
      "path": "<absolute-path-to-repository>",
      "origin_url": "https://github.com/example/example-repo.git",
      "branch": "main"
    }
  },
  "scheduled_tasks": {
    "example-service": {
      "task_name": "ExampleScheduledTask",
      "task_path": "\\"
    }
  }
}
```

Repository pulls fail closed unless all of these are true:

- the configured path is the exact Git repository root.
- the current branch is `main`.
- tracked and untracked status is clean.
- there are no unresolved index conflicts.
- the current `origin` URL exactly matches the local allowlist.
- the update can complete with `--ff-only`.

The runner also disables Git hooks and recursive submodule updates for maintenance Git calls, and disables interactive credential prompts. The MCP schema has no path, remote, branch, argument or command-string field.

Scheduled Task lookup is exact after local alias resolution. The remote MCP caller cannot choose a Task Scheduler name/path or PowerShell argument.

The host-maintenance tools return compact structured JSON. If a bounded synchronous call times out, it returns a `job_id` that can be inspected with `maintenance_job_status`.

For the initial activation on an already-installed DockerLocal stack, `enable-host-maintenance.ps1` validates one repository and one Scheduled Task, merges them into the local allowlist, preserves the existing Cloudflare gateway configuration, rebuilds the MCP image and restarts the Maintenance Runner. Re-run it with another pair of aliases to extend the local allowlist later.

```powershell
.\enable-host-maintenance.ps1 `
  -RepositoryAlias example-repo `
  -RepositoryPath C:\path\to\example-repo `
  -ScheduledTaskAlias example-service `
  -ScheduledTaskName ExampleScheduledTask
```

To allowlist an additional repository without creating a Scheduled Task mapping, use the repo-only helper:

```powershell
.\add-host-maintenance-repository.ps1 `
  -RepositoryAlias another-repo `
  -RepositoryPath C:\path\to\another-repo
```

The helper performs the same exact-root, `main`, and HTTPS GitHub-origin validation, preserves the existing task allowlist, and restarts only the local Maintenance Runner so it reloads the updated configuration.

## Host MCP port registry

Local MCP services should not independently guess static ports. Docker MCP installs a small host-side
registry at:

```text
%LOCALAPPDATA%\DockerLocalMCP\port-registry.json
```

The default managed range is **8760–8799**. A service reserves a port once through
`port-registry.ps1` and then reuses that reservation on every normal start. Allocation is protected
by a named Windows mutex and an atomic JSON write.

The intended lifecycle is:

```text
first install
  -> request preferred port (optional)
  -> skip ports reserved by another service
  -> skip ports with an unrelated live listener
  -> reserve first safe port
  -> persist mapping

normal start / restart
  -> read the existing service reservation
  -> use exactly that port
  -> if another process owns it, fail closed
```

Do **not** automatically move to another port at runtime. Cloudflare ingress, health checks and MCP
clients rely on stable local endpoints. Dynamic allocation happens only when a service has no
reservation yet.

For migration of an already-running service, the helper can adopt a listening port only when the
installer supplies an expected command-line fragment and the listener owner matches it. This is for
local installer use; the remote Docker MCP surface exposes only `port_registry_status`, never an
arbitrary process/command matching primitive.

The allocator also inspects Docker's configured host-port bindings, including stopped containers.
A Docker-backed service therefore keeps its host port protected even while its container is down;
another MCP cannot claim the port during that outage.

The read-only status tool reports both Docker-configured host ports and live listeners inside
8760–8799 that are not yet in the registry. This makes legacy/manual allocations visible before
they create another collision.

Existing non-Docker services can be seeded once with the local-only helper:

```powershell
.\reserve-mcp-port.ps1 -Service example-http -PreferredPort 8765 -AdoptIfCommandContains "expected-process-fragment"
```

The command-line fragment is checked only on the host during migration and is not exposed through
the remote MCP surface.

## Event-driven local runtime supervisor

Some local MCP runtimes intentionally keep credentials only in ephemeral container storage such as `tmpfs`. Those credentials disappear when Docker Desktop or the container is restarted. Requiring a user to rerun a bootstrap script after every Docker restart defeats the purpose of a resilient local runtime.

Docker MCP therefore includes an **optional host-side runtime supervisor**. It is event-driven rather than a fixed polling watchdog:

```text
Windows logon
  -> Runtime Supervisor
  -> Docker events
  -> relevant container start / restart / health change
  -> runtime health check
  -> allowlisted local recovery script
```

When Docker Engine itself disappears, the supervisor waits. When Docker becomes available again it subscribes to the Docker event stream **before** the initial reconciliation pass, so container events that occur during a longer recovery are buffered rather than lost. While idle it refreshes only its local heartbeat state; it does not query healthy containers every few minutes.

The supervisor contains no credentials and is not exposed as an MCP tool. It only invokes PowerShell scripts explicitly listed in the trusted local configuration file:

```text
%LOCALAPPDATA%\DockerLocalMCP\runtime-supervisor.local.json
```

The configuration can define one or more container health checks per runtime: whether each named container is running, whether Docker reports it as `healthy`, and whether expected ephemeral files still exist inside it.

Recovery is restricted to an absolute local `.ps1` file plus an argument array. There is no inline shell-command field. Recovery scripts are launched as isolated child PowerShell processes so Docker/Compose progress written to stderr cannot be mistaken for a supervisor failure. `recovery_wait_seconds` controls the bounded post-recovery health wait for runtimes that need a few seconds to become healthy.

Start with:

```powershell
Copy-Item .\runtime-supervisor.example.json "$env:LOCALAPPDATA\DockerLocalMCP\runtime-supervisor.local.json"
```

Edit only the local copy to point at runtimes that genuinely need post-restart recovery, then install:

```powershell
.\install-runtime-supervisor.ps1
```

The installer registers `DockerLocalRuntimeSupervisor` at Windows logon. By default it uses a tiny Windows Script Host wrapper so the long-running supervisor stays completely backgrounded even when Windows Terminal is the system's default console host. Pass `-Visible` only for foreground troubleshooting. The process remains attached to `docker events`; polling is used only while Docker Engine is unavailable so it can reconnect. Start/restart events use a short startup grace period for health-only runtimes, while tmpfs-file checks remain fast. Healthy healthcheck events are ignored so normal startup cannot create a recovery feedback loop.

Do not add a runtime merely because it is Dockerized. Persistent `.env` configuration and ordinary Docker restart policies do not need this supervisor. It is intended for runtimes with a real host-side recovery step, especially ephemeral secret rehydration.

## Secret handling

Do not commit:

- `public/gateway.env`.
- `.env` files.
- API keys, tokens, passwords, Access audience values, or identity allowlists.
- `maintenance-projects.local.json`.
- runtime logs, heartbeats, or maintenance job files.

## Dependency and security automation

This repository includes:

- Dependabot version updates for Python, Rust, Dockerfiles, Docker Compose and GitHub Actions.
- CodeQL analysis for Python, Rust, JavaScript/TypeScript and GitHub Actions.
- GitHub Dependabot vulnerability alerts through the repository's security settings.

## License

MIT. See [LICENSE](LICENSE).

### Local MCP tool usage

`tool_usage(days=7, limit=50, tool=None)` reports per-tool counts, fixed error categories, approximate latency median/p95 and unobserved registered tools. Local SQLite aggregates retain 30 UTC days in a dedicated metrics volume (not the maintenance control directory); other deployments can mount a separate directory with `DOCKERLOCAL_TOOL_USAGE_DIR`. No arguments, container identifiers, paths, logs, credentials, response bodies or exception text are stored. Disable with `DOCKERLOCAL_MCP_TOOL_USAGE=off`. Reports cover MCP calls, not background maintenance job durations. Existing security controls and audit mechanisms remain unchanged. Pending calls may be lost on abrupt termination.

Existing installed DockerLocal runtimes need the reviewed host-local `refresh-public-runtime.ps1 -Apply` (after pulling clean main). The helper builds the Rust server image and adds only the fixed metrics volume and the read-only report tools `tool_usage` and `dev_maintenance_status` to the existing explicit allowlist, refusing unexpected formats. It preserves gateway.env, existing policy, and control mount. Local stdio launchers use a separate named metrics volume when next started. Restarting existing clients remains a local decision.
