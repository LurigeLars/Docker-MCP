//! DockerLocal MCP in Rust, ported tool by tool from server.py with parity checks.
//! Batches 1-6: Docker API reads, host runner/control-file tools, audits,
//! proxy writes, Scout, tool-usage statistics, schemas and the streamable HTTP transport.
//! Built into the production image `dockerlocal-mcp:local`.

mod audit;
mod control;
mod docker;
mod schemas;
mod scout;
mod secrets;
mod text;
mod usage;
mod writes;

use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
    time::Instant,
};

use axum::serve::ListenerExt;
use rmcp::{
    ErrorData, RoleServer, ServerHandler, ServiceExt,
    handler::server::{router::tool::ToolRouter, tool::ToolCallContext, wrapper::{Json, Parameters}},
    model::{
        CallToolRequestParams, CallToolResponse, CallToolResult, ContentBlock, Implementation, ListToolsResult,
        PaginatedRequestParams, ServerCapabilities, ServerConfig, Tool,
    },
    schemars, service::RequestContext, tool, tool_router,
    transport::streamable_http_server::{StreamableHttpServerConfig, StreamableHttpService, session::local::LocalSessionManager},
};
use serde::Deserialize;
use serde_json::{Map, Value, json};

use docker::{
    COMPOSE_PROJECT, CONTAINER_REF, IMAGE_REF, api_json, api_post_json, api_post_raw, api_raw, blocking, get, num, obj, quote,
    round2, valid,
};
use text::{bytes_human, decode_logs, redact};

