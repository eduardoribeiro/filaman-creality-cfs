"""Manifest + ZIP checks mirroring Filaman's PluginInstallService rules."""
import importlib.util
import json
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from build_zip import build  # noqa: E402

ALLOWED = {".py", ".json", ".md", ".txt", ".cfg", ".ini", ".yaml", ".yml", ".toml", ".html", ".svg"}
REQUIRED = {"plugin_key", "name", "version", "description", "author"}


class ManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads((ROOT / "creality_cfs" / "plugin.json").read_text())

    def test_required_fields(self):
        for f in REQUIRED | {"driver_key"}:
            self.assertTrue(self.manifest.get(f), f)

    def test_key_rules(self):
        m = self.manifest
        self.assertRegex(m["plugin_key"], r"^[a-z][a-z0-9_]{2,49}$")
        self.assertEqual(m["driver_key"], m["plugin_key"])
        self.assertRegex(m["version"], r"^\d+\.\d+\.\d+(-[a-zA-Z0-9.]+)?$")
        self.assertEqual(m["plugin_type"], "driver")

    def test_dependencies_are_plain_requirements(self):
        for dep in self.manifest["dependencies"]:
            self.assertIsInstance(dep, str)
            self.assertFalse(re.search(r"(://|\.whl|\.zip|\.tar)", dep), dep)

    def test_source_version_is_placeholder(self):
        # Real versions are stamped at release time from git tags (scripts/build_zip.py).
        self.assertEqual(self.manifest["version"], "0.0.0-dev")

    def test_icon_declared_and_small(self):
        icon = ROOT / "creality_cfs" / self.manifest["icon"]
        self.assertTrue(icon.is_file())
        self.assertLessEqual(icon.stat().st_size, 4096)
        text = icon.read_text(encoding="utf-8")
        self.assertIn("currentColor", text)
        for bad in ("<style", "<script", "href", "<!--", "<!DOCTYPE", "Gradient", "<filter", "<image"):
            self.assertNotIn(bad, text)

    @unittest.skipUnless(importlib.util.find_spec("app") is not None, "FilaMan backend not on PYTHONPATH")
    def test_icon_passes_filaman_validator(self):
        from app.services.plugin_icon_service import read_plugin_icon

        read_plugin_icon(ROOT / "creality_cfs", self.manifest["icon"], max_bytes=4096)

    def test_catalog_metadata(self):
        self.assertTrue(self.manifest.get("license"))
        self.assertTrue(self.manifest.get("homepage"))

    def test_driver_key_matches_class(self):
        self.assertIn(f'driver_key = "{self.manifest["driver_key"]}"',
                      (ROOT / "creality_cfs" / "driver.py").read_text())


class ZipTests(unittest.TestCase):
    def test_built_zip_is_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, digest = build("9.9.9", Path(tmp))
            self.assertEqual(len(digest), 64)
            data = path.read_bytes()
            self.assertLess(len(data), 10 * 1024 * 1024)
            with zipfile.ZipFile(path) as zf:
                self.assertIsNone(zf.testzip())
                names = zf.namelist()
                for required in ("plugin.json", "__init__.py", "driver.py"):
                    self.assertIn(f"creality_cfs/{required}", names)
                for info in zf.infolist():
                    self.assertIn(info.compress_type, (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED))
                    self.assertLess(info.file_size, 1024 * 1024)
                    self.assertIn(Path(info.filename).suffix, ALLOWED)
                    self.assertFalse(info.filename.startswith(("/", "..")))
                    self.assertFalse(any(p.startswith(".") for p in Path(info.filename).parts))
                self.assertEqual(json.loads(zf.read("creality_cfs/plugin.json"))["version"], "9.9.9")

    def test_build_is_deterministic(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self.assertEqual(build("1.0.0", Path(a))[1], build("1.0.0", Path(b))[1])

    @unittest.skipUnless(importlib.util.find_spec("app") is not None, "FilaMan backend not on PYTHONPATH")
    def test_filaman_installer_accepts_zip(self):
        from app.services.plugin_service import PluginInstallService

        with tempfile.TemporaryDirectory() as tmp:
            path, _ = build("9.9.9", Path(tmp))
            with PluginInstallService.validated_archive(path.read_bytes(), ("creality_cfs", "9.9.9")):
                pass


if __name__ == "__main__":
    unittest.main()
