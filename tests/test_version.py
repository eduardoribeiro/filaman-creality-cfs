import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from next_version import bump, classify  # noqa: E402


class ClassifyTests(unittest.TestCase):
    def test_none_for_non_release_types(self):
        self.assertIsNone(classify(["docs: x", "chore: y", "ci: z", "test: t", "style: s"]))

    def test_patch(self):
        self.assertEqual(classify(["fix: a", "docs: b"]), "patch")
        self.assertEqual(classify(["perf(driver): a"]), "patch")

    def test_minor_beats_patch(self):
        self.assertEqual(classify(["fix: a", "feat: b"]), "minor")

    def test_major_via_bang_or_footer(self):
        self.assertEqual(classify(["feat!: a"]), "major")
        self.assertEqual(classify(["fix: a\n\nBREAKING CHANGE: gone"]), "major")

    def test_non_conventional_ignored(self):
        self.assertIsNone(classify(["Update stuff", "Merge branch x"]))


class BumpTests(unittest.TestCase):
    def test_bumps(self):
        self.assertEqual(bump("1.2.3", "patch"), "1.2.4")
        self.assertEqual(bump("1.2.3", "minor"), "1.3.0")
        self.assertEqual(bump("1.2.3", "major"), "2.0.0")

    def test_pre_one_breaking_bumps_minor(self):
        self.assertEqual(bump("0.4.0", "major"), "0.5.0")


if __name__ == "__main__":
    unittest.main()
