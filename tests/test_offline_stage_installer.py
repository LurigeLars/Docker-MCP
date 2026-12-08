"""Deny-by-default static guard for the reviewed *staging-only* Windows script.

This is NOT a Docker/Windows integration test and must not be treated as one.
"""
from pathlib import Path
import re
import unittest

SCRIPT = (Path(__file__).resolve().parents[1] /
          "scripts" / "windows" / "stage-secure-test-runner.ps1")


class OfflineStageInstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SCRIPT.read_text(encoding="utf-8")
        cls.code = "\n".join(
            line for line in cls.source.splitlines() if not line.lstrip().startswith("#")
        )

    def test_no_activation_or_public_gateway_modification(self):
        self.assertIn("enabled = $false", self.code)
        self.assertIn("Worker: NOT installed", self.code)
        self.assertIn("Local MCP: NOT registered", self.code)
        for blocked in (
            "Register-ScheduledTask", "New-Service", "Start-Service",
            "Start-ScheduledTask", "Invoke-Expression", "Invoke-Command",
            "docker run", "docker exec", "mcp.run", "compose_redeploy",
            "ALLOWED_TOOLS =", "Cloudflare Access",
        ):
            self.assertNotIn(blocked, self.code)

    def test_no_callers_can_override_execution_profile(self):
        self.assertIn("ExpectedRepoHead", self.code)
        self.assertIn("repoRoot -ne 'C:\\ClaudeCode\\Docker-MCP'", self.code)
        self.assertIn("$tradeRepo = 'C:\\ClaudeCode\\trade-spine'", self.code)
        self.assertIn("$imageTag = 'dockerlocal-regression-sandbox:staged'", self.code)
        self.assertIn("image_id = $imageId", self.code)
        self.assertIn("allowed_ref = 'refs/remotes/origin/disable/official-tradingview-20261020'", self.code)
        self.assertIn("$private = Join-Path $env:LOCALAPPDATA", self.code)

    def test_scout_and_isolation_are_mandatory(self):
        for required in (
            "seccomp", "scout cves --only-severity high,critical --exit-code",
            "Pinned, reviewed Alpine Dockerfile base has changed",
            "SetAccessRuleProtection($true, $false)", "Set-Acl -LiteralPath",
            "if ($LASTEXITCODE -ne 0)", "dockerExe build --pull",
        ):
            self.assertIn(required, self.code)

    def test_windows_staging_requires_the_runner_dockerfiles_exact_base_pin(self):
        dockerfile = SCRIPT.parents[2] / "local-test-runner" / "Dockerfile"
        base = next(line for line in dockerfile.read_text(encoding="utf-8").splitlines()
                    if line.startswith("FROM "))
        pin_guard = re.search(r"\$dockerfile -cnotmatch '([^']+)'", self.code)
        self.assertIsNotNone(pin_guard)
        pattern = pin_guard.group(1)
        self.assertRegex(base, pattern)
        self.assertNotRegex(base.split("@", 1)[0], pattern)
        self.assertNotRegex(base[:-1] + ("0" if base[-1] != "0" else "1"), pattern)

    def test_docker_binary_is_resolved_and_verified_before_execution(self):
        # The Docker install root is not necessarily in ProgramFiles.
        # Accept discovery only after Authenticode verification, then pin
        # the verified absolute file path into the private config.
        required = (
            "Get-Command docker.exe -CommandType Application",
            "$dockerExe = $dockerCommand.Source",
            "Get-AuthenticodeSignature -FilePath $dockerExe",
            "$dockerSignature.Status -ne 'Valid'",
            "$dockerSignature.SignerCertificate.Subject -notmatch '(?i)Docker'",
            "throw 'Docker CLI signature or publisher is unverified.",
            "docker_executable = $dockerExe",
        )
        for expression in required:
            self.assertIn(expression, self.code)
        assert_ordered = (
            self.code.index("Get-Command docker.exe"),
            self.code.index("Get-AuthenticodeSignature -FilePath $dockerExe"),
            self.code.index("$daemonOs = (& $dockerExe info"),
        )
        self.assertEqual(assert_ordered, tuple(sorted(assert_ordered)))
        self.assertNotIn("dockerExe = Join-Path $env:ProgramFiles", self.code)

    def test_all_git_commands_use_pinned_binary(self):
        self.assertNotIn("& git -C", self.code)
        self.assertIn("& $gitExe -C", self.code)


if __name__ == "__main__":
    unittest.main()
