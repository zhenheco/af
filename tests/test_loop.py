import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


class AutonomousLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.calls = self.base / "worker-calls"
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home)
        self.env["PATH"] = f"{self.bin}{os.pathsep}{self.env.get('PATH', '')}"
        self.env["WORKER_CALLS"] = str(self.calls)
        self.env.pop("AF_CONFIG", None)
        self.env.pop("AF_NO_HOST", None)
        self.repo = self.base / "project"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test User")
        hooks = self.base / "empty-hooks"
        hooks.mkdir()
        git(self.repo, "config", "core.hooksPath", str(hooks))
        (self.repo / "README.md").write_text("fixture\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "fixture")
        self.write_exe("fake-test", "#!/bin/sh\necho \"suite $1\"\necho \"line two\"\nexit 0\n")
        self.write_exe("pi", "#!/bin/sh\necho call >> \"$WORKER_CALLS\"\necho ok\nexit 0\n")
        self.config = self.base / "af.config.json"
        self.settings = {"tests": {"focused": "fake-test focused", "full": "fake-test full"},
                         "auto_merge": True, "high_risk_paths": [],
                         "roles": {"writer": [{"via": "pi", "provider": "openai", "model": "writer",
                                               "company": "OpenAI"}]}}

    def write_exe(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)

    def run_af(self, *args):
        return subprocess.run([str(ROOT / "bin" / "af"), *map(str, args)], cwd=self.repo, env=self.env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def create_flow(self, flow_id="loop-001", **extra):
        self.config.write_text(json.dumps({**self.settings, **extra}))
        created = self.run_af("worktree", "create", "--repo", self.repo, "--flow-id", flow_id)
        self.assertEqual(created.returncode, 0, created.stderr)
        worktree = Path(json.loads(created.stdout)["path"])
        started = self.run_af("state", "start", "--repo", worktree, "--flow-id", flow_id,
                              "--base-sha", git(worktree, "rev-parse", "HEAD"),
                              "--config", self.config, "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        return worktree

    def evidence(self, flow_id="loop-001"):
        common = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        return common / ".af" / "evidence" / flow_id

    def record(self, flow_id="loop-001"):
        common = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        return json.loads((common / ".af" / "flows" / f"{flow_id}.json").read_text())

    def rows(self, flow_id="loop-001"):
        lines = (self.evidence(flow_id) / "decisions.tsv").read_text().splitlines()
        self.assertEqual(lines[0], "ts\tkind\tresult\treason\thead")
        return [line.split("\t") for line in lines[1:]]

    def repair(self, worktree, issue="finding-1", *extra):
        return self.run_af("repair", "--worktree", worktree, "--flow-id", "loop-001", "--issue", issue, *extra)

    def commit_change(self, worktree):
        (worktree / "feature.txt").write_text("feature\n")
        git(worktree, "add", "feature.txt")
        git(worktree, "commit", "-qm", "feature")

    def run_full(self, worktree):
        """Record the passing full suite that `--tests pass` needs at the current tip."""
        tested = self.run_af("gate", "test", "--repo", worktree, "--flow-id", "loop-001", "--suite", "full")
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)

    # Feature 1: per-issue repair cap

    def test_repair_counts_attempts_then_demands_escalation(self):
        worktree = self.create_flow(max_repair_attempts=2)
        first = self.repair(worktree)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout),
                         {"issue": "finding-1", "attempt": 1, "remaining": 1, "escalate": False})
        second = json.loads(self.repair(worktree).stdout)
        self.assertEqual((second["attempt"], second["remaining"], second["escalate"]), (2, 0, True))
        refused = self.repair(worktree)
        self.assertEqual(refused.returncode, 5)
        output = json.loads(refused.stdout)
        self.assertTrue(output["escalate"])
        self.assertIn("issue finding-1 failed 2 repairs", output["reason"])
        self.assertIn("--escalated-by", output["reason"])
        self.assertEqual(self.record()["repairs"]["finding-1"]["attempts"], 2)

    def test_escalation_opens_one_new_window_then_blocks_for_the_owner(self):
        worktree = self.create_flow(max_repair_attempts=1, max_escalations=1)
        self.assertEqual(self.repair(worktree).returncode, 0)
        self.assertEqual(self.repair(worktree).returncode, 5)
        missing = self.repair(worktree, "finding-1", "--escalated-by", "opus")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("--diagnosis", missing.stderr)
        absent = self.repair(worktree, "finding-1", "--escalated-by", "opus", "--diagnosis", self.base / "nope.md")
        self.assertNotEqual(absent.returncode, 0)
        outside = self.base / "diagnosis.md"
        outside.write_text("root cause\n")
        rejected = self.repair(worktree, "finding-1", "--escalated-by", "opus", "--diagnosis", outside)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("evidence", rejected.stderr)
        diagnosis = self.evidence() / "diagnosis.md"
        diagnosis.write_text("root cause\n")
        escalated = self.repair(worktree, "finding-1", "--escalated-by", "opus", "--diagnosis", diagnosis)
        self.assertEqual(escalated.returncode, 0, escalated.stderr)
        self.assertEqual(json.loads(escalated.stdout)["attempt"], 2)
        entry = self.record()["repairs"]["finding-1"]
        self.assertEqual(entry["attempts"], 2)
        self.assertEqual(entry["escalations"][0]["by"], "opus")
        self.assertEqual(entry["escalations"][0]["diagnosis"], str(diagnosis.resolve()))
        self.assertIn("at", entry["escalations"][0])
        for extra in ((), ("--escalated-by", "fable", "--diagnosis", diagnosis)):
            blocked = self.repair(worktree, "finding-1", *extra)
            self.assertEqual(blocked.returncode, 5)
            output = json.loads(blocked.stdout)
            self.assertTrue(output["blocked"])
            self.assertIn("needs the owner", output["reason"])
        self.assertEqual(self.record()["repairs"]["finding-1"]["attempts"], 2)
        self.assertEqual(len(self.record()["repairs"]["finding-1"]["escalations"]), 1)

    def test_repair_defaults_to_three_attempts_and_tracks_issues_separately(self):
        worktree = self.create_flow()
        for _ in range(3):
            self.assertEqual(self.repair(worktree).returncode, 0)
        self.assertEqual(self.repair(worktree).returncode, 5)
        other = self.repair(worktree, "finding-2")
        self.assertEqual(json.loads(other.stdout)["attempt"], 1)

    def test_repair_rejects_unsafe_issue_keys(self):
        worktree = self.create_flow()
        bad = self.repair(worktree, "../x")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("issue", bad.stderr)
        self.assertNotIn("repairs", self.record())

    def test_repair_calls_are_logged_as_decisions(self):
        worktree = self.create_flow(max_repair_attempts=1)
        self.repair(worktree)
        self.repair(worktree)
        rows = self.rows()
        self.assertEqual([row[1] for row in rows], ["repair", "repair"])
        self.assertEqual(rows[0][2], "attempt 1")
        self.assertEqual(rows[1][2], "escalate")
        self.assertEqual(rows[0][4], git(worktree, "rev-parse", "HEAD"))

    # Feature 2: per-flow dispatch budget

    def test_dispatch_counts_calls_and_refuses_at_the_budget(self):
        worktree = self.create_flow(max_dispatches=2)
        for expected in (1, 2):
            result = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                                 "--role", "writer", "--prompt", "do it")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.record()["dispatches"], expected)
        refused = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                              "--role", "writer", "--prompt", "do it")
        self.assertEqual(refused.returncode, 77)
        output = json.loads(refused.stdout)
        self.assertTrue(output["budget_exhausted"])
        self.assertEqual((output["dispatches"], output["max_dispatches"]), (2, 2))
        self.assertEqual(len(self.calls.read_text().splitlines()), 2)
        self.assertEqual(self.record()["dispatches"], 2)

    def test_dispatch_has_no_budget_override(self):
        worktree = self.create_flow(max_dispatches=1)
        result = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                             "--role", "writer", "--prompt", "do it", "--budget-override")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.calls.exists())

    # Feature 3: evidence and decision log

    def test_gate_test_writes_evidence_and_a_decision_row(self):
        worktree = self.create_flow()
        result = self.run_af("gate", "test", "--repo", worktree, "--flow-id", "loop-001", "--suite", "focused")
        self.assertEqual(result.returncode, 0, result.stderr)
        files = sorted(self.evidence().glob("gate-test-*.json"))
        self.assertEqual(len(files), 1)
        evidence = json.loads(files[0].read_text())
        self.assertEqual(evidence["command"], "fake-test focused")
        self.assertEqual(evidence["scope"], "focused")
        self.assertEqual(evidence["exit_status"], 0)
        self.assertIsInstance(evidence["duration_seconds"], float)
        self.assertEqual(evidence["output_tail"], ["suite focused", "line two"])
        self.assertEqual(evidence["head"], git(worktree, "rev-parse", "HEAD"))
        self.assertEqual(self.rows()[0][1:3], ["gate-test", "pass"])

    def test_gate_test_keeps_only_the_last_200_output_lines(self):
        self.write_exe("fake-test", "#!/bin/sh\ni=0\nwhile [ $i -lt 250 ]; do echo line$i; i=$((i+1)); done\nexit 1\n")
        worktree = self.create_flow()
        result = self.run_af("gate", "test", "--repo", worktree, "--flow-id", "loop-001", "--suite", "full")
        self.assertEqual(result.returncode, 1)
        evidence = json.loads(next(self.evidence().glob("gate-test-*.json")).read_text())
        self.assertEqual(len(evidence["output_tail"]), 200)
        self.assertEqual(evidence["output_tail"][-1], "line249")
        self.assertEqual(self.rows()[0][1:3], ["gate-test", "fail"])

    def test_decide_and_host_decisions_are_logged_with_sanitized_fields(self):
        worktree = self.create_flow()
        decided = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                              "--tests", "fail", "--reviews", "pass")
        self.assertEqual(decided.returncode, 2)
        host = self.run_af("decision", "--worktree", worktree, "--flow-id", "loop-001",
                           "--what", "skip\tflaky", "--why", "known\nupstream bug")
        self.assertEqual(host.returncode, 0, host.stderr)
        rows = self.rows()
        self.assertEqual(rows[0][1:4], ["gate-decide", "blocked", "tests and reviews must pass"])
        self.assertEqual(rows[1][1:4], ["host", "skip flaky", "known upstream bug"])
        self.assertTrue(all(len(row) == 5 for row in rows))

    def test_gate_merge_result_is_logged(self):
        worktree = self.create_flow()
        merged = self.run_af("gate", "merge", "--repo", worktree, "--flow-id", "loop-001",
                             "--tests", "pending", "--reviews", "pass")
        self.assertEqual(merged.returncode, 2)
        self.assertEqual(self.rows()[0][1:3], ["gate-merge", "blocked"])

    # Feature 4: reflection gate

    def test_decide_blocks_until_reflection_is_recorded(self):
        worktree = self.create_flow()
        self.commit_change(worktree)
        self.run_full(worktree)
        blocked = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                              "--tests", "pass", "--reviews", "pass")
        self.assertEqual(blocked.returncode, 2)
        self.assertEqual(json.loads(blocked.stdout)["reasons"], ["no reflection recorded: run af reflect"])
        reflected = self.run_af("reflect", "--worktree", worktree, "--flow-id", "loop-001",
                                "--lesson", "fixtures drift", "--proposal", "pin fixtures", "--proposal", "add check")
        self.assertEqual(reflected.returncode, 0, reflected.stderr)
        local = (self.evidence() / "lessons.md").read_text()
        for text in ("loop-001", "fixtures drift", "pin fixtures", "add check"):
            self.assertIn(text, local)
        self.assertIn("fixtures drift", (self.home / ".config" / "af" / "lessons.md").read_text())
        merged = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                             "--tests", "pass", "--reviews", "pass")
        self.assertEqual(merged.returncode, 0, merged.stdout)
        self.assertEqual(json.loads(merged.stdout)["decision"], "merge")

    def test_reflection_appends_to_configured_global_lessons(self):
        lessons = self.base / "deep" / "lessons.md"
        worktree = self.create_flow(lessons_path=str(lessons))
        for lesson in ("first", "second"):
            self.assertEqual(self.run_af("reflect", "--worktree", worktree, "--flow-id", "loop-001",
                                         "--lesson", lesson).returncode, 0)
        text = lessons.read_text()
        self.assertLess(text.index("first"), text.index("second"))
        self.assertEqual((self.evidence() / "lessons.md").read_text().count("## "), 2)

    def test_reflection_requirement_can_be_disabled(self):
        worktree = self.create_flow(require_reflection=False)
        self.commit_change(worktree)
        self.run_full(worktree)
        decided = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                              "--tests", "pass", "--reviews", "pass")
        self.assertEqual(json.loads(decided.stdout)["decision"], "merge")

    def test_failing_tests_still_win_over_missing_reflection(self):
        worktree = self.create_flow()
        decided = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                              "--tests", "fail", "--reviews", "pass")
        self.assertEqual(json.loads(decided.stdout)["reasons"], ["tests and reviews must pass"])

    # Feature 5: resumable status

    def test_status_reports_loop_state_and_old_records_still_load(self):
        worktree = self.create_flow(max_dispatches=7)
        status = self.run_af("state", "status", "--repo", worktree, "--flow-id", "loop-001")
        self.assertEqual(status.returncode, 0, status.stderr)
        output = json.loads(status.stdout)
        self.assertEqual((output["repairs"], output["dispatches"], output["max_dispatches"]), ({}, 0, 7))
        self.assertEqual(output["evidence_dir"], str(self.evidence()))
        self.repair(worktree)
        output = json.loads(self.run_af("state", "status", "--repo", worktree, "--flow-id", "loop-001").stdout)
        self.assertEqual(output["repairs"]["finding-1"]["attempts"], 1)

    def test_new_config_fields_are_validated(self):
        for index, (field, value) in enumerate((("max_repair_attempts", 0), ("max_escalations", -1),
                                                ("max_dispatches", True), ("require_reflection", "yes"),
                                                ("lessons_path", 3), ("lessons_path", "relative/lessons.md"))):
            self.config.write_text(json.dumps({**self.settings, field: value}))
            flow_id = f"bad-{index}"
            created = self.run_af("worktree", "create", "--repo", self.repo, "--flow-id", flow_id)
            worktree = Path(json.loads(created.stdout)["path"])
            started = self.run_af("state", "start", "--repo", worktree, "--flow-id", flow_id,
                                  "--base-sha", git(worktree, "rev-parse", "HEAD"),
                                  "--config", self.config, "--chain", "tdd")
            self.assertNotEqual(started.returncode, 0, field)
            self.assertIn(field, started.stderr)

    # Review fixes

    def write_record(self, data, flow_id="loop-001"):
        common = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        (common / ".af" / "flows" / f"{flow_id}.json").write_text(json.dumps(data))

    def test_log_decision_warns_instead_of_failing_silently(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from loop import log_decision; "
                  "log_decision(sys.argv[2], 'x-1', 'k', 'r', 'why')")
        result = subprocess.run(["python3", "-c", script, str(ROOT / "lib"), str(self.base / "not-a-repo")],
                                env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning", result.stderr)

    def test_repair_rejects_an_issue_key_with_a_trailing_newline(self):
        worktree = self.create_flow()
        bad = self.repair(worktree, "finding-1\n")
        self.assertEqual(bad.returncode, 2)
        self.assertNotIn("repairs", self.record())

    def test_reflection_text_cannot_forge_sections(self):
        lessons = self.base / "shared" / "lessons.md"
        worktree = self.create_flow(lessons_path=str(lessons))
        result = self.run_af("reflect", "--worktree", worktree, "--flow-id", "loop-001",
                             "--lesson", "real\n## forged\nmore", "--proposal", "p\n# also forged")
        self.assertEqual(result.returncode, 0, result.stderr)
        for text in ((self.evidence() / "lessons.md").read_text(), lessons.read_text()):
            headings = [line for line in text.splitlines() if line.startswith("#")]
            self.assertEqual(len(headings), 1, text)
            self.assertIn("real ## forged more", text)

    def test_reflection_requires_a_nonempty_lesson(self):
        worktree = self.create_flow()
        self.commit_change(worktree)
        self.run_full(worktree)
        blank = self.run_af("reflect", "--worktree", worktree, "--flow-id", "loop-001", "--lesson", "  \n")
        self.assertNotEqual(blank.returncode, 0)
        self.evidence().mkdir(parents=True, exist_ok=True)
        (self.evidence() / "lessons.md").write_text("")
        decided = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                              "--tests", "pass", "--reviews", "pass")
        self.assertEqual(json.loads(decided.stdout)["reasons"], ["no reflection recorded: run af reflect"])

    def test_parallel_decisions_write_one_header(self):
        worktree = self.create_flow()
        procs = [subprocess.Popen([str(ROOT / "bin" / "af"), "decision", "--worktree", str(worktree),
                                   "--flow-id", "loop-001", "--what", f"w{i}", "--why", "y"],
                                  cwd=self.repo, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                 for i in range(12)]
        self.assertEqual([proc.wait() for proc in procs], [0] * 12)
        self.assertEqual(len(self.rows()), 12)

    def test_reflection_writes_shared_lessons_before_local(self):
        blocker = self.base / "blocker"
        blocker.write_text("a file, not a directory\n")
        worktree = self.create_flow(lessons_path=str(blocker / "lessons.md"))
        result = self.run_af("reflect", "--worktree", worktree, "--flow-id", "loop-001", "--lesson", "x")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.evidence() / "lessons.md").exists())

    def test_escalation_is_refused_while_attempts_remain(self):
        worktree = self.create_flow(max_repair_attempts=2)
        self.assertEqual(self.repair(worktree).returncode, 0)
        self.evidence().mkdir(parents=True, exist_ok=True)
        diagnosis = self.evidence() / "diagnosis.md"
        diagnosis.write_text("cause\n")
        early = self.repair(worktree, "finding-1", "--escalated-by", "opus", "--diagnosis", diagnosis)
        self.assertNotEqual(early.returncode, 0)
        self.assertIn("attempts remain", early.stderr)
        self.assertEqual(self.record()["repairs"]["finding-1"].get("escalations", []), [])
        self.assertEqual(self.record()["repairs"]["finding-1"]["attempts"], 1)

    def test_a_new_flow_does_not_inherit_stale_evidence(self):
        self.evidence().mkdir(parents=True)
        (self.evidence() / "lessons.md").write_text("\n## old loop-001\n\nLesson: stale\n")
        (self.evidence() / "decisions.tsv").write_text("ts\tkind\tresult\treason\thead\nold\thost\tx\ty\tz\n")
        worktree = self.create_flow()
        self.commit_change(worktree)
        self.run_full(worktree)
        self.assertFalse((self.evidence() / "lessons.md").exists())
        decided = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                              "--tests", "pass", "--reviews", "pass")
        self.assertEqual(json.loads(decided.stdout)["reasons"], ["no reflection recorded: run af reflect"])
        self.assertEqual([row[1] for row in self.rows()], ["gate-test", "gate-decide"])

    def test_dispatch_waiting_on_quota_does_not_spend_the_budget(self):
        self.write_exe("pi", "#!/bin/sh\necho call >> \"$WORKER_CALLS\"\nexit 75\n")
        worktree = self.create_flow(max_dispatches=1)
        waiting = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                              "--role", "writer", "--prompt", "do it")
        self.assertEqual(waiting.returncode, 75, waiting.stdout + waiting.stderr)
        self.assertEqual(self.record().get("dispatches", 0), 0)

    def test_flows_started_before_the_reflection_gate_are_not_blocked(self):
        worktree = self.create_flow()
        self.commit_change(worktree)
        self.run_full(worktree)
        old = self.record()
        old.pop("require_reflection", None)
        self.write_record(old)
        decided = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                              "--tests", "pass", "--reviews", "pass")
        self.assertEqual(json.loads(decided.stdout)["decision"], "merge", decided.stdout)

    # Second review fixes

    def test_worker_exit_77_is_not_reported_as_budget_exhausted(self):
        self.write_exe("pi", "#!/bin/sh\necho call >> \"$WORKER_CALLS\"\nexit 77\n")
        worktree = self.create_flow(max_dispatches=5)
        result = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                             "--role", "writer", "--prompt", "do it")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        output = json.loads(result.stdout)
        self.assertNotIn("budget_exhausted", output)
        self.assertEqual(output["attempts"][0]["exit_status"], 77)

    def test_worker_exit_on_any_af_reserved_code_is_reported_as_1(self):
        # quota_stop moved off 75 so a worker's own 75 reaches the generic failure path
        worktree = self.create_flow(max_dispatches=20, quota_stop={"exit_statuses": [99]})
        for code in (2, 3, 4, 5, 75, 76, 77, 124):
            with self.subTest(code=code):
                self.write_exe("pi", f"#!/bin/sh\nexit {code}\n")
                result = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                                     "--role", "writer", "--prompt", "do it")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual(output["attempts"][0]["exit_status"], code)
                self.assertFalse(output["attempts"][0]["timed_out"])
        self.write_exe("pi", "#!/bin/sh\nexit 9\n")
        other = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                            "--role", "writer", "--prompt", "do it")
        self.assertEqual(other.returncode, 9, other.stdout + other.stderr)

    def test_review_dispatches_do_not_spend_the_writer_budget(self):
        roles = {**self.settings["roles"],
                 "big_review": [{"via": "pi", "provider": "x", "model": "reviewer", "company": "Reviewer Co"}]}
        worktree = self.create_flow(max_dispatches=1, roles=roles)
        for _ in range(3):
            review = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                                 "--role", "big_review", "--prompt", "review it", "--writer-company", "OpenAI")
            self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
        self.assertEqual(self.record().get("dispatches", 0), 0)
        writer = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                             "--role", "writer", "--prompt", "do it")
        self.assertEqual(writer.returncode, 0, writer.stdout + writer.stderr)
        self.assertEqual(self.record()["dispatches"], 1)
        refused = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                              "--role", "writer", "--prompt", "do it")
        self.assertEqual(refused.returncode, 77)
        review = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                             "--role", "big_review", "--prompt", "review it", "--writer-company", "OpenAI")
        self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
        self.assertEqual(self.record()["dispatches"], 1)

    def review_roles(self):
        return {**self.settings["roles"],
                "big_review": [{"via": "pi", "provider": "x", "model": "reviewer", "company": "Reviewer Co"}]}

    def test_review_waiting_on_quota_gives_back_no_writer_dispatch(self):
        worktree = self.create_flow(max_dispatches=5, roles=self.review_roles())
        writer = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                             "--role", "writer", "--prompt", "do it")
        self.assertEqual(writer.returncode, 0, writer.stdout + writer.stderr)
        self.assertEqual(self.record()["dispatches"], 1)
        self.write_exe("pi", "#!/bin/sh\nexit 75\n")
        review = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                             "--role", "big_review", "--prompt", "review it", "--writer-company", "OpenAI")
        self.assertEqual(review.returncode, 75, review.stdout + review.stderr)
        self.assertEqual(json.loads(review.stdout)["status"], "waiting_for_quota")
        self.assertEqual(self.record()["dispatches"], 1)

    def test_review_worker_exit_124_is_reported_as_1_not_timeout(self):
        worktree = self.create_flow(roles=self.review_roles())
        self.write_exe("pi", "#!/bin/sh\nexit 124\n")
        review = self.run_af("dispatch", "--worktree", worktree, "--flow-id", "loop-001",
                             "--role", "big_review", "--prompt", "review it", "--writer-company", "OpenAI")
        self.assertEqual(review.returncode, 1, review.stdout + review.stderr)
        attempt = json.loads(review.stdout)["attempts"][0]
        self.assertEqual((attempt["exit_status"], attempt["timed_out"]), (124, False))

    def test_gate_test_runs_nothing_when_evidence_cannot_be_written(self):
        worktree = self.create_flow()
        self.evidence().mkdir(parents=True)
        (self.evidence() / "decisions.tsv").write_text("ts\tkind\tresult\treason\thead\n")
        started = self.base / "suite-started"
        self.write_exe("fake-test", f"#!/bin/sh\ntouch '{started}'\n")
        self.evidence().chmod(0o555)
        self.addCleanup(self.evidence().chmod, 0o755)
        result = self.run_af("gate", "test", "--repo", worktree, "--flow-id", "loop-001", "--suite", "focused")
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(result.stdout)
        self.assertFalse(report["passed"])
        self.assertIn("nothing ran", report["error"])
        self.assertFalse(started.exists())
        self.assertEqual(self.rows()[0][1:3], ["gate-test", "fail"])

    def test_decide_reads_lessons_that_are_not_utf8(self):
        worktree = self.create_flow()
        self.commit_change(worktree)
        self.run_full(worktree)
        self.evidence().mkdir(parents=True, exist_ok=True)
        (self.evidence() / "lessons.md").write_bytes(b"\n## loop-001 \xff\xfe\n\nLesson: real lesson\n")
        decided = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "loop-001",
                              "--tests", "pass", "--reviews", "pass")
        self.assertEqual(decided.returncode, 0, decided.stdout + decided.stderr)
        self.assertEqual(json.loads(decided.stdout)["decision"], "merge")

    def test_repair_rejects_a_blank_escalated_by(self):
        worktree = self.create_flow(max_repair_attempts=1)
        self.assertEqual(self.repair(worktree).returncode, 0)
        self.evidence().mkdir(parents=True, exist_ok=True)
        diagnosis = self.evidence() / "diagnosis.md"
        diagnosis.write_text("cause\n")
        blank = self.repair(worktree, "finding-1", "--escalated-by", "  ", "--diagnosis", diagnosis)
        self.assertEqual(blank.returncode, 2, blank.stdout)
        self.assertIn("--escalated-by", blank.stderr)
        self.assertEqual(self.record()["repairs"]["finding-1"]["escalations"], [])

    def test_repair_refuses_a_flow_that_is_not_active(self):
        worktree = self.create_flow()
        stopped = self.run_af("state", "stop", "--repo", worktree, "--flow-id", "loop-001")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        refused = self.repair(worktree)
        self.assertEqual(refused.returncode, 2, refused.stdout)
        self.assertIn("not active", refused.stderr)
        self.assertNotIn("repairs", self.record())

    def test_a_symlinked_stale_evidence_directory_is_unlinked_not_followed(self):
        target = self.base / "elsewhere"
        target.mkdir()
        (target / "keep.txt").write_text("keep\n")
        self.evidence().parent.mkdir(parents=True)
        self.evidence().symlink_to(target)
        self.create_flow()
        self.assertFalse(self.evidence().is_symlink())
        self.assertTrue((target / "keep.txt").is_file())

    def test_gate_merge_is_blocked_while_reflection_is_missing(self):
        worktree = self.create_flow()
        self.commit_change(worktree)
        self.run_full(worktree)
        merged = self.run_af("gate", "merge", "--repo", worktree, "--flow-id", "loop-001",
                             "--tests", "pass", "--reviews", "pass")
        self.assertEqual(merged.returncode, 2, merged.stdout)
        output = json.loads(merged.stdout)
        self.assertEqual((output["decision"], output["reasons"]),
                         ("blocked", ["no reflection recorded: run af reflect"]))
        self.assertTrue(worktree.is_dir())
        self.assertEqual(self.rows()[-1][1:3], ["gate-merge", "blocked"])


if __name__ == "__main__":
    unittest.main()
