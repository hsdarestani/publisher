"""Exercise the release backup choice and demo gate without contacting a host."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

source = Path(__file__).with_name("host-release.sh").read_text()
functions = source[source.index("require_demo() {"):source.index("scanner_version_evidence() (")]
capacity = source[source.index("release_capacity() {"):source.index("check_capacity() {")]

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

    def test_capacity_reports_every_blocker_at_the_existing_thresholds(self):
        memory = 256 * 1024**2
        db = 14 * 1024**2
        disk = 3 * db + memory

        def verify(host, group, storage):
            return subprocess.run(["bash", "-eu", "-c", capacity + 'release_capacity "$@"', "--",
                                   str(host), str(group), str(storage), str(db)],
                                  text=True, capture_output=True)

        passed = verify(memory + 1, memory + 1, disk + 1)
        self.assertEqual(passed.returncode, 0)
        self.assertEqual(passed.stdout, "")
        measured = verify(723034112, 95072256, 62753316864)
        self.assertEqual(measured.returncode, 1)
        self.assertEqual(measured.stdout, "CAPACITY_BLOCKER=taskservice_slice_memory available=95072256 must_exceed=268435456\n")
        failed = verify(memory, memory, disk)
        self.assertEqual(failed.returncode, 1)
        self.assertEqual([line.split()[0] for line in failed.stdout.splitlines()],
                         ["CAPACITY_BLOCKER=host_memory", "CAPACITY_BLOCKER=taskservice_slice_memory",
                          "CAPACITY_BLOCKER=database_disk"])

    def test_checkpoint_retains_hard_cap_and_reserves_demo_growth(self):
        mib = 1024**2
        old_cap = 32 * mib
        max_demo = 2 * old_cap

        def verify(backup_scope, size, **overrides):
            extra = max(0, size - old_cap) if backup_scope == "demo_local" else 0
            remaining = dict(disk=3 * size + 256 * mib + 1, host=256 * mib + extra + 1,
                             scope=128 * mib + extra + 1, database=64 * mib + extra + 1, tasks=16)
            remaining.update(overrides)
            return subprocess.run(
                ["bash", "-eu", "-c", capacity + 'checkpoint_capacity "$@"', "--", backup_scope, str(size),
                 *map(str, remaining.values())], text=True, capture_output=True,
            )

        observed = 33_609_407
        passed = verify("demo_local", observed, disk=60_250_419_200, host=604_004_352, scope=620_797_952)
        self.assertEqual(passed.returncode, 0)
        self.assertIn("extra_reserve=54975", passed.stdout)
        self.assertEqual(verify("off_host", old_cap).returncode, 0)
        self.assertEqual(verify("off_host", old_cap + 1).returncode, 1)
        self.assertEqual(verify("demo_local", max_demo).returncode, 0)
        self.assertEqual(verify("demo_local", max_demo + 1).returncode, 1)

        extra = observed - old_cap
        for metric, minimum in [("disk", 3 * observed + 256 * mib), ("host", 256 * mib + extra),
                                ("scope", 128 * mib + extra), ("database", 64 * mib + extra), ("tasks", 15)]:
            with self.subTest(metric=metric):
                self.assertEqual(verify("demo_local", observed, **{metric: minimum}).returncode, 1)

    def test_capacity_breakdown_reports_numeric_memory_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "memory.current").write_text("1500\n")
            (path / "memory.stat").write_text("anon 900\nfile 300\nshmem 100\nother 35\n")
            (path / "memory.events").write_text("high 30\noom 0\noom_kill 0\n")
            (path / "memory.pressure").write_text("full avg10=0.16 avg60=0.04 avg300=0.01 total=900\n")
            result = subprocess.run(["bash", "-eu", "-c", capacity + 'memory_breakdown "$@"', "--", "scanner", directory],
                                    text=True, capture_output=True, check=True)
        self.assertIn("CAPACITY_MEMORY scope=scanner memory.current=1500", result.stdout)
        self.assertIn("CAPACITY_MEMORY scope=scanner anon=900", result.stdout)
        self.assertIn("CAPACITY_MEMORY scope=scanner file=300", result.stdout)
        self.assertIn("CAPACITY_MEMORY scope=scanner event_oom_kill=0", result.stdout)
        self.assertIn("CAPACITY_MEMORY scope=scanner pressure_full avg10=0.16", result.stdout)
        self.assertNotIn("other=", result.stdout)