#[derive(Deserialize, schemars::JsonSchema)]
struct ListArgs {
    #[serde(default = "yes")]
    include_stopped: bool,
}
fn yes() -> bool {
    true
}
#[derive(Deserialize, schemars::JsonSchema)]
struct ContainerArg {
    container: String,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct LogsArgs {
    container: String,
    #[serde(default = "default_tail")]
    tail: i64,
}
fn default_tail() -> i64 {
    200
}
#[derive(Deserialize, schemars::JsonSchema)]
struct ProjectArg {
    #[serde(default)]
    project: Option<String>,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct ImageArg {
    image: String,
}

/// Container details without environment variables, command arguments or raw labels.
fn inspect_projection(raw: &Value) -> Value {
    let (state, config, host, net) = (get(raw, "State"), get(raw, "Config"), get(raw, "HostConfig"), get(raw, "NetworkSettings"));
    let lower_hex = |s: &str, len: usize| {
        s.len() == len && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    };
    let manifest_digest = get(get(raw, "ImageManifestDescriptor"), "digest").as_str()
        .filter(|s| s.strip_prefix("sha256:").is_some_and(|h| lower_hex(h, 64)));
    // A container label is a recorded claim, not verified image provenance.
    let revision = get(get(config, "Labels"), "org.opencontainers.image.revision").as_str()
        .filter(|s| lower_hex(s, 40));
    let networks: Map<String, Value> = obj(get(net, "Networks")).iter().map(|(k, v)| {
        (k.clone(), json!({"ip_address": get(v, "IPAddress"), "gateway": get(v, "Gateway"), "aliases": get(v, "Aliases")}))
    }).collect();
    let mounts: Vec<Value> = get(raw, "Mounts").as_array().into_iter().flatten().map(|m| json!({
        "type": get(m, "Type"), "name": get(m, "Name"), "source": get(m, "Source"),
        "destination": get(m, "Destination"), "rw": get(m, "RW"),
    })).collect();
    json!({
        "id": get(raw, "Id"),
        "name": get(raw, "Name").as_str().unwrap_or("").trim_start_matches('/'),
        "image": get(config, "Image"), "image_id": get(raw, "Image"),
        "image_manifest_digest": manifest_digest, "recorded_image_revision": revision,
        "created": get(raw, "Created"), "platform": get(raw, "Platform"),
        "configured_user": get(config, "User").as_str().unwrap_or(""),
        "restart_count": get(raw, "RestartCount"),
        "state": {
            "status": get(state, "Status"), "running": get(state, "Running"), "paused": get(state, "Paused"),
            "restarting": get(state, "Restarting"), "started_at": get(state, "StartedAt"),
            "finished_at": get(state, "FinishedAt"), "exit_code": get(state, "ExitCode"),
            "oom_killed": get(state, "OOMKilled").as_bool(),
            "health": get(get(state, "Health"), "Status"),
        },
        "restart_policy": get(get(host, "RestartPolicy"), "Name"),
        "ports": get(net, "Ports"), "networks": networks, "mounts": mounts,
    })
}

/// FastMCP's list contract: text is the bare array, structured content wraps it in "result".
fn list_result(rows: Vec<Value>) -> CallToolResult {
    let text = Value::Array(rows.clone()).to_string();
    let mut result = CallToolResult::structured(json!({ "result": rows }));
    result.content = vec![ContentBlock::text(text)];
    result
}

#[derive(Deserialize, schemars::JsonSchema)]
struct RepoArg {
    repo: String,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct TaskArg {
    task: String,
}
#[derive(Deserialize, schemars::JsonSchema)]
#[serde(rename_all = "lowercase")]
enum TaskOperation {
    Start,
    Stop,
    Restart,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct TaskControlArgs {
    task: String,
    operation: TaskOperation,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct JobArg {
    job_id: String,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct SupervisorArgs {
    #[serde(default = "default_log_tail")]
    log_tail: i64,
}
fn default_log_tail() -> i64 {
    40
}
#[derive(Deserialize, schemars::JsonSchema)]
struct RunnerStatusArgs {
    #[serde(default)]
    include_host_checks: bool,
}

/// Tools that return a pre-serialized JSON string: FastMCP sends it as plain text only.
fn text_result(text: String) -> CallToolResult {
    CallToolResult::success(vec![ContentBlock::text(text)])
}

/// One `_compact_runner_request` round trip on a blocking thread.
async fn runner(payload: Value, fields: &'static [&'static str], timeout: f64) -> Result<CallToolResult, String> {
    let text = blocking(move || control::compact_request(&control::control_dir(), payload, fields, timeout)).await?;
    Ok(text_result(text))
}

const REPO_STATUS_FIELDS: &[&str] = &["repo", "branch", "head", "clean", "conflicts", "origin_ok", "eligible_for_pull"];
const REPO_PULL_FIELDS: &[&str] = &["action", "repo", "branch", "before_head", "after_head", "changed", "clean"];
const PORT_FIELDS: &[&str] = &["version", "range_start", "range_end", "services", "docker_reserved_ports", "unregistered_listeners"];
const TASK_STATUS_FIELDS: &[&str] = &[
    "task", "state", "principal", "run_level", "last_run_time", "last_task_result",
    "next_run_time", "report_status", "report_header", "report_mtime",
];
const TASK_CONTROL_FIELDS: &[&str] = &["action", "task", "operation", "before_state", "after_state", "last_task_result"];
const DISK_FIELDS: &[&str] = &["measurement_status", "measured_unix", "drives"];
const TRADE_ALERT_FIELDS: &[&str] = &["startup_status", "process_status", "process_count", "measured_unix"];
const DEV_MAINTENANCE_FIELDS: &[&str] = &[
    "report_status", "reason", "report_mode", "started", "finished", "age_hours", "run_status",
    "agent_state", "updated", "available", "deferred", "failed", "needs_approval", "errors",
    "verification", "path_duplicates", "invalid_rows", "task_state", "next_run",
];

#[derive(Deserialize, schemars::JsonSchema)]
struct DeploymentAuditArgs {
    #[serde(default)]
    include_image_usage: bool,
}

#[derive(Deserialize, schemars::JsonSchema)]
struct CleanupArgs {
    image_refs: Vec<String>,
}
#[derive(Deserialize, serde::Serialize, schemars::JsonSchema, Default)]
#[serde(rename_all = "snake_case")]
enum RedeployOperation {
    RedeployCurrent,
    #[default]
    RebuildAndRedeploy,
    SyncUpstream,
    BuildOnly,
    DeployStaged,
    UpdateStateless,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct RedeployArgs {
    project: String,
    #[serde(default)]
    services: Option<Vec<String>>,
    #[serde(default)]
    operation: RedeployOperation,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct StaleArgs {
    #[serde(default = "default_stale_minutes")]
    min_age_minutes: i64,
}
fn default_stale_minutes() -> i64 {
    15
}
#[derive(Deserialize, schemars::JsonSchema)]
struct RestartArgs {
    container: String,
    #[serde(default = "default_restart_timeout")]
    timeout_seconds: i64,
}
fn default_restart_timeout() -> i64 {
    10
}

/// Python `_json(...) or {}`.
fn or_empty(v: Value) -> Value {
    if control::py_truthy(&v) { v } else { json!({}) }
}

#[derive(Deserialize, schemars::JsonSchema)]
struct ScoutCvesArgs {
    image: String,
    #[serde(default)]
    severity: Option<Vec<String>>,
    #[serde(default)]
    only_fixed: bool,
    #[serde(default)]
    cisa_kev: bool,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct ScoutSbomArgs {
    image: String,
    #[serde(default)]
    package_type: Option<String>,
}
#[derive(Deserialize, schemars::JsonSchema)]
struct ScoutCompareArgs {
    image: String,
    baseline: String,
    #[serde(default)]
    only_fixed: bool,
}

/// FastMCP's `-> str` contract: the raw text as content, `{"result": text}` as structured content.
fn string_result(text: String) -> CallToolResult {
    let mut result = CallToolResult::structured(json!({ "result": text }));
    result.content = vec![ContentBlock::text(text)];
    result
}

/// Size guard plus one Scout run on a blocking thread.
async fn scout_run(images: Vec<String>, args: Vec<String>) -> Result<CallToolResult, String> {
    let output = blocking(move || {
        for image in &images {
            scout::assert_image_size(image)?;
        }
        scout::run(&args, std::time::Duration::from_secs(180))
    }).await?;
    Ok(string_result(output))
}

#[derive(Deserialize, schemars::JsonSchema)]
struct ToolUsageArgs {
    #[serde(default = "seven")]
    #[schemars(range(min = 1, max = 30))]
    days: i64,
    #[serde(default = "fifty")]
    #[schemars(range(min = 1, max = 100))]
    limit: i64,
    #[serde(default)]
    #[schemars(length(max = 64))]
    tool: Option<String>,
}
fn seven() -> i64 {
    7
}
fn fifty() -> i64 {
    50
}

#[derive(Clone)]
struct DockerLocal {
    tool_router: ToolRouter<Self>,
    tools: Arc<Vec<Tool>>,
    /// Allowed argument names per tool: the `additionalProperties: false` check rmcp does not do.
    arguments: Arc<HashMap<String, HashSet<String>>>,
    usage: Arc<usage::Store>,
}

impl DockerLocal {
    fn new() -> Self {
        let tool_router = Self::tool_router();
        let mut tools = tool_router.list_all();
        let mut arguments = HashMap::new();
        for tool in &mut tools {
            let schema = schemas::input_schema(Value::Object((*tool.input_schema).clone()));
            let names = schema["properties"].as_object().into_iter().flatten().map(|(k, _)| k.clone()).collect();
            arguments.insert(tool.name.to_string(), names);
            tool.input_schema = Arc::new(schema.as_object().cloned().unwrap_or_default());
            tool.output_schema = schemas::output_schema(&tool.name).map(|s| Arc::new(s.as_object().cloned().unwrap_or_default()));
        }
        let names = tools.iter().map(|t| t.name.to_string()).collect();
        Self { tool_router, tools: Arc::new(tools), arguments: Arc::new(arguments), usage: Arc::new(usage::Store::from_env(names)) }
    }
}

impl ServerHandler for DockerLocal {
    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build())
            .with_server_info(Implementation::new("DockerLocal", env!("CARGO_PKG_VERSION")))
    }

    async fn list_tools(
        &self,
        _request: Option<PaginatedRequestParams>,
        _context: RequestContext<RoleServer>,
    ) -> Result<ListToolsResult, ErrorData> {
        Ok(ListToolsResult::with_all_items(self.tools.as_ref().clone()))
    }

    /// One usage record per call; observability never changes the result.
    async fn call_tool(
        &self,
        request: CallToolRequestParams,
        context: RequestContext<RoleServer>,
    ) -> Result<CallToolResponse, ErrorData> {
        let name = request.name.to_string();
        let started = Instant::now();
        // Same rejection as FastMCP's additionalProperties: false, before the tool runs.
        if let (Some(allowed), Some(args)) = (self.arguments.get(&name), &request.arguments) {
            if let Some(extra) = args.keys().find(|k| !allowed.contains(*k)) {
                let error = format!("failed to deserialize parameters: unexpected argument '{extra}'");
                self.usage.record(&name, started.elapsed().as_secs_f64() * 1000.0, "VALIDATION");
                return Ok(CallToolResult::error(vec![ContentBlock::text(error)]).into());
            }
        }
        let result = self.tool_router.call(ToolCallContext::new(self, request, context)).await;
        self.usage.record(&name, started.elapsed().as_secs_f64() * 1000.0, usage::code_for(&result));
        result
    }
}

#[tool_router]
impl DockerLocal {
    #[tool(description = "Local per-tool counts, latency, errors and unobserved tools (1-30 UTC days).",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn tool_usage(&self, Parameters(a): Parameters<ToolUsageArgs>) -> Result<Json<Value>, String> {
        if !(1..=30).contains(&a.days) || !(1..=100).contains(&a.limit) || a.tool.as_ref().is_some_and(|t| t.chars().count() > 64) {
            return Err("Input validation error".into());
        }
        let usage = self.usage.clone();
        let report = blocking(move || {
            Ok(usage.report(a.days, a.limit as usize, a.tool.as_deref())
                .unwrap_or_else(|_| json!({"success": false, "error": "Tool usage report unavailable"})))
        }).await?;
        Ok(Json(report))
    }

    #[tool(description = "List local Docker containers without modifying them.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn containers_list(&self, Parameters(a): Parameters<ListArgs>) -> Result<CallToolResult, String> {
        let all = if a.include_stopped { "1" } else { "0" };
        let rows = blocking(move || api_json(&format!("/containers/json?all={all}"))).await?;
        let out = rows.as_array().into_iter().flatten().map(|r| json!({
            "id": get(r, "Id"), "names": get(r, "Names"), "image": get(r, "Image"),
            "image_id": get(r, "ImageID"), "state": get(r, "State"), "status": get(r, "Status"),
            "ports": get(r, "Ports"),
            "networks": obj(get(get(r, "NetworkSettings"), "Networks")).keys().collect::<Vec<_>>(),
        })).collect();
        Ok(list_result(out))
    }

    #[tool(description = "Inspect one container without environment variables, command arguments or raw labels; include the recorded image manifest digest and OCI revision claim when available.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn container_inspect(&self, Parameters(a): Parameters<ContainerArg>) -> Result<Json<Value>, String> {
        let c = valid(&CONTAINER_REF, a.container, "Invalid container name or ID")?;
        let raw = blocking(move || api_json(&format!("/containers/{}/json", quote(&c)))).await?;
        Ok(Json(inspect_projection(&raw)))
    }

