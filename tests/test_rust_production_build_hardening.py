"""Every script that builds the production image must build the Rust server from pinned bases."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


class RustProductionBuildTests(unittest.TestCase):
    def test_no_script_builds_the_python_server_as_the_production_image(self):
        builds = {
            script.name: line.strip()
            for script in ROOT.glob("*.ps1")
            for line in script.read_text(encoding="utf-8").splitlines()
            if re.search(r"docker(\.exe)? build .*dockerlocal-mcp:local", line)
        }
        self.assertEqual(
            set(builds),
            {"install.ps1", "install-public.ps1", "enable-host-maintenance.ps1",
             "refresh-public-runtime.ps1", "dockerlocal-scout-runtime.ps1"},
        )
        for name, line in builds.items():
            self.assertRegex(line, r"(Join-Path \$(Source|PSScriptRoot) ['\"]rust['\"]\)|#\$\{Revision\}:rust\")$", name)

    def test_reviewed_backend_refresh_builds_rust_and_proxy_is_unchanged(self):
        script = read("maintain-reviewed-runtime.ps1")
        backend = script.split("if ($Target -ceq 'Backend') {\n    $Image", 1)[1].split("} else {", 1)
        self.assertIn(r"$Dockerfile = 'rust\Dockerfile'", backend[0])
        self.assertIn("$Context = Join-Path $Source 'rust'", backend[0])
        self.assertIn("$Files = @()", backend[0])
        self.assertIn("Assert-ShelllessScripts $LocalRoot", backend[0])
        proxy = backend[1].split("}", 1)[0]
        self.assertIn("$Dockerfile = 'Dockerfile.proxy'", proxy)
        self.assertIn("$Context = $Source", proxy)
        self.assertIn("'-t',$CandidateTag,$Context)", script)

    def test_rust_image_uses_digest_pinned_bases_and_source_label(self):
        dockerfile = read("rust/Dockerfile")
        for base in re.findall(r"(?m)^FROM (\S+)", dockerfile):
            if base != "scratch":
                self.assertRegex(base, r":\d+\.\d+\.\d+\S*@sha256:[0-9a-f]{64}$")
        self.assertIn("org.opencontainers.image.revision=", dockerfile)


if __name__ == "__main__":
    unittest.main()
