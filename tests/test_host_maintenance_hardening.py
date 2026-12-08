import json
import sys
import types
import unittest
import unittest.mock


class _DummyMCP:
    def tool(self, **_kwargs):
        def decorator(func):
            return func
        return decorator


fastmcp = types.ModuleType("fastmcp")
fastmcp.FastMCP = lambda _name: _DummyMCP()
mcp_pkg = types.ModuleType("mcp")
mcp_types = types.ModuleType("mcp.types")
mcp_types.ToolAnnotations = lambda **_kwargs: object()
mcp_pkg.types = mcp_types
sys.modules.setdefault("fastmcp", fastmcp)
sys.modules.setdefault("mcp", mcp_pkg)
sys.modules.setdefault("mcp.types", mcp_types)

import server


class HostMaintenanceBoundaryTests(unittest.TestCase):
    def test_upstream_sync_reuses_fixed_script_handler_without_client_commands(self):
        with unittest.mock.patch.object(server, "_write_job", return_value="a" * 32) as enqueue:
            result = json.loads(server.compose_redeploy("firecrawl", operation="sync_upstream"))
        self.assertEqual(result["operation"], "sync_upstream")
        enqueue.assert_called_once_with({
            "action": "compose_redeploy",
            "project": "firecrawl",
            "services": [],
            "operation": "sync_upstream",
        })

        with unittest.mock.patch.object(server, "_write_job") as enqueue:
            with self.assertRaises(ValueError):
                server.compose_redeploy(
                    "firecrawl", services=["api"], operation="sync_upstream"
                )
            with self.assertRaises(ValueError):
                server.compose_redeploy(
                    "../firecrawl", operation="sync_upstream"
                )
        enqueue.assert_not_called()

    def test_runner_forbids_compose_upstream_sync_and_requires_explicit_handler(self):
        from pathlib import Path
        runner = (Path(__file__).resolve().parents[1] / "maintenance-runner.ps1").read_text()
        self.assertIn('($Arguments.Count -ne 2', runner)
        self.assertIn('($HandlerArgs.Count -ne 2', runner)
        self.assertIn('Restricted actions are never available to plain Compose projects.', runner)
        self.assertIn('"-Action"', runner)
        self.assertIn('"sync-upstream"', runner)
        self.assertNotIn('git reset --hard', runner)

    def test_staged_image_operations_accept_only_a_fixed_project_action(self):
        for operation in ("build_only", "deploy_staged"):
            with self.subTest(operation=operation):
                with unittest.mock.patch.object(server, "_write_job", return_value="b" * 32) as enqueue:
                    result = json.loads(server.compose_redeploy("firecrawl", operation=operation))
                self.assertEqual(result["operation"], operation)
                enqueue.assert_called_once_with({
                    "action": "compose_redeploy",
                    "project": "firecrawl",
                    "services": [],
                    "operation": operation,
                })
                with unittest.mock.patch.object(server, "_write_job") as enqueue:
                    with self.assertRaises(ValueError):
                        server.compose_redeploy("firecrawl", services=["mcp"], operation=operation)
                    with self.assertRaises(ValueError):
                        server.compose_redeploy("../firecrawl", operation=operation)
                enqueue.assert_not_called()

    def test_runner_restricts_staging_to_fixed_script_backed_actions(self):
        from pathlib import Path
        runner = (Path(__file__).resolve().parents[1] / "maintenance-runner.ps1").read_text()
        self.assertIn('"build_only"', runner)
        self.assertIn('"deploy_staged"', runner)
        self.assertIn('build_only = "build-mcp"', runner)
        self.assertIn('deploy_staged = "redeploy-mcp"', runner)
        self.assertIn('Restricted actions are never available to plain Compose projects.', runner)
        self.assertIn('if ($Requested.Count -gt 0)', runner)
        self.assertIn('if (-not $Cfg.Operations.ContainsKey($Operation))', runner)
        self.assertNotIn('Invoke-Expression', runner)

    def test_one_operation_per_allowlisted_stateless_firecrawl_service(self):
        reviewed = ("api", "mcp", "playwright-service",
                    "browser-session-service", "playwright-public-proxy-service")
        for service in reviewed:
            with self.subTest(service=service):
                with unittest.mock.patch.object(server, "_write_job", return_value="a" * 32) as enqueue:
                    result = json.loads(server.compose_redeploy(
                        "firecrawl", services=[service], operation="update_stateless"
                    ))
                self.assertEqual(result["operation"], "update_stateless")
                enqueue.assert_called_once_with({
                    "action": "compose_redeploy",
                    "project": "firecrawl",
                    "services": [service],
                    "operation": "update_stateless",
                })
        for project, services in (
            ("firecrawl", []),
            ("firecrawl", ["api", "mcp"]),
            ("firecrawl", ["redis"]),
            ("firecrawl", ["rabbitmq"]),
            ("firecrawl", ["nuq-postgres"]),
            ("firecrawl", ["searxng"]),
            ("influencerresearch", ["camofox"]),
        ):
            with self.subTest(project=project, services=services):
                with unittest.mock.patch.object(server, "_write_job") as enqueue:
                    with self.assertRaises(ValueError):
                        server.compose_redeploy(
                            project, services=services, operation="update_stateless"
                        )
                    enqueue.assert_not_called()

        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        runner = (root / "maintenance-runner.ps1").read_text()
        optin = (root / "enable-project-staged-rollout.ps1").read_text()
        self.assertIn('update_stateless = "maintain-stateless"', runner)
        self.assertIn('$Required["update_stateless"] = "maintain-stateless"', optin)
        self.assertIn('if ($Project -ceq "firecrawl")', optin)
        self.assertIn('$Requested.Count -ne 1', runner)
        self.assertIn('$Requested[0] -cnotin @($Cfg.Services)', runner)
        self.assertIn('$HandlerArgs += @("-Service", [string]$Requested[0])', runner)
        self.assertIn('3600', runner)
        self.assertNotIn('Invoke-Expression', runner)

    def test_repo_status_uses_alias_only_and_compacts_result(self):
        raw = {
            "job_id": "a" * 32,
            "status": "succeeded",
            "started_unix": 1,
            "finished_unix": 2,
            "repo": "avanza-mcp",
            "branch": "main",
            "head": "1" * 40,
            "clean": True,
            "conflicts": False,
            "origin_ok": True,
            "eligible_for_pull": True,
            "output": "must-not-leak",
        }
        with unittest.mock.patch.object(server, "_runner_request", return_value=raw) as runner:
            result = json.loads(server.repo_status("avanza-mcp"))

        runner.assert_called_once_with(
            {"action": "repo_status", "repo": "avanza-mcp"},
            timeout_seconds=8.0,
        )
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["repo"], "avanza-mcp")
        self.assertEqual(result["branch"], "main")
        self.assertTrue(result["eligible_for_pull"])
        self.assertNotIn("output", result)
        self.assertNotIn("started_unix", result)
        self.assertNotIn("job_id", result)

    def test_port_registry_status_is_read_only_and_compacts_listener_state(self):
        raw = {
            "status": "succeeded",
            "version": 1,
            "range_start": 8760,
            "range_end": 8799,
            "services": [
                {
                    "service": "yfinance",
                    "port": 8772,
                    "reserved_at": "2026-09-30T19:00:00Z",
                    "preferred_port": 8772,
                    "listener": {
                        "listening": True,
                        "processes": [{"pid": 1234, "name": "pythonw.exe"}],
                    },
                }
            ],
            "docker_reserved_ports": [
                {
                    "port": 8771,
                    "container": "influencerresearch-mcp",
                    "container_id": "abcdef123456",
                    "container_port": "8770/tcp",
                }
            ],
            "unregistered_listeners": [
                {
                    "port": 8773,
                    "listener": {
                        "listening": True,
                        "processes": [{"pid": 5678, "name": "python.exe"}],
                    },
                }
            ],
            "output": "must-not-leak",
        }
        with unittest.mock.patch.object(server, "_runner_request", return_value=raw) as runner:
            result = json.loads(server.port_registry_status())

        runner.assert_called_once_with(
            {"action": "port_registry_status"},
            timeout_seconds=12.0,
        )
        self.assertEqual(result["range_start"], 8760)
        self.assertEqual(result["range_end"], 8799)
        self.assertEqual(result["services"][0]["service"], "yfinance")
        self.assertEqual(result["services"][0]["port"], 8772)
        self.assertEqual(result["docker_reserved_ports"][0]["port"], 8771)
        self.assertEqual(result["unregistered_listeners"][0]["port"], 8773)
        self.assertNotIn("output", result)

    def test_scheduled_task_status_includes_security_context_and_uses_longer_timeout(self):
        raw = {
            "status": "succeeded",
            "task": "avanza-mcp-http",
            "state": "Running",
            "principal": "SYSTEM",
            "run_level": "Highest",
            "last_run_time": "2026-09-28T18:36:09+02:00",
            "last_task_result": 267009,
        }
        with unittest.mock.patch.object(server, "_runner_request", return_value=raw) as runner:
            result = json.loads(server.scheduled_task_status("avanza-mcp-http"))

        runner.assert_called_once_with(
            {"action": "scheduled_task_status", "task": "avanza-mcp-http"},
            timeout_seconds=12.0,
        )
        self.assertEqual(result["principal"], "SYSTEM")
        self.assertEqual(result["run_level"], "Highest")

    def test_trade_spine_status_only_projects_report_metadata_and_timing(self):
        raw = {
            "status": "succeeded",
            "task": "trade-spine",
            "state": "Ready",
            "last_run_time": "2000-01-02T21:30:01+01:00",
            "last_task_result": 0,
            "next_run_time": "2000-01-03T21:30:00+01:00",
            "report_status": "available",
            "report_header": "# trade-spine — 2000-01-02",
            "report_mtime": "2000-01-02T21:30:26+01:00",
        }
        with unittest.mock.patch.object(
            server, "_runner_request", return_value={**raw, "output": "private"}
        ) as runner:
            result = json.loads(server.scheduled_task_status("trade-spine"))

        runner.assert_called_once_with(
            {"action": "scheduled_task_status", "task": "trade-spine"},
            timeout_seconds=12.0,
        )
        self.assertEqual(result, raw)

    def test_repo_pull_payload_has_no_path_branch_remote_or_arguments(self):
        raw = {
            "status": "succeeded",
            "action": "repo_pull_ff",
            "repo": "avanza-mcp",
            "branch": "main",
            "before_head": "1" * 40,
            "after_head": "2" * 40,
            "changed": True,
            "clean": True,
        }
        with unittest.mock.patch.object(server, "_runner_request", return_value=raw) as runner:
            result = json.loads(server.repo_pull_ff("avanza-mcp"))

        payload = runner.call_args.args[0]
        self.assertEqual(payload, {"action": "repo_pull_ff", "repo": "avanza-mcp"})
        self.assertEqual(result["before_head"], "1" * 40)
        self.assertEqual(result["after_head"], "2" * 40)
        for forbidden in ("path", "branch", "remote", "arguments", "command", "shell"):
            self.assertNotIn(forbidden, payload)

    def test_repository_alias_rejects_path_like_input_before_runner(self):
        with unittest.mock.patch.object(server, "_runner_request") as runner:
            with self.assertRaises(ValueError):
                server.repo_status("../avanza-mcp")
        runner.assert_not_called()

    def test_scheduled_task_control_uses_alias_and_fixed_operation(self):
        raw = {
            "status": "succeeded",
            "action": "scheduled_task_control",
            "task": "avanza-mcp-http",
            "operation": "restart",
            "before_state": "Running",
            "after_state": "Running",
            "last_task_result": 0,
        }
        with unittest.mock.patch.object(server, "_runner_request", return_value=raw) as runner:
            result = json.loads(server.scheduled_task_control("avanza-mcp-http", "restart"))

        runner.assert_called_once_with(
            {
                "action": "scheduled_task_control",
                "task": "avanza-mcp-http",
                "operation": "restart",
            },
            timeout_seconds=20.0,
        )
        self.assertEqual(result["operation"], "restart")

    def test_scheduled_task_rejects_arbitrary_operation(self):
        with unittest.mock.patch.object(server, "_runner_request") as runner:
            with self.assertRaises(ValueError):
                server.scheduled_task_control("avanza-mcp-http", "powershell -c whoami")
        runner.assert_not_called()

    def test_timeout_keeps_only_job_id_for_followup(self):
        with unittest.mock.patch.object(
            server,
            "_runner_request",
            return_value={"status": "timeout", "job_id": "b" * 32, "output": "hidden"},
        ):
            result = json.loads(server.repo_pull_ff("avanza-mcp"))
        self.assertEqual(result, {"status": "timeout", "job_id": "b" * 32})


    def test_allowlisted_master_branch_and_runner_startup_grace(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        runner = (root / "maintenance-runner.ps1").read_text()
        register = (root / "add-host-maintenance-repository.ps1").read_text()
        enable = (root / "enable-host-maintenance.ps1").read_text()
        install = (root / "install-maintenance-runner.ps1").read_text()
        self.assertIn('$ConfiguredBranch -notin @("main", "master")', runner)
        self.assertIn('Branch = $ApprovedBranch', runner)
        self.assertIn('$BranchName -ceq [string]$Cfg.Branch', runner)
        self.assertIn('$Before.branch -cne $ExpectedBranch', runner)
        self.assertIn('@("pull", "--ff-only", "--no-rebase", "origin", $ExpectedBranch)', runner)
        self.assertIn('$After.branch -cne $ExpectedBranch', runner)
        self.assertIn('branch = $ExpectedBranch', runner)
        self.assertIn('$OriginOk', runner)
        self.assertIn('if ($Branch -notin @("main", "master"))', register)
        self.assertIn('branch = $Branch', register)
        self.assertIn('if ($Branch -notin @("main", "master"))', enable)
        self.assertIn('branch = $Branch', enable)
        self.assertIn('Wait-Process -Id $ExistingPid -Timeout 5', install)
        self.assertIn('AddSeconds(30)', install)

if __name__ == "__main__":
    unittest.main()

class FirecrawlAuditModeTests(unittest.TestCase):
    def test_audit_overlay_requires_reviewed_marker_and_running_identity(self):
        from pathlib import Path
        source = (Path(__file__).resolve().parents[1] / "maintenance-runner.ps1").read_text(encoding="utf-8")
        self.assertIn('rust-active-v1', source)
        self.assertIn('firecrawl-rust-api:local|firecrawl|api|true|firecrawl_rust-jobs:true', source)
        self.assertIn('firecrawl_transition_mode_unverified', source)
        self.assertIn('research\\compose.rust-production-plan.yaml', source)
        self.assertIn('engine_mode = $EngineMode', source)
        self.assertIn('legacy-rollback', source)
        self.assertIn('firecrawl_rust_config_unverified', source)
        self.assertNotIn('detail = ([string]$ConfigRun.output).Trim()', source)