    #[tool(description = "Read up to 1000 recent log lines from one container with basic secret redaction.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn container_logs(&self, Parameters(a): Parameters<LogsArgs>) -> Result<Json<Value>, String> {
        let c = valid(&CONTAINER_REF, a.container, "Invalid container name or ID")?;
        let tail = a.tail.clamp(1, 1000);
        let q = quote(&c);
        let body = blocking(move || {
            api_raw(&format!("/containers/{q}/logs?stdout=1&stderr=1&timestamps=1&tail={tail}"))
        }).await?;
        Ok(Json(json!({ "container": c, "tail": tail, "logs": redact(&decode_logs(&body)) })))
    }

    #[tool(description = "Return one non-streaming CPU, memory, network and PID snapshot.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn container_stats(&self, Parameters(a): Parameters<ContainerArg>) -> Result<Json<Value>, String> {
        let c = valid(&CONTAINER_REF, a.container, "Invalid container name or ID")?;
        let q = quote(&c);
        let s = blocking(move || api_json(&format!("/containers/{q}/stats?stream=false"))).await?;
        let (cpu, pre) = (get(&s, "cpu_stats"), get(&s, "precpu_stats"));
        let cpu_delta = num(get(get(cpu, "cpu_usage"), "total_usage")) - num(get(get(pre, "cpu_usage"), "total_usage"));
        let sys_delta = num(get(cpu, "system_cpu_usage")) - num(get(pre, "system_cpu_usage"));
        let percpu = get(get(cpu, "cpu_usage"), "percpu_usage").as_array().map_or(0, Vec::len);
        let cpus = match num(get(cpu, "online_cpus")) { n if n > 0.0 => n, _ if percpu > 0 => percpu as f64, _ => 1.0 };
        let cpu_percent = if cpu_delta > 0.0 && sys_delta > 0.0 { cpu_delta / sys_delta * cpus * 100.0 } else { 0.0 };
        let mem = get(&s, "memory_stats");
        let (usage, limit) = (num(get(mem, "usage")), num(get(mem, "limit")));
        let nets = obj(get(&s, "networks"));
        let rx: f64 = nets.values().map(|v| num(get(v, "rx_bytes"))).sum();
        let tx: f64 = nets.values().map(|v| num(get(v, "tx_bytes"))).sum();
        Ok(Json(json!({
            "container": c, "cpu_percent": round2(cpu_percent),
            "memory": bytes_human(usage), "memory_limit": bytes_human(limit),
            "memory_percent": round2(if limit > 0.0 { usage / limit * 100.0 } else { 0.0 }),
            "network_rx": bytes_human(rx), "network_tx": bytes_human(tx),
            "pids": get(get(&s, "pids_stats"), "current"),
        })))
    }

