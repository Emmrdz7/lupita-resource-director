"""The shipped blank factory must import without the engineering checkout."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('isolated_project_release_builder', ROOT / 'scripts/build_project_cli_release.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class ProjectReleasePackagingTests(unittest.TestCase):
    def test_extracted_factory_and_upgrade_start_without_repo_imports(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            with patch.object(builder, 'OUTPUT', base / 'artifact'):
                release = builder.build()
            with zipfile.ZipFile(base / 'artifact' / release['artifact']) as archive:
                archive.extractall(base / 'standalone')
            kit = base / 'standalone' / builder.NAME
            self.assertTrue((kit / 'project-cli-template.pyproj').is_file())
            for name in ('project_console', 'console_input', 'console_display', 'console_live', 'project_agent', 'codex_conversation', 'agy_conversation',
                         'console_session', 'guarded_tools', 'guarded_command', 'guarded_worker'):
                module = kit / 'console' / (name + '.py')
                self.assertTrue(module.is_file(), name)
                self.assertEqual(module.read_bytes(), (ROOT / 'scripts' / (name + '.py')).read_bytes(), name)
                compile(module.read_bytes(), str(module), 'exec')
            for entry in ('provision_project.py', 'upgrade_existing.py'):
                with self.subTest(entry=entry):
                    result = subprocess.run([sys.executable, '-E', '-B', str(kit / entry), '--help'],
                        cwd=base, capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('--control-root', result.stdout)


if __name__ == '__main__':
    unittest.main()
