"""Exercise the isolated capacity metrics reader without accessing a remote host."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class CapacityObservation(unittest.TestCase):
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
