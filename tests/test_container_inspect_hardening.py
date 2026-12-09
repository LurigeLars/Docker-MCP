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


class ContainerInspectSecurityTests(unittest.TestCase):
    def test_exposes_configured_user_without_environment_or_command(self):
        raw = {
            "Id": "a" * 64,
            "Name": "/example",
            "Image": "sha256:" + ("b" * 64),
            "Created": "2026-09-28T00:00:00Z",
            "Platform": "linux",
            "RestartCount": 0,
            "State": {"Status": "running", "Running": True, "ExitCode": 0},
            "Config": {
                "Image": "node:26.10.0-alpine",
                "User": "node",
                "Env": ["SECRET=must-not-leak"],
                "Cmd": ["node", "/app/server.js"],
            },
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
            "NetworkSettings": {"Networks": {}, "Ports": {}},
            "Mounts": [],
        }
        with unittest.mock.patch.object(server, "_json", return_value=raw):
            result = server.container_inspect("example")

        self.assertEqual(result["configured_user"], "node")
        self.assertNotIn("Env", result)
        self.assertNotIn("Cmd", result)

    def test_oom_state_preserves_boolean_and_unknown(self):
        for state, expected in (({"OOMKilled": True}, True), ({"OOMKilled": False}, False),
                                ({}, None), ({"OOMKilled": "invalid"}, None)):
            with unittest.mock.patch.object(server, "_json", return_value={"State": state}):
                self.assertIs(server.container_inspect("example")["state"]["oom_killed"], expected)

    def test_empty_configured_user_is_preserved_for_entrypoint_managed_images(self):
        raw = {
            "Id": "a" * 64,
            "Name": "/example",
            "Image": "sha256:" + ("b" * 64),
            "Config": {"Image": "redis:8.10.2-alpine", "User": ""},
            "State": {},
            "HostConfig": {},
            "NetworkSettings": {},
            "Mounts": [],
        }
        with unittest.mock.patch.object(server, "_json", return_value=raw):
            result = server.container_inspect("example")

        self.assertEqual(result["configured_user"], "")

    def test_recorded_image_identity_is_validated_without_exposing_other_labels(self):
        digest = "sha256:" + ("c" * 64)
        revision = "d" * 40
        raw = {
            "Image": "sha256:" + ("b" * 64),
            "ImageManifestDescriptor": {
                "digest": digest,
                "annotations": {"hidden": "secret-annotation"},
            },
            "Config": {
                "Image": "example:latest",
                "Labels": {
                    "org.opencontainers.image.revision": revision,
                    "unrelated": "secret-label",
                },
            },
        }
        with unittest.mock.patch.object(server, "_json", return_value=raw):
            result = server.container_inspect("example")
        self.assertEqual(result["image_manifest_digest"], digest)
        self.assertEqual(result["recorded_image_revision"], revision)
        self.assertNotIn("secret-", str(result))

        raw["ImageManifestDescriptor"]["digest"] = "invalid-secret"
        raw["Config"]["Labels"]["org.opencontainers.image.revision"] = "invalid-secret"
        with unittest.mock.patch.object(server, "_json", return_value=raw):
            result = server.container_inspect("example")
        self.assertIsNone(result["image_manifest_digest"])
        self.assertIsNone(result["recorded_image_revision"])
        self.assertNotIn("invalid-secret", str(result))

        with unittest.mock.patch.object(server, "_json", return_value={"Config": {}}):
            result = server.container_inspect("example")
        self.assertIsNone(result["image_manifest_digest"])
        self.assertIsNone(result["recorded_image_revision"])


if __name__ == "__main__":
    unittest.main()