    #[tool(description = "Summarize Compose projects using Docker labels; no Compose files are opened.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn compose_status(&self, Parameters(a): Parameters<ProjectArg>) -> Result<CallToolResult, String> {
        let project = match a.project {
            Some(p) => Some(valid(&COMPOSE_PROJECT, p, "Invalid Compose project name")?),
            None => None,
        };
        let rows = blocking(|| api_json("/containers/json?all=1")).await?;
        // Insertion order of first occurrence, like the Python dict.
        let mut grouped: Vec<(String, Value)> = Vec::new();
        for row in rows.as_array().into_iter().flatten() {
            let labels = get(row, "Labels");
            let Some(name) = get(labels, "com.docker.compose.project").as_str().filter(|n| !n.is_empty()) else { continue };
            if project.as_deref().is_some_and(|p| p != name) {
                continue;
            }
            let idx = match grouped.iter().position(|(n, _)| n == name) {
                Some(i) => i,
                None => {
                    grouped.push((name.to_string(), json!({
                        "project": name,
                        "config_files": get(labels, "com.docker.compose.project.config_files"),
                        "working_dir": get(labels, "com.docker.compose.project.working_dir"),
                        "containers": [],
                    })));
                    grouped.len() - 1
                }
            };
            let first_name = get(row, "Names").as_array().and_then(|n| n.first()).cloned().unwrap_or(Value::Null);
            grouped[idx].1["containers"].as_array_mut().unwrap().push(json!({
                "name": first_name, "service": get(labels, "com.docker.compose.service"),
                "image": get(row, "Image"), "state": get(row, "State"), "status": get(row, "Status"),
            }));
        }
        Ok(list_result(grouped.into_iter().map(|(_, v)| v).collect()))
    }

