import json
import sys
import types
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


class DeploymentAuditComposeDriftTests(unittest.TestCase):
    def _json_side_effect(self, method, path, *, query=None, timeout=30):
        if path == "/containers/json":
            return [
                {
                    "Id": "a" * 64,
                    "Names": ["/avanza-mcp-gateway"],
                    "Image": "node:26.9.0-alpine",
                    "ImageID": "sha256:" + ("1" * 64),
                    "State": "running",
                    "Status": "Up 1 hour",
                    "Labels": {
                        "com.docker.compose.project": "avanza-mcp-public",
                        "com.docker.compose.service": "gateway",
                    },
                }
            ]
        if path == "/images/json":
            return []
        if path.startswith("/containers/") and path.endswith("/json"):
            return {
                "Image": "sha256:" + ("1" * 64),
                "Config": {
                    "Image": "node:26.9.0-alpine",
                    "Labels": {
                        "com.docker.compose.project": "avanza-mcp-public",
                        "com.docker.compose.service": "gateway",
                        "com.docker.compose.config-hash": "oldhash",
                    },
                },
            }
        if path == "/dockerlocal/runtime-source-drift":
            return {"status": "ok", "checked_files": 0, "drift": [], "errors": []}
        raise AssertionError(f"unexpected Docker API request: {method} {path}")

    def test_manifest_identity_is_not_confused_with_index_or_config(self):
        rows = self._json_side_effect("GET", "/containers/json")
        row = rows[0]
        manifest = "sha256:" + "a" * 64
        inspect = {"Image": row["ImageID"], "ImageManifestDescriptor": {"digest": manifest}}
        inspections = {row["Id"]: inspect}
        images = [
            {"Id": "sha256:" + "b" * 64, "RepoTags": [row["Image"]],
             "Manifests": [{"ID": manifest, "Kind": "image", "Available": True}]},
            {"Id": "sha256:" + "c" * 64, "RepoTags": ["node:unknown"]},
        ]
        with unittest.mock.patch.object(server, "_runner_request", return_value={"status": "succeeded"}):
            with unittest.mock.patch.object(server, "_json", return_value={"status": "ok"}):
                result = server._deployment_audit(rows, images, inspections)
        self.assertEqual(result["local_image_drift"], [])
        self.assertEqual(result["local_image_identity_unknown"], [])
        usage = server._image_usage_audit(rows, images, inspections)
        self.assertEqual(usage["images"][0]["in_use_by"], ["avanza-mcp-gateway"])
        self.assertEqual(usage["images"][1]["usage_unknown_by"], ["avanza-mcp-gateway"])
        self.assertEqual(usage["summary"]["unknown"], 1)
        self.assertEqual(usage["repository_superseded_hints"], [])
        images[0]["Manifests"][0]["ID"] = "sha256:" + "d" * 64
        self.assertIs(server._image_identity_match(row, inspect, images[0]), False)
        del images[0]["Manifests"]
        self.assertIsNone(server._image_identity_match(row, inspect, images[0]))
        images[0]["RepoDigests"] = [f"example@{images[0]['Id']}"]
        self.assertIsNone(server._image_identity_match(row, {}, images[0]))

    def test_two_audit_phases_each_share_one_fresh_inventory(self):
        image_id = "sha256:" + ("1" * 64)
        digest = "node@" + image_id
        between_audits = False

        def docker_api(method, path, **kwargs):
            self.assertEqual(method, "GET")
            if path == "/images/json":
                return [{"Id": image_id, "RepoTags": ["node:26.9.0-alpine"], "RepoDigests": [digest]}]
            if between_audits and path == "/containers/json":
                rows = self._json_side_effect(method, path, **kwargs)
                rows[0].update(State="exited", Status="Exited")
                return rows
            return self._json_side_effect(method, path, **kwargs)

        desired = {"status": "succeeded", "projects": {}, "errors": []}
        with unittest.mock.patch.object(server, "_json", side_effect=docker_api) as requests:
            with unittest.mock.patch.object(server, "_runner_request", return_value=desired) as runner:
                before = json.loads(server.mcp_deployment_audit(include_image_usage=True))
                between_audits = True
                after = json.loads(server.mcp_deployment_audit(include_image_usage=True))

        phase = ["/containers/json", "/images/json", f"/containers/{'a' * 64}/json", "/dockerlocal/runtime-source-drift"]
        self.assertEqual([call.args[1] for call in requests.call_args_list], phase * 2)
        self.assertEqual(runner.call_args_list, [unittest.mock.call({"action": "compose_desired_state"})] * 2)
        self.assertEqual(before["stopped_or_unhealthy"], [])
        self.assertEqual(len(after["stopped_or_unhealthy"]), 1)
        for audit in (before, after):
            self.assertEqual(audit["container_inspect_failures"], [])
            self.assertEqual(audit["image_usage"]["images"][0]["repo_digests"], [digest])
            self.assertEqual(audit["image_usage"]["images"][0]["in_use_by"], ["avanza-mcp-gateway"])
            self.assertEqual(audit["image_usage"]["safe_superseded_candidates"], [])

    def test_batch_marks_failed_inspection_and_keeps_list_fallback(self):
        image_id = "sha256:" + ("1" * 64)

        def docker_api(method, path, **kwargs):
            if path == "/images/json":
                return [{"Id": image_id}]
            if path == "/dockerlocal/runtime-source-drift":
                return {}
            if path.startswith("/containers/") and path != "/containers/json":
                raise RuntimeError("internal detail must stay private")
            return self._json_side_effect(method, path, **kwargs)

        with unittest.mock.patch.object(server, "_json", side_effect=docker_api):
            with unittest.mock.patch.object(server, "_runner_request", return_value={"status": "timeout"}):
                audit = json.loads(server.mcp_deployment_audit(include_image_usage=True))

        self.assertEqual(audit["container_inspect_failures"], ["a" * 64])
        self.assertEqual(audit["image_usage"]["images"][0]["in_use_by"], ["avanza-mcp-gateway"])
        self.assertEqual(audit["compose_desired_state"]["status"], "timeout")
        self.assertEqual(audit["runtime_source_audit"]["status"], "unavailable")
        self.assertNotIn("internal detail", json.dumps(audit))

    def test_reports_desired_compose_hash_and_image_drift(self):
        desired = {
            "status": "succeeded",
            "projects": {
                "avanza-mcp-public": {
                    "services": {
                        "gateway": {
                            "image": "node:26.10.0-alpine",
                            "config_hash": "newhash",
                        }
                    }
                }
            },
            "errors": [],
        }

        with unittest.mock.patch.object(server, "_json", side_effect=self._json_side_effect):
            with unittest.mock.patch.object(
                server,
                "_runner_request",
                side_effect=[
                    desired,
                ],
            ):
                payload = json.loads(server.mcp_deployment_audit())

        self.assertEqual(payload["summary"]["compose_config_drift"], 1)
        drift = payload["compose_config_drift"][0]
        self.assertEqual(drift["project"], "avanza-mcp-public")
        self.assertEqual(drift["service"], "gateway")
        self.assertTrue(drift["image_mismatch"])
        self.assertTrue(drift["config_hash_mismatch"])
        self.assertEqual(drift["desired_image"], "node:26.10.0-alpine")
        self.assertEqual(drift["running_configured_image"], "node:26.9.0-alpine")

    def test_no_compose_drift_when_desired_state_matches_running_container(self):
        desired = {
            "status": "succeeded",
            "projects": {
                "avanza-mcp-public": {
                    "services": {
                        "gateway": {
                            "image": "node:26.9.0-alpine",
                            "config_hash": "oldhash",
                        }
                    }
                }
            },
            "errors": [],
        }

        with unittest.mock.patch.object(server, "_json", side_effect=self._json_side_effect):
            with unittest.mock.patch.object(
                server,
                "_runner_request",
                side_effect=[
                    desired,
                ],
            ):
                payload = json.loads(server.mcp_deployment_audit())

        self.assertEqual(payload["compose_config_drift"], [])
        self.assertEqual(payload["summary"]["compose_config_drift"], 0)


    def test_local_image_revision_is_recorded_but_never_inferred(self):
        image_sha = "sha256:" + ("2" * 64)
        revision = "3" * 40

        def docker_api(method, path, **kwargs):
            if path == "/containers/json":
                return [{
                    "Id": "a" * 64, "Names": ["/dockerlocal-mcp-http"],
                    "Image": "dockerlocal-mcp:local", "State": "running",
                    "Status": "Up", "Labels": {
                        "com.docker.compose.project": "dockerlocal-public",
                        "com.docker.compose.service": "mcp",
                    },
                }]
            if path == "/images/json":
                return []
            if path.startswith("/containers/") and path.endswith("/json"):
                return {"Image": image_sha, "Config": {
                    "Image": "dockerlocal-mcp:local", "Labels": {}
                }}
            if path.startswith("/images/") and path.endswith("/json"):
                return {"Id": image_sha, "Config": {"Labels": {
                    "org.opencontainers.image.revision": revision,
                    "org.opencontainers.image.source": "https://github.com/LurigeLars/Docker-MCP",
                    "secret": "NEVER_EXPOSE_ME",
                }}}
            if path == "/dockerlocal/runtime-source-drift":
                return {"status": "ok", "checked_files": 0, "drift": [], "errors": []}
            raise AssertionError(path)

        desired = {"status": "succeeded", "projects": {}, "errors": []}
        with unittest.mock.patch.object(server, "_json", side_effect=docker_api):
            with unittest.mock.patch.object(server, "_runner_request", side_effect=[desired]):
                payload = json.loads(server.mcp_deployment_audit())
        self.assertEqual(payload["image_provenance"][0]["revision"], revision)
        self.assertEqual(payload["image_provenance"][0]["status"], "recorded")
        self.assertEqual(payload["summary"]["local_images_without_recorded_revision"], 0)
        self.assertNotIn("NEVER_EXPOSE_ME", json.dumps(payload))

        def missing_metadata(method, path, **kwargs):
            if path != "/images/json" and path.startswith("/images/") and path.endswith("/json"):
                return {"Id": image_sha, "Config": {"Labels": {}}}
            return docker_api(method, path, **kwargs)
        with unittest.mock.patch.object(server, "_json", side_effect=missing_metadata):
            with unittest.mock.patch.object(server, "_runner_request", side_effect=[desired]):
                payload = json.loads(server.mcp_deployment_audit())
        self.assertEqual(payload["image_provenance"][0]["status"], "unknown")
        self.assertIsNone(payload["image_provenance"][0]["revision"])
        self.assertEqual(payload["summary"]["local_images_without_recorded_revision"], 1)

    def test_indexed_image_provenance_uses_exact_manifest_even_when_tag_moves(self):
        config, manifest, old_index, new_index, other_manifest = [
            "sha256:" + digit * 64 for digit in "12345"
        ]
        revision = "a" * 40
        row = {"Id": "c" * 64, "Names": ["/mcp"], "Image": "dockerlocal-mcp:local",
               "ImageID": config, "State": "running"}
        inspect = {
            "Image": config,
            "ImageManifestDescriptor": {"digest": manifest, "platform": {"os": "linux", "architecture": "amd64"}},
            "Config": {"Labels": {"org.opencontainers.image.revision": "b" * 40}},
        }
        images = [
            {"Id": old_index, "RepoTags": ["dockerlocal-mcp:previous"], "Manifests": [{"ID": manifest}]},
            {"Id": new_index, "RepoTags": ["dockerlocal-mcp:local"], "Manifests": [{"ID": other_manifest}]},
        ]

        def audit(selected_manifest, inventory):
            def docker_api(method, path, *, query=None):
                if path == "/dockerlocal/runtime-source-drift":
                    return {"status": "ok"}
                if path in {f"/images/{server._quote(digest)}/json" for digest in (manifest, config)}:
                    raise RuntimeError("404")
                self.assertEqual(path, f"/images/{server._quote(old_index)}/json")
                self.assertEqual(json.loads(query["platform"]), {"os": "linux", "architecture": "amd64"})
                return {
                    "Id": selected_manifest, "Descriptor": {"digest": selected_manifest},
                    "Config": {"Labels": {"org.opencontainers.image.revision": revision,
                                          "org.opencontainers.image.source": "https://github.com/example/repo"}},
                }

            with (unittest.mock.patch.object(server, "_json", side_effect=docker_api),
                  unittest.mock.patch.object(server, "_runner_request", return_value={"status": "succeeded"})):
                return server._deployment_audit([row], inventory, {row["Id"]: inspect})

        result = audit(manifest, images)
        self.assertEqual(result["summary"]["local_image_drift"], 1)
        self.assertEqual(result["image_provenance"][0]["revision"], revision)
        for result in (audit(other_manifest, images), audit(manifest, images[1:])):
            self.assertEqual(result["image_provenance"][0]["status"], "unavailable")
            self.assertIsNone(result["image_provenance"][0]["revision"])
        inspect["Image"] = old_index
        self.assertEqual(audit(manifest, images[1:])["image_provenance"][0]["revision"], revision)

    def test_dockerlocal_build_uses_reviewed_source_head(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        dockerfile = (root / "rust" / "Dockerfile").read_text()
        refresh = (root / "refresh-public-runtime.ps1").read_text()
        self.assertIn('ARG SOURCE_REVISION=unknown', dockerfile)
        self.assertIn('org.opencontainers.image.revision=', dockerfile)
        self.assertIn('docker.exe build --build-arg "SOURCE_REVISION=$Head"', refresh)
        self.assertIn("source checkout has uncommitted changes", refresh.lower())

    def test_missing_compose_file_remains_visible_without_mtime_audit(self):
        desired = {
            "status": "succeeded",
            "projects": {},
            "errors": [{"project": "firecrawl", "file": "compose.local.yaml",
                        "error": "compose_file_missing"}],
        }
        with unittest.mock.patch.object(server, "_json", side_effect=self._json_side_effect):
            with unittest.mock.patch.object(server, "_runner_request", return_value=desired) as request:
                payload = json.loads(server.mcp_deployment_audit())
        request.assert_called_once_with({"action": "compose_desired_state"})
        self.assertEqual(payload["compose_desired_state"]["errors"], desired["errors"])
        self.assertNotIn("compose_file_unverified", payload)
        self.assertNotIn("compose_file_drift", payload)
        self.assertEqual(payload["summary"]["compose_config_drift"], 0)

    def test_runner_keeps_desired_state_checks_without_timestamp_logic(self):
        from pathlib import Path
        source = (Path(__file__).resolve().parents[1] / "maintenance-runner.ps1").read_text()
        self.assertIn('function Get-ComposeDesiredState {', source)
        self.assertIn('"compose_file_missing"', source)
        self.assertIn('[IO.Path]::GetExtension([string]$_).ToLowerInvariant() -notin @(".yaml", ".yml")', source)
        self.assertNotIn("function Get-ComposeFileState {", source)
        self.assertNotIn('"compose_file_state"', source)

if __name__ == "__main__":
    unittest.main()

class RustTransitionAuditTests(unittest.TestCase):
    def test_only_successful_desired_firecrawl_init_jobs_are_exempt_from_health_findings(self):
        for service, is_init in (
            ("rust-init", True),
            ("camofox-research-secrets-init", True),
            ("public-proxy-metrics-init", True),
            ("unrelated-init", False),
        ):
            for project, services, state, exit_code, oom, reported in (
                ("firecrawl", {service: {}}, "exited", 0, False, not is_init),
                ("firecrawl", {service: {}}, "exited", 1, False, True),
                ("firecrawl", {service: {}}, "exited", None, False, True),
                ("firecrawl", {service: {}}, "exited", False, False, True),
                ("firecrawl", {service: {}}, "exited", 0, True, True),
                ("firecrawl", {service: {}}, "dead", 0, False, True),
                ("firecrawl", {"api": {}}, "exited", 0, False, True),
                ("firecrawl", {}, "exited", 0, False, not is_init),
                ("firecrawl", {}, "exited", 1, False, True),
                ("firecrawl", None, "exited", 0, False, True),
                ("other", {service: {}}, "exited", 0, False, True),
            ):
                with self.subTest(service=service, project=project, state=state,
                                  services=services, exit_code=exit_code, oom=oom):
                    row = {"Id": "a" * 64, "Names": [f"/{project}-{service}-1"], "State": state,
                           "Labels": {"com.docker.compose.project": project, "com.docker.compose.service": service}}
                    inspections = {row["Id"]: {"State": {"ExitCode": exit_code, "OOMKilled": oom}}}
                    desired = {"status": "succeeded", "projects": {project: {
                        "engine_mode": "rust", "services": services
                    }}}
                    with (unittest.mock.patch.object(server, "_runner_request", return_value=desired),
                          unittest.mock.patch.object(server, "_json", return_value={"status": "ok"})):
                        result = server._deployment_audit([row], [], inspections)
                    self.assertEqual(result["summary"]["stopped_or_unhealthy"], int(reported))
                    self.assertEqual(result["projects"][0]["non_running"], 1)

    def test_only_verified_rust_mode_suppresses_expected_stopped_services(self):
        rows = []
        inspections = {}
        for i, (service, state, exit_code) in enumerate([
            ("redis", "exited", 0), ("rabbitmq", "running", 0),
            ("nuq-postgres", "exited", 143), ("rust-init", "exited", 0),
            ("pdf-ocr", "exited", 1), ("mcp", "running", 0),
        ]):
            cid = str(i + 1) * 64
            labels = {"com.docker.compose.project": "firecrawl", "com.docker.compose.service": service}
            rows.append({"Id":cid, "Names":["/firecrawl-"+service+"-1"], "Labels":labels,
                         "State":state, "Status":state, "Image":"synthetic:local"})
            inspections[cid] = {"Config":{"Image":"synthetic:local","Labels":labels}, "State":{"ExitCode":exit_code}}
        for mode in ("rust", "legacy", "unverified"):
            desired = {"status":"succeeded","projects":{"firecrawl":{"engine_mode":mode,"services":{"mcp":{},"pdf-ocr":{},"rust-init":{}}}},"errors":[]}
            with unittest.mock.patch.object(server,"_runner_request",return_value=desired), unittest.mock.patch.object(server,"_json",return_value={"status":"ok","checked_files":0,"drift":[],"errors":[]}):
                result = server._deployment_audit(rows, [], inspections)
            stopped = {item["service"] for item in result["stopped_or_unhealthy"]}
            retained = {item["service"] for item in result["retained_legacy"]}
            if mode == "rust":
                self.assertEqual(retained, {"redis","nuq-postgres"})
                self.assertEqual(stopped, {"rabbitmq","pdf-ocr"})
            else:
                self.assertEqual(retained, set())
                self.assertEqual(stopped, {"redis","nuq-postgres","rust-init","pdf-ocr"})
