"""Exercise the isolated capacity metrics reader without accessing a remote host."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest


class CapacityObservation(unittest.TestCase):
    def test_application_revision_only_accepts_exact_image_label(self):
        script = Path(__file__).with_name('capacity-observe.sh')
        command = '''source "$1"
timeout() { shift; "$@"; }
# Override Docker with a deterministic label reader for the test.
docker() {
    if [[ $1 == inspect ]]; then printf 'sha256:%064d' 0
    else printf '%s' "$OBSERVED_REVISION"; fi
}
application_revision fixture'''
        for revision, expected in [('a'*40, 0), ('unlabelled', 1), ('a'*39, 1)]:
            result = subprocess.run(['bash','-eu','-c',command,'--',str(script)],
                                    env={**os.environ,'OBSERVED_REVISION':revision},capture_output=True,text=True)
            self.assertEqual(expected, result.returncode)
            if expected == 0: self.assertEqual(revision,result.stdout)

    def test_numeric_snapshot_without_writes_or_unknown_fields(self):
        script = Path(__file__).with_name('capacity-observe.sh')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            values = {'memory.current': '1200\n', 'memory.peak': '1400\n',
                      'memory.max': '1600\n', 'memory.swap.current': '0\n',
                      'memory.stat': 'anon 900\nfile 300\nother 10\n',
                      'memory.events': 'oom_kill 6\n',
                      'io.pressure': 'full avg10=0.00 avg60=0.00 avg300=0.00 total=20\n'}
            for name, value in values.items():
                (path / name).write_text(value)
            result = subprocess.run(['bash', '-eu', '-c', 'source "$1"; scope_metrics scanner "$2"',
                                     '--', str(script), directory], capture_output=True, text=True, check=True)
            self.assertIn('scope=scanner memory.peak=1400', result.stdout)
            self.assertIn('scope=scanner memory.swap.current=0', result.stdout)
            self.assertIn('scope=scanner memory.events.oom_kill=6', result.stdout)
            self.assertIn('scope=scanner io.pressure full avg10=0.00', result.stdout)
            self.assertNotIn('other', result.stdout)
            self.assertEqual(values, {item.name: item.read_text() for item in path.iterdir()})
