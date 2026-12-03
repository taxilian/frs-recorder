from pathlib import Path
import subprocess
import tempfile
import unittest

import build_receiver


class BuildReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir="/tmp/opencode" if Path("/tmp/opencode").exists() else None
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        subprocess.run(["git", "init", "-q", str(self.source)], check=True)
        (self.source / "example").write_text("original\n")
        subprocess.run(["git", "add", "example"], cwd=self.source, check=True)
        subprocess.run([
            "git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-q", "-m", "fixture",
        ], cwd=self.source, check=True)
        self.revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=self.source, text=True
        ).strip()
        self.patch = self.root / "change.patch"
        self.patch.write_text(
            "diff --git a/example b/example\n"
            "--- a/example\n+++ b/example\n@@ -1 +1 @@\n-original\n+patched\n"
        )

    def test_patch_application_is_idempotent(self):
        build_receiver.prepare_source(self.source, self.patch, self.revision)
        build_receiver.prepare_source(self.source, self.patch, self.revision)
        self.assertEqual((self.source / "example").read_text(), "patched\n")

    def test_local_conflicting_work_is_preserved(self):
        (self.source / "example").write_text("user work\n")
        with self.assertRaises(subprocess.CalledProcessError):
            build_receiver.prepare_source(self.source, self.patch, self.revision)
        self.assertEqual((self.source / "example").read_text(), "user work\n")

    def test_unexpected_revision_is_not_reset(self):
        with self.assertRaises(RuntimeError):
            build_receiver.prepare_source(self.source, self.patch, "wrongrevision")
        self.assertEqual((self.source / "example").read_text(), "original\n")

    def test_own_previous_patch_can_be_upgraded_without_reset(self):
        build_receiver.prepare_source(self.source, self.patch, self.revision)
        self.patch.write_text(self.patch.read_text().replace("+patched", "+updated"))
        build_receiver.prepare_source(self.source, self.patch, self.revision)
        self.assertEqual((self.source / "example").read_text(), "updated\n")


if __name__ == "__main__":
    unittest.main()