    #[tool(description = "List local Docker images.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn images_list(&self) -> Result<CallToolResult, String> {
        let rows = blocking(|| api_json("/images/json?all=0")).await?;
        let out = rows.as_array().into_iter().flatten().map(|r| json!({
            "id": get(r, "Id"), "repo_tags": get(r, "RepoTags"), "repo_digests": get(r, "RepoDigests"),
            "created": get(r, "Created"), "size": bytes_human(num(get(r, "Size"))),
        })).collect();
        Ok(list_result(out))
    }

    #[tool(description = "Inspect local image metadata.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn image_inspect(&self, Parameters(a): Parameters<ImageArg>) -> Result<Json<Value>, String> {
        let i = valid(&IMAGE_REF, a.image, "Invalid image reference")?;
        let raw = blocking(move || api_json(&format!("/images/{}/json", quote(&i)))).await?;
        Ok(Json(json!({
            "id": get(&raw, "Id"), "repo_tags": get(&raw, "RepoTags"), "repo_digests": get(&raw, "RepoDigests"),
            "created": get(&raw, "Created"), "architecture": get(&raw, "Architecture"), "os": get(&raw, "Os"),
            "size": bytes_human(num(get(&raw, "Size"))),
        })))
    }

    #[tool(description = "Read HEAD and pull eligibility for one allowlisted local repository alias.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn repo_status(&self, Parameters(a): Parameters<RepoArg>) -> Result<CallToolResult, String> {
        let repo = control::alias(a.repo)?;
        runner(json!({"action": "repo_status", "repo": repo}), REPO_STATUS_FIELDS, 8.0).await
    }

    #[tool(description = "Fast-forward one allowlisted clean main checkout from its exact allowlisted origin.",
           annotations(read_only_hint = false, destructive_hint = false, idempotent_hint = false, open_world_hint = false))]
    async fn repo_pull_ff(&self, Parameters(a): Parameters<RepoArg>) -> Result<CallToolResult, String> {
        let repo = control::alias(a.repo)?;
        runner(json!({"action": "repo_pull_ff", "repo": repo}), REPO_PULL_FIELDS, 30.0).await
    }

    #[tool(description = "Read the persistent host MCP port registry and current listener ownership.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn port_registry_status(&self) -> Result<CallToolResult, String> {
        runner(json!({"action": "port_registry_status"}), PORT_FIELDS, 12.0).await
    }

    #[tool(description = "Read state and execution principal for one allowlisted Windows Scheduled Task alias.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn scheduled_task_status(&self, Parameters(a): Parameters<TaskArg>) -> Result<CallToolResult, String> {
        let task = control::alias(a.task)?;
        runner(json!({"action": "scheduled_task_status", "task": task}), TASK_STATUS_FIELDS, 12.0).await
    }

    #[tool(description = "Start, stop, or restart one allowlisted Windows Scheduled Task alias.",
           annotations(read_only_hint = false, destructive_hint = false, idempotent_hint = false, open_world_hint = false))]
    async fn scheduled_task_control(&self, Parameters(a): Parameters<TaskControlArgs>) -> Result<CallToolResult, String> {
        let task = control::alias(a.task)?;
        let operation = match a.operation {
            TaskOperation::Start => "start",
            TaskOperation::Stop => "stop",
            TaskOperation::Restart => "restart",
        };
        runner(json!({"action": "scheduled_task_control", "task": task, "operation": operation}), TASK_CONTROL_FIELDS, 20.0).await
    }

    #[tool(description = "Read status and bounded output for a previously queued host maintenance job.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn maintenance_job_status(&self, Parameters(a): Parameters<JobArg>) -> Result<CallToolResult, String> {
        let job = blocking(move || control::read_job(&control::control_dir(), &a.job_id)).await?;
        Ok(text_result(job.to_string()))
    }

    #[tool(description = "Report host runtime-supervisor state and a bounded, redacted log tail.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn runtime_supervisor_status(&self, Parameters(a): Parameters<SupervisorArgs>) -> Result<CallToolResult, String> {
        let text = blocking(move || Ok(control::runtime_supervisor_status(&control::control_dir(), a.log_tail))).await?;
        Ok(text_result(text))
    }

    #[tool(description = "Read fixed-drive capacity and free space from Windows, without shell access or cleanup.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn host_disk_usage(&self) -> Result<CallToolResult, String> {
        runner(json!({"action": "host_disk_usage"}), DISK_FIELDS, 12.0).await
    }

    #[tool(description = "Summarize the latest weekly Windows dev-toolchain maintenance report: run time, age, updates done, available, deferred or awaiting approval, errors, verification and next scheduled run.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn dev_maintenance_status(&self) -> Result<CallToolResult, String> {
        runner(json!({"action": "dev_maintenance_status"}), DEV_MAINTENANCE_FIELDS, 12.0).await
    }

    #[tool(description = "Read runner health and optionally disk capacity, MCP port registry and fixed read-only Trade Alert status, each with its own status.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn maintenance_runner_status(&self, Parameters(a): Parameters<RunnerStatusArgs>) -> Result<CallToolResult, String> {
        let text = blocking(move || {
            let dir = control::control_dir();
            let mut payload = control::runner_heartbeat(&dir);
            if a.include_host_checks {
                let checks: [(&str, Value, &[&str]); 3] = [
                    ("disk", json!({"action": "host_disk_usage"}), DISK_FIELDS),
                    ("ports", json!({"action": "port_registry_status"}), PORT_FIELDS),
                    ("trade_alert", json!({"action": "trade_alert_status"}), TRADE_ALERT_FIELDS),
                ];
                for (name, request, fields) in checks {
                    let result = control::compact_request(&dir, request, fields, 12.0)
                        .ok()
                        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
                        .map(|mut v| {
                            if let Some(m) = v.as_object_mut() {
                                m.shift_remove("error");
                            }
                            v
                        })
                        .unwrap_or_else(|| json!({"status": "unavailable"}));
                    payload[name] = result;
                }
            }
            Ok(payload.to_string())
        }).await?;
        Ok(text_result(text))
    }

    #[tool(description = "Audit health, desired Compose config, image drift and runtime source. Optionally include image usage and digests from the same inventory.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn mcp_deployment_audit(&self, Parameters(a): Parameters<DeploymentAuditArgs>) -> Result<CallToolResult, String> {
        let text = blocking(move || {
            let inv = audit::inventory()?;
            let mut payload = audit::deployment_audit(
                &inv, &audit::desired_state(), &audit::source_audit(), &audit::expected_projects(),
                &audit::fetch_image, audit::now(),
            );
            if a.include_image_usage {
                payload["image_usage"] = audit::image_usage_audit(&inv);
                payload["container_inspect_failures"] = Value::Array(inv.failed.clone());
            }
            Ok(payload.to_string())
        }).await?;
        Ok(text_result(text))
    }

    #[tool(description = "Classify local images by container use and report repository-level superseded hints.

