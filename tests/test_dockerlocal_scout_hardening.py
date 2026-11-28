from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SERVER = (ROOT / "server.py").read_text(encoding="utf-8")
COMPOSE = (ROOT / "compose.public.yaml").read_text(encoding="utf-8")
CATALOG = (ROOT / "dockerlocal.yaml").read_text(encoding="utf-8")
RUNTIME = (ROOT / "dockerlocal-scout-runtime.ps1").read_text(encoding="utf-8")


class DockerLocalScoutHardeningTests(unittest.TestCase):
    def test_long_lived_service_uses_file_pointers_not_credentials(self) -> None:
        self.assertIn("DOCKER_SCOUT_HUB_USER_FILE:", COMPOSE)
        self.assertIn("DOCKER_SCOUT_HUB_PASSWORD_FILE:", COMPOSE)
        self.assertNotIn("DOCKER_SCOUT_HUB_USER:", COMPOSE)
        self.assertNotIn("DOCKER_SCOUT_HUB_PASSWORD:", COMPOSE)

    def test_scout_secrets_live_in_dedicated_tmpfs(self) -> None:
        self.assertIn("/run/dockerlocal-secrets:rw,nosuid,nodev,noexec", COMPOSE)
        self.assertIn("/run/dockerlocal-secrets/scout_hub_user", COMPOSE)
        self.assertIn("/run/dockerlocal-secrets/scout_hub_password", COMPOSE)

    def test_server_strips_parent_credentials_and_loads_runtime_files(self) -> None:
        self.assertIn('env.pop("DOCKER_SCOUT_HUB_USER", None)', SERVER)
        self.assertIn('env.pop("DOCKER_SCOUT_HUB_PASSWORD", None)', SERVER)
        self.assertIn('env["DOCKER_SCOUT_HUB_USER"] = scout_user', SERVER)
        self.assertIn('env["DOCKER_SCOUT_HUB_PASSWORD"] = scout_password', SERVER)

    def test_scout_subprocesses_are_serialized_around_shared_cache(self) -> None:
        self.assertIn("import threading", SERVER)
        self.assertIn("_SCOUT_LOCK = threading.Lock()", SERVER)
        self.assertIn("with _SCOUT_LOCK:", SERVER)

    def test_public_scout_has_image_size_limit_and_ephemeral_cache(self) -> None:
        self.assertIn('DOCKER_SCOUT_MAX_IMAGE_BYTES: "1073741824"', COMPOSE)
        self.assertIn('DOCKER_SCOUT_EPHEMERAL_CACHE: "1"', COMPOSE)
        self.assertIn("def _assert_scout_image_size", SERVER)
        self.assertIn("SCOUT_MAX_IMAGE_BYTES", SERVER)
        self.assertIn("tempfile.TemporaryDirectory", SERVER)
        self.assertIn("_assert_scout_image_size(image)", SERVER)

    def test_catalog_no_longer_requests_scout_env_credentials(self) -> None:
        self.assertNotIn("DOCKER_SCOUT_HUB_USER", CATALOG)
        self.assertNotIn("DOCKER_SCOUT_HUB_PASSWORD", CATALOG)

    def test_host_runtime_uses_dpapi_and_supervisor_rehydration(self) -> None:
        self.assertIn("scout_hub_user.dpapi", RUNTIME)
        self.assertIn("scout_hub_password.dpapi", RUNTIME)
        self.assertIn("ConvertFrom-SecureString", RUNTIME)
        self.assertIn('name = "dockerlocal-scout-secrets"', RUNTIME)
        self.assertIn('arguments = @("Up")', RUNTIME)
        self.assertIn("required_files", RUNTIME)

    def test_shellless_rust_image_uses_the_bounded_secret_subcommands(self) -> None:
        self.assertIn("Test-ShelllessServer", RUNTIME)
        self.assertIn('"/dockerlocal-rs", "--write-secret", $Path', RUNTIME)
        self.assertIn("/dockerlocal-rs --secret-present $Path", RUNTIME)
        # Python images keep the original shell path.
        self.assertIn("umask 077; cat > '$Path'", RUNTIME)

    def test_existing_mcp_edge_recovery_is_normalized_to_positional_action(self) -> None:
        self.assertIn('[string]$existingRuntime.name -eq "mcp-edge"', RUNTIME)
        self.assertIn('$existingRuntime.recovery.arguments = @("Up")', RUNTIME)

    def test_pinned_install_syncs_and_recreates_public_gateway(self) -> None:
        self.assertIn('"public/gateway/gateway.mjs"', RUNTIME)
        self.assertIn("New-Item -ItemType Directory -Force -Path $parent", RUNTIME)
        self.assertIn("up -d --force-recreate mcp gateway", RUNTIME)

    def test_pinned_install_syncs_and_rebuilds_socket_proxy(self) -> None:
        self.assertIn('"proxy.py"', RUNTIME)
        self.assertIn('"Dockerfile.proxy"', RUNTIME)
        self.assertIn('"compose.proxy.yaml"', RUNTIME)
        self.assertIn('$ProxyComposePath = Join-Path $ContainerizedRoot "compose.proxy.yaml"', RUNTIME)
        self.assertIn(
            "compose -f $ProxyComposePath up -d --build --force-recreate socket-proxy",
            RUNTIME,
        )

    def test_socket_proxy_is_rebuilt_before_public_mcp_recreation(self) -> None:
        proxy_rebuild = RUNTIME.index(
            "compose -f $ProxyComposePath up -d --build --force-recreate socket-proxy"
        )
        public_recreate = RUNTIME.index(
            "compose -f $ComposePath up -d --force-recreate mcp gateway"
        )
        self.assertLess(proxy_rebuild, public_recreate)

    def test_migration_recreates_container_before_runtime_hydration(self) -> None:
        recreate = RUNTIME.index("--force-recreate")
        hydrate = RUNTIME.index("Invoke-RuntimeHydration", recreate)
        self.assertLess(recreate, hydrate)


if __name__ == "__main__":
    unittest.main()
