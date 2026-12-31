from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


class PartLoader(unittest.TestLoader):
    def __init__(self, index, parts):
        super().__init__()
        self.index, self.parts = index, parts

    def discover(self, *args, **kwargs):
        tests = list(flatten(super().discover(*args, **kwargs)))
        self.discovered = len(tests)
        self.digest = hashlib.sha256(json.dumps([test.id() for test in tests]).encode()).hexdigest()
        return self.suiteClass(tests[self.index::self.parts])


def run_part(index, parts, report):
    sys.path[0] = os.getcwd()  # what `python -m unittest` puts there
    loader = PartLoader(index, parts)
    result = unittest.main(module=None, testLoader=loader, exit=False, argv=[
        "tests/run.py", "discover", "-s", "tests", "-p", "test_*.py", "-v"]).result
    Path(report).write_text(json.dumps({"discovered": loader.discovered, "digest": loader.digest,
                                        "ran": result.testsRun}))
    return 0 if result.wasSuccessful() else 1


def start_part(root, index, parts):
    home, log, report = root / f"{index}", root / f"{index}.log", root / f"{index}.json"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
    with log.open("wb") as output:
        code = subprocess.run([sys.executable, "-u", __file__, "--part", str(index), str(parts), str(report)],
                              env=env, stdout=output, stderr=subprocess.STDOUT).returncode
    try:
        counts = json.loads(report.read_text())
    except (OSError, ValueError):
        counts = None
    return index, code, counts, log.read_bytes()


def run_all(root, parts):
    problems, reports = {}, []
    print(f"part logs until the run ends: {root}", flush=True)
    with ThreadPoolExecutor(parts) as pool:
        for done in as_completed([pool.submit(start_part, root, index, parts) for index in range(parts)]):
            index, code, counts, output = done.result()
            print(f"=== part {index + 1} of {parts} ===", flush=True)
            sys.stdout.buffer.write(output)
            if output and not output.endswith(b"\n"):  # a part that ended early stops mid-line
                sys.stdout.buffer.write(b"\n")
            sys.stdout.buffer.flush()
            if counts:
                reports.append(counts)
            if code or not counts:
                ended = f"signal {-code}" if code < 0 else f"exit {code}"
                problems[index] = f"part {index + 1} ({ended}{'' if counts else ', no report'})"
    failed = [problems[index] for index in sorted(problems)]
    discovered = max((counts["discovered"] for counts in reports), default=0)
    ran = sum(counts["ran"] for counts in reports)
    if len({counts["digest"] for counts in reports}) > 1:
        failed.append("parts discovered different tests")
    if reports and not discovered:
        failed.append("no tests discovered")
    if ran != discovered and not failed:
        failed.append("some tests did not run")
    print(f"{ran} of {discovered} tests ran in {parts} parts: "
          + (f"FAILED {', '.join(failed)}" if failed else "all passed"), flush=True)
    return 1 if failed else 0


def main():
    if sys.argv[1:2] == ["--part"]:
        return run_part(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
    jobs = os.environ.get("AF_TEST_JOBS", "3")
    if not (jobs.isascii() and jobs.isdigit() and int(jobs)):
        return f"AF_TEST_JOBS must be a positive integer, not {jobs!r}"
    with tempfile.TemporaryDirectory(prefix="af-tests-home-") as root:
        return run_all(Path(root), int(jobs))


if __name__ == "__main__":
    raise SystemExit(main())
