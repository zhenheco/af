"""af gate test --suite related: selection, fallback to the full suite, evidence, and the merge guard."""

import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "lib")]
import related  # noqa: E402
import test_gate  # noqa: E402  (imported as a module so its TestCase is not collected twice)

git = test_gate.git

# Stands in for `node lib/related_vitest.mjs`: FAKE_GRAPH maps a changed file to its tests.
FAKE_NODE = """#!/usr/bin/env python3
import json, os, sys
helper, root, output, request = sys.argv[1:]
assert helper.endswith("related_vitest.mjs"), helper
graph = json.loads(os.environ["FAKE_GRAPH"])
if graph.get("crash"): sys.exit("no graph")
request = json.loads(request)
full = lambda names: [os.path.join(root, name) for name in names]
rel = lambda path: os.path.relpath(path, root)
json.dump({"related": {path: full(graph.get(rel(path), [])) for path in request["changed"]},
           "readers": sorted({test for path in request["readers"] for test in full(graph.get(rel(path), []))})},
          open(output, "w"))
"""

# Stands in for vitest, jest and flutter runs. FAKE_RUN: ok, fail, skipped or silent.
# FAKE_SKIP and FAKE_OMIT name test files whose tests are skipped, or that are missing from the report.
# FAKE_EXIT replaces the exit code; FAKE_REPORT adds fields to the vitest and jest report, FAKE_DONE to Dart's testDone events.
# FAKE_RAW replaces the vitest and jest report, and is added as the last line of the Dart report.
FAKE_RUNNER = """#!/usr/bin/env python3
import json, os, sys
args, mode = sys.argv[1:], os.environ.get("FAKE_RUN", "ok")
name = os.path.basename(sys.argv[0])
if "--showConfig" in args:
    print(json.dumps({"configs": [json.loads(os.environ.get("FAKE_JEST_CONFIG", "{}"))]})); sys.exit()
if "--listTests" in args:
    graph = json.loads(os.environ["FAKE_GRAPH"])
    asked = [os.path.relpath(path, os.getcwd()) for path in args[args.index("--findRelatedTests") + 1:]]
    for test in sorted({test for path in asked for test in graph.get(path, [])}): print(os.path.join(os.getcwd(), test))
    sys.exit()
files = [arg for arg in args if arg.endswith((".ts", ".js", "_test.dart"))]
with open(os.environ["TEST_LOG"], "a") as log: log.write(f"{name} {' '.join(files)}\\n")
if mode == "silent": sys.exit()
status = {"ok": "passed", "fail": "failed", "skipped": "skipped"}[mode]
skip = os.environ.get("FAKE_SKIP", "").split()
files = [path for path in files if path not in os.environ.get("FAKE_OMIT", "").split()]
if name == "flutter":
    report = args[args.index("--file-reporter") + 1].removeprefix("json:")
    with open(report, "w") as out:
        for number, path in enumerate(files):
            for event in ({"type": "suite", "suite": {"id": number, "path": os.path.join(os.getcwd(), path)}},
                          {"type": "testStart", "test": {"id": number, "suiteID": number}},
                          {"type": "testDone", "testID": number, "hidden": False, "skipped": mode == "skipped" or path in skip,
                           "result": "failure" if mode == "fail" else "success",
                           **json.loads(os.environ.get("FAKE_DONE", "{}"))}):
                out.write(json.dumps(event) + "\\n")
        out.write(os.environ.get("FAKE_RAW", ""))
else:
    report = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--outputFile"))
    json.dump({**json.loads(os.environ.get("FAKE_REPORT", "{}")), "testResults": [{"name": os.path.join(os.getcwd(), path), "assertionResults": [{"status": "skipped" if path in skip else status}]}
                               for path in files]}, open(report, "w"))
    if "FAKE_RAW" in os.environ:
        with open(report, "w") as out: out.write(os.environ["FAKE_RAW"])
sys.exit(int(os.environ.get("FAKE_EXIT", mode == "fail")))
"""


