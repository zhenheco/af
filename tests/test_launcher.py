import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class LauncherTests(unittest.TestCase):
    def test_help_works_when_command_is_symlinked_outside_repository(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            link = Path(temp_dir) / "af"
            os.symlink(ROOT / "bin" / "af", link)

            result = subprocess.run([str(link), "--help"], text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout.lower())

    def test_ci_script_runs_the_suite_and_returns_its_status(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            copy = Path(temp_dir) / "a checkout"
            for name in ("scripts/ci.sh", "tests/run.sh", "tests/run.py"):
                (copy / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / name, copy / name)
            for passes in (True, False):
                with self.subTest(passes=passes):
                    ran = copy / f"ran-{passes}"
                    (copy / "tests/test_tiny.py").write_text(
                        "import unittest\nfrom pathlib import Path\n\nclass Tiny(unittest.TestCase):\n"
                        f"    def test_it(self):\n        Path({str(ran)!r}).touch()\n        self.assertTrue({passes})\n")
                    result = subprocess.run([str(copy / "scripts/ci.sh")], cwd=temp_dir, text=True,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self.assertEqual((result.returncode == 0, ran.exists()), (passes, True), result.stderr)


if __name__ == "__main__":
    unittest.main()
