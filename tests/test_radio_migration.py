import tempfile
import unittest
from pathlib import Path

import yaml

from scripts.update_radio_presets import migrate


class RadioMigrationTest(unittest.TestCase):
    def test_preview_apply_and_idempotence(self):
        original = """# my settings
stations:
  lounge:
    name: My Lounge
    url: https://mscp4.live-streams.nl:8142/lounge.ogg
  salad:
    name: My Salad
    url: https://hls.somafm.com/hls/groovesalad/FLAC/program.m3u8
    image_url: null
  lapfox:
    name: Custom station
    url: https://example.invalid/stream
  nts1:
    name: My NTS
    url: https://example.invalid/nts
  custom:
    name: Custom
    url: https://example.invalid/custom
other: keep me
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "radio.yaml"
            path.write_text(original)
            path.chmod(0o600)
            preview, backup = migrate(path)
            self.assertEqual(preview, ["Add artwork: lounge", "Add preset: nts2"])
            self.assertIsNone(backup)
            self.assertEqual(path.read_text(), original)
            existing_backup = path.with_name("radio.yaml.bak")
            existing_backup.write_text("older backup")
            changes, backup = migrate(path, apply=True)
            self.assertEqual(changes, preview)
            self.assertEqual(backup.read_text(), original)
            self.assertEqual(existing_backup.read_text(), "older backup")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            data = yaml.safe_load(path.read_text())
            stations = data["stations"]
            self.assertEqual(list(stations), ["lounge", "salad", "lapfox", "nts1", "custom", "nts2"])
            self.assertEqual(stations["lounge"]["name"], "My Lounge")
            self.assertTrue(stations["lounge"]["image_url"].startswith("https://"))
            self.assertIsNone(stations["salad"]["image_url"])
            self.assertNotIn("image_url", stations["lapfox"])
            self.assertEqual(stations["nts1"]["url"], "https://example.invalid/nts")
            self.assertEqual(data["other"], "keep me")
            updated = path.read_bytes()
            self.assertEqual(migrate(path, apply=True), ([], None))
            self.assertEqual(path.read_bytes(), updated)