class RelatedTests(test_gate.GateCommandTests):
    """Reuses the gate fixtures; the inherited tests are removed below so they run once, in test_gate."""

    def script(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    def put(self, tree, files):
        for name, text in files.items():
            path = Path(tree) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def project(self, files, graph=None, related=None, package="", high=(), **settings):
        """Commit files as the base of a new flow and return its tree."""
        self.script(self.bin / "node", FAKE_NODE)
        self.script(self.bin / "flutter", FAKE_RUNNER)
        self.env["FAKE_GRAPH"] = json.dumps(graph or {})
        self.put(self.repo, {".gitignore": "node_modules/\n.dart_tool/\n", **files})
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "project")
        tests = {"focused": "fake-test focused", "full": "fake-test full", **({"related": related} if related else {})}
        self.config.write_text(json.dumps({"tests": tests, "require_reflection": False, "auto_merge": True,
                                           "high_risk_paths": list(high), **settings}))
        tree = self.create_flow("rel")
        for tool in ("vitest", "jest"):
            self.script(tree / package / "node_modules" / ".bin" / tool, FAKE_RUNNER)
        return tree

    def vitest(self, extra=None, graph=None, script="vitest run", **options):
        return self.project({
            "package.json": json.dumps({"name": "app", "scripts": {"test": script}, "devDependencies": {"vitest": "5"}}),
            "src/a.ts": "export const a = 1\n", "src/b.ts": "export const b = 1\n",
            "src/a.test.ts": "import './a'\n", "src/b.test.ts": "import './b'\n", **(extra or {})},
            graph or {"src/a.ts": ["src/a.test.ts"], "src/b.ts": ["src/b.test.ts"],
                      "src/a.test.ts": ["src/a.test.ts"]}, **options)

    def dart(self, extra=None, **options):
        return self.project({
            "pubspec.yaml": "name: app\ndev_dependencies:\n  flutter_test:\n    sdk: flutter\n",
            "lib/a.dart": "part 'a_part.dart';\n", "lib/a_part.dart": "part of 'a.dart';\n",
            "lib/barrel.dart": "export 'a.dart';\n", "lib/b.dart": "\n",
            "test/a_test.dart": "import 'package:app/barrel.dart';\n", "test/b_test.dart": "import '../lib/b.dart';\n",
            **(extra or {})}, **options)

    def related(self, tree):
        self.test_log.unlink(missing_ok=True)
        result = self.run_af("gate", "test", "--repo", tree, "--flow-id", "rel", "--suite", "related")
        report = json.loads(result.stdout)
        self.assertNotIn("error", report)
        return result.returncode, report, self.test_log.read_text().splitlines() if self.test_log.exists() else []

    def assert_selected(self, tree, tests, runner="vitest"):
        code, report, log = self.related(tree)
        self.assertEqual(log, [f"{runner} {' '.join(tests)}"], report)
        self.assertEqual((code, report["passed"], report["fallback"], report["selected_tests"]), (0, True, None, tests))
        return report

    def assert_full(self, tree, reason):
        code, report, log = self.related(tree)
        self.assertEqual(log[-1:], ["full"], report)
        self.assertEqual((code, report["passed"]), (0, True))
        self.assertIn(reason, report["fallback"])
        return report

    # --- changed files, output and evidence ---

    def test_runs_only_the_related_tests_and_records_the_selection(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        report = self.assert_selected(tree, ["src/a.test.ts"])
        self.assertEqual(report["changed_files"], [{"status": "M", "path": "src/a.ts"}])
        self.assertIn("vitest run", report["command"])
        evidence = self.files_evidence("rel")[-1]
        self.assertEqual(evidence["scope"], "related")
        for field in ("changed_files", "selected_tests", "fallback", "command"):
            self.assertEqual(evidence[field], report[field])

    def test_changes_are_committed_uncommitted_and_untracked_together(self):
        tree = self.vitest(graph={"src/a.ts": ["src/a.test.ts"], "src/b.ts": ["src/b.test.ts"],
                                  "src/new é.test.ts": ["src/new é.test.ts"]})
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 2\n")
        self.put(tree, {"src/b.ts": "export const b = 2\n", "src/new é.test.ts": "\n"})
        code, report, _ = self.related(tree)
        self.assertEqual((code, report["fallback"]), (0, None))
        self.assertEqual([entry["path"] for entry in report["changed_files"]],
                         ["src/a.ts", "src/b.ts", "src/new é.test.ts"])
        self.assertEqual(report["selected_tests"], ["src/a.test.ts", "src/b.test.ts", "src/new é.test.ts"])

    def test_deleted_and_renamed_files_run_the_full_suite(self):
        tree = self.vitest()
        (tree / "src/b.ts").unlink()
        report = self.assert_full(tree, "src/b.ts: deleted")
        self.assertEqual(report["changed_files"], [{"status": "D", "path": "src/b.ts"}])
        git(tree, "checkout", "--", "src/b.ts")
        git(tree, "mv", "src/b.ts", "src/c.ts")
        report = self.assert_full(tree, "src/c.ts: renamed")
        self.assertEqual(report["changed_files"], [{"status": "R", "path": "src/c.ts", "from": "src/b.ts"}])

    def test_no_change_runs_the_full_suite(self):
        self.assert_full(self.vitest(), "no changed files")

    def test_a_failing_related_test_fails_the_gate(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "broken\n"})
        self.env["FAKE_RUN"] = "fail"
        code, report, log = self.related(tree)
        self.assertEqual((code, report["passed"], log), (1, False, ["vitest src/a.test.ts"]))

    # --- never zero tests with a pass ---

    def test_a_changed_file_without_a_test_runs_the_full_suite_even_beside_a_covered_one(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "export const a = 2\n", "src/lonely.ts": "export {}\n"})
        self.assert_full(tree, "src/lonely.ts: no related test")

    def test_a_run_that_executed_nothing_runs_the_full_suite(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        for mode, reason in (("skipped", "ran no test"), ("silent", "left no readable report")):
            with self.subTest(mode=mode):
                self.env["FAKE_RUN"] = mode
                self.assert_full(tree, reason)

    def test_every_changed_file_needs_a_related_test_that_ran(self):
        tree = self.vitest({"src/reader.test.ts": "import { readFileSync } from 'node:fs'\n"},
                           {"src/a.ts": ["src/a.test.ts"], "src/b.ts": ["src/b.test.ts"],
                            "src/reader.test.ts": ["src/reader.test.ts"]})
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        self.env["FAKE_SKIP"] = "src/a.test.ts"
        with self.subTest("only a file-reading test ran"):
            self.assert_full(tree, "src/a.ts: its related tests ran no test")
        self.put(tree, {"src/b.ts": "export const b = 2\n"})
        with self.subTest("only the other changed file's test ran"):
            self.assert_full(tree, "src/a.ts: its related tests ran no test")

    def test_a_selected_test_missing_from_the_report_runs_the_full_suite(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "export const a = 2\n", "src/b.ts": "export const b = 2\n"})
        self.env["FAKE_OMIT"] = "src/b.test.ts"
        self.assert_full(tree, "vitest did not run src/b.test.ts")

    def test_every_selected_test_file_must_run_a_test(self):
        tree = self.vitest({"src/reader.test.ts": "import { readFileSync } from 'node:fs'\n"},
                           {"src/a.ts": ["src/a.test.ts", "src/more.test.ts"], "src/reader.test.ts": ["src/reader.test.ts"]})
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        for skipped in ("src/reader.test.ts", "src/more.test.ts"):
            with self.subTest(skipped=skipped):
                self.env["FAKE_SKIP"] = skipped
                self.assert_full(tree, f"vitest ran no test in {skipped}")

    def test_every_selected_dart_test_file_must_run_a_test(self):
        tree = self.dart({"test/scan_test.dart": "final f = File('x');\n"})
        self.put(tree, {"lib/a.dart": "part 'a_part.dart';\n// changed\n"})
        self.env["FAKE_SKIP"] = "test/scan_test.dart"
        self.assert_full(tree, "flutter ran no test in test/scan_test.dart")

    def assert_reported_failure(self, tree, runner):
        code, report, log = self.related(tree)
        self.assertEqual((code, report["passed"], report["fallback"], len(log)), (1, False, None, 1), report)
        self.assertTrue(log[0].startswith(runner), log)
        self.assertIs(self.files_evidence("rel")[-1]["passed"], False)

    def test_a_failure_in_the_report_fails_the_gate_even_with_exit_code_zero(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        self.env["FAKE_EXIT"] = "0"
        for env in ({"FAKE_RUN": "fail"}, {"FAKE_REPORT": '{"success": false}'}):
            with self.subTest(env=env):
                self.env.update(env)
                self.assert_reported_failure(tree, "vitest")
                for key in env: del self.env[key]

    def test_a_dart_failure_in_the_report_fails_the_gate_even_with_exit_code_zero(self):
        tree = self.dart()
        self.put(tree, {"lib/b.dart": "// changed\n"})
        self.env.update(FAKE_EXIT="0", FAKE_RUN="fail")
        self.assert_reported_failure(tree, "flutter")

    def test_a_carriage_return_in_a_file_name_survives(self):
        name = "src/odd\rname.test.ts"
        tree = self.vitest(graph={name: [name]})
        self.put(tree, {name: "\n"})
        code, report, _ = self.related(tree)
        self.assertEqual((code, report["changed_files"]), (0, [{"status": "?", "path": name}]))

    def test_a_selector_error_runs_the_full_suite(self):
        tree = self.vitest(graph={"crash": True})
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        self.assert_full(tree, "no graph")

    def test_an_unexpected_selector_error_runs_the_full_suite(self):
        tree = self.vitest({"package.json": "{broken"})
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        self.assert_full(tree, "selection failed: JSONDecodeError")

    # --- files that always need the full suite ---

    def test_untraceable_files_run_the_full_suite(self):
        tree = self.vitest()
        cases = {
            "package-lock.json": "lock file", "bun.lock": "lock file", "tsconfig.json": "configuration or data",
            "vite.config.ts": "configuration or data", ".github/x.ts": "configuration or data",
            "config/app.yaml": "configuration or data",
            "src/test/render.ts": "shared test code", "tests/fixtures/user.ts": "shared test code",
            "src/__mocks__/a.ts": "shared test code", "vitest.setup.ts": "shared test code",
            "src/test-utils.ts": "shared test code", "db/migrations/001.ts": "database migration",
            "schema.sql": "database migration", "src/api.gen.ts": "generated", "src/generated/x.ts": "generated",
            "src/style.css": "cannot be traced", "docs/x.md": "cannot be traced", "tool.py": "cannot be traced"}
        for path, reason in cases.items():
            with self.subTest(path=path):
                self.put(tree, {path: "\n"})
                self.assert_full(tree, f"{path}: {reason}")
                (tree / path).unlink()

    def test_a_generated_header_and_a_symlink_run_the_full_suite(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "// Code generated by x. DO NOT EDIT.\n"})
        self.assert_full(tree, "src/a.ts: generated")
        git(tree, "checkout", "--", "src/a.ts")
        (tree / "src/link.ts").symlink_to("a.ts")
        self.assert_full(tree, "src/link.ts: not a regular file")

    # --- tools ---

    def test_an_unknown_tool_runs_the_full_suite(self):
        tree = self.project({"src/a.ts": "\n"})
        self.put(tree, {"src/a.ts": "x\n"})
        self.assert_full(tree, "no package.json or pubspec.yaml")

    def test_a_package_whose_test_script_af_cannot_reproduce_runs_the_full_suite(self):
        for script in ("node --test", "TZ=UTC vitest run", "vitest run --config other.ts", "npm run lint && vitest run"):
            with self.subTest(script=script):
                self.doCleanups()
                self.setUp()
                tree = self.vitest(script=script)
                self.put(tree, {"src/a.ts": "x\n"})
                self.assert_full(tree, "test script")

    def test_another_script_with_its_own_setup_runs_the_full_suite(self):
        tree = self.vitest({"package.json": json.dumps(
            {"scripts": {"test": "vitest run", "test:api": "vitest run --config api.ts"}, "devDependencies": {"vitest": "5"}})})
        self.put(tree, {"src/a.ts": "x\n"})
        self.assert_full(tree, "script test:api runs vitest with another setup")

    def test_a_missing_install_or_a_second_runner_runs_the_full_suite(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "x\n"})
        (tree / "node_modules/.bin/vitest").unlink()
        self.assert_full(tree, "vitest is not installed")
        self.doCleanups()
        self.setUp()
        tree = self.vitest({"package.json": json.dumps(
            {"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "5", "jest": "30"}})})
        self.put(tree, {"src/a.ts": "x\n"})
        self.assert_full(tree, "more than one test tool")

    def test_tests_that_read_files_always_run_but_do_not_count_as_coverage(self):
        reader = {"src/reader.test.ts": "import { readFileSync } from 'node:fs'\n"}
        graph = {"src/a.ts": ["src/a.test.ts"], "src/reader.test.ts": ["src/reader.test.ts"]}
        tree = self.vitest(reader, graph)
        self.put(tree, {"src/a.ts": "x\n"})
        self.assert_selected(tree, ["src/a.test.ts", "src/reader.test.ts"])
        self.put(tree, {"src/b.ts": "x\n"})
        self.assert_full(tree, "src/b.ts: no related test")

    def jest(self, **extra):
        return self.project({"package.json": json.dumps({"scripts": {"test": "jest --runInBand"},
                                                         "devDependencies": {"jest": "30"}}),
                             "a.js": "\n", "a.test.js": "\n", "setup.js": "", **extra}, {"a.js": ["a.test.js"]})

    def test_jest_uses_its_native_related_tests(self):
        tree = self.jest()
        self.put(tree, {"a.js": "x\n"})
        report = self.assert_selected(tree, ["a.test.js"], "jest")
        self.assertIn("--runInBand", report["command"])

    def test_jest_setup_code_that_loads_project_files_runs_the_full_suite(self):
        tree = self.jest(**{"setup.js": "require('./a')\n"})
        self.put(tree, {"a.js": "x\n"})
        self.env["FAKE_JEST_CONFIG"] = json.dumps({"setupFiles": [str(tree / "setup.js")]})
        self.assert_full(tree, "jest setup file setup.js loads project code")
        self.env["FAKE_JEST_CONFIG"] = json.dumps({"testEnvironment": str(tree / "a.js")})
        self.assert_full(tree, "a.js: used by the jest configuration")

    def test_dart_follows_import_export_and_part_backwards(self):
        tree = self.dart()
        self.put(tree, {"lib/a_part.dart": "part of 'a.dart';\n// x\n"})
        self.assert_selected(tree, ["test/a_test.dart"], "flutter")
        git(tree, "checkout", "--", ".")
        self.put(tree, {"lib/b.dart": "// x\n"})
        self.assert_selected(tree, ["test/b_test.dart"], "flutter")

    def test_dart_follows_conditional_imports_and_ignored_generated_files(self):
        tree = self.dart({"lib/c.dart": "import 'b.dart'\n    if (dart.library.io) 'c_io.dart';\n", "lib/c_io.dart": "\n",
                          "lib/d.dart": "\n", ".gitignore": "node_modules/\nmade.dart\n",
                          "test/c_test.dart": "import 'package:app/c.dart';\nimport 'package:app/made.dart';\n"})
        self.put(tree, {"lib/made.dart": "import 'd.dart';\n", "lib/c_io.dart": "// x\n"})
        self.assert_selected(tree, ["test/c_test.dart"], "flutter")
        git(tree, "checkout", "--", ".")
        self.put(tree, {"lib/d.dart": "// x\n"})
        self.assert_selected(tree, ["test/c_test.dart"], "flutter")

    def test_dart_always_adds_tests_that_read_files_directly_or_through_a_helper(self):
        tree = self.dart({"test/scan.dart": "import 'dart:io';\nfinal d = Directory('lib');\n",
                          "test/scan_test.dart": "import 'scan.dart';\n"})
        self.put(tree, {"lib/b.dart": "// x\n"})
        self.assert_selected(tree, ["test/b_test.dart", "test/scan_test.dart"], "flutter")

    def test_dart_finds_a_file_reading_helper_outside_the_test_directory(self):
        tree = self.dart({"lib/reader.dart": "import 'dart:io';\nread(p) => File(p).readAsStringSync();\n",
                          "test/snapshot_test.dart": "import 'package:app/reader.dart';\n"})
        self.put(tree, {"lib/a.dart": "part 'a_part.dart';\n// changed\n"})
        self.assert_selected(tree, ["test/a_test.dart", "test/snapshot_test.dart"], "flutter")

    def test_dart_never_passes_without_a_related_or_executed_test(self):
        tree = self.dart()
        self.put(tree, {"lib/lonely.dart": "\n"})
        self.assert_full(tree, "lib/lonely.dart: no related test")
        (tree / "lib/lonely.dart").unlink()
        self.put(tree, {"assets/words.txt": "x\n"})
        self.assert_full(tree, "assets/words.txt: cannot be traced")
        (tree / "assets/words.txt").unlink()
        self.put(tree, {"lib/b.dart": "// x\n"})
        self.env["FAKE_RUN"] = "skipped"
        self.assert_full(tree, "ran no test")

    # --- monorepo ---

    def monorepo(self, other, root=None, extra=None):
        app = {"name": "@x/app", "scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "5"}}
        return self.project({"package.json": json.dumps(root or {"private": True}),
                             "apps/app/package.json": json.dumps(app), "apps/app/src/a.ts": "\n",
                             "apps/app/src/a.test.ts": "\n", "apps/other/package.json": '{"name": "@x/other"}',
                             "apps/other/index.ts": other, **(extra or {})}, {"src/a.ts": ["src/a.test.ts"]}, package="apps/app")

    def test_a_monorepo_runs_in_the_changed_files_package(self):
        tree = self.monorepo("import '../unrelated'\n")
        self.put(tree, {"apps/app/src/a.ts": "x\n"})
        code, report, log = self.related(tree)
        self.assertEqual((code, report["fallback"], log), (0, None, ["vitest src/a.test.ts"]))
        self.assertEqual(report["selected_tests"], ["apps/app/src/a.test.ts"])
        self.assertIn("cd apps/app &&", report["command"])

    def test_a_package_used_by_another_package_runs_the_full_suite(self):
        for other in ("import '@x/app/a'\n", "import '../app/src/a'\n"):
            with self.subTest(other=other):
                self.doCleanups()
                self.setUp()
                tree = self.monorepo(other)
                self.put(tree, {"apps/app/src/a.ts": "x\n"})
                self.assert_full(tree, "apps/other/index.ts refers to")

    def test_an_enclosing_package_with_its_own_tests_runs_the_full_suite(self):
        tree = self.monorepo("\n", root={"scripts": {"test": "vitest run"}})
        self.put(tree, {"apps/app/src/a.ts": "x\n"})
        self.assert_full(tree, "enclosing package")

    def test_an_enclosing_package_that_only_forwards_to_its_packages_does_not_widen_the_run(self):
        tree = self.monorepo("\n", root={"scripts": {"test": "pnpm -r test"}})
        self.put(tree, {"apps/app/src/a.ts": "x\n"})
        code, report, log = self.related(tree)
        self.assertEqual((code, report["fallback"], log), (0, None, ["vitest src/a.test.ts"]))

    def test_an_enclosing_package_that_forwards_and_runs_more_runs_the_full_suite(self):
        tree = self.monorepo("\n", root={"scripts": {"test": "pnpm -r test && node check.mjs"}})
        self.put(tree, {"apps/app/src/a.ts": "x\n"})
        self.assert_full(tree, "enclosing package")

    def test_an_outside_test_that_names_the_package_path_runs_the_full_suite(self):
        for name in ("scripts/release.test.sh", "scripts/tests/check.py"):
            with self.subTest(name=name):
                self.doCleanups()
                self.setUp()
                tree = self.monorepo("\n", extra={name: "grep x apps/app/src/a.ts\n"})
                self.put(tree, {"apps/app/src/a.ts": "x\n"})
                self.assert_full(tree, f"{name} refers to")

    def test_a_nested_package_that_may_use_the_changed_one_runs_the_full_suite(self):
        nested = json.dumps({"name": "client"})
        tested = json.dumps({"name": "client", "scripts": {"test": "vitest run"}})
        cases = ({"apps/client/package.json": tested},
                 {"apps/client/package.json": nested, "apps/client/index.ts": "import { a } from '../../src/a'\n"},
                 {"apps/client/package.json": nested, "apps/client/index.ts": "import { a } from `../../src/a`\n"},
                 {"apps/client/package.json": nested, "apps/client/index.ts": "import { a } from 'app'\n"},
                 {"apps/client/package.json": nested, "apps/client/index.ts": "export * from '../..'\n"},
                 {"apps/client/package.json": json.dumps({"name": "client", "dependencies": {"x": "file:../.."}})})
        for files in cases:
            with self.subTest(files=files):
                self.setUp()
                tree = self.vitest(files)
                self.put(tree, {"src/a.ts": "export const a = 2\n"})
                self.assert_full(tree, "package apps/client has its own tests" if tested in files.values()
                                 else "refers to package .")

    def test_an_unrelated_nested_package_without_tests_does_not_widen_the_run(self):
        tree = self.vitest({"tools/gen/package.json": json.dumps({"name": "gen"}), "tools/gen/index.ts": "import './own'\n"})
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        self.assert_selected(tree, ["src/a.test.ts"])

    def test_a_ci_workflow_that_names_the_package_does_not_widen_the_run(self):
        tree = self.monorepo("\n", extra={".github/workflows/ci.yml": "run: pnpm --filter @x/app test\n"})
        self.put(tree, {"apps/app/src/a.ts": "x\n"})
        code, report, log = self.related(tree)
        self.assertEqual((code, report["fallback"], log), (0, None, ["vitest src/a.test.ts"]))

    # --- the project's own command ---

    def test_a_project_command_gets_the_changed_files_and_must_name_the_tests_it_ran(self):
        self.script(self.bin / "own", "#!/bin/sh\necho \"own $*\" >> \"$TEST_LOG\"\n"
                                      "[ -z \"$OWN\" ] || echo \"$OWN\" > \"$AF_RELATED_REPORT\"\nexit ${OWN_EXIT:-0}\n")
        tree = self.project({"a.py": "\n", "a b.py": "\n", "test_a.py": "\n"}, related="own {files}")
        self.put(tree, {"a.py": "x\n", "a b.py": "x\n"})
        self.env["OWN"] = "test_a.py"
        code, report, log = self.related(tree)
        self.assertEqual((code, report["fallback"], report["selected_tests"], log),
                         (0, None, ["test_a.py"], ["own a b.py a.py"]))
        self.assertIn("own 'a b.py' a.py", report["command"])
        for value, reason in (("", "named no test"), ("missing.py", "missing.py, which does not exist")):
            self.env["OWN"] = value
            self.assert_full(tree, reason)
        self.env.update(OWN="", OWN_EXIT="3")
        code, report, log = self.related(tree)
        self.assertEqual((code, report["passed"], len(log)), (3, False, 1))
        self.env.pop("OWN_EXIT")
        self.put(tree, {"uv.lock": "\n"})
        report = self.assert_full(tree, "uv.lock: lock file")
        self.assertEqual(report["command"], "fake-test full")

    def test_a_project_command_may_only_name_tests_inside_the_repository(self):
        outside = self.base / "outside.py"
        outside.write_text("\n")
        self.script(self.bin / "own", '#!/bin/sh\necho own >> "$TEST_LOG"\nprintf "$OWN" > "$AF_RELATED_REPORT"\n')
        tree = self.project({"a.py": "\n", "test_a.py": "\n"}, related="own")
        self.put(tree, {"a.py": "x\n"})
        (tree / "link.py").symlink_to(outside)
        exclude = Path(git(tree, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("link.py\n")  # ignored, so the link is not itself a change
        for value, reason in (("/bin/sh", "/bin/sh, which is outside the repository"),
                              (os.path.relpath(outside, os.path.realpath(tree)), "which is outside the repository"),
                              ("test_a.py\\nlink.py", "link.py, which is outside the repository"),
                              ("\\377.py", "no readable report"), ("a\\000b", "does not exist")):
            with self.subTest(value=value):
                self.env["OWN"] = value
                self.assert_full(tree, reason)

    def test_a_project_command_with_a_misplaced_placeholder_is_refused(self):
        tree = self.project({"a.py": "\n"}, related="own '{files}'")
        self.put(tree, {"a.py": "x\n"})
        result = self.run_af("gate", "test", "--repo", tree, "--flow-id", "rel", "--suite", "related")
        self.assertEqual(result.returncode, 2)
        self.assertIn("{files} must appear once in tests.related", json.loads(result.stdout)["error"])
        self.assertFalse(self.test_log.exists())

    def test_the_related_command_must_be_a_nonempty_string(self):
        for value in ("", "  \n", 5):
            with self.subTest(value=value):
                self.config.write_text(json.dumps({"tests": {"full": "true", "related": value}}))
                result = self.run_af("state", "start", "--repo", self.repo, "--flow-id", "bad", "--base-sha",
                                     git(self.repo, "rev-parse", "HEAD"), "--config", self.config, "--chain", "tdd")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("test commands must be nonempty strings", result.stdout + result.stderr)

    # --- a related run is never the pre-merge full run ---

    def gate(self, tree, suite):
        result = self.run_af("gate", "test", "--repo", tree, "--flow-id", "rel", "--suite", suite)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_related_pass_cannot_be_claimed_as_the_full_suite(self):
        tree = self.vitest()
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 2\n")
        decision = lambda: self.decide(tree, "rel")[1]
        self.assertEqual(decision()["decision"], "blocked")  # no record at all proves nothing
        self.assertIn("run af gate test --suite full", decision()["reasons"][0])
        self.gate(tree, "related")
        self.assertIs(self.files_evidence("rel")[-1]["passed"], True)
        self.assertEqual(decision()["decision"], "blocked")
        self.assertIn("run af gate test --suite full", decision()["reasons"][0])
        self.gate(tree, "full")
        self.assertEqual(decision()["decision"], "merge")
        self.gate(tree, "related")
        self.assertEqual(decision()["decision"], "merge")  # the full run at this commit still stands
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 3\n")
        self.assertEqual(decision()["decision"], "blocked")  # but not for a later commit
        self.test_bin.write_text("#!/bin/sh\nexit 1\n")
        self.run_af("gate", "test", "--repo", tree, "--flow-id", "rel", "--suite", "full")
        self.assertEqual(decision()["decision"], "blocked")

    def test_a_related_run_that_fell_back_is_still_not_the_full_suite(self):
        tree = self.vitest()
        self.commit_file(tree, "rel", "tsconfig.json", "{}\n")
        self.gate(tree, "related")
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "blocked")
        self.install_gh()
        git(self.repo, "remote", "remove", "gh-fixture")
        self.assertEqual(self.gate_merge(tree, "rel")[1]["decision"], "blocked")

    def test_a_high_flow_runs_the_full_suite_once_at_the_final_head(self):
        tree = self.vitest(high=["src/**"])
        decision = lambda: self.decide(tree, "rel")[1]["decision"]
        full_runs = lambda: self.test_log.read_text().splitlines().count("full")
        for number in range(2, 7):  # three writer steps, then two repair rounds
            self.put(tree, {"src/a.ts": f"export const a = {number}\n"})
            self.gate(tree, "related")
            self.commit_file(tree, "rel", "src/a.ts", f"export const a = {number}\n")
            self.assertEqual(decision(), "blocked")
        self.assertEqual(self.test_log.read_text().splitlines(), ["vitest src/a.test.ts"] * 5)
        self.gate(tree, "full")
        self.assertEqual((decision(), decision(), full_runs()), ("ask", "ask", 1))  # one result serves every later check
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 7\n")
        self.assertEqual(decision(), "blocked")  # the old result is not reused for a new HEAD
        self.gate(tree, "full")
        self.assertEqual((decision(), full_runs()), ("ask", 2))

    def test_demonstration_of_a_high_flow_with_three_review_rounds_and_one_full_run(self):
        calls = self.base / "review-calls"
        self.env["REVIEW_CALLS"] = str(calls)
        self.script(self.bin / "pi", '#!/bin/sh\necho call >> "$REVIEW_CALLS"\necho ok\n')
        tree = self.vitest(high=["src/**"], roles={"big_review": [
            {"via": "pi", "provider": "x", "model": "reviewer", "company": "Reviewer Co"}]})
        number = 1
        for steps, verdict in ((3, "fail"), (1, "fail"), (1, "pass")):  # three writer steps, then two repair rounds
            for _ in range(steps):
                number += 1
                self.put(tree, {"src/a.ts": f"export const a = {number}\n"})
                self.gate(tree, "related")
                self.commit_file(tree, "rel", "src/a.ts", f"export const a = {number}\n")
            review = self.run_af("dispatch", "--worktree", tree, "--flow-id", "rel", "--role", "big_review",
                                 "--prompt", "review standards and behavior", "--writer-company", "OpenAI")
            self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
            self.assertEqual(self.decide(tree, "rel", reviews=verdict)[1]["decision"], "blocked")
        self.gate(tree, "full")
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "ask")
        self.assertEqual(calls.read_text().splitlines(), ["call"] * 3)
        self.assertEqual(self.test_log.read_text().splitlines(), ["vitest src/a.test.ts"] * 5 + ["full"])

    def test_focused_runs_or_an_old_full_pass_do_not_prove_the_final_head(self):
        for suites in (["focused"], ["full"]):
            with self.subTest(suites=suites):
                self.setUp()
                tree = self.vitest()
                for suite in suites: self.gate(tree, suite)
                self.commit_file(tree, "rel", "src/a.ts", "export const a = 2\n")
                result = self.decide(tree, "rel")[1]
                self.assertEqual(result["decision"], "blocked")
                self.assertIn("run af gate test --suite full", result["reasons"][0])
                self.gate(tree, "full")
                self.assertEqual(self.decide(tree, "rel")[1]["decision"], "merge")

    def test_an_unreadable_record_blocks_the_merge_decision(self):
        tree = self.vitest()
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 2\n")
        self.gate(tree, "full")
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "merge")
        record, = (self.repo / ".git" / ".af" / "evidence" / "rel").glob("gate-test-*.json")
        record.with_name("gate-test-99999999T999999.json").write_text("{")
        result = self.decide(tree, "rel")[1]
        self.assertEqual(result["decision"], "blocked")
        self.assertIn("run af gate test --suite full", result["reasons"][0])

    def test_a_later_failure_at_the_same_head_undoes_the_full_pass_for_decide_and_remote_merge(self):
        tree = self.vitest()
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 2\n")
        self.install_gh()
        self.gh_pr(git(tree, "rev-parse", "HEAD"))
        self.gate(tree, "full")
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "merge")
        self.env["FAKE_RUN"] = "fail"
        self.assertEqual(self.related(tree)[0], 1)
        for result in (self.decide(tree, "rel")[1], self.gate_merge(tree, "rel")[1]):
            self.assertEqual(result["decision"], "blocked")
            self.assertIn("run af gate test --suite full", result["reasons"][0])
        self.assertFalse(any(call.startswith("pr merge") for call in self.gh_calls()))
        del self.env["FAKE_RUN"]
        self.gate(tree, "related")
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "blocked")  # a related pass does not replace the full run
        self.gate(tree, "full")
        self.assertEqual(self.gate_merge(tree, "rel")[1].get("merge"), "merged")

    def test_a_full_pass_counts_only_for_the_configured_command(self):
        tree = self.vitest()
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 2\n")
        self.gate(tree, "full")
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "merge")
        config = json.loads(self.config.read_text())
        config["tests"]["full"] = "fake-test full more"
        self.config.write_text(json.dumps(config))
        self.run_af("state", "stop", "--repo", self.repo, "--flow-id", "rel")
        refreshed = self.run_af("state", "resume", "--repo", self.repo, "--flow-id", "rel", "--refresh-config")
        self.assertEqual(refreshed.returncode, 0, refreshed.stdout + refreshed.stderr)
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "blocked")
        self.gate(tree, "full")
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "merge")

    def test_a_record_from_an_older_af_asks_for_a_new_full_run(self):
        tree = self.vitest()
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 2\n")
        self.gate(tree, "full")
        record, = (self.repo / ".git" / ".af" / "evidence" / "rel").glob("gate-test-*.json")
        run = json.loads(record.read_text())
        for old in ({key: value for key, value in run.items() if key != "clean_checkout"}, {}, [], None, "text"):
            with self.subTest(old=old):
                record.write_text(json.dumps(old))
                result = self.decide(tree, "rel")[1]
                self.assertEqual(result["decision"], "blocked")
                self.assertIn("run af gate test --suite full", result["reasons"][0])
        record.write_text(json.dumps({key: value for key, value in run.items() if key != "clean_checkout"}))
        self.gate(tree, "full")
        self.assertEqual(self.decide(tree, "rel")[1]["decision"], "merge")

    def test_a_local_merge_reuses_the_full_pass_after_a_related_run_at_the_same_head(self):
        tree = self.vitest()
        self.commit_file(tree, "rel", "src/a.ts", "export const a = 2\n")
        self.install_gh()
        git(self.repo, "remote", "remove", "gh-fixture")
        self.gate(tree, "full")
        self.gate(tree, "related")
        self.env["FAKE_RUN"] = "fail"
        self.assertEqual(self.related(tree)[0], 1)
        self.assertEqual(self.gate_merge(tree, "rel")[1]["decision"], "blocked")  # a later failure is not ignored
        del self.env["FAKE_RUN"]
        self.gate(tree, "full")
        self.gate(tree, "related")
        self.assertEqual(self.gate_merge(tree, "rel")[1].get("merge"), "merged")

    # --- reports, packages and commands that af must not guess about ---

    def test_a_report_with_an_unexpected_structure_runs_the_full_suite(self):
        tree = self.vitest()
        self.put(tree, {"src/a.ts": "export const a = 2\n"})
        for name, value in (("FAKE_RAW", "[]"), ("FAKE_RAW", "null"), ("FAKE_RAW", '{"testResults": [5]}'),
                            ("FAKE_REPORT", '{"success": null}'), ("FAKE_REPORT", '{"success": "false"}'),
                            ("FAKE_REPORT", '{"success": 0}')):
            with self.subTest(name=name, value=value):
                self.env[name] = value
                self.assert_full(tree, "vitest left no readable report")
                del self.env[name]

    def test_a_dart_report_with_an_unexpected_structure_runs_the_full_suite(self):
        tree = self.dart()
        self.put(tree, {"lib/b.dart": "// b\n"})
        for name, value in (("FAKE_RAW", "[]"), ("FAKE_RAW", '{"type": "done", "success": null}'),
                            ("FAKE_RAW", '{"type": "done", "success": "true"}'), ("FAKE_DONE", '{"hidden": null}'),
                            ("FAKE_DONE", '{"skipped": null}'), ("FAKE_DONE", '{"result": null}'),
                            ("FAKE_DONE", '{"result": "unknown"}')):
            with self.subTest(name=name, value=value):
                self.env[name] = value
                self.assert_full(tree, "flutter left no readable report" if name == "FAKE_RAW" else "ran no test")
                del self.env[name]

    def test_a_reported_failure_counts_even_when_the_rest_of_the_report_is_unreadable(self):
        tree = self.dart()
        self.put(tree, {"lib/b.dart": "// b\n"})
        self.env.update(FAKE_RUN="fail", FAKE_EXIT="0", FAKE_RAW="[]")
        self.assert_reported_failure(tree, "flutter")

    def test_a_dart_package_is_named_by_its_pubspec(self):
        extra = {"package.json": json.dumps({"name": "web"}), "test/c_test.dart": "import 'package:app/b.dart';\n"}
        tree = self.dart(extra)
        self.put(tree, {"lib/b.dart": "// b\n"})
        self.assert_selected(tree, ["test/b_test.dart", "test/c_test.dart"], "flutter")
        self.doCleanups()
        self.setUp()
        tree = self.dart({**extra, "pubspec.yaml": "dev_dependencies:\n  flutter_test:\n    sdk: flutter\n"})
        self.put(tree, {"lib/b.dart": "// b\n"})
        self.assert_full(tree, "pubspec.yaml: no package name")

    def test_another_package_may_use_either_name_of_a_package(self):
        for number, line in enumerate(("import 'package:app/b.dart';\n", "import 'web/b';\n")):
            with self.subTest(line=line):
                if number:
                    self.doCleanups()
                    self.setUp()
                tree = self.project({
                    "apps/app/pubspec.yaml": "name: app\ndev_dependencies:\n  flutter_test:\n    sdk: flutter\n",
                    "apps/app/package.json": json.dumps({"name": "web"}), "apps/app/lib/b.dart": "\n",
                    "apps/app/test/b_test.dart": "import '../lib/b.dart';\n",
                    "apps/other/package.json": json.dumps({"name": "other"}), "apps/other/use.dart": line})
                self.put(tree, {"apps/app/lib/b.dart": "// b\n"})
                self.assert_full(tree, "apps/other/use.dart refers to package apps/app")

    def test_any_sign_of_tests_in_a_nested_or_enclosing_package_runs_the_full_suite(self):
        signs = ({"scripts": {"test:unit": "run-them"}}, {"scripts": {"e2e": "playwright test"}},
                 {"scripts": {"check": "node --test"}}, {"scripts": {"ci": "bun test"}}, {"jest": {}},
                 "vitest.config.ts", "playwright.config.ts", ".mocharc.json", "src/x.spec.ts", "__tests__/x.ts")
        for number, sign in enumerate(signs):
            for place in ("nested", "enclosing"):
                with self.subTest(sign=sign, place=place):
                    self.doCleanups()
                    self.setUp()
                    fields, extra = (sign, {}) if isinstance(sign, dict) else ({}, {sign: "\n"})
                    if place == "nested":
                        tree = self.vitest({"tools/gen/package.json": json.dumps({"name": "gen", **fields}),
                                            **{f"tools/gen/{name}": text for name, text in extra.items()}})
                        self.put(tree, {"src/a.ts": "export const a = 2\n"})
                        self.assert_full(tree, "nested package tools/gen has its own tests")
                    else:
                        tree = self.monorepo("\n", root=fields, extra=extra)
                        self.put(tree, {"apps/app/src/a.ts": "x\n"})
                        self.assert_full(tree, "enclosing package . has its own tests")

    def test_a_project_command_must_name_plain_relative_test_files(self):
        self.script(self.bin / "own", '#!/bin/sh\necho own >> "$TEST_LOG"\nprintf "$OWN" > "$AF_RELATED_REPORT"\n')
        tree = self.project({"a.py": "\n", "test_a.py": "\n", "sub/b.py": "\n"}, related="own")
        self.put(tree, {"a.py": "x\n"})
        for value, reason in ((f"{tree}/test_a.py", "which is outside the repository"),
                              ("sub/../test_a.py", "which is outside the repository"),
                              ("sub", "which does not exist"), ("test_a.py/", "which does not exist")):
            with self.subTest(value=value):
                self.env["OWN"] = value
                self.assert_full(tree, reason)

    def test_a_package_run_ignores_the_search_path_of_cd(self):
        tree = self.monorepo("\n")
        self.put(tree, {"apps/app/src/a.ts": "x\n"})
        elsewhere = self.base / "elsewhere"
        self.script(elsewhere / "apps/app/node_modules/.bin/vitest", '#!/bin/sh\necho wrong >> "$TEST_LOG"\n')
        self.env["CDPATH"] = str(elsewhere)
        code, report, log = self.related(tree)
        self.assertEqual((code, report["fallback"], log), (0, None, ["vitest src/a.test.ts"]))

    def test_only_known_wrapper_options_may_come_before_the_command(self):
        good = ("env -i A=1 run", "env -u X -C sub run", "env --unset=X run", "env -uX run", "env -- run", "exec -a n run",
                "command -p run", "nohup run", "time -p run", "nice -n 5 run", "nice -n5 run", "nice --adjustment=5 run",
                "timeout -k 5 -s KILL 20 run", "timeout --signal KILL 20 run", "timeout --foreground 20 run",
                "sudo -E -n -u me run", "sudo -- run", "xargs -0 -n 1 run", "env -i nice -n 5 run", "env -i run --unknown")
        bad = ("env -i", "env -S run", "env -Srun x", "env -P /bin run", "env -iu X run", "env --unknown run", "env -u",
               "env -- ", "exec -z run", "command -v run", "command -V run", "nohup -x run", "builtin -x run",
               "time -o log run", "nice -5 run", "timeout 20", "timeout --unknown 20 run", "timeout --foreground=x 20 run",
               "sudo -Z run", "sudo -s", "sudo -u me", "xargs -x run", "xargs -n 1", "env -i env -P /bin run")
        for commands, accepted in ((good, True), (bad, False)):
            for command in commands:
                with self.subTest(command=command):
                    try:
                        found = related.split_files_command(command.rstrip() + " {files}", "tests.focused") is not None
                    except ValueError:
                        found = False
                    self.assertEqual(found, accepted)


for name in dir(test_gate.GateCommandTests):
    if name.startswith("test_"):
        setattr(RelatedTests, name, None)

if __name__ == "__main__":
    import unittest
    unittest.main()
