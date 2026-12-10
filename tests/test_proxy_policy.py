import base64
import json
import unittest.mock
import urllib.parse

import proxy


IMAGE_ID = "sha256:" + ("a" * 64)


class ProxyPolicyTests(unittest.TestCase):
    def test_platform_inspect_is_read_only_scoped_to_immutable_image_ids(self):
        def query(platform):
            return urllib.parse.urlencode({"platform": json.dumps(platform)})

        platform = {"os": "linux", "architecture": "arm64", "variant": "v8"}
        path = f"/images/{IMAGE_ID}/json"
        target = f"{path}?{query(platform)}"
        self.assertTrue(proxy.allowed("GET", target))
        self.assertTrue(proxy.allowed("GET", target.replace("sha256:", "sha256%3A")))
        self.assertFalse(proxy.allowed("POST", target))
        self.assertFalse(proxy.allowed("GET", target.replace(IMAGE_ID, "example:latest")))
        self.assertFalse(proxy.allowed("GET", target + "&all=1"))
        self.assertFalse(proxy.allowed("GET", target + "&" + query(platform)))
        for invalid in ("linux/arm64", {"os": "linux"}, {**platform, "architecture": ["arm64"]},
                        {**platform, "os": "../linux"}, {**platform, "os.features": ["feature"]}):
            self.assertFalse(proxy.allowed("GET", f"{path}?{query(invalid)}"))

    def test_scout_inspect_keeps_the_existing_proxy_boundary(self):
        namespaced = "/v1.54/images/example/package:1.0/json"
        immutable = f"/v1.54/images/{IMAGE_ID}/json"
        self.assertTrue(proxy.allowed("GET", namespaced.replace("example/", "example%2F")))
        self.assertTrue(proxy.allowed("GET", immutable))
        self.assertFalse(proxy.allowed("GET", namespaced))
        self.assertFalse(proxy.allowed("GET", immutable + "?unexpected=1"))
        self.assertFalse(proxy.allowed("POST", immutable))

    def test_scout_export_allows_one_immutable_image_id(self):
        self.assertTrue(
            proxy.allowed("GET", f"/v1.54/images/get?names={IMAGE_ID}")
        )

    def test_scout_export_rejects_broad_or_mutable_requests(self):
        self.assertFalse(proxy.allowed("GET", "/v1.54/images/get"))
        self.assertFalse(proxy.allowed("GET", "/v1.54/images/get?names=node:26-alpine"))
        self.assertFalse(
            proxy.allowed(
                "GET",
                f"/v1.54/images/get?names={IMAGE_ID}&names={IMAGE_ID}",
            )
        )
        self.assertFalse(
            proxy.allowed("GET", f"/v1.54/images/get?names={IMAGE_ID}&extra=1")
        )
        self.assertFalse(
            proxy.allowed("POST", f"/v1.54/images/get?names={IMAGE_ID}")
        )

    def test_existing_single_image_export_route_still_works(self):
        self.assertTrue(
            proxy.allowed("GET", f"/v1.54/images/{IMAGE_ID}/get")
        )


    def test_exact_public_read_shapes(self):
        self.assertTrue(proxy.allowed("GET", "/v1.54/containers/json?all=1"))
        self.assertTrue(proxy.allowed("GET", "/v1.54/containers/json?all=0"))
        self.assertTrue(
            proxy.allowed(
                "GET",
                "/v1.54/containers/example/logs?stdout=1&stderr=1&timestamps=1&tail=200",
            )
        )
        self.assertTrue(
            proxy.allowed("GET", "/v1.54/containers/example/stats?stream=false")
        )
        self.assertTrue(proxy.allowed("GET", "/v1.54/images/json?all=0"))
        self.assertTrue(proxy.allowed("GET", "/v1.54/images/json?all=0&manifests=1"))
        self.assertFalse(proxy.allowed("GET", "/v1.54/images/json?all=0&manifests=0"))
        self.assertFalse(proxy.allowed("GET", "/v1.54/images/json?all=0&manifests=1&all=1"))
        self.assertTrue(proxy.allowed("GET", "/v1.54/containers/example/json"))
        self.assertTrue(proxy.allowed("GET", "/v1.54/images/example/json"))

    def test_streaming_and_unbounded_queries_are_rejected(self):
        self.assertFalse(proxy.allowed("GET", "/v1.54/containers/json"))
        self.assertFalse(
            proxy.allowed(
                "GET",
                "/v1.54/containers/example/logs?stdout=1&stderr=1&timestamps=1&tail=all",
            )
        )
        self.assertFalse(
            proxy.allowed(
                "GET",
                "/v1.54/containers/example/logs?stdout=1&stderr=1&timestamps=1&tail=200&follow=1",
            )
        )
        self.assertFalse(
            proxy.allowed("GET", "/v1.54/containers/example/stats?stream=true")
        )
        self.assertFalse(proxy.allowed("GET", "/v1.54/containers/example/stats"))
        self.assertFalse(proxy.allowed("GET", "/v1.54/images/json?all=1"))

    def test_restart_is_limited_to_timeout_only(self):
        self.assertTrue(
            proxy.allowed("POST", "/v1.54/containers/example/restart?t=10")
        )
        self.assertTrue(
            proxy.allowed("POST", "/v1.54/containers/example/restart?t=0")
        )
        self.assertFalse(
            proxy.allowed("POST", "/v1.54/containers/example/restart")
        )
        self.assertFalse(
            proxy.allowed("POST", "/v1.54/containers/example/restart?t=61")
        )
        self.assertFalse(
            proxy.allowed(
                "POST",
                "/v1.54/containers/example/restart?t=0&signal=SIGKILL",
            )
        )

    def test_image_pull_rejects_import_and_extra_parameters(self):
        self.assertTrue(
            proxy.allowed("POST", "/v1.54/images/create?fromImage=node:26-alpine")
        )
        self.assertFalse(
            proxy.allowed(
                "POST",
                "/v1.54/images/create?fromSrc=http://169.254.169.254/latest/meta-data/&repo=x",
            )
        )
        self.assertFalse(
            proxy.allowed("POST", "/v1.54/images/create?fromSrc=-&repo=x")
        )
        self.assertFalse(
            proxy.allowed(
                "POST",
                "/v1.54/images/create?fromImage=node:26-alpine&platform=linux/amd64",
            )
        )

    def test_prune_is_dangling_only(self):
        dangling = "%7B%22dangling%22%3A%5B%22true%22%5D%7D"
        not_dangling = "%7B%22dangling%22%3A%5B%22false%22%5D%7D"
        self.assertTrue(
            proxy.allowed("POST", f"/v1.54/images/prune?filters={dangling}")
        )
        self.assertFalse(proxy.allowed("POST", "/v1.54/images/prune"))
        self.assertFalse(
            proxy.allowed("POST", f"/v1.54/images/prune?filters={not_dangling}")
        )
        self.assertFalse(
            proxy.allowed(
                "POST",
                f"/v1.54/images/prune?filters={dangling}&extra=1",
            )
        )

    def test_dangerous_engine_operations_are_denied(self):
        denied = [
            ("POST", "/v1.54/containers/create"),
            ("POST", "/v1.54/containers/example/start"),
            ("POST", "/v1.54/containers/example/stop"),
            ("POST", "/v1.54/containers/example/kill"),
            ("POST", "/v1.54/containers/example/exec"),
            ("POST", "/v1.54/exec/example/start"),
            ("DELETE", "/v1.54/containers/example?force=1"),
            ("POST", "/v1.54/volumes/create"),
            ("DELETE", "/v1.54/volumes/example"),
            ("POST", "/v1.54/networks/create"),
            ("DELETE", "/v1.54/networks/example"),
            ("POST", "/v1.54/build"),
            ("POST", "/v1.54/commit"),
            ("POST", "/v1.54/images/load"),
            ("DELETE", "/v1.54/images/example"),
        ]
        for method, target in denied:
            with self.subTest(method=method, target=target):
                self.assertFalse(proxy.allowed(method, target))

    def test_only_immutable_image_exports_are_allowed(self):
        self.assertTrue(
            proxy.allowed("GET", f"/v1.54/images/{IMAGE_ID}/get")
        )
        self.assertFalse(
            proxy.allowed("GET", "/v1.54/images/node:26.10.0-alpine/get")
        )
        self.assertFalse(
            proxy.allowed("GET", f"/v1.54/images/{IMAGE_ID}/get?extra=1")
        )

    def test_absolute_form_and_queries_on_no_query_routes_are_rejected(self):
        self.assertFalse(proxy.allowed("GET", "http://docker/version"))
        self.assertFalse(proxy.allowed("GET", "/version?x=1"))
        self.assertFalse(proxy.allowed("GET", "/info#fragment"))

    def test_encoded_container_path_smuggling_is_rejected(self):
        self.assertFalse(
            proxy.allowed(
                "GET",
                "/v1.54/containers/example%2F..%2Fother/json",
            )
        )
        self.assertFalse(
            proxy.allowed(
                "POST",
                "/v1.54/containers/example%2F..%2Fother/restart?t=10",
            )
        )
        self.assertFalse(
            proxy.allowed(
                "GET",
                "/v1.54/containers/example%2F..%2Fother/stats?stream=false",
            )
        )

    def test_image_refs_allow_registry_paths_but_reject_traversal_segments(self):
        self.assertTrue(
            proxy.allowed(
                "GET",
                "/v1.54/images/ghcr.io%2Fowner%2Fimage:tag/json",
            )
        )
        self.assertFalse(
            proxy.allowed(
                "GET",
                "/v1.54/images/ghcr.io%2Fowner%2F..%2Fimage:tag/json",
            )
        )
        self.assertFalse(
            proxy.allowed(
                "GET",
                "/v1.54/distribution/ghcr.io%2Fowner%2F..%2Fimage:tag/json",
            )
        )

    def test_custom_routes_have_exact_request_shapes(self):
        self.assertTrue(
            proxy.allowed_custom("GET", "/dockerlocal/runtime-source-drift")
        )
        self.assertFalse(
            proxy.allowed_custom(
                "GET", "/dockerlocal/runtime-source-drift?extra=1"
            )
        )
        self.assertTrue(
            proxy.allowed_custom(
                "POST",
                "/dockerlocal/cleanup-stale-mcp-probes?min_age_seconds=900",
            )
        )
        self.assertFalse(
            proxy.allowed_custom(
                "POST",
                "/dockerlocal/cleanup-stale-mcp-probes?min_age_seconds=299",
            )
        )
        self.assertFalse(
            proxy.allowed_custom(
                "POST",
                "/dockerlocal/cleanup-stale-mcp-probes?min_age_seconds=900&extra=1",
            )
        )
        cleanup_refs = "%5B%22busybox%3A1.37.0-musl%22%5D"
        self.assertTrue(
            proxy.allowed_custom(
                "POST",
                f"/dockerlocal/cleanup-superseded-images?refs={cleanup_refs}",
            )
        )
        self.assertFalse(
            proxy.allowed_custom(
                "POST", "/dockerlocal/cleanup-superseded-images"
            )
        )
        self.assertTrue(
            proxy.allowed_custom(
                "POST",
                "/dockerlocal/cleanup-superseded-images?refs=%5B%22busybox%3Alatest%22%5D",
            )
        )
        self.assertFalse(
            proxy.allowed_custom(
                "POST",
                f"/dockerlocal/cleanup-superseded-images?refs={cleanup_refs}&extra=1",
            )
        )