Hints are never declared safe for deletion because an unused local image may still
be an active Dockerfile build-stage/base dependency.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = false))]
    async fn image_usage_audit(&self) -> Result<CallToolResult, String> {
        let text = blocking(|| Ok(audit::image_usage_audit(&audit::inventory()?).to_string())).await?;
        Ok(text_result(text))
    }

    #[tool(description = "Remove only explicitly requested local image refs that no container uses.",
           annotations(read_only_hint = false, destructive_hint = true, idempotent_hint = false, open_world_hint = false))]
    async fn cleanup_superseded_images(&self, Parameters(a): Parameters<CleanupArgs>) -> Result<CallToolResult, String> {
        let target = writes::cleanup_target(&a.image_refs)?;
        let raw = blocking(move || api_post_json(&target, 180)).await?;
        Ok(text_result(or_empty(raw).to_string()))
    }

    #[tool(description = "Queue a reviewed allowlisted project action; no paths, commands or image refs accepted.",
           annotations(read_only_hint = false, destructive_hint = true, idempotent_hint = false, open_world_hint = false))]
    async fn compose_redeploy(&self, Parameters(a): Parameters<RedeployArgs>) -> Result<CallToolResult, String> {
        let operation = serde_json::to_value(&a.operation).map_err(|e| e.to_string())?;
        let operation = operation.as_str().unwrap_or_default().to_string();
        let Value::Object(job) = writes::redeploy_job(&a.project, &a.services.unwrap_or_default(), &operation)? else {
            unreachable!()
        };
        let job_id = blocking(move || control::write_job(&control::control_dir(), job)).await?;
        Ok(text_result(json!({"job_id": job_id, "status": "queued", "operation": operation}).to_string()))
    }

    #[tool(description = "Remove only stale, unmanaged MCP discovery-probe containers proven by their probe log signature.",
           annotations(read_only_hint = false, destructive_hint = true, idempotent_hint = false, open_world_hint = false))]
    async fn cleanup_stale_mcp_containers(&self, Parameters(a): Parameters<StaleArgs>) -> Result<CallToolResult, String> {
        let (target, minutes) = writes::stale_target(a.min_age_minutes);
        let mut raw = or_empty(blocking(move || api_post_json(&target, 90)).await?);
        let map = raw.as_object_mut().ok_or("Unexpected cleanup response")?;
        map.insert("min_age_minutes".into(), json!(minutes));
        Ok(text_result(raw.to_string()))
    }

    #[tool(description = "Pull a public image. Does not recreate running containers.",
           annotations(read_only_hint = false, destructive_hint = false, idempotent_hint = false, open_world_hint = false))]
    async fn image_pull(&self, Parameters(a): Parameters<ImageArg>) -> Result<Json<Value>, String> {
        let image = valid(&IMAGE_REF, a.image, "Invalid image reference")?;
        let target = writes::pull_target(&image);
        let body = blocking(move || api_post_raw(&target, 180)).await?;
        Ok(Json(json!({"image": image, "status": writes::pull_messages(&body)?})))
    }

    #[tool(description = "Restart an existing container without changing its image or configuration.",
           annotations(read_only_hint = false, destructive_hint = false, idempotent_hint = false, open_world_hint = false))]
    async fn container_restart(&self, Parameters(a): Parameters<RestartArgs>) -> Result<Json<Value>, String> {
        let c = valid(&CONTAINER_REF, a.container, "Invalid container name or ID")?;
        let (target, _) = writes::restart_target(&c, a.timeout_seconds);
        blocking(move || api_post_raw(&target, 90)).await?;
        Ok(Json(json!({"container": c, "restarted": true})))
    }

    #[tool(description = "Delete only dangling unused image layers; tagged images are not targeted.",
           annotations(read_only_hint = false, destructive_hint = true, idempotent_hint = false, open_world_hint = false))]
    async fn image_prune_dangling(&self) -> Result<Json<Value>, String> {
        let raw = or_empty(blocking(|| api_post_json(&writes::prune_target(), 90)).await?);
        Ok(Json(json!({
            "images_deleted": if control::py_truthy(get(&raw, "ImagesDeleted")) { get(&raw, "ImagesDeleted").clone() } else { json!([]) },
            "space_reclaimed": bytes_human(num(get(&raw, "SpaceReclaimed"))),
        })))
    }

    #[tool(description = "Run Docker Scout quickview for a local image.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = true))]
    async fn scout_quickview(&self, Parameters(a): Parameters<ImageArg>) -> Result<CallToolResult, String> {
        let image = valid(&IMAGE_REF, a.image, "Invalid image reference")?;
        let args = vec!["quickview".into(), format!("local://{image}")];
        scout_run(vec![image], args).await
    }

    #[tool(description = "Scan a local image for CVEs with optional severity, fixability and CISA KEV filters.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = true))]
    async fn scout_cves(&self, Parameters(a): Parameters<ScoutCvesArgs>) -> Result<CallToolResult, String> {
        let image = valid(&IMAGE_REF, a.image, "Invalid image reference")?;
        // Python checks the size before validating severities; keep that order for the error a caller sees.
        let severity = a.severity.unwrap_or_default();
        let probe = image.clone();
        blocking(move || scout::assert_image_size(&probe)).await?;
        let args = scout::cves_args(&image, &severity, a.only_fixed, a.cisa_kev)?;
        scout_run(vec![], args).await
    }

    #[tool(description = "Queue a host-based Docker Scout CVE scan for a local image, including images above the public 1 GiB limit.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = true))]
    async fn scout_full_scan(&self, Parameters(a): Parameters<ScoutCvesArgs>) -> Result<CallToolResult, String> {
        let image = valid(&IMAGE_REF, a.image, "Invalid image reference")?;
        let Value::Object(job) = scout::full_scan_job(&image, &a.severity.unwrap_or_default(), a.only_fixed, a.cisa_kev)? else {
            unreachable!()
        };
        let job_id = blocking(move || control::write_job(&control::control_dir(), job)).await?;
        Ok(string_result(json!({"job_id": job_id, "status": "queued"}).to_string()))
    }

    #[tool(description = "Show Docker Scout remediation recommendations for a local image.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = true))]
    async fn scout_recommendations(&self, Parameters(a): Parameters<ImageArg>) -> Result<CallToolResult, String> {
        let image = valid(&IMAGE_REF, a.image, "Invalid image reference")?;
        let args = vec!["recommendations".into(), format!("local://{image}")];
        scout_run(vec![image], args).await
    }

    #[tool(description = "Return a package-list SBOM for a local image.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = true))]
    async fn scout_sbom(&self, Parameters(a): Parameters<ScoutSbomArgs>) -> Result<CallToolResult, String> {
        let image = valid(&IMAGE_REF, a.image, "Invalid image reference")?;
        let image_id = blocking(move || scout::resolve_sbom_image(&image)).await?;
        let args = scout::sbom_args(&image_id, a.package_type.as_deref())?;
        scout_run(vec![], args).await
    }

    #[tool(description = "Compare two local images with Docker Scout.",
           annotations(read_only_hint = true, destructive_hint = false, idempotent_hint = true, open_world_hint = true))]
    async fn scout_compare(&self, Parameters(a): Parameters<ScoutCompareArgs>) -> Result<CallToolResult, String> {
        let image = valid(&IMAGE_REF, a.image, "Invalid image reference")?;
        let baseline = valid(&IMAGE_REF, a.baseline, "Invalid image reference")?;
        let args = scout::compare_args(&image, &baseline, a.only_fixed);
        scout_run(vec![image, baseline], args).await
    }
}

