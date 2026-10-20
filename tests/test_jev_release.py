import json
import shutil
import subprocess
import unittest
import uuid
from pathlib import Path


class JevReleaseTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(__file__).resolve().parents[1]
        self.release = self.repo / "releases" / "jev-director-2.0.0"
        self.sandbox = self.repo / f".test-release-{uuid.uuid4().hex}"
        self.controller = self.sandbox / "controller"
        self.config = self.sandbox / "config"
        self.controller.mkdir(parents=True)
        self.config.mkdir()
        self.addCleanup(shutil.rmtree, self.sandbox, True)

    def run_deploy(self, *arguments):
        return subprocess.run([
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            str(self.release / "deploy.ps1"), *map(str, arguments),
        ], check=True, capture_output=True, text=True)

    def test_package_verifies_and_excludes_trr(self):
        result = json.loads(self.run_deploy("-Action", "Verify").stdout)
        manifest = json.loads((self.release / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(result["verified"])
        self.assertFalse(result["activation"])
        self.assertEqual(manifest["excluded_targets"], ["TRR"])
        self.assertNotIn("trr", manifest["targets"])

    def test_install_backs_up_each_existing_file_and_rollback_restores(self):
        original_code = b"# original controller\n"
        original_config = b'{"enabled":true,"marker":"original"}\n'
        (self.controller / "jev_director.py").write_bytes(original_code)
        (self.config / "jev.json").write_bytes(original_config)
        installed = json.loads(self.run_deploy(
            "-Action", "Install", "-Target", "personal",
            "-ControllerRoot", self.controller, "-ConfigRoot", self.config,
            "-SessionStopped").stdout)
        self.assertEqual(installed["status"], "staged-disabled")
        receipt = Path(installed["receipt"])
        entries = json.loads(receipt.read_text(encoding="utf-8-sig"))["entries"]
        self.assertEqual(len(entries), 3)
        self.assertTrue(all((not row["existed"]) or Path(row["backup"]).is_file() for row in entries))
        self.run_deploy("-Action", "Rollback", "-Target", "personal",
                        "-ControllerRoot", self.controller, "-ConfigRoot", self.config,
                        "-Receipt", receipt, "-SessionStopped")
        self.assertEqual((self.controller / "jev_director.py").read_bytes(), original_code)
        self.assertEqual((self.config / "jev.json").read_bytes(), original_config)
        self.assertFalse((self.controller / "jev_evaluation.py").exists())

    def test_v2_payload_remains_self_consistent_after_v3_is_staged(self):
        names = ("jev_director.py", "jev_evaluation.py")
        manifest = json.loads((self.release / "manifest.json").read_text(encoding="utf-8"))
        entries = {Path(row["source"]).name: row for row in manifest["files"]}
        for name in names:
            expected = (self.release / "payload" / name).read_bytes()
            self.assertEqual(entries[name]["sha256"], __import__("hashlib").sha256(expected).hexdigest())


if __name__ == "__main__":
    unittest.main()