class SelectiveImageCleanupTests(unittest.TestCase):
    def test_cleanup_deletes_only_explicitly_requested_unused_image(self):
        busybox_id = "sha256:" + ("b" * 64)
        node_id = "sha256:" + ("c" * 64)
        images = [
            {
                "Id": busybox_id,
                "RepoTags": ["busybox:1.37.0-musl"],
                "RepoDigests": [],
                "Size": 1024,
            },
            {
                "Id": node_id,
                "RepoTags": ["node:22.23.3-slim"],
                "RepoDigests": [],
                "Size": 2048,
            },
        ]

        with unittest.mock.patch.object(
            proxy, "engine_json", side_effect=[[], images]
        ):
            with unittest.mock.patch.object(
                proxy,
                "engine_request",
                return_value=(200, {}, b""),
            ) as delete:
                result = proxy.cleanup_superseded_images(
                    ["busybox:1.37.0-musl"]
                )

        self.assertEqual(result["removed_count"], 1)
        self.assertEqual(result["removed"][0]["ref"], "busybox:1.37.0-musl")
        self.assertNotIn("node:22.23.3-slim", str(result))
        delete.assert_called_once()
        self.assertIn("busybox%3A1.37.0-musl", delete.call_args.args[1])


    def test_cleanup_removes_each_explicit_alias_for_same_unused_image(self):
        image_id = "sha256:" + ("d" * 64)
        digest_ref = "cloudflare/cloudflared@sha256:" + ("d" * 64)
        refs = [
            "cloudflare/cloudflared:2026.9.3",
            "cloudflare/cloudflared:latest",
            digest_ref,
        ]
        images = [
            {
                "Id": image_id,
                "RepoTags": refs[:2],
                "RepoDigests": [digest_ref],
                "Size": 4096,
            }
        ]

        with unittest.mock.patch.object(
            proxy, "engine_json", side_effect=[[], images]
        ):
            with unittest.mock.patch.object(
                proxy,
                "engine_request",
                return_value=(200, {}, b""),
            ) as delete:
                result = proxy.cleanup_superseded_images(refs)

        self.assertEqual(result["removed_count"], 3)
        self.assertEqual([item["ref"] for item in result["removed"]], refs)
        self.assertEqual(delete.call_count, 3)
        called_targets = [call.args[1] for call in delete.call_args_list]
        self.assertTrue(any("2026.9.3" in target for target in called_targets))
        self.assertTrue(any("latest" in target for target in called_targets))
        self.assertTrue(any("%40sha256%3A" in target for target in called_targets))

    def test_cleanup_refuses_image_used_by_any_container(self):
        busybox_id = "sha256:" + ("b" * 64)
        rows = [
            {
                "Id": "",
                "ImageID": busybox_id,
                "Names": ["/secret-holder"],
            }
        ]
        images = [
            {
                "Id": busybox_id,
                "RepoTags": ["busybox:1.37.0-musl"],
                "RepoDigests": [],
                "Size": 1024,
            }
        ]

        with unittest.mock.patch.object(
            proxy, "engine_json", side_effect=[rows, images]
        ):
            with unittest.mock.patch.object(proxy, "engine_request") as delete:
                result = proxy.cleanup_superseded_images(
                    ["busybox:1.37.0-musl"]
                )

        self.assertEqual(result["removed_count"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "in_use")
        self.assertEqual(result["skipped"][0]["in_use_by"], ["secret-holder"])
        delete.assert_not_called()

    def test_cleanup_protects_manifest_used_images_and_unknown_usage(self):
        manifest = "sha256:" + "1" * 64
        rows = [{"Id": "", "Names": ["/guard"], "ImageID": "sha256:" + "2" * 64,
                 "ImageManifestDescriptor": {"digest": manifest}}]
        images = [
            {"Id": "sha256:" + "3" * 64, "RepoTags": ["guard:local"],
             "Manifests": [{"ID": manifest, "Kind": "image", "Available": True}]},
            {"Id": "sha256:" + "4" * 64, "RepoTags": ["guard:unknown"]},
            {"Id": "sha256:" + "5" * 64, "RepoTags": ["guard:rollback-123"],
             "Manifests": [{"ID": "sha256:" + "6" * 64}]},
        ]
        with unittest.mock.patch.object(proxy, "engine_json", side_effect=[rows, images]):
            with unittest.mock.patch.object(proxy, "engine_request") as delete:
                result = proxy.cleanup_superseded_images(["guard:local", "guard:unknown", "guard:rollback-123"])
        self.assertEqual(result["removed_count"], 0)
        self.assertEqual([x["reason"] for x in result["skipped"]],
                         ["in_use", "image_usage_unknown", "protected_name"])
        delete.assert_not_called()

    def test_cleanup_reports_unrequested_or_missing_refs_without_broadening_scope(self):
        images = [
            {
                "Id": "sha256:" + ("c" * 64),
                "RepoTags": ["node:22.23.3-slim"],
                "RepoDigests": [],
                "Size": 2048,
            }
        ]

        with unittest.mock.patch.object(
            proxy, "engine_json", side_effect=[[], images]
        ):
            with unittest.mock.patch.object(proxy, "engine_request") as delete:
                result = proxy.cleanup_superseded_images(
                    ["busybox:1.37.0-musl"]
                )

        self.assertEqual(result["removed_count"], 0)
        self.assertEqual(result["skipped"], [{"ref": "busybox:1.37.0-musl", "reason": "not_found"}])
        delete.assert_not_called()


class RuntimeSourceDriftTests(unittest.TestCase):
    def test_detects_newer_read_only_bind_mounted_command_source(self):
        rows = [
            {
                "Id": "a" * 64,
                "State": "running",
                "Names": ["/gdrive-gateway"],
                "Labels": {
                    "com.docker.compose.project": "gdrive-public",
                    "com.docker.compose.service": "gateway",
                },
            }
        ]
        inspect = {
            "Name": "/gdrive-gateway",
            "State": {"StartedAt": "2026-09-27T20:00:00Z"},
            "Path": "docker-entrypoint.sh",
            "Args": ["sh", "-c", "exec node /app/gateway.mjs"],
            "Config": {
                "Cmd": ["sh", "-c", "exec node /app/gateway.mjs"],
                "Labels": rows[0]["Labels"],
            },
            "Mounts": [
                {
                    "Type": "bind",
                    "Destination": "/app",
                    "RW": False,
                }
            ],
        }
        stat = base64.b64encode(
            json.dumps(
                {
                    "name": "gateway.mjs",
                    "size": 123,
                    "mode": 0,
                    "mtime": "2026-09-27T20:05:00Z",
                    "linkTarget": "",
                }
            ).encode()
        ).decode()

        with unittest.mock.patch.object(proxy, "engine_json", side_effect=[rows, inspect]):
            with unittest.mock.patch.object(
                proxy,
                "engine_request",
                return_value=(200, {"x-docker-container-path-stat": stat}, b""),
            ):
                result = proxy.runtime_source_drift()

        self.assertEqual(result["checked_files"], 1)
        self.assertEqual(len(result["drift"]), 1)
        self.assertEqual(result["drift"][0]["name"], "gdrive-gateway")
        self.assertEqual(result["drift"][0]["container_path"], "/app/gateway.mjs")

    def test_ignores_source_older_than_process_and_writable_mounts(self):
        inspect = {
            "Name": "/gateway",
            "State": {"StartedAt": "2026-09-27T20:05:00Z"},
            "Args": ["node", "/app/gateway.mjs", "/work/helper.py"],
            "Config": {"Cmd": ["node", "/app/gateway.mjs", "/work/helper.py"]},
            "Mounts": [
                {"Type": "bind", "Destination": "/app", "RW": False},
                {"Type": "bind", "Destination": "/work", "RW": True},
            ],
        }
        self.assertEqual(proxy.command_source_paths(inspect), ["/app/gateway.mjs"])

        rows = [{"Id": "b" * 64, "State": "running", "Names": ["/gateway"]}]
        stat = base64.b64encode(
            json.dumps({"mtime": "2026-09-27T20:04:00Z"}).encode()
        ).decode()
        with unittest.mock.patch.object(proxy, "engine_json", side_effect=[rows, inspect]):
            with unittest.mock.patch.object(
                proxy,
                "engine_request",
                return_value=(200, {"x-docker-container-path-stat": stat}, b""),
            ):
                result = proxy.runtime_source_drift()

        self.assertEqual(result["checked_files"], 1)
        self.assertEqual(result["drift"], [])


if __name__ == "__main__":
    unittest.main()
