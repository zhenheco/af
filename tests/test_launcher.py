import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
TINY_TESTS = [f"test_{number}" for number in range(7)]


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
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    self.assertEqual((result.returncode == 0, ran.exists()), (passes, True), result.stdout)


class PartsTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.copy = Path(temp_dir.name) / "a checkout"
        for name in ("scripts/ci.sh", "tests/run.sh", "tests/run.py"):
            (self.copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, self.copy / name)
        self.log = self.copy / "ran.log"

    def write_tests(self, bodies=None):
        """Two files, seven tests; bodies maps a test name to the statement it ends with."""
        for file, names in (("a", TINY_TESTS[:3]), ("b", TINY_TESTS[3:])):
            lines = ["import os, signal, time, unittest", "class Tiny(unittest.TestCase):"]
            for name in names:
                lines += [f"    def {name}(self):",
                          f"        with open({str(self.log)!r}, 'a') as log:",
                          f"            log.write('{name}|' + os.environ['HOME'] + '\\n')",
                          f"        {(bodies or {}).get(name, 'pass')}"]
            (self.copy / f"tests/test_{file}.py").write_text("\n".join(lines) + "\n")

    def run_suite(self, jobs=None, script="tests/run.sh"):
        self.log.unlink(missing_ok=True)
        env = {key: value for key, value in os.environ.items() if key not in ("AF_TEST_JOBS", "PYTHONUNBUFFERED")}
        if jobs is not None:
            env["AF_TEST_JOBS"] = jobs
        result = subprocess.run(["bash", str(self.copy / script)], cwd=self.copy.parent, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        ran = [line.split("|") for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return result, sorted(name for name, _ in ran), {home for _, home in ran}

    def test_every_test_runs_once_and_each_part_has_its_own_home(self):
        self.write_tests()
        for jobs, parts, homes_used in ((None, 3, 3), ("1", 1, 1), ("2", 2, 2), ("9", 9, 7)):
            with self.subTest(jobs=jobs):
                result, ran, homes = self.run_suite(jobs)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(ran, TINY_TESTS)
                self.assertEqual(len(homes), homes_used)
                self.assertNotIn(os.environ.get("HOME"), homes)
                self.assertEqual(result.stdout.splitlines()[-1], f"7 of 7 tests ran in {parts} parts: all passed")

    def test_a_failure_in_any_part_fails_both_scripts_and_the_other_tests_still_run(self):
        for position in range(3):
            self.write_tests({TINY_TESTS[position]: "self.fail('tiny failure text')"})
            for script in ("tests/run.sh", "scripts/ci.sh"):
                with self.subTest(position=position, script=script):
                    result, ran, _ = self.run_suite(script=script)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertEqual(ran, TINY_TESTS)
                    self.assertIn("tiny failure text", result.stdout)
                    self.assertEqual(result.stdout.splitlines()[-1],
                                     f"7 of 7 tests ran in 3 parts: FAILED part {position + 1} (exit 1)")

    def test_a_file_that_cannot_be_imported_fails_and_the_other_tests_still_run(self):
        self.write_tests()
        (self.copy / "tests/test_broken.py").write_text("import no_such_module_here\n")
        result, ran, _ = self.run_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(ran, TINY_TESTS)
        self.assertIn("no_such_module_here", result.stdout)

    def test_a_part_that_ends_early_fails_and_the_other_parts_still_run(self):
        # Part 2 holds tests 1 and 4, so test 4 is the only one lost.
        for body, reason in (("os._exit(0)", "exit 0, no report"),
                             ("os.kill(os.getpid(), signal.SIGKILL)", "signal 9, no report")):
            with self.subTest(body=body):
                self.write_tests({"test_1": body})
                result, ran, _ = self.run_suite()
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(ran, [name for name in TINY_TESTS if name != "test_4"])
                self.assertEqual(result.stdout.splitlines()[-1],
                                 f"5 of 7 tests ran in 3 parts: FAILED part 2 ({reason})")

    def test_the_summary_has_its_own_line_after_a_part_that_ends_early(self):
        self.write_tests({"test_1": "os._exit(0)"})
        result, _, _ = self.run_suite("1")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1],
                         "0 of 0 tests ran in 1 parts: FAILED part 1 (exit 0, no report)")

    def test_tests_that_did_not_run_fail_the_suite(self):
        self.write_tests()
        with (self.copy / "tests/test_b.py").open("a") as file:
            file.write("    @classmethod\n    def setUpClass(cls):\n        raise unittest.SkipTest('all')\n")
        result, ran, _ = self.run_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(ran, TINY_TESTS[:3])
        self.assertIn("3 of 7 tests ran", result.stdout.splitlines()[-1])

    def test_parts_that_discover_different_tests_fail_the_suite(self):
        self.write_tests()
        with (self.copy / "tests/test_b.py").open("a") as file:
            file.write(f"try:\n    os.mkdir({str(self.copy / 'first')!r})\n"
                       "    Tiny.test_extra = lambda self: None\nexcept FileExistsError:\n    pass\n")
        result, _, _ = self.run_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("parts discovered different tests", result.stdout.splitlines()[-1])

    def test_parts_that_discover_as_many_but_other_tests_fail_the_suite(self):
        first = self.copy / "first"
        for difference, code in (
                ("names", "setattr(Tiny, f'test_extra_{os.getpid()}', lambda self: None)\n"),
                ("order", f"try:\n    os.mkdir({str(first)!r})\n"
                          "    def load_tests(loader, tests, pattern):\n"
                          "        names = loader.getTestCaseNames(Tiny)\n"
                          "        return unittest.TestSuite(map(Tiny, reversed(names)))\n"
                          "except FileExistsError:\n    pass\n")):
            with self.subTest(difference=difference):
                self.write_tests()
                with (self.copy / "tests/test_b.py").open("a") as file:
                    file.write(code)
                result, _, _ = self.run_suite()
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("parts discovered different tests", result.stdout.splitlines()[-1])

    def test_a_killed_run_has_said_where_the_part_logs_are(self):
        self.write_tests({"test_1": "print('last words', flush=True); os.killpg(0, signal.SIGKILL)"})
        temp = self.copy / "temp"
        temp.mkdir()
        # One part: another part that finished before the kill would have its output printed too.
        result = subprocess.run(["bash", str(self.copy / "tests/run.sh")],
                                env=dict(os.environ, TMPDIR=str(temp), AF_TEST_JOBS="1"),
                                start_new_session=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stdout)
        self.assertRegex(result.stdout, r"\Apart logs until the run ends: .+\n\Z")
        logs = Path(result.stdout.rstrip("\n").split(": ", 1)[1])
        self.assertIn("last words", "".join(log.read_text() for log in logs.glob("*.log")))

    def test_unflushed_output_of_a_part_that_ends_early_is_shown(self):
        self.write_tests({"test_1": "print('last words'); os._exit(0)"})
        result, _, _ = self.run_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("last words", result.stdout)

    def test_parts_do_not_unbuffer_the_python_children_of_the_tests(self):
        self.write_tests({"test_1": "self.assertIsNone(os.environ.get('PYTHONUNBUFFERED'))"})
        result, _, _ = self.run_suite()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_no_tests_is_a_failure(self):
        result, _, _ = self.run_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1], "0 of 0 tests ran in 3 parts: FAILED no tests discovered")

    def test_invalid_job_count_runs_nothing(self):
        self.write_tests()
        for jobs in ("0", "-1", "two", "1.5", ""):
            with self.subTest(jobs=jobs):
                result, ran, _ = self.run_suite(jobs)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(ran, [])
                self.assertIn("AF_TEST_JOBS must be a positive integer", result.stdout)

    def test_output_of_parts_does_not_interleave(self):
        self.write_tests({name: f"print('{name} says', flush=True); time.sleep(0.1)" for name in TINY_TESTS})
        result, _, _ = self.run_suite()
        self.assertEqual(result.returncode, 0, result.stdout)
        said = [int(line.split("test_")[-1][0]) % 3 for line in result.stdout.splitlines() if line.endswith(" says")]
        self.assertEqual(len(said), 7)
        self.assertEqual(sum(a != b for a, b in zip(said, said[1:])), 2, result.stdout)


if __name__ == "__main__":
    unittest.main()
