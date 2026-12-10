import runpy
import tempfile
import unittest
from pathlib import Path

latest_migration = runpy.run_path(Path(__file__).with_name("expected-migration.py"))["latest_migration"]


class ExpectedMigrationTest(unittest.TestCase):
    def test_selects_latest_declared_id(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "A.cs").write_text('[Migration("20261209008000_ErpPortal")]\n', encoding="utf-8")
            (path / "Z.cs").write_text('[Migration("20261205003400_PrivacyCases")]\n', encoding="utf-8")
            self.assertEqual(latest_migration(path), "20261209008000_ErpPortal")

    def test_rejects_missing_invalid_or_duplicate_ids(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            for versions in [[], ["invalid"], ["20261209008000_ErpPortal"] * 2]:
                with self.subTest(versions=versions):
                    (path / "A.cs").write_text("".join(f'[Migration("{version}")]\n' for version in versions), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        latest_migration(path)