/// Hosts the container is reached as: the gateway's upstream name (with and without port),
/// the container name and loopback. Any other Host is rejected (DNS rebinding).
const ALLOWED_HOSTS: [&str; 7] = [
    "mcp", "mcp:8811", "dockerlocal-mcp-http", "dockerlocal-mcp-http:8811", "localhost", "127.0.0.1", "::1",
];

/// SIGTERM (docker stop): PID 1 ignores it without a handler, so flush and leave cleanly.
async fn terminated() {
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).expect("SIGTERM handler");
    term.recv().await;
}

async fn serve_http(server: DockerLocal) -> Result<(), Box<dyn std::error::Error>> {
    let host = std::env::var("DOCKERLOCAL_MCP_HOST").unwrap_or_else(|_| "0.0.0.0".into());
    let port: u16 = std::env::var("DOCKERLOCAL_MCP_PORT").unwrap_or_else(|_| "8811".into()).parse()?;
    let config = StreamableHttpServerConfig::default().with_allowed_hosts(ALLOWED_HOSTS);
    let service = StreamableHttpService::new(move || Ok(server.clone()), Arc::new(LocalSessionManager::default()), config);
    let router = axum::Router::new().nest_service("/mcp", service);
    // Replies are several small SSE writes; with Nagle each waits for the peer's delayed ACK.
    let listener = tokio::net::TcpListener::bind((host.as_str(), port)).await?.tap_io(|tcp| {
        let _ = tcp.set_nodelay(true);
    });
    axum::serve(listener, router).with_graceful_shutdown(terminated()).await?;
    Ok(())
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if let Some(code) = secrets::run(&args) {
        std::process::exit(code);
    }
    if args == ["--check-proxy"] {
        std::process::exit(i32::from(!docker::proxy_ready()));
    }
    let server = DockerLocal::new();
    let usage = server.usage.clone();
    let transport = std::env::var("DOCKERLOCAL_MCP_TRANSPORT").unwrap_or_else(|_| "stdio".into()).trim().to_lowercase();
    match transport.as_str() {
        "stdio" => {
            let service = server.serve(rmcp::transport::stdio()).await?;
            tokio::select! { _ = service.waiting() => {}, _ = terminated() => {} }
        }
        "http" | "streamable-http" => serve_http(server).await?,
        other => return Err(format!("Unsupported DOCKERLOCAL_MCP_TRANSPORT: {other}").into()),
    }
    usage.flush();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn raw(config: Value) -> Value {
        json!({"Id": "a".repeat(64), "Name": "/example", "Image": format!("sha256:{}", "b".repeat(64)),
            "Created": "2026-09-28T00:00:00Z", "Platform": "linux", "RestartCount": 0,
            "State": {"Status": "running", "Running": true, "ExitCode": 0}, "Config": config,
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
            "NetworkSettings": {"Networks": {}, "Ports": {}}, "Mounts": []})
    }

    #[test]
    fn inspect_exposes_the_user_but_never_environment_command_or_labels() {
        let out = inspect_projection(&raw(json!({"Image": "node:26", "User": "node",
            "Env": ["SECRET=must-not-leak"], "Cmd": ["node", "/app/server.js"], "Labels": {"a": "label-secret"}})));
        assert_eq!(out["configured_user"], json!("node"));
        assert_eq!(out["name"], json!("example"));
        let keys: Vec<&String> = out.as_object().unwrap().keys().collect();
        assert!(!keys.iter().any(|k| ["Env", "Cmd", "Labels"].contains(&k.as_str())));
        let text = out.to_string();
        assert!(!text.contains("must-not-leak") && !text.contains("server.js") && !text.contains("label-secret"));
        assert_eq!(inspect_projection(&raw(json!({"Image": "redis", "User": ""})))["configured_user"], json!(""));
    }

    #[test]
    fn inspect_preserves_only_boolean_oom_state() {
        let mut input = raw(json!({"Image": "example:latest"}));
        assert!(inspect_projection(&input)["state"]["oom_killed"].is_null());
        for v in [true, false] {
            input["State"]["OOMKilled"] = json!(v);
            assert_eq!(inspect_projection(&input)["state"]["oom_killed"], json!(v));
        }
        input["State"]["OOMKilled"] = json!("invalid");
        assert!(inspect_projection(&input)["state"]["oom_killed"].is_null());
    }

    #[test]
    fn inspect_exposes_only_validated_recorded_image_identity() {
        let digest = format!("sha256:{}", "c".repeat(64));
        let revision = "d".repeat(40);
        let mut input = raw(json!({"Image": "example:latest",
            "Labels": {"org.opencontainers.image.revision": revision, "unrelated": "secret-label"}}));
        input["ImageManifestDescriptor"] = json!({"digest": digest, "annotations": {"hidden": "secret-annotation"}});
        let out = inspect_projection(&input);
        assert_eq!(out["image_manifest_digest"], json!(digest));
        assert_eq!(out["recorded_image_revision"], json!(revision));
        assert!(!out.to_string().contains("secret-"));
        input["ImageManifestDescriptor"]["digest"] = json!("invalid-secret");
        input["Config"]["Labels"]["org.opencontainers.image.revision"] = json!("invalid-secret");
        let out = inspect_projection(&input);
        assert!(out["image_manifest_digest"].is_null());
        assert!(out["recorded_image_revision"].is_null());
        assert!(!out.to_string().contains("invalid-secret"));
        let missing = inspect_projection(&raw(json!({"Image": "example:latest"})));
        assert!(missing["image_manifest_digest"].is_null());
        assert!(missing["recorded_image_revision"].is_null());
    }

    #[test]
    fn task_operation_rejects_arbitrary_values_and_repo_args_are_strict() {
        assert!(serde_json::from_value::<TaskControlArgs>(json!({"task": "x", "operation": "delete"})).is_err());
        assert!(serde_json::from_value::<TaskControlArgs>(json!({"task": "x", "operation": "restart"})).is_ok());
        assert!(serde_json::from_value::<RepoArg>(json!({"repo": "docker-mcp"})).is_ok());
    }
}
