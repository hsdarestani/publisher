"""Exercise the release backup choice and demo gate without contacting a host."""
import os
from pathlib import Path
import subprocess
import unittest

source = Path(__file__).with_name("host-release.sh").read_text()
functions = source[source.index("require_demo() {"):source.index("scanner_version_evidence() (")]

class DemoScope(unittest.TestCase):
    def run_gate(self, command, config="1", session='{"demo":true,"signedIn":false}'):
        mocks = """
die() { echo "$*" >&2; exit 1; }
compose() { echo mock-api; }
timeout() { shift; "$@"; }
docker() { [[ "$DEMO_CONFIG" == 1 ]]; }
curl() { printf '%s' "$DEMO_SESSION"; }
"""
        return subprocess.run(["bash", "-eu", "-o", "pipefail", "-c", mocks + functions + "\n" + command],
                              env={**os.environ, "DEMO_CONFIG": config, "DEMO_SESSION": session},
                              text=True, capture_output=True)

    def test_demo_gate_requires_config_and_anonymous_demo_session(self):
        self.assertEqual(self.run_gate("require_demo").returncode, 0)
        for cfg, session in [("0", '{"demo":true,"signedIn":false}'),
                             ("1", '{"demo":false,"signedIn":false}'),
                             ("1", '{"demo":true,"signedIn":true}'),
                             ("1", '{"signedIn":false}'),
                             ("1", 'invalid')]:
            with self.subTest(config=cfg, session=session):
                self.assertNotEqual(self.run_gate("require_demo", cfg, session).returncode, 0)

    def test_off_host_path_is_unchanged_and_demo_is_explicit(self):
        stub = "load_backup_config() { echo OFF; }; load_demo_backup_config() { echo DEMO; }; "
        for scope, expected in [("off_host", "OFF"), ("demo_local", "DEMO")]:
            result = self.run_gate(stub + "backup_scope=" + scope + "; load_release_backup_config")
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.strip(), expected)
