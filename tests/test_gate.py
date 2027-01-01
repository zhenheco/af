import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
WAIT = 60  # generous limit for an event; never the thing that decides an order

# Runs `af` with known signal handling; the test timeout passes the moment the file `expire` exists, not after a guessed time.
GATE_DRIVER = """
import os, signal, sys, time, types
lib, expire, grace, ignored = sys.argv[1:5]
for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGINT):
    default = signal.default_int_handler if number == signal.SIGINT else signal.SIG_DFL
    signal.signal(number, signal.SIG_IGN if str(int(number)) == ignored else default)
sys.path.insert(0, lib)
import af, gate
if expire: gate.time = types.SimpleNamespace(monotonic=lambda: time.monotonic() + 1e6 * os.path.exists(expire))
if grace: gate.STOP_GRACE_SECONDS = float(grace)
sys.exit(af.main(sys.argv[5:]))
"""

# A child that starts a grandchild. Each writes its pid once its signal handling is in place, and lives until told to end.
PROCESS_TREE = """
import os, pathlib, signal, subprocess, sys, time
folder, role, mode = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def write(name, text=""):
    (folder / (name + ".tmp")).write_text(text)
    os.replace(folder / (name + ".tmp"), folder / name)
def wait_for(name):
    while not (folder / name).exists(): time.sleep(0.05)
def stop(number, _):
    write(role + ".signal", str(int(number)))
    if mode == "cleanup" and role == "child":
        write("stopping")
        wait_for("go")
        for _ in range(150): print("x" * 2000)
        print("cleaned up", flush=True)
        write("cleaned")
    os._exit(0)
for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
    if mode == "stubborn": signal.signal(number, signal.SIG_IGN)
    elif signal.getsignal(number) != signal.SIG_IGN: signal.signal(number, stop)
print(role, "started", flush=True)
write(role + ".pid", str(os.getpid()))
if role == "child":
    subprocess.Popen([sys.executable, __file__, str(folder), "grandchild", mode], start_new_session=mode == "escaped")
wait_for("finish")
print(role, "finished", flush=True)
"""


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


class GateCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.test_log = self.base / "test-log"
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home)
        self.env["PATH"] = f"{self.bin}{os.pathsep}{self.env.get('PATH', '')}"
        self.env["TEST_LOG"] = str(self.test_log)
        self.env.pop("AF_CONFIG", None)
        self.repo = self.base / "project"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test User")
        self.hooks = self.base / "empty-hooks"
        self.hooks.mkdir()
        git(self.repo, "config", "core.hooksPath", str(self.hooks))
        (self.repo / "README.md").write_text("fixture\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "fixture")
        self.test_bin = self.bin / "fake-test"
        self.test_bin.write_text("#!/bin/sh\necho \"$1\" >> \"$TEST_LOG\"\nexit 0\n")
        self.test_bin.chmod(0o755)
        self.config = self.base / "af.config.json"
        self.config.write_text(json.dumps({"tests": {
            "focused": "fake-test focused", "full": "fake-test full"
        }, "require_reflection": False, "auto_merge": True, "high_risk_paths": []}))

    def fake_gitleaks(self, exit_code=0):
        path = self.bin / "gitleaks"
        path.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$TEST_LOG\"\nexit {exit_code}\n")
        path.chmod(0o755)
        return path

    def disable_gitleaks(self):
        tools = self.base / "no-gitleaks"
        tools.mkdir(exist_ok=True)
        for name in ("bash", "python3", "git", "dirname", "env"):
            (tools / name).symlink_to(shutil.which(name))
        self.env["PATH"] = f"{self.bin}{os.pathsep}{tools}"

    def run_af(self, *args):
        return subprocess.run([str(ROOT / "bin" / "af"), *args], cwd=self.repo, env=self.env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def create_flow(self, flow_id, *extra):
        created = self.run_af("worktree", "create", "--repo", self.repo,
                              "--flow-id", flow_id, *extra)
        self.assertEqual(created.returncode, 0, created.stderr)
        worktree = Path(json.loads(created.stdout)["path"])
        started = self.run_af("state", "start", "--repo", worktree, "--flow-id", flow_id,
                              "--base-sha", git(worktree, "rev-parse", "HEAD"),
                              "--config", self.config, "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        return worktree

    def test_commit_fails_closed_when_recorded_config_changes(self):
        worktree = self.create_flow("gate-config-change")
        self.config.write_text(json.dumps({"require_reflection": False, "auto_merge": True, "high_risk_paths": []}))
        (worktree / "change.txt").write_text("change\n")
        committed = self.run_af("gate", "commit", "--repo", worktree, "--flow-id", "gate-config-change",
                                "--message", "change", "--paths", "change.txt")
        self.assertNotEqual(committed.returncode, 0)
        self.assertIn("config changed since flow start", committed.stderr)
        self.assertEqual(git(worktree, "rev-list", "--count", "HEAD"), git(self.repo, "rev-list", "--count", "HEAD"))

    def test_runs_the_configured_focused_and_full_test_commands(self):
        worktree = self.create_flow("gate-tests")
        for suite in ("focused", "full"):
            result = self.run_af("gate", "test", "--repo", worktree, "--flow-id", "gate-tests",
                                 "--suite", suite)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["suite"], suite)
            self.assertNotIn("stdout", report)
            self.assertNotIn("stderr", report)
        self.assertEqual(self.test_log.read_text().splitlines(), ["focused", "full"])

    def test_test_and_decision_require_a_recorded_flow(self):
        test = self.run_af("gate", "test", "--repo", self.repo, "--config", self.config, "--suite", "focused")
        decision = self.run_af("gate", "decide", "--repo", self.repo, "--config", self.config,
                               "--base", git(self.repo, "rev-parse", "HEAD"),
                               "--tests", "pass", "--reviews", "pass")
        self.assertNotEqual(test.returncode, 0)
        self.assertNotEqual(decision.returncode, 0)

    def test_invalid_global_config_blocks_gate_decision_with_exit_two(self):
        worktree = self.create_flow("gate-invalid-global")
        global_config = self.home / ".config" / "af" / "af.config.json"
        global_config.parent.mkdir(parents=True)
        global_config.write_text("{")

        result = self.run_af("gate", "decide", "--repo", worktree,
                             "--flow-id", "gate-invalid-global", "--tests", "pass", "--reviews", "pass")

        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["decision"], "blocked")
        self.assertIn("invalid global config", report["reasons"][0])

    def test_broken_global_baseline_symlink_blocks_gate_decision(self):
        worktree = self.create_flow("gate-broken-global")
        global_config = self.home / ".config" / "af" / "af.config.json"
        global_config.parent.mkdir(parents=True)
        global_config.symlink_to(self.base / "unmounted" / "af.config.json")

        result = self.run_af("gate", "decide", "--repo", worktree,
                             "--flow-id", "gate-broken-global", "--tests", "pass", "--reviews", "pass")

        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["decision"], "blocked")
        self.assertIn("invalid global config", report["reasons"][0])

    def test_broken_global_parent_symlink_blocks_gate_decision(self):
        worktree = self.create_flow("gate-broken-global-parent")
        config_dir = self.home / ".config"
        config_dir.mkdir()
        (config_dir / "af").symlink_to(self.base / "unmounted" / "dotfiles" / "af")

        result = self.run_af("gate", "decide", "--repo", worktree,
                             "--flow-id", "gate-broken-global-parent", "--tests", "pass", "--reviews", "pass")

        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["decision"], "blocked")
        self.assertIn("invalid global config", report["reasons"][0])

    def test_unreadable_global_parent_blocks_gate_decision(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read a mode-000 directory")
        worktree = self.create_flow("gate-unreadable-global-parent")
        global_config = self.home / ".config" / "af" / "af.config.json"
        global_config.parent.mkdir(parents=True)
        global_config.write_text(json.dumps({"high_risk_paths": ["*"]}))
        original_mode = global_config.parent.stat().st_mode & 0o777
        self.addCleanup(global_config.parent.chmod, original_mode)
        global_config.parent.chmod(0)

        result = self.run_af("gate", "decide", "--repo", worktree,
                             "--flow-id", "gate-unreadable-global-parent", "--tests", "pass", "--reviews", "pass")

        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["decision"], "blocked")
        self.assertIn("invalid global config", report["reasons"][0])

    def test_invalid_utf8_global_config_blocks_gate_decision(self):
        global_config = self.home / ".config" / "af" / "af.config.json"
        global_config.parent.mkdir(parents=True)
        global_config.write_text(json.dumps({"high_risk_paths": ["billing/"]}))
        created = self.run_af("worktree", "create", "--repo", self.repo,
                              "--flow-id", "gate-utf8-global")
        self.assertEqual(created.returncode, 0, created.stderr)
        worktree = Path(json.loads(created.stdout)["path"])
        started = self.run_af("state", "start", "--repo", worktree, "--flow-id", "gate-utf8-global",
                              "--base-sha", git(worktree, "rev-parse", "HEAD"),
                              "--config", global_config, "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        global_config.write_bytes(b"\xff\xfe invalid utf-8")

        result = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "gate-utf8-global",
                             "--tests", "pass", "--reviews", "pass")

        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["decision"], "blocked")
        self.assertIn("invalid global config", report["reasons"][0])

    def test_global_baseline_asks_for_billing_but_merges_readme(self):
        global_config = self.home / ".config" / "af" / "af.config.json"
        global_config.parent.mkdir(parents=True)
        global_config.write_text(json.dumps({"high_risk_paths": ["billing/"]}))

        billing = self.create_flow("gate-global-billing")
        (billing / "billing").mkdir()
        (billing / "billing" / "charge.py").write_text("value = 1\n")
        committed = self.run_af("gate", "commit", "--repo", billing, "--flow-id", "gate-global-billing",
                                "--message", "add billing change", "--paths", "billing/charge.py")
        self.assertEqual(committed.returncode, 0, committed.stderr)
        self.run_full(billing, "gate-global-billing")
        decision = self.run_af("gate", "decide", "--repo", billing, "--flow-id", "gate-global-billing",
                               "--tests", "pass", "--reviews", "pass")
        self.assertEqual(decision.returncode, 0, decision.stderr)
        report = json.loads(decision.stdout)
        self.assertEqual(report["decision"], "ask")
        self.assertEqual(report["high_risk_paths"], ["billing/charge.py"])

        readme = self.create_flow("gate-global-readme")
        (readme / "README.md").write_text("documentation\n")
        committed = self.run_af("gate", "commit", "--repo", readme, "--flow-id", "gate-global-readme",
                                "--message", "update readme", "--paths", "README.md")
        self.assertEqual(committed.returncode, 0, committed.stderr)
        self.run_full(readme, "gate-global-readme")
        decision = self.run_af("gate", "decide", "--repo", readme, "--flow-id", "gate-global-readme",
                               "--tests", "pass", "--reviews", "pass")
        self.assertEqual(decision.returncode, 0, decision.stderr)
        report = json.loads(decision.stdout)
        self.assertEqual(report["decision"], "merge")
        self.assertEqual(report["high_risk_paths"], [])

    def test_global_pattern_negation_cannot_reinclude_below_ignored_directory(self):
        global_config = self.home / ".config" / "af" / "af.config.json"
        global_config.parent.mkdir(parents=True)
        cases = (
            ("file", ["scripts/ci*"], ["!scripts/ci-local.sh"], "merge", []),
            ("directory", ["scripts/"], ["!scripts/ci-local.sh"], "ask", ["scripts/ci-local.sh"]),
        )
        for suffix, baseline, local, expected_decision, expected_paths in cases:
            with self.subTest(suffix=suffix):
                global_config.write_text(json.dumps({"high_risk_paths": baseline}))
                self.config.write_text(json.dumps({"tests": {"focused": "fake-test focused", "full": "fake-test full"},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": local}))
                flow_id = f"gate-global-negation-{suffix}"
                worktree = self.create_flow(flow_id)
                path = worktree / "scripts" / "ci-local.sh"
                path.parent.mkdir()
                path.write_text("fixture\n")
                committed = self.run_af("gate", "commit", "--repo", worktree, "--flow-id", flow_id,
                                        "--message", "add CI file", "--paths", "scripts/ci-local.sh")
                self.assertEqual(committed.returncode, 0, committed.stderr)
                self.run_full(worktree, flow_id)
                decision = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", flow_id,
                                       "--tests", "pass", "--reviews", "pass")
                self.assertEqual(decision.returncode, 0, decision.stderr)
                report = json.loads(decision.stdout)
                self.assertEqual(report["decision"], expected_decision)
                self.assertEqual(report["high_risk_paths"], expected_paths)

    def test_last_occurrence_dedupe_preserves_gitignore_reinclude_semantics(self):
        global_config = self.home / ".config" / "af" / "af.config.json"
        global_config.parent.mkdir(parents=True)
        global_config.write_text(json.dumps({"high_risk_paths": ["secrets/"]}))
        self.config.write_text(json.dumps({
            "tests": {"focused": "fake-test focused", "full": "fake-test full"},
            "require_reflection": False, "auto_merge": True, "high_risk_paths": ["!secrets/", "secrets/"]}))
        worktree = self.create_flow("gate-reinclude")
        (worktree / "secrets").mkdir()
        (worktree / "secrets" / "x").write_text("fixture\n")
        committed = self.run_af("gate", "commit", "--repo", worktree, "--flow-id", "gate-reinclude",
                                "--message", "reincluded secrets path", "--paths", "secrets/x")
        self.assertEqual(committed.returncode, 0, committed.stderr)

        self.run_full(worktree, "gate-reinclude")
        decision = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "gate-reinclude",
                               "--tests", "pass", "--reviews", "pass")

        self.assertEqual(decision.returncode, 0, decision.stderr)
        report = json.loads(decision.stdout)
        self.assertEqual(report["decision"], "ask")
        self.assertEqual(report["high_risk_paths"], ["secrets/x"])

    def test_high_risk_checks_create_info_directory_with_custom_git_template(self):
        template = self.base / "git-template"
        template.mkdir()
        (self.home / ".gitconfig").write_text(f"[init]\n\ttemplateDir = {template}\n")
        self.config.write_text(json.dumps({"tests": {"focused": "fake-test focused", "full": "fake-test full"},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": ["config/secrets"]}))
        worktree = self.create_flow("gate-template")
        (worktree / "config" / "secrets").mkdir(parents=True)
        (worktree / "config" / "secrets" / "token.json").write_text("fixture\n")

        committed = self.run_af("gate", "commit", "--repo", worktree, "--flow-id", "gate-template",
                                "--message", "commit high-risk fixture", "--paths", "config/secrets/token.json")
        self.assertEqual(committed.returncode, 0, committed.stderr)
        self.run_full(worktree, "gate-template")
        result = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "gate-template",
                             "--tests", "pass", "--reviews", "pass")

        self.assertEqual(result.returncode, 0, result.stderr)
        decision = json.loads(result.stdout)
        self.assertEqual(decision["decision"], "ask")
        self.assertEqual(decision["high_risk_paths"], ["config/secrets/token.json"])

    def test_high_risk_paths_remain_visible_after_host_commit(self):
        self.config.write_text(json.dumps({"tests": {"focused": "fake-test focused", "full": "fake-test full"},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": ["payments/**"]}))
        worktree = self.create_flow("gate-risk")
        (worktree / "payments").mkdir()
        (worktree / "payments" / "api.py").write_text("value = 1\n")
        committed = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-risk",
                                "--message", "commit high-risk fixture", "--paths", "payments/api.py")
        self.assertEqual(committed.returncode, 0, committed.stderr)
        self.run_full(worktree, "gate-risk")
        decision = self.run_af("gate", "decide", "--repo", str(worktree), "--flow-id", "gate-risk",
                               "--tests", "pass", "--reviews", "pass")
        self.assertEqual(decision.returncode, 0, decision.stderr)
        self.assertEqual(json.loads(decision.stdout)["decision"], "ask")

    def test_decide_blocks_uncommitted_staged_unstaged_and_untracked_changes(self):
        worktree = self.create_flow("gate-dirty")

        def decide():
            result = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "gate-dirty",
                                 "--tests", "pass", "--reviews", "pass")
            self.assertEqual(result.returncode, 2, result.stderr)
            record = json.loads(result.stdout)
            self.assertEqual(record["decision"], "blocked")
            self.assertEqual(record["reasons"], ["uncommitted changes: run af gate commit first"])

        (worktree / "README.md").write_text("unstaged\n")
        decide()
        git(worktree, "reset", "--hard", "HEAD")
        (worktree / "staged.txt").write_text("staged\n")
        git(worktree, "add", "staged.txt")
        decide()
        git(worktree, "reset", "--hard", "HEAD")
        (worktree / "untracked.txt").write_text("untracked\n")
        decide()

    def commit_file(self, worktree, flow_id, relative, text="value = 1\n"):
        path = worktree / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        committed = self.run_af("gate", "commit", "--repo", worktree, "--flow-id", flow_id,
                                "--message", f"add {relative}", "--paths", relative)
        self.assertEqual(committed.returncode, 0, committed.stderr)

    def run_full(self, worktree, flow_id):
        """Record the passing full suite that `--tests pass` needs at the current tip."""
        tested = self.run_af("gate", "test", "--repo", worktree, "--flow-id", flow_id, "--suite", "full")
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)

    def decide(self, worktree, flow_id, *extra, tests="pass", reviews="pass"):
        result = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", flow_id,
                             "--tests", tests, "--reviews", reviews, *extra)
        return result, json.loads(result.stdout)

    def write_gate_config(self, **extra):
        self.config.write_text(json.dumps({"tests": {"focused": "fake-test focused", "full": "fake-test full"},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": [], **extra}))

    def test_payment_diff_needs_the_owner_and_exits_three(self):
        self.write_gate_config(owner_approval_paths=["payments/", "*stripe*"])
        worktree = self.create_flow("gate-owner")
        self.commit_file(worktree, "gate-owner", "src/stripe_client.py")
        self.commit_file(worktree, "gate-owner", "docs/notes.md")

        self.run_full(worktree, "gate-owner")
        result, report = self.decide(worktree, "gate-owner")

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(report["decision"], "owner")
        self.assertEqual(report["owner_approval_paths"], ["src/stripe_client.py"])
        self.assertEqual(report["high_risk_paths"], [])
        self.assertEqual(report["reasons"], ["payment paths need the owner's approval before merging"])

    def test_owner_outranks_ask_and_blocked_outranks_owner(self):
        self.write_gate_config(owner_approval_paths=["payments/"], high_risk_paths=["payments/"],
                               auto_merge=False)
        worktree = self.create_flow("gate-owner-rank")
        self.commit_file(worktree, "gate-owner-rank", "payments/api.py")

        self.run_full(worktree, "gate-owner-rank")
        result, report = self.decide(worktree, "gate-owner-rank")
        self.assertEqual((result.returncode, report["decision"]), (3, "owner"))
        self.assertEqual(report["high_risk_paths"], ["payments/api.py"])
        self.assertEqual(report["owner_approval_paths"], ["payments/api.py"])

        for tests, reviews in (("fail", "pass"), ("pass", "pending")):
            result, report = self.decide(worktree, "gate-owner-rank", tests=tests, reviews=reviews)
            self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
            self.assertEqual(report["owner_approval_paths"], ["payments/api.py"])

    def test_decide_without_payment_paths_reports_an_empty_owner_list(self):
        self.write_gate_config(owner_approval_paths=["payments/"])
        worktree = self.create_flow("gate-owner-none")
        self.commit_file(worktree, "gate-owner-none", "docs/notes.md")

        self.run_full(worktree, "gate-owner-none")
        result, report = self.decide(worktree, "gate-owner-none")

        self.assertEqual((result.returncode, report["decision"]), (0, "merge"))
        self.assertEqual(report["owner_approval_paths"], [])


    def bare_remote(self, name):
        """A bare repo holding the current branch, with HEAD pointing at it."""
        remote = self.base / name
        branch = git(self.repo, "branch", "--show-current")
        git(self.base, "init", "-q", "--bare", str(remote))
        git(self.repo, "push", "-q", str(remote), branch)
        git(remote, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
        return remote

    def add_origin(self, set_head=True):
        origin = self.bare_remote("origin.git")
        git(self.repo, "remote", "add", "origin", str(origin))
        branch = git(self.repo, "branch", "--show-current")
        git(self.repo, "fetch", "-q", "origin")
        if set_head:
            git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}")
        return origin

    def test_decide_blocks_a_base_that_is_not_on_origins_default_branch(self):
        self.add_origin()
        (self.repo / "local.txt").write_text("unpushed\n")
        git(self.repo, "add", "local.txt")
        git(self.repo, "commit", "-qm", "unpushed local commit")
        worktree = self.create_flow("gate-base-off-origin", "--base", "HEAD")

        self.run_full(worktree, "gate-base-off-origin")
        result, report = self.decide(worktree, "gate-base-off-origin")

        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
        self.assertEqual(report["reasons"], [
            "base_sha is not on origin's default branch: the PR would carry unpushed commits; "
            "run git fetch origin or start the flow from origin's default branch"])

    def test_decide_accepts_a_base_on_origin_and_skips_the_check_without_origin_head(self):
        self.add_origin()
        worktree = self.create_flow("gate-base-on-origin")
        self.commit_file(worktree, "gate-base-on-origin", "docs/notes.md")
        self.run_full(worktree, "gate-base-on-origin")
        result, report = self.decide(worktree, "gate-base-on-origin")
        self.assertEqual((result.returncode, report["decision"]), (0, "merge"))

        git(self.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        (self.repo / "local.txt").write_text("unpushed\n")
        git(self.repo, "add", "local.txt")
        git(self.repo, "commit", "-qm", "unpushed local commit")
        unchecked = self.create_flow("gate-no-origin-head")
        self.run_full(unchecked, "gate-no-origin-head")
        result, report = self.decide(unchecked, "gate-no-origin-head")
        self.assertEqual((result.returncode, report["decision"]), (0, "merge"))

    def install_gh(self):
        """Fake gh that logs every call and answers each subcommand from FAKE_GH_<SUB>_{OUT,ERR,EXIT}."""
        self.gh_log = self.base / "gh-calls"
        gh = self.bin / "gh"
        gh.write_text("#!/bin/sh\n"
                      "printf '%s\\n' \"$*\" >> \"$GH_LOG\"\n"
                      "case \"$1 $2\" in\n"
                      "  'pr view') out=$FAKE_GH_VIEW_OUT err=$FAKE_GH_VIEW_ERR code=${FAKE_GH_VIEW_EXIT:-0}\n"
                      "    [ -z \"$FAKE_GH_VIEW_RUN\" ] || sh -c \"$FAKE_GH_VIEW_RUN\" >&2\n"
                      "    [ -z \"$FAKE_GH_VIEW_LATER\" ] || [ \"$(grep -c '^pr view' \"$GH_LOG\")\" -lt 2 ] || out=$FAKE_GH_VIEW_LATER\n"
                      "    case \"$*\" in *' --json state') out=$FAKE_GH_STATE_OUT code=${FAKE_GH_STATE_EXIT:-0};;\n"
                      "      *' --json state,headRefOid') out=${FAKE_GH_PROOF_OUT-$FAKE_GH_VIEW_OUT};;\n"
                      "      *' --json number,headRefOid,body,comments') out=$FAKE_GH_TALK_OUT err=$FAKE_GH_TALK_ERR code=${FAKE_GH_TALK_EXIT:-0}\n"
                      "        [ -z \"$FAKE_GH_TALK_LATER\" ] || [ \"$(grep -c 'body,comments$' \"$GH_LOG\")\" -lt 2 ] || out=$FAKE_GH_TALK_LATER;; esac;;\n"
                      "  'api graphql') out=$FAKE_GH_GRAPHQL_OUT err=$FAKE_GH_GRAPHQL_ERR code=${FAKE_GH_GRAPHQL_EXIT:-0};;\n"
                      "  'api repos/{owner}/{repo}/branches/'*|'api repos/o/r/branches/'*) out=$FAKE_GH_BRANCH_OUT err=$FAKE_GH_BRANCH_ERR code=${FAKE_GH_BRANCH_EXIT:-0}\n"
                      "    [ -z \"$FAKE_GH_BRANCH_LATER\" ] || [ \"$(grep -c '/branches/main$' \"$GH_LOG\")\" -lt 2 ] || out=$FAKE_GH_BRANCH_LATER;;\n"
                      "  'api repos/{owner}/{repo}/rules/branches/'*|'api repos/o/r/rules/branches/'*) out=$FAKE_GH_RULES_OUT err=$FAKE_GH_RULES_ERR code=${FAKE_GH_RULES_EXIT:-0}\n"
                      "    [ -z \"$FAKE_GH_RULES_RUN\" ] || sh -c \"$FAKE_GH_RULES_RUN\" >&2;;\n"
                      "  'pr merge') [ -z \"$FAKE_GH_MERGE_TOUCH\" ] || touch \"$FAKE_GH_MERGE_TOUCH\"\n"
                      "    out=$FAKE_GH_MERGE_OUT err=$FAKE_GH_MERGE_ERR code=${FAKE_GH_MERGE_EXIT:-0};;\n"
                      "  *) echo \"unexpected gh call: $*\" >&2; exit 99;;\n"
                      "esac\n"
                      "printf '%s' \"$out\"; printf '%s' \"$err\" >&2; exit \"$code\"\n")
        gh.chmod(0o755)
        # gh needs a remote; without any remote gate merge squashes locally instead.
        if "gh-fixture" not in git(self.repo, "remote").split():
            git(self.repo, "remote", "add", "gh-fixture", str(self.bare_remote("gh-fixture.git")))
        self.env["GH_LOG"] = str(self.gh_log)
        self.env["FAKE_GH_STATE_OUT"] = json.dumps({"state": "MERGED"})
        self.required_checks()

    def required_checks(self, contexts=(), rules=()):
        """Script the base branch protection (contexts) and repository rules (rule contexts) the fake gh reports."""
        protection = {"enabled": bool(contexts), "required_status_checks": {
            "contexts": list(contexts), "checks": [{"context": name, "app_id": None} for name in contexts],
            "enforcement_level": "non_admins"}} if contexts else {"enabled": False}
        fixture = self.base / "gh-fixture.git"
        tip = git(fixture, "rev-parse", "refs/heads/main") if fixture.exists() else "0" * 40
        self.env["FAKE_GH_BRANCH_OUT"] = json.dumps({"name": "main", "commit": {"sha": tip}, "protection": protection})
        # gh api --paginate --slurp wraps the pages in one outer array.
        self.env["FAKE_GH_RULES_OUT"] = json.dumps([
            [{"type": "required_status_checks",
              "parameters": {"required_status_checks": [{"context": name} for name in rules]}}] if rules else []])

    def gh_calls(self):
        return self.gh_log.read_text().splitlines() if self.gh_log.exists() else []

    def gh_pr(self, tip, rollup=None, **extra):
        view = {"id": "PR_node1", "number": 7, "url": "https://example.invalid/o/r/pull/7", "state": "OPEN",
                "headRefOid": tip, "baseRefName": "main", "statusCheckRollup": [] if rollup is None else rollup, **extra}
        self.env["FAKE_GH_VIEW_OUT"] = json.dumps(view)

    def merge_flow(self, flow_id, path="docs/notes.md", full=True):
        worktree = self.create_flow(flow_id)
        self.commit_file(worktree, flow_id, path)
        if full:
            self.run_full(worktree, flow_id)
        self.install_gh()
        tip = git(worktree, "rev-parse", f"refs/heads/af/{flow_id}")
        self.gh_pr(tip)
        return worktree, tip

    def gate_merge(self, worktree, flow_id, *extra, tests="pass", reviews="pass"):
        result = self.run_af("gate", "merge", "--repo", worktree, "--flow-id", flow_id,
                             "--tests", tests, "--reviews", reviews, *extra)
        return result, json.loads(result.stdout)

    def local_flow(self, flow_id, relative="docs/notes.md"):
        """A flow in a repo with no remote, full suite run at the tip; gh is installed but must not be called."""
        # An earlier flow of the same test may have left the remote that install_gh adds.
        if "gh-fixture" in git(self.repo, "remote").split(): git(self.repo, "remote", "remove", "gh-fixture")
        worktree = self.create_flow(flow_id)
        self.commit_file(worktree, flow_id, relative)
        tested = self.run_af("gate", "test", "--repo", worktree, "--flow-id", flow_id, "--suite", "full")
        self.assertEqual(tested.returncode, 0, tested.stderr)
        self.install_gh()
        git(self.repo, "remote", "remove", "gh-fixture")
        return worktree, git(worktree, "rev-parse", f"refs/heads/af/{flow_id}")

    def test_merge_cleanup_keeps_a_worktree_with_ignored_files(self):
        worktree, _ = self.local_flow("gate-keep-env")
        with open(self.repo / ".git" / "info" / "exclude", "a") as exclude: exclude.write(".env\n")
        (worktree / ".env").write_text("SECRET=1\n")

        result, report = self.gate_merge(worktree, "gate-keep-env")

        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), result.stderr)
        self.assertIn("has ignored files (e.g. .env); remove manually", report["cleanup"]["kept"])
        self.assertEqual((worktree / ".env").read_text(), "SECRET=1\n")

    def test_merge_without_a_remote_squashes_locally_and_cleans_up(self):
        base = git(self.repo, "rev-parse", "HEAD")
        branch = git(self.repo, "branch", "--show-current")
        worktree, tip = self.local_flow("gate-local")

        result, report = self.gate_merge(worktree, "gate-local")

        self.assertEqual((result.returncode, report["decision"], report["merge"]), (0, "merge", "merged"), result.stderr)
        self.assertEqual(report["cleanup"], {"removed": True, "remote_branch": "kept: local squash never touches the remote"})
        self.assertEqual(git(self.repo, "branch", "--show-current"), branch)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), base)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^{tree}"), git(self.repo, "rev-parse", f"{tip}^{{tree}}"))
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "add docs/notes.md")
        self.assertEqual(report["commit"], git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual((self.repo / "docs" / "notes.md").read_text(), "value = 1\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/gate-local"), "")
        self.assertEqual(self.gh_calls(), [])

    def assert_local_blocked(self, worktree, flow_id, reason):
        head = git(self.repo, "rev-parse", "HEAD")
        result, report = self.gate_merge(worktree, flow_id)
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stderr)
        self.assertIn(reason, report["reasons"][0])
        self.assertNotIn("merge", report)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertNotEqual(git(self.repo, "branch", "--list", f"af/{flow_id}"), "")
        self.assertTrue(worktree.exists())
        self.assertEqual(self.gh_calls(), [])

    def test_merge_without_a_remote_blocks_a_dirty_base_checkout(self):
        worktree, _ = self.local_flow("gate-local-dirty")
        (self.repo / "README.md").write_text("edited\n")
        self.assert_local_blocked(worktree, "gate-local-dirty", "base checkout has uncommitted changes")
        self.assertEqual((self.repo / "README.md").read_text(), "edited\n")

    def test_merge_without_a_remote_blocks_when_the_base_moved(self):
        worktree, _ = self.local_flow("gate-local-moved")
        (self.repo / "other.txt").write_text("moved\n")
        git(self.repo, "add", "other.txt")
        git(self.repo, "commit", "-qm", "base moved")
        self.assert_local_blocked(worktree, "gate-local-moved", "base branch moved")

    def test_merge_without_a_remote_blocks_an_untested_tip(self):
        worktree, _ = self.local_flow("gate-local-untested")
        self.commit_file(worktree, "gate-local-untested", "docs/more.md")
        self.assert_local_blocked(worktree, "gate-local-untested", "no passing full-suite test run at the tip")

    def test_merge_without_a_remote_blocks_a_focused_only_test_run(self):
        worktree = self.create_flow("gate-local-focused")
        self.commit_file(worktree, "gate-local-focused", "docs/notes.md")
        tested = self.run_af("gate", "test", "--repo", worktree, "--flow-id", "gate-local-focused", "--suite", "focused")
        self.assertEqual(tested.returncode, 0, tested.stderr)
        self.install_gh()
        git(self.repo, "remote", "remove", "gh-fixture")
        self.assert_local_blocked(worktree, "gate-local-focused", "no passing full-suite test run at the tip")

    def files_flow(self, flow_id, focused="files-test {files}", full="fake-test full"):
        """A flow whose files-test command logs the number of arguments it got, then one argument per line."""
        script = self.bin / "files-test"
        script.write_text("#!/bin/sh\nprintf '%s\\n' \"$#\" \"$@\" >> \"$TEST_LOG\"\n")
        script.chmod(0o755)
        self.config.write_text(json.dumps({"tests": {"focused": focused, "full": full},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": []}))
        flow = self.create_flow(flow_id)
        (flow / "tests").mkdir()
        for name in ("a.py", "b.py"):
            (flow / "tests" / name).write_text("")
        return flow

    def gate_files(self, flow, flow_id, *args, suite="focused"):
        return self.run_af("gate", "test", "--repo", flow, "--flow-id", flow_id, "--suite", suite, *args)

    def files_evidence(self, flow_id):
        directory = self.repo / ".git" / ".af" / "evidence" / flow_id
        return [json.loads(path.read_text()) for path in sorted(directory.glob("gate-test-*.json"))]

    def assert_files_refused(self, flow, flow_id, reason, *args, suite="focused"):
        result = self.gate_files(flow, flow_id, *args, suite=suite)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertIs(report["passed"], False)
        self.assertIn(reason, report["error"])
        self.assertFalse(self.test_log.exists(), "a refused run must not execute any test command")
        self.assertEqual(self.files_evidence(flow_id), [])

    def test_focused_files_runs_only_the_named_files_and_records_them(self):
        flow = self.files_flow("gate-files", "files-test {files} --quiet")
        for files in (["tests/a.py"], ["tests/a.py", "tests/b.py"]):
            self.test_log.unlink(missing_ok=True)
            result = self.gate_files(flow, "gate-files", "--files", *files)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.test_log.read_text().splitlines(), [str(len(files) + 1), *files, "--quiet"])
            evidence = self.files_evidence("gate-files")[-1]
            self.assertEqual(evidence["command"], f"files-test {' '.join(files)} --quiet")
            self.assertEqual(evidence["files"], files)
            self.assertEqual(evidence["scope"], "focused")
            # The test files are untracked here, so the run keeps its result but the evidence is no pass for the commit.
            self.assertEqual((evidence["passed"], evidence["exit_status"]), (False, 0))

    def test_repeated_files_options_add_up(self):
        flow = self.files_flow("gate-files-twice")
        result = self.gate_files(flow, "gate-files-twice", "--files", "tests/a.py", "--files", "tests/b.py")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.test_log.read_text().splitlines(), ["2", "tests/a.py", "tests/b.py"])

    def test_focused_files_never_lets_the_shell_interpret_a_file_name(self):
        flow = self.files_flow("gate-files-shell")
        names = ["with space.py", "x$(touch pwned).py", "x`touch pwned`.py", "x;touch pwned;.py", "it's.py",
                 'dq".py', "*.py", "$HOME.py", "x\ny.py", "{files}.py"]
        for name in names:
            (flow / name).write_text("")
        result = self.gate_files(flow, "gate-files-shell", "--files", *names)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.test_log.read_text(), "".join(f"{line}\n" for line in [len(names), *names]))
        self.assertFalse((flow / "pwned").exists())
        self.assertEqual(self.files_evidence("gate-files-shell")[-1]["files"], names)

    def test_files_are_refused_with_the_full_suite(self):
        flow = self.files_flow("gate-files-full", full="files-test {files}")
        for suite in ("full", "local"):
            self.assert_files_refused(flow, "gate-files-full",
                                      f"--files works only with --suite focused, not --suite {suite}",
                                      "--files", "tests/a.py", suite=suite)

    def test_a_placeholder_without_files_is_refused(self):
        flow = self.files_flow("gate-files-missing")
        self.assert_files_refused(flow, "gate-files-missing", "tests.focused contains {files}: name the test files")

    def test_files_without_a_placeholder_are_refused(self):
        flow = self.files_flow("gate-files-none", focused="fake-test focused")
        self.assert_files_refused(flow, "gate-files-none", "tests.focused has no {files} placeholder",
                                  "--files", "tests/a.py")

    def test_an_unusable_placeholder_is_refused(self):
        commands = ("files-test {files} {files}", "sh -c 'files-test {files}'", 'files-test "{files}"',
                    'sh -c "files-test {files} x"', "files-test --only={files}", "files-test {files}.bak",
                    "echo `files-test {files} x`", "files-test all # {files}", "sh <<EOF\nfiles-test {files} \nEOF",
                    "{files}", " {files}",
                    "check && {files}", "check || {files}", "check; {files}", "check | {files}", "check & {files}",
                    "check\n{files}", "( {files} )", "check > {files}", "check >> {files}", "check 2> {files}",
                    "check &> {files}", "check >| {files}", "check < {files}", "check <> {files}", "check >& {files}",
                    "FOO=1 {files}", "> log {files}", "env {files}", "env -u X A=1 {files}", "exec {files}",
                    "timeout -s KILL 5 {files}", "xargs -n 1 {files}", "! {files}", "if {files} ; then x; fi",
                    "eval files-test {files}", "sh -c {files}", "bash -ec {files}", "files-test\\ {files}",
                    "echo $(files-test {files} )", "cat <(files-test {files} )", "echo ';' && {files}",
                    "env -P /usr/bin {files}", "env -P /usr/bin files-test {files}", "env -S files-test {files}",
                    "env -iu X files-test {files}", "command -v {files}", "sudo -Z files-test {files}",
                    "timeout --unknown 5 files-test {files}")
        for index, command in enumerate(commands):
            with self.subTest(command=command):
                flow = self.files_flow(f"gate-files-bad-{index}", focused=command)
                self.assert_files_refused(flow, f"gate-files-bad-{index}",
                                          "{files} must appear once in tests.focused, as its own unquoted word after the command",
                                          "--files", "tests/a.py")

    def test_a_placeholder_in_an_argument_position_is_accepted(self):
        commands = ("cd tests/.. && files-test {files}", "FOO=1 files-test {files}", "env -u X A=1 files-test {files}",
                    "( files-test {files} )", "files-test > /dev/null {files}", "files-test {files} 2>&1 | cat",
                    "true; files-test {files} ; true", "files-test $(true) {files}", "timeout 20 files-test {files}",
                    "true '>' && files-test {files}", "files-test \\\n {files}", "true\nfiles-test {files}",
                    "if files-test {files} ; then true; fi", "files-test 2>&1 {files}")
        for index, command in enumerate(commands):
            with self.subTest(command=command):
                if command.startswith("timeout"):
                    (self.bin / "timeout").write_text('#!/bin/sh\nshift\nexec "$@"\n')
                    (self.bin / "timeout").chmod(0o755)
                flow = self.files_flow(f"gate-files-good-{index}", focused=command)
                self.test_log.unlink(missing_ok=True)
                result = self.gate_files(flow, f"gate-files-good-{index}", "--files", "tests/a.py")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.test_log.read_text().splitlines(), ["1", "tests/a.py"])

    def test_unsafe_or_missing_files_are_refused(self):
        flow = self.files_flow("gate-files-unsafe")
        outside = self.base / "outside.py"
        outside.write_text("")
        (flow / "link.py").symlink_to(outside)
        (flow / "-k.py").write_text("")
        unsafe = "must be relative to the repository, without '..' or a leading '-'"
        for value, reason in ((str(flow / "tests" / "a.py"), unsafe), ("tests/../tests/a.py", unsafe),
                              ("../outside.py", unsafe), ("-k.py", unsafe), ("", unsafe),
                              ("tests/missing.py", "is not an existing file"), ("tests", "is not an existing file"),
                              ("link.py", "leads outside the repository")):
            with self.subTest(value=value):
                # One bad value refuses the whole run, even next to a good one.
                self.assert_files_refused(flow, "gate-files-unsafe", reason, "--files", "tests/a.py", f"--files={value}")

    def test_the_full_suite_ignores_the_focused_placeholder(self):
        flow = self.files_flow("gate-files-full-same")
        result = self.gate_files(flow, "gate-files-full-same", suite="full")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.test_log.read_text().splitlines(), ["full"])
        evidence = self.files_evidence("gate-files-full-same")[-1]
        self.assertEqual((evidence["command"], evidence["scope"]), ("fake-test full", "full"))
        self.assertNotIn("files", evidence)

    def test_a_command_without_a_placeholder_is_unchanged(self):
        flow = self.files_flow("gate-files-legacy", focused="fake-test focused")
        result = self.gate_files(flow, "gate-files-legacy")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.test_log.read_text().splitlines(), ["focused"])
        evidence = self.files_evidence("gate-files-legacy")[-1]
        self.assertEqual((evidence["command"], evidence["scope"]), ("fake-test focused", "focused"))
        self.assertNotIn("files", evidence)

    def test_merge_without_a_remote_blocks_a_focused_files_run(self):
        flow = self.files_flow("gate-files-merge")
        self.commit_file(flow, "gate-files-merge", "tests/a.py")
        self.commit_file(flow, "gate-files-merge", "tests/b.py")
        tested = self.gate_files(flow, "gate-files-merge", "--files", "tests/a.py", "tests/b.py")
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
        self.assertIs(self.files_evidence("gate-files-merge")[-1]["passed"], True)
        self.install_gh()
        git(self.repo, "remote", "remove", "gh-fixture")
        self.assert_local_blocked(flow, "gate-files-merge", "no passing full-suite test run at the tip")

    def test_gate_test_records_the_head_from_before_the_run_and_fails_if_it_moved(self):
        mover = self.bin / "move-test"
        mover.write_text("#!/bin/sh\ngit commit -q --allow-empty -m moved\nexit 0\n")  # runs in the flow worktree
        mover.chmod(0o755)
        self.config.write_text(json.dumps({"tests": {"focused": "move-test", "full": "move-test"},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": []}))
        worktree = self.create_flow("gate-moving")
        self.commit_file(worktree, "gate-moving", "docs/notes.md")
        start = git(worktree, "rev-parse", "HEAD")
        tested = self.run_af("gate", "test", "--repo", worktree, "--flow-id", "gate-moving", "--suite", "full")
        self.assertNotEqual(tested.returncode, 0, tested.stdout)
        self.assertFalse(json.loads(tested.stdout)["passed"], tested.stdout)
        self.assertNotEqual(git(worktree, "rev-parse", "HEAD"), start)
        evidence = sorted((self.repo / ".git" / ".af").rglob("gate-test-*.json"))
        self.assertEqual(json.loads(evidence[-1].read_text())["head"], start)

    def test_gate_test_fails_when_the_checkout_leaves_the_flow_branch_during_the_run(self):
        bodies = {"switched": "git switch -q -c elsewhere", "detached": "git checkout -q --detach",
                  "other-commit": "git switch -q -c other && git commit -q --allow-empty -m other"}
        for name, body in bodies.items():
            with self.subTest(name=name):
                mover = self.bin / f"{name}-test"
                mover.write_text(f"#!/bin/sh\n{body}\n")  # runs in the flow checkout; the flow branch ref never moves
                mover.chmod(0o755)
                self.write_gate_config(tests={"focused": mover.name, "full": mover.name})
                tree, flow_id = self.create_flow(f"gate-{name}"), f"gate-{name}"
                self.commit_file(tree, flow_id, "docs/notes.md")
                tested = self.run_af("gate", "test", "--repo", tree, "--flow-id", flow_id, "--suite", "full")
                self.assertNotEqual(tested.returncode, 0, tested.stdout)
                self.assertTrue(json.loads(tested.stdout)["head_moved"], tested.stdout)
                self.assertIs(self.files_evidence(flow_id)[-1]["passed"], False)
                git(tree, "switch", "-q", f"af/{flow_id}")
                self.assertEqual(self.decide(tree, flow_id)[1]["decision"], "blocked")

    def test_merge_without_a_remote_blocks_when_the_base_checkout_is_on_another_branch(self):
        worktree, _ = self.local_flow("gate-local-other")
        git(self.repo, "switch", "-q", "-c", "other")
        self.assert_local_blocked(worktree, "gate-local-other", "the flow's base branch is main")
        self.assertEqual(git(self.repo, "branch", "--list", "main", "--format=%(objectname)"),
                         git(self.repo, "rev-parse", "other"))

    def test_merge_without_a_remote_blocks_overwriting_an_ignored_file(self):
        worktree, _ = self.local_flow("gate-local-ignored")
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "exclude").write_text("docs/notes.md\n")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "notes.md").write_text("mine\n")
        self.assert_local_blocked(worktree, "gate-local-ignored", "would overwrite ignored files: docs/notes.md")
        self.assertEqual((self.repo / "docs" / "notes.md").read_text(), "mine\n")

    def test_merge_without_a_remote_changes_nothing_when_the_base_ref_is_locked(self):
        worktree, _ = self.local_flow("gate-local-locked")
        lock = self.repo / ".git" / "refs" / "heads" / "main.lock"
        lock.write_text("")
        self.assert_local_blocked(worktree, "gate-local-locked", "could not move main")
        lock.unlink()
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all"), "")
        self.assertFalse((self.repo / "docs" / "notes.md").exists())

    def test_merge_without_a_remote_ignores_merge_options_config(self):
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "config", "branch.main.mergeOptions", "--squash")
        worktree, _ = self.local_flow("gate-local-options")
        result, report = self.gate_merge(worktree, "gate-local-options")
        self.assertEqual((result.returncode, report.get("merge")), (0, "merged"), result.stdout)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), report["commit"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), base)
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all"), "")

    def test_merge_uses_gh_when_only_the_primary_checkout_config_has_a_remote(self):
        worktree, _ = self.local_flow("gate-local-wtconfig")
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        git(self.repo, "config", "--worktree", "remote.origin.url", str(self.bare_remote("origin.git")))
        self.assertEqual(git(worktree, "remote"), "")
        result, report = self.gate_merge(worktree, "gate-local-wtconfig")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("no open pull request", report["reasons"][0])
        self.assertTrue(self.gh_calls())

    def test_local_squash_cleanup_refuses_a_branch_that_moved_past_the_merged_tip(self):
        import sys
        sys.path.insert(0, str(ROOT / "lib"))
        from worktree import remove_flow
        worktree, merged = self.local_flow("gate-local-advanced")
        self.commit_file(worktree, "gate-local-advanced", "docs/more.md")
        with self.assertRaisesRegex(RuntimeError, "moved past the merged tip"):
            remove_flow(self.repo, "gate-local-advanced", merged_tip=merged)
        self.assertTrue(worktree.exists())
        self.assertNotEqual(git(self.repo, "branch", "--list", "af/gate-local-advanced"), "")

    def test_merge_without_a_remote_keeps_the_flow_when_the_checkout_update_fails_and_cleanup_retries(self):
        worktree, tip = self.local_flow("gate-local-index")
        lock = self.repo / ".git" / "index.lock"
        lock.write_text("")
        result, report = self.gate_merge(worktree, "gate-local-index")
        self.assertEqual((result.returncode, report.get("merge")), (1, "merged"), result.stdout)
        self.assertNotIn("cleanup", report)
        self.assertIn("af cleanup --repo", report["checkout"])
        self.assertEqual(git(self.repo, "rev-parse", "main"), report["commit"])
        self.assertTrue(worktree.exists())
        self.assertEqual(git(self.repo, "rev-parse", "af/gate-local-index"), tip)
        lock.unlink()
        git(self.repo, "read-tree", "-u", "-m", report["commit"] + "^", report["commit"])
        cleaned = self.run_af("cleanup", "--repo", self.repo, "--worktrees")
        self.assertEqual(cleaned.returncode, 0, cleaned.stderr)
        self.assertIn("gate-local-index", json.loads(cleaned.stdout)["worktrees"]["removed"], cleaned.stdout)
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/gate-local-index"), "")

    def deferred_local_merge(self, flow_id):
        worktree, tip = self.local_flow(flow_id)
        lock = self.repo / ".git" / "index.lock"
        lock.write_text("")
        result, report = self.gate_merge(worktree, flow_id)
        self.assertEqual((result.returncode, report.get("merge")), (1, "merged"), result.stdout)
        lock.unlink()
        return worktree, tip, report

    def test_cleanup_refuses_a_recorded_local_squash_that_left_the_base(self):
        worktree, _, report = self.deferred_local_merge("gate-local-undone")
        git(self.repo, "update-ref", "refs/heads/main", report["commit"] + "^")
        cleaned = self.run_af("cleanup", "--repo", self.repo, "--worktrees")
        self.assertEqual(cleaned.returncode, 0, cleaned.stderr)
        self.assertNotIn("gate-local-undone", json.loads(cleaned.stdout)["worktrees"]["removed"], cleaned.stdout)
        self.assertTrue(worktree.exists())
        self.assertNotEqual(git(self.repo, "branch", "--list", "af/gate-local-undone"), "")

    def test_cleanup_of_a_local_squash_keeps_the_remote_branch(self):
        _, tip, report = self.deferred_local_merge("gate-local-remote")
        git(self.repo, "read-tree", "-u", "-m", report["commit"] + "^", report["commit"])
        origin = self.base / "origin.git"
        git(self.base, "init", "-q", "--bare", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "push", "-q", "origin", "af/gate-local-remote")
        cleaned = self.run_af("cleanup", "--repo", self.repo, "--worktrees")
        self.assertEqual(cleaned.returncode, 0, cleaned.stderr)
        self.assertIn("gate-local-remote", json.loads(cleaned.stdout)["worktrees"]["removed"], cleaned.stdout)
        self.assertEqual(git(origin, "rev-parse", "refs/heads/af/gate-local-remote"), tip)

    def test_merge_without_a_remote_leaves_the_checkout_alone_when_it_switched_branch_after_the_ref_moved(self):
        worktree, _ = self.local_flow("gate-local-switch")
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "branch", "other")
        hooks = self.base / "switch-hooks"
        hooks.mkdir()
        hook = hooks / "reference-transaction"
        hook.write_text("#!/bin/sh\n[ \"$1\" = committed ] || exit 0\n"
                        "grep -q ' refs/heads/main$' && git symbolic-ref HEAD refs/heads/other\nexit 0\n")
        hook.chmod(0o755)
        git(self.repo, "config", "core.hooksPath", str(hooks))
        result, report = self.gate_merge(worktree, "gate-local-switch")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("cleanup", report)
        self.assertIn("switched", report["checkout"])
        self.assertEqual(git(self.repo, "symbolic-ref", "HEAD"), "refs/heads/other")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), base)
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all"), "")
        self.assertTrue(worktree.exists())

    def test_merge_without_a_remote_blocks_overwriting_an_ignored_parent_path(self):
        worktree, _ = self.local_flow("gate-local-parent", relative="cache/item")
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "exclude").write_text("cache\n")
        (self.repo / "cache").write_text("mine\n")
        self.assert_local_blocked(worktree, "gate-local-parent", "would overwrite ignored files: cache")
        self.assertEqual((self.repo / "cache").read_text(), "mine\n")

    def assert_no_recorded_pass(self, tested):
        self.assertEqual(tested.returncode, 0, tested.stdout)  # the run itself passed; only the evidence refuses it
        self.assertTrue(json.loads(tested.stdout)["dirty"])
        evidence = sorted((self.repo / ".git" / ".af").rglob("gate-test-*.json"))
        self.assertFalse(json.loads(evidence[-1].read_text())["passed"])

    def test_gate_test_records_no_pass_for_a_dirty_worktree(self):
        worktree = self.create_flow("gate-dirty")
        self.commit_file(worktree, "gate-dirty", "docs/notes.md")
        (worktree / "scratch.txt").write_text("not committed\n")
        self.assert_no_recorded_pass(self.run_af("gate", "test", "--repo", worktree, "--flow-id", "gate-dirty", "--suite", "full"))

    def test_gate_test_records_no_pass_for_a_worktree_the_run_left_dirty(self):
        dirtier = self.bin / "dirty-test"
        dirtier.write_text("#!/bin/sh\necho x > left-behind.txt\nexit 0\n")  # runs in the flow worktree
        dirtier.chmod(0o755)
        self.config.write_text(json.dumps({"tests": {"focused": "dirty-test", "full": "dirty-test"},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": []}))
        worktree = self.create_flow("gate-dirtied")
        self.commit_file(worktree, "gate-dirtied", "docs/notes.md")
        self.assert_no_recorded_pass(self.run_af("gate", "test", "--repo", worktree, "--flow-id", "gate-dirtied", "--suite", "full"))

    def test_merge_without_a_remote_blocks_a_tip_that_does_not_contain_the_base(self):
        worktree = self.create_flow("gate-local-orphan")
        self.commit_file(worktree, "gate-local-orphan", "docs/notes.md")
        orphan = git(worktree, "commit-tree", "HEAD^{tree}", "-m", "orphan")
        git(worktree, "reset", "-q", "--hard", orphan)
        tested = self.run_af("gate", "test", "--repo", worktree, "--flow-id", "gate-local-orphan", "--suite", "full")
        self.assertEqual(tested.returncode, 0, tested.stderr)
        self.install_gh()
        git(self.repo, "remote", "remove", "gh-fixture")
        self.assert_local_blocked(worktree, "gate-local-orphan", "rebase onto")

    def test_primary_checkout_comes_from_the_worktree_list_not_the_git_dir_parent(self):
        import sys
        sys.path.insert(0, str(ROOT / "lib"))
        from worktree import primary_checkout
        linked = self.base / "linked"
        git(self.repo, "worktree", "add", "-q", str(linked), "-b", "linked")
        self.assertEqual(primary_checkout(linked), self.repo.resolve())
        moved = self.base / "separate-gitdir"  # a git dir named .git would make git itself report its parent as the worktree
        git(self.repo, "init", "-q", "--separate-git-dir", str(moved))
        with self.assertRaisesRegex(RuntimeError, "working tree"):
            primary_checkout(self.repo)

    def test_merge_without_a_remote_keeps_the_existing_gates(self):
        worktree, _ = self.local_flow("gate-local-gates")
        result, report = self.gate_merge(worktree, "gate-local-gates", reviews="pending")
        self.assertEqual((result.returncode, report["reasons"]), (2, ["tests and reviews must pass"]))
        self.assertTrue(worktree.exists())

    def test_merge_stops_without_calling_gh_when_blocked_or_owner_approval_is_missing(self):
        self.write_gate_config(owner_approval_paths=["payments/"])
        worktree, _ = self.merge_flow("gate-merge-stop", path="payments/api.py")

        result, report = self.gate_merge(worktree, "gate-merge-stop", tests="fail")
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
        result, report = self.gate_merge(worktree, "gate-merge-stop")
        self.assertEqual((result.returncode, report["decision"]), (3, "owner"))
        self.assertEqual(report["owner_approval_paths"], ["payments/api.py"])
        result, report = self.gate_merge(worktree, "gate-merge-stop", "--owner-approved", tests="fail")
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
        self.assertEqual(self.gh_calls(), [])

    def test_merge_with_owner_approval_merges_a_payment_diff(self):
        self.write_gate_config(owner_approval_paths=["payments/"])
        worktree, tip = self.merge_flow("gate-merge-owner-ok", path="payments/api.py")

        result, report = self.gate_merge(worktree, "gate-merge-owner-ok", "--owner-approved")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((report["decision"], report["merge"]), ("owner", "merged"))
        self.assertEqual(self.gh_calls()[-3], f"pr merge 7 --squash --match-head-commit {tip}")

    def test_merge_does_not_merge_ask_without_owner_approval(self):
        for label, extra in (("high-risk", {"high_risk_paths": ["docs/"]}), ("auto-off", {"auto_merge": False})):
            with self.subTest(label):
                self.write_gate_config(**extra)
                flow_id = f"gate-merge-ask-{label}"
                worktree, tip = self.merge_flow(flow_id)
                self.merged_proof(tip)

                result, report = self.gate_merge(worktree, flow_id)

                self.assertEqual((result.returncode, report["decision"]), (3, "ask"), result.stdout)
                self.assertNotIn("merge", report)
                self.assertTrue(any(reason.startswith("not merged:") for reason in report["reasons"]), report)
                self.assertEqual(self.gh_calls(), [])
                self.assertTrue(worktree.exists())
                self.assertEqual(git(self.repo, "rev-parse", f"refs/heads/af/{flow_id}"), tip)
                common = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
                row = (common / ".af" / "evidence" / flow_id / "decisions.tsv").read_text().splitlines()[-1].split("\t")
                self.assertEqual(row[1:3], ["gate-merge", "ask"])
                self.assertIn("not merged", row[3])

    def test_merge_without_a_remote_does_not_merge_ask_without_owner_approval(self):
        self.write_gate_config(high_risk_paths=["docs/"])
        worktree, tip = self.local_flow("gate-local-ask")
        base = git(self.repo, "rev-parse", "HEAD")
        result, report = self.gate_merge(worktree, "gate-local-ask")
        self.assertEqual((result.returncode, report["decision"]), (3, "ask"), result.stdout)
        self.assertNotIn("merge", report)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), base)
        self.assertTrue(worktree.exists())
        self.assertEqual(self.gh_calls(), [])

    def test_merge_with_owner_approval_merges_ask_and_reports_pr_details(self):
        self.write_gate_config(high_risk_paths=["docs/"], auto_merge=False)
        worktree, tip = self.merge_flow("gate-merge-ask")

        result, report = self.gate_merge(worktree, "gate-merge-ask", "--owner-approved")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((report["decision"], report["merge"]), ("ask", "merged"))
        self.assertEqual(report["high_risk_paths"], ["docs/notes.md"])
        self.assertEqual(report["owner_approval_paths"], [])
        self.assertEqual((report["pr"], report["url"]), (7, "https://example.invalid/o/r/pull/7"))
        self.assertEqual(self.gh_calls(), [
            "pr view af/gate-merge-ask --json id,number,url,state,headRefOid,baseRefName,statusCheckRollup",
            f"pr merge 7 --squash --match-head-commit {tip}",
            "pr view af/gate-merge-ask --json state",
            "pr view af/gate-merge-ask --json state,headRefOid"])
        common = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        row = (common / ".af" / "evidence" / "gate-merge-ask" / "decisions.tsv").read_text().splitlines()[-1].split("\t")
        self.assertEqual(row[1:3], ["gate-merge", "merged"])
        self.assertIn("decision ask", row[3])

    def test_merge_cleans_up_the_recorded_worktree_outside_the_sibling_path(self):
        flow_id = "gate-merge-orca"
        worktree = self.base / "workspaces" / "repo-x" / flow_id  # an Orca-style path, not <repo>-<flow>
        worktree.parent.mkdir(parents=True)
        git(self.repo, "worktree", "add", "-q", "-b", f"af/{flow_id}", str(worktree))
        started = self.run_af("state", "start", "--repo", worktree, "--flow-id", flow_id,
                              "--base-sha", git(worktree, "rev-parse", "HEAD"),
                              "--config", self.config, "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        self.commit_file(worktree, flow_id, "docs/notes.md")
        self.run_full(worktree, flow_id)
        self.install_gh()
        tip = git(worktree, "rev-parse", f"refs/heads/af/{flow_id}")
        self.gh_pr(tip)
        self.merged_proof(tip)

        result, report = self.gate_merge(worktree, flow_id)

        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), result.stderr)
        self.assertEqual(report["cleanup"].get("removed"), True, report["cleanup"])
        self.assertFalse(worktree.exists())

    def test_merge_requires_an_open_pr_at_the_tested_tip(self):
        worktree, tip = self.merge_flow("gate-merge-pr")
        cases = [
            ("failed query", {"FAKE_GH_VIEW_EXIT": "1", "FAKE_GH_VIEW_OUT": ""}),
            ("bad json", {"FAKE_GH_VIEW_OUT": "not json"}),
            ("merged", None),
            ("moved tip", None),
        ]
        for label, overrides in cases:
            with self.subTest(label):
                self.env.pop("FAKE_GH_VIEW_EXIT", None)
                self.gh_pr(tip)
                if label == "merged": self.gh_pr(tip, state="MERGED")
                if label == "moved tip": self.gh_pr("0" * 40)
                self.env.update(overrides or {})
                result, report = self.gate_merge(worktree, "gate-merge-pr")
                self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
                self.assertIn("push the tested tip and open the PR", report["reasons"][0])
        self.assertTrue(all(call.startswith("pr view") for call in self.gh_calls()))

        self.env.pop("FAKE_GH_VIEW_EXIT", None)
        (self.bin / "gh").unlink()
        tools = self.base / "no-gh"
        tools.mkdir()
        for name in ("bash", "python3", "git", "dirname", "env", "sh"):
            (tools / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(tools)
        result, report = self.gate_merge(worktree, "gate-merge-pr")
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))

    def test_merge_is_blocked_while_ci_is_failing(self):
        worktree, tip = self.merge_flow("gate-merge-ci-fail")
        failing = [
            [{"__typename": "CheckRun", "name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"},
             {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "TIMED_OUT"}],
            [{"__typename": "StatusContext", "context": "ci/legacy", "state": "ERROR"},
             {"__typename": "CheckRun", "name": "slow", "status": "IN_PROGRESS", "conclusion": ""}],
        ]
        for rollup, names in zip(failing, ("lint", "ci/legacy")):
            with self.subTest(names):
                self.gh_pr(tip, rollup)
                result, report = self.gate_merge(worktree, "gate-merge-ci-fail")
                self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
                self.assertEqual(report["reasons"], [f"CI is failing: {names}"])
        self.assertTrue(all(call.startswith("pr view") for call in self.gh_calls()))

    def test_merge_enables_auto_merge_while_checks_are_pending(self):
        worktree, tip = self.merge_flow("gate-merge-pending")
        pending = [
            [{"__typename": "CheckRun", "name": "unit", "status": "QUEUED", "conclusion": ""}],
            [{"__typename": "StatusContext", "context": "ci/legacy", "state": "EXPECTED"}],
            [{"__typename": "CheckRun", "name": "a", "status": "COMPLETED", "conclusion": "SUCCESS"},
             {"__typename": "CheckRun", "name": "b", "status": "IN_PROGRESS", "conclusion": ""}],
        ]
        for rollup in pending:
            with self.subTest(rollup=rollup):
                self.gh_log.unlink(missing_ok=True)
                self.gh_pr(tip, rollup)
                self.required_checks(contexts=["unit", "ci/legacy"], rules=["b"])
                result, report = self.gate_merge(worktree, "gate-merge-pending")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(report["merge"], "auto")
                calls = self.gh_calls()
                self.assertEqual([call.split(" ")[0:2] for call in calls],
                                 [["pr", "view"], ["api", "repos/{owner}/{repo}/branches/main"],
                                  ["api", "repos/{owner}/{repo}/rules/branches/main"], ["api", "graphql"]])
                for expected in ("enablePullRequestAutoMerge", "mergeMethod: SQUASH", "expectedHeadOid",
                                 "id=PR_node1", f"oid={tip}"):
                    self.assertIn(expected, calls[-1])

    def test_merge_waits_when_a_pending_check_is_not_required(self):
        worktree, tip = self.merge_flow("gate-merge-unrequired")
        self.gh_pr(tip, [{"__typename": "CheckRun", "name": "unit", "status": "QUEUED", "conclusion": ""},
                         {"__typename": "CheckRun", "name": "e2e", "status": "IN_PROGRESS", "conclusion": ""},
                         {"__typename": "StatusContext", "context": "ci/legacy", "state": "PENDING"}])
        self.required_checks(contexts=["unit"])

        result, report = self.gate_merge(worktree, "gate-merge-unrequired")

        self.assertEqual(result.returncode, 4)
        self.assertEqual(report["merge"], "waiting_for_ci")
        self.assertEqual(report["reasons"], ["GitHub auto-merge would not wait for these non-required checks: "
                                             "e2e, ci/legacy"])
        self.assertFalse(any(call.startswith(("api graphql", "pr merge")) for call in self.gh_calls()))

    def test_merge_decides_an_empty_rollup_with_workflows_by_the_required_checks(self):
        worktree, tip = self.merge_flow("gate-merge-registering", path=".github/workflows/ci.yml")
        self.required_checks(rules=["build"])
        result, report = self.gate_merge(worktree, "gate-merge-registering")
        self.assertEqual((result.returncode, report["merge"]), (0, "auto"))
        self.assertTrue(self.gh_calls()[-1].startswith("api graphql "))

        self.gh_log.unlink()
        self.required_checks()
        result, report = self.gate_merge(worktree, "gate-merge-registering")
        self.assertEqual((result.returncode, report["merge"]), (4, "waiting_for_ci"))
        self.assertEqual(report["reasons"], ["CI has not registered checks and none are required"])
        self.assertFalse(any(call.startswith(("api graphql", "pr merge")) for call in self.gh_calls()))

    def test_merge_waits_when_the_required_checks_cannot_be_read(self):
        worktree, tip = self.merge_flow("gate-merge-api-error")
        self.gh_pr(tip, [{"__typename": "CheckRun", "name": "unit", "status": "QUEUED", "conclusion": ""}])
        for label, overrides in (
                ("branch api fails", {"FAKE_GH_BRANCH_EXIT": "1", "FAKE_GH_BRANCH_ERR": "HTTP 403"}),
                ("rules api fails", {"FAKE_GH_RULES_EXIT": "1", "FAKE_GH_RULES_ERR": "HTTP 500"}),
                ("branch bad json", {"FAKE_GH_BRANCH_OUT": "not json"}),
                ("branch null", {"FAKE_GH_BRANCH_OUT": "null"}),
                ("branch not an object", {"FAKE_GH_BRANCH_OUT": "[]"}),
                ("rules null", {"FAKE_GH_RULES_OUT": "null"}),
                ("rules not a list", {"FAKE_GH_RULES_OUT": "{}"}),
                ("rules page not a list", {"FAKE_GH_RULES_OUT": "[{}]"}),
                ("protection not an object", {"FAKE_GH_BRANCH_OUT": json.dumps({"protection": [1]})}),
                ("required_status_checks not an object",
                 {"FAKE_GH_BRANCH_OUT": json.dumps({"protection": {"required_status_checks": [1]}})}),
                ("contexts not strings",
                 {"FAKE_GH_BRANCH_OUT": json.dumps({"protection": {"required_status_checks": {"contexts": ["unit", 1]}}})}),
                ("contexts not a list",
                 {"FAKE_GH_BRANCH_OUT": json.dumps({"protection": {"required_status_checks": {"contexts": "unit", "checks": [{"context": "unit"}]}}})}),
                ("checks not objects",
                 {"FAKE_GH_BRANCH_OUT": json.dumps({"protection": {"required_status_checks": {"contexts": ["unit"], "checks": [1]}}})}),
                ("check context not a string",
                 {"FAKE_GH_BRANCH_OUT": json.dumps(
                     {"protection": {"required_status_checks": {"contexts": ["unit"], "checks": [{"context": 1}]}}})}),
                ("rule not an object", {"FAKE_GH_RULES_OUT": json.dumps([[1]])}),
                ("rule parameters not an object",
                 {"FAKE_GH_RULES_OUT": json.dumps([[{"type": "required_status_checks", "parameters": [1]}]])}),
                ("rule checks not a list",
                 {"FAKE_GH_RULES_OUT": json.dumps(
                     [[{"type": "required_status_checks", "parameters": {"required_status_checks": 1}}]])}),
                ("rule check context missing",
                 {"FAKE_GH_RULES_OUT": json.dumps(
                     [[{"type": "required_status_checks", "parameters": {"required_status_checks": [{}]}}]])})):
            with self.subTest(label):
                self.required_checks(contexts=["unit"])
                self.gh_log.unlink(missing_ok=True)
                self.env.update(overrides)
                result, report = self.gate_merge(worktree, "gate-merge-api-error")
                self.assertEqual((result.returncode, report["merge"]), (4, "waiting_for_ci"))
                self.assertTrue(report["reasons"][0])
                self.assertFalse(any(call.startswith(("api graphql", "pr merge")) for call in self.gh_calls()))
            for name in overrides: self.env.pop(name)

    def test_merge_reads_every_page_of_the_branch_rules(self):
        worktree, tip = self.merge_flow("gate-merge-pages")
        self.gh_pr(tip, [{"__typename": "CheckRun", "name": "unit", "status": "QUEUED", "conclusion": ""}])
        self.required_checks()
        other = {"type": "pull_request", "parameters": {}}
        late = {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "unit"}]}}
        self.env["FAKE_GH_RULES_OUT"] = json.dumps([[other] * 30, [late]])

        result, report = self.gate_merge(worktree, "gate-merge-pages")

        self.assertEqual((result.returncode, report["merge"]), (0, "auto"))
        rules_call = next(call for call in self.gh_calls() if "/rules/branches/" in call)
        self.assertIn("--paginate --slurp", rules_call)

    def test_merge_waits_when_a_pending_check_shares_a_name_with_another_check(self):
        worktree, tip = self.merge_flow("gate-merge-twin")
        self.gh_pr(tip, [{"__typename": "CheckRun", "name": "unit", "status": "QUEUED", "conclusion": ""},
                         {"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"},
                         {"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS", "conclusion": ""}])
        self.required_checks(contexts=["unit", "build"])

        result, report = self.gate_merge(worktree, "gate-merge-twin")

        self.assertEqual((result.returncode, report["merge"]), (4, "waiting_for_ci"))
        self.assertIn("build", report["reasons"][0])
        self.assertFalse(any(call.startswith(("api graphql", "pr merge")) for call in self.gh_calls()))

    def test_merge_reports_waiting_for_ci_when_auto_merge_cannot_be_enabled(self):
        worktree, tip = self.merge_flow("gate-merge-waiting")
        self.gh_pr(tip, [{"__typename": "CheckRun", "name": "unit", "status": "QUEUED", "conclusion": ""}])
        self.required_checks(contexts=["unit"])
        self.env.update(FAKE_GH_GRAPHQL_EXIT="1", FAKE_GH_GRAPHQL_ERR="Auto merge is not allowed")

        result, report = self.gate_merge(worktree, "gate-merge-waiting")

        self.assertEqual(result.returncode, 4)
        self.assertEqual((report["merge"], report["reasons"]), ("waiting_for_ci", ["Auto merge is not allowed"]))
        self.assertFalse(any(call.startswith("pr merge") for call in self.gh_calls()))

    def test_merge_merges_directly_when_no_check_is_failing_or_pending(self):
        worktree, tip = self.merge_flow("gate-merge-green")
        green = [
            [],
            [{"__typename": "CheckRun", "name": "a", "status": "COMPLETED", "conclusion": "SUCCESS"},
             {"__typename": "CheckRun", "name": "b", "status": "COMPLETED", "conclusion": "NEUTRAL"},
             {"__typename": "CheckRun", "name": "c", "status": "COMPLETED", "conclusion": "SKIPPED"},
             {"__typename": "StatusContext", "context": "ci/legacy", "state": "SUCCESS"}],
        ]
        for rollup in green:
            with self.subTest(rollup=rollup):
                self.gh_log.unlink(missing_ok=True)
                self.gh_pr(tip, rollup)
                result, report = self.gate_merge(worktree, "gate-merge-green")
                self.assertEqual((result.returncode, report["merge"]), (0, "merged"))
                self.assertEqual(self.gh_calls()[-3], f"pr merge 7 --squash --match-head-commit {tip}")

        self.env.update(FAKE_GH_MERGE_EXIT="1", FAKE_GH_MERGE_ERR="head moved")
        result, report = self.gate_merge(worktree, "gate-merge-green")
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
        self.assertEqual(report["reasons"], ["head moved"])

    def test_merge_reports_queued_until_github_says_merged(self):
        worktree, tip = self.merge_flow("gate-merge-queue")
        cases = [("merge queue", {"FAKE_GH_STATE_OUT": json.dumps({"state": "OPEN"})}),
                 ("state unreadable", {"FAKE_GH_STATE_EXIT": "1", "FAKE_GH_STATE_OUT": ""}),
                 ("merged", {})]
        for label, overrides in cases:
            with self.subTest(label):
                self.env.update(overrides)
                result, report = self.gate_merge(worktree, "gate-merge-queue")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(report["merge"], "merged" if label == "merged" else "queued")
            for name in overrides: self.env.pop(name)
            self.env["FAKE_GH_STATE_OUT"] = json.dumps({"state": "MERGED"})

    def merged_proof(self, tip):
        self.env["FAKE_GH_PROOF_OUT"] = json.dumps({"state": "MERGED", "headRefOid": tip})

    def test_merge_removes_the_flow_worktree_and_branch_once_merged(self):
        worktree, tip = self.merge_flow("gate-merge-clean")
        self.merged_proof(tip)

        # Run from inside the worktree that is about to be deleted.
        result = subprocess.run([str(ROOT / "bin" / "af"), "gate", "merge", "--repo", worktree,
                                 "--flow-id", "gate-merge-clean", "--tests", "pass", "--reviews", "pass"],
                                cwd=worktree, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        report = json.loads(result.stdout)

        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), result.stderr)
        self.assertEqual(report["cleanup"]["removed"], True)
        self.assertEqual(report["cleanup"]["remote_branch"], "no remote")
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/gate-merge-clean"), "")
        self.assertEqual(self.run_af("state", "advance", "--repo", self.repo, "--flow-id", "gate-merge-clean").returncode, 0)
        done = self.run_af("state", "complete", "--repo", self.repo, "--flow-id", "gate-merge-clean")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_merge_logs_a_merged_row_after_the_worktree_is_removed(self):
        worktree, tip = self.merge_flow("gate-merge-log")
        self.merged_proof(tip)
        result, report = self.gate_merge(worktree, "gate-merge-log")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), result.stderr)
        self.assertFalse(worktree.exists())
        common = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        rows = (common / ".af" / "evidence" / "gate-merge-log" / "decisions.tsv").read_text().splitlines()
        self.assertEqual(rows[-1].split("\t")[1:3], ["gate-merge", "merged"])
        self.assertEqual(rows[-1].split("\t")[4], tip)

    def test_merge_keeps_the_worktree_and_still_succeeds_when_cleanup_is_refused(self):
        worktree, tip = self.merge_flow("gate-merge-keep")
        # No merge proof: the fake gh reports the PR still OPEN when removal asks.
        result, report = self.gate_merge(worktree, "gate-merge-keep")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"))
        self.assertIn("not merged", report["cleanup"]["kept"])
        self.assertTrue(worktree.exists())

        # Work that appears after the gate evaluated is never discarded.
        self.merged_proof(tip)
        self.env["FAKE_GH_MERGE_TOUCH"] = str(worktree / "late.txt")
        result, report = self.gate_merge(worktree, "gate-merge-keep")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"))
        self.assertIn("untracked", report["cleanup"]["kept"])
        self.assertTrue((worktree / "late.txt").exists())

    def test_merge_does_not_clean_up_unless_github_says_merged(self):
        worktree, tip = self.merge_flow("gate-merge-nocleanup")
        self.merged_proof(tip)
        self.env["FAKE_GH_STATE_OUT"] = json.dumps({"state": "OPEN"})
        result, report = self.gate_merge(worktree, "gate-merge-nocleanup")
        self.assertEqual(report["merge"], "queued")
        self.assertNotIn("cleanup", report)
        self.env["FAKE_GH_STATE_OUT"] = json.dumps({"state": "MERGED"})
        self.gh_pr(tip, [{"__typename": "CheckRun", "name": "unit", "status": "QUEUED", "conclusion": ""}])
        self.required_checks(contexts=["unit"])
        result, report = self.gate_merge(worktree, "gate-merge-nocleanup")
        self.assertEqual(report["merge"], "auto")
        self.assertNotIn("cleanup", report)
        result, report = self.gate_merge(worktree, "gate-merge-nocleanup", tests="fail")
        self.assertEqual(report["decision"], "blocked")
        self.assertNotIn("cleanup", report)
        self.assertTrue(worktree.exists())

    def test_merge_on_a_reused_worktree_switches_back_and_keeps_the_folder(self):
        app = self.base / "app"
        git(self.repo, "worktree", "add", "-q", "-b", "feature", str(app))
        created = self.run_af("worktree", "create", "--repo", app, "--flow-id", "gate-merge-reuse",
                              "--reuse-current")
        self.assertEqual(created.returncode, 0, created.stderr)
        started = self.run_af("state", "start", "--repo", app, "--flow-id", "gate-merge-reuse",
                              "--base-sha", git(app, "rev-parse", "HEAD"), "--config", self.config,
                              "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        self.commit_file(app, "gate-merge-reuse", "docs/notes.md")
        self.run_full(app, "gate-merge-reuse")
        self.install_gh()
        tip = git(app, "rev-parse", "refs/heads/af/gate-merge-reuse")
        self.gh_pr(tip)
        self.merged_proof(tip)

        result, report = self.gate_merge(app, "gate-merge-reuse")

        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), result.stderr)
        self.assertEqual(report["cleanup"]["removed"], True)
        self.assertTrue(app.exists())
        self.assertEqual(git(app, "branch", "--show-current"), "feature")
        self.assertEqual(git(self.repo, "branch", "--list", "af/gate-merge-reuse"), "")

    def push_main(self, files):
        """Another PR lands on origin's main; nothing in self.repo learns about it."""
        other = self.base / "other-clone"
        if not other.exists():
            git(self.base, "clone", "-q", str(self.base / "origin.git"), str(other))
            for key, value in (("user.email", "other@example.invalid"), ("user.name", "Other"),
                               ("core.hooksPath", str(self.hooks))):
                git(other, "config", key, value)
        for relative, text in files.items():
            (other / relative).parent.mkdir(parents=True, exist_ok=True)
            (other / relative).write_text(text)
        git(other, "add", "-A")
        git(other, "commit", "-qm", "another PR")
        git(other, "push", "-q", "origin", "HEAD")
        return git(other, "rev-parse", "HEAD")

    def merge_main(self, flow, *args):
        # Fetch by path so no remote-tracking ref moves.
        git(flow, "fetch", "-q", str(self.base / "origin.git"), "main")
        git(flow, "merge", "-q", "--no-edit", *args, "FETCH_HEAD")

    def origin_flow(self, flow_id):
        self.write_gate_config(owner_approval_paths=["payments/"], high_risk_paths=["auth/"])
        (self.repo / "payments").mkdir()
        (self.repo / "payments" / "api.py").write_text("old\n")
        git(self.repo, "add", "payments/api.py")
        git(self.repo, "commit", "-qm", "payment code")
        self.add_origin()
        flow = self.create_flow(flow_id)
        self.commit_file(flow, flow_id, "docs/notes.md")
        return flow, git(flow, "rev-parse", "HEAD^")

    def recorded_base(self, flow_id):
        return json.loads((self.repo / ".git" / ".af" / "flows" / f"{flow_id}.json").read_text())["base_sha"]

    def assert_base_blocked(self, flow, flow_id, reason):
        """decide and merge both block on the change base, and merge never reaches gh."""
        self.install_gh()
        for run in (self.decide, self.gate_merge):
            result, report = run(flow, flow_id)
            self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stdout)
            self.assertIn("cannot compute the change base: ", report["reasons"][0])
            self.assertIn(reason, report["reasons"][0])
            self.assertEqual(report["head"], git(flow, "rev-parse", "HEAD"))
            self.assertNotIn("base", report)
            self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.gh_calls(), [])

    def test_decide_counts_only_the_flows_files_after_merging_a_new_main(self):
        flow, base_sha = self.origin_flow("gate-merged-main")
        landed = self.push_main({"payments/api.py": "fixed\n", "auth/login.py": "new\n"})
        self.merge_main(flow)

        self.run_full(flow, "gate-merged-main")
        result, report = self.decide(flow, "gate-merged-main")

        self.assertEqual((result.returncode, report["decision"]), (0, "merge"), result.stdout)
        self.assertEqual((report["high_risk_paths"], report["owner_approval_paths"]), ([], []))
        self.assertEqual((report["base"], report["head"]), (landed, git(flow, "rev-parse", "HEAD")))
        self.assertEqual(self.recorded_base("gate-merged-main"), base_sha)

    def test_a_flow_created_while_local_main_is_behind_merges_with_only_its_own_paths(self):
        self.write_gate_config(high_risk_paths=["*"])
        self.add_origin()
        landed = self.push_main({"auth/login.py": "new\n"})
        self.assertNotEqual(git(self.repo, "rev-parse", "HEAD"), landed)
        flow = self.create_flow("gate-behind")
        self.assertEqual(self.recorded_base("gate-behind"), landed)
        self.commit_file(flow, "gate-behind", "docs/notes.md")
        self.run_full(flow, "gate-behind")
        result, report = self.decide(flow, "gate-behind")
        self.assertEqual((result.returncode, report["decision"], report["high_risk_paths"], report["base"]),
                         (0, "ask", ["docs/notes.md"], landed), result.stdout)

        self.write_gate_config(high_risk_paths=["auth/"])
        flow = self.create_flow("gate-behind-merge")
        self.commit_file(flow, "gate-behind-merge", "docs/notes.md")
        self.run_full(flow, "gate-behind-merge")
        result, report = self.decide(flow, "gate-behind-merge")
        self.assertEqual((result.returncode, report["decision"], report["high_risk_paths"]), (0, "merge", []), result.stdout)

    def test_a_merge_that_undoes_mains_payment_fix_needs_the_owner(self):
        flow, base_sha = self.origin_flow("gate-undone-fix")
        landed = self.push_main({"payments/api.py": "fixed\n"})
        self.merge_main(flow, "--no-commit", "--no-ff")
        git(flow, "checkout", "-q", base_sha, "--", "payments/api.py")
        git(flow, "commit", "-qm", "merge main, keep the old payment code")
        self.run_full(flow, "gate-undone-fix")
        self.install_gh()

        for run in (self.decide, self.gate_merge):
            result, report = run(flow, "gate-undone-fix")
            self.assertEqual((result.returncode, report["decision"]), (3, "owner"), result.stdout)
            self.assertEqual(report["owner_approval_paths"], ["payments/api.py"])
            self.assertEqual((report["base"], report["head"]), (landed, git(flow, "rev-parse", "HEAD")))
        self.assertEqual(self.gh_calls(), [])

    def test_a_payment_change_made_after_merging_main_needs_the_owner(self):
        flow, _ = self.origin_flow("gate-own-payment")
        self.push_main({"auth/login.py": "new\n"})
        self.merge_main(flow)
        self.commit_file(flow, "gate-own-payment", "payments/api.py", "mine\n")
        self.run_full(flow, "gate-own-payment")
        result, report = self.decide(flow, "gate-own-payment")
        self.assertEqual((result.returncode, report["decision"]), (3, "owner"), result.stdout)
        self.assertEqual((report["high_risk_paths"], report["owner_approval_paths"]), ([], ["payments/api.py"]))

    def test_base_stays_base_sha_when_main_moved_but_was_never_merged(self):
        flow, base_sha = self.origin_flow("gate-unmerged-main")
        self.commit_file(flow, "gate-unmerged-main", "auth/session.py")
        self.push_main({"payments/api.py": "fixed\n"})
        self.run_full(flow, "gate-unmerged-main")
        result, report = self.decide(flow, "gate-unmerged-main")
        self.assertEqual((result.returncode, report["decision"]), (0, "ask"), result.stdout)
        self.assertEqual((report["high_risk_paths"], report["owner_approval_paths"]), (["auth/session.py"], []))
        self.assertEqual(report["base"], base_sha)

    def test_decide_refreshes_a_stale_main_without_a_local_origin_head(self):
        flow, base_sha = self.origin_flow("gate-stale-refs")
        git(self.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        landed = self.push_main({"payments/api.py": "fixed\n"})
        self.merge_main(flow)
        self.assertEqual(git(flow, "rev-parse", "refs/remotes/origin/main"), base_sha)
        self.run_full(flow, "gate-stale-refs")
        result, report = self.decide(flow, "gate-stale-refs")
        self.assertEqual((result.returncode, report["decision"], report["base"]), (0, "merge", landed), result.stdout)
        self.assertEqual(git(flow, "rev-parse", "refs/remotes/origin/main"), landed)

    def test_an_unreachable_remote_blocks_even_with_a_local_tracking_ref(self):
        flow, base_sha = self.origin_flow("gate-unreachable")
        (self.base / "origin.git").rename(self.base / "gone.git")
        self.assertEqual(git(flow, "rev-parse", "refs/remotes/origin/main"), base_sha)
        self.assert_base_blocked(flow, "gate-unreachable", "does not appear to be a git repository")

    def test_a_failed_fetch_blocks_even_when_ls_remote_works_and_a_tracking_ref_exists(self):
        flow, base_sha = self.origin_flow("gate-fetch-fails")
        landed = self.push_main({"auth/login.py": "new\n"})
        origin = self.base / "origin.git"
        # Without its tree the new tip is still advertised but cannot be packed.
        tree = git(origin, "rev-parse", f"{landed}^{{tree}}")
        (origin / "objects" / tree[:2] / tree[2:]).unlink()
        self.assertIn(landed, git(flow, "ls-remote", "--symref", "origin", "HEAD"))
        self.assertEqual(git(flow, "rev-parse", "refs/remotes/origin/main"), base_sha)
        self.assert_base_blocked(flow, "gate-fetch-fails", tree)
        self.assertEqual(git(flow, "rev-parse", "refs/remotes/origin/main"), base_sha)

    def test_a_remote_without_a_default_branch_blocks(self):
        flow, base_sha = self.origin_flow("gate-no-default")
        git(self.base / "origin.git", "update-ref", "--no-deref", "HEAD", base_sha)
        self.assert_base_blocked(flow, "gate-no-default", "origin does not report a default branch")

    def test_several_remotes_without_origin_block(self):
        flow, _ = self.origin_flow("gate-two-remotes")
        git(self.repo, "remote", "rename", "origin", "upstream")
        git(self.repo, "remote", "add", "fork", str(self.bare_remote("fork.git")))
        self.assert_base_blocked(flow, "gate-two-remotes", "several remotes and none is named origin")

    def test_unrelated_histories_block(self):
        flow, _ = self.origin_flow("gate-unrelated")
        git(flow, "reset", "-q", "--hard", git(flow, "commit-tree", "HEAD^{tree}", "-m", "orphan"))
        self.assert_base_blocked(flow, "gate-unrelated", "no common ancestor")

    def test_several_merge_bases_block(self):
        flow, _ = self.origin_flow("gate-criss-cross")
        mine = git(flow, "rev-parse", "HEAD")
        landed = self.push_main({"auth/login.py": "new\n"})
        self.merge_main(flow)
        crossed = git(flow, "commit-tree", "HEAD^{tree}", "-p", landed, "-p", mine, "-m", "crossed")
        git(flow, "push", "-q", str(self.base / "origin.git"), f"{crossed}:refs/heads/main")
        self.assert_base_blocked(flow, "gate-criss-cross", "merge main into af/gate-criss-cross and retry")

    def test_network_git_timeout_and_os_error_become_runtime_errors(self):
        import sys
        from unittest import mock
        sys.path.insert(0, str(ROOT / "lib"))
        import worktree
        for error in (subprocess.TimeoutExpired("git", 60), OSError("no git")):
            with self.subTest(error=error), mock.patch.object(worktree.subprocess, "run", side_effect=error) as run:
                with self.assertRaises(RuntimeError) as raised:
                    worktree.network_git(self.repo, "origin", "ls-remote", "origin")
                self.assertEqual("run git fetch origin by hand" in str(raised.exception),
                                 isinstance(error, subprocess.TimeoutExpired), raised.exception)
                self.assertEqual(run.call_args.kwargs["timeout"], 60)
                self.assertEqual(run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_every_merge_outcome_reports_base_and_head(self):
        flow, tip = self.merge_flow("gate-shas")
        used = (git(self.repo, "rev-parse", "HEAD"), tip)
        pending = [{"__typename": "CheckRun", "name": "unit", "status": "QUEUED", "conclusion": ""}]
        for outcome, rollup, required, state, tests in (
                ("blocked", [], [], "OPEN", "fail"), ("waiting_for_ci", pending, [], "OPEN", "pass"),
                ("auto", pending, ["unit"], "OPEN", "pass"), ("queued", [], [], "OPEN", "pass"),
                ("merged", [], [], "MERGED", "pass")):
            with self.subTest(outcome):
                self.gh_pr(tip, rollup)
                self.required_checks(contexts=required)
                self.env["FAKE_GH_STATE_OUT"] = json.dumps({"state": state})
                _, report = self.gate_merge(flow, "gate-shas", tests=tests)
                self.assertEqual(report.get("merge", report["decision"]), outcome)
                self.assertEqual((report["base"], report["head"]), used)
        (flow / "README.md").write_text("dirty\n")
        _, report = self.decide(flow, "gate-shas")
        self.assertEqual((report["decision"], report["head"]), ("blocked", tip))
        self.assertNotIn("base", report)

    def test_without_a_remote_the_base_is_the_recorded_base_sha(self):
        flow, tip = self.local_flow("gate-no-remote")
        base_sha = self.recorded_base("gate-no-remote")
        for run in (self.decide, self.gate_merge):
            result, report = run(flow, "gate-no-remote")
            self.assertEqual((result.returncode, report["decision"]), (0, "merge"), result.stdout)
            self.assertEqual((report["base"], report["head"]), (base_sha, tip))
        self.assertEqual(report["merge"], "merged")

    CI = {"repo": "o/r", "checks": ["gate"], "local_test": ""}

    def check_run(self, name="gate", status="COMPLETED", conclusion="SUCCESS"):
        return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}

    def ci_flow(self, flow_id, path="docs/notes.md", **settings):
        """A flow whose config trusts CI, with an open PR at the tip and a green gate check."""
        self.write_gate_config(ci_evidence={**self.CI, **settings})
        worktree, tip = self.merge_flow(flow_id, path, full=False)
        self.ci_pr(tip)
        return worktree, tip

    def ci_pr(self, tip, rollup=None, **extra):
        self.gh_pr(tip, [self.check_run()] if rollup is None else rollup,
                   **{"url": "https://github.com/O/r/pull/7", **extra})

    def assert_ci_blocked(self, worktree, flow_id, reason):
        """Both decide and merge refuse, and nothing is merged or enabled."""
        for run in (lambda: self.decide(worktree, flow_id, tests="ci"),
                    lambda: self.gate_merge(worktree, flow_id, "--owner-approved", tests="ci")):
            result, report = run()
            self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stderr)
            self.assertIn(reason, report["reasons"][0])
            self.assertNotIn("ci_evidence", report)
        self.assertFalse([call for call in self.gh_calls() if call.startswith(("pr merge", "api graphql"))])

    def repaired(self, worktree, flow_id, suite="full"):
        """Fail a suite at the current tip, then commit a repair; returns (failed head, new head)."""
        self.test_bin.write_text("#!/bin/sh\nexit 1\n")
        failed = self.run_af("gate", "test", "--repo", worktree, "--flow-id", flow_id, "--suite", suite)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.test_bin.write_text("#!/bin/sh\nexit 0\n")
        old = git(worktree, "rev-parse", "HEAD")
        self.commit_file(worktree, flow_id, "docs/repair.md")
        return old, git(worktree, "rev-parse", "HEAD")

    def assert_needs_review(self, answer):
        result, report = answer
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stderr)
        self.assertIn("--reviewed-head", " ".join(report["reasons"]))
        return report

    def test_a_repaired_head_needs_its_own_review_before_a_remote_merge(self):
        worktree, _ = self.merge_flow("review-remote", full=False)
        old, new = self.repaired(worktree, "review-remote")
        self.run_full(worktree, "review-remote")
        self.gh_pr(new)
        for run in (self.decide, self.gate_merge):
            report = self.assert_needs_review(run(worktree, "review-remote"))
            self.assertIn("review", report["reasons"][0])
            self.assertIn(new[:12], report["reasons"][0])
            for stale in (old, "HEAD", "af/review-remote", new[:7], new[:12], new.upper(), new + "0", ""):
                with self.subTest(run=run.__name__, stale=stale):
                    self.assert_needs_review(run(worktree, "review-remote", "--reviewed-head", stale))
        self.assertFalse([call for call in self.gh_calls() if call.startswith("pr merge")])

        result, report = self.decide(worktree, "review-remote", "--reviewed-head", new)
        self.assertEqual((result.returncode, report["decision"]), (0, "merge"), result.stdout)
        self.assertEqual(report["reviewed_head"], new)
        log = next((self.repo / ".git").glob("**/review-remote/decisions.tsv")).read_text().splitlines()
        self.assertEqual(log[0], "ts\tkind\tresult\treason\thead")
        self.assertIn(f"reviewed head (host statement) {new}", log[-1].split("\t")[3])
        self.gate_merge(worktree, "review-remote", "--reviewed-head", new)
        self.assertTrue([call for call in self.gh_calls() if call.startswith("pr merge")])

    def test_a_repaired_head_needs_its_own_review_before_a_local_merge(self):
        worktree, _ = self.local_flow("review-local")
        old, new = self.repaired(worktree, "review-local")
        self.run_full(worktree, "review-local")
        self.assert_needs_review(self.gate_merge(worktree, "review-local"))
        self.assert_needs_review(self.gate_merge(worktree, "review-local", "--reviewed-head", old))
        result, report = self.gate_merge(worktree, "review-local", "--reviewed-head", new)
        self.assertEqual((result.returncode, report.get("merge")), (0, "merged"), result.stdout)

    def test_no_earlier_failure_needs_no_reviewed_head_but_a_given_one_is_checked(self):
        worktree, first = self.merge_flow("review-clean")
        # A dirty run that passed, and a failure at the current head that a rerun cleared, are not repairs.
        (worktree / "draft.md").write_text("draft\n")
        self.run_full(worktree, "review-clean")
        (worktree / "draft.md").unlink()
        self.commit_file(worktree, "review-clean", "docs/more.md")
        self.test_bin.write_text("#!/bin/sh\nexit 1\n")
        self.run_af("gate", "test", "--repo", worktree, "--flow-id", "review-clean", "--suite", "full")
        self.test_bin.write_text("#!/bin/sh\nexit 0\n")
        self.run_full(worktree, "review-clean")
        result, report = self.decide(worktree, "review-clean")
        self.assertEqual((result.returncode, report["decision"]), (0, "merge"), result.stdout)
        self.assertNotIn("reviewed_head", report)
        self.assert_needs_review(self.decide(worktree, "review-clean", "--reviewed-head", first))

    def test_failures_that_leave_a_record_require_a_review_with_ci_evidence_too(self):
        for name, suite in (("focused", "focused"), ("full", "full")):
            with self.subTest(name=name):
                flow = f"review-ci-{name}"
                worktree, _ = self.ci_flow(flow)
                _, new = self.repaired(worktree, flow, suite)
                self.ci_pr(new)
                self.assert_needs_review(self.decide(worktree, flow, tests="ci"))
                self.assert_needs_review(self.gate_merge(worktree, flow, tests="ci"))
                result, report = self.decide(worktree, flow, "--reviewed-head", new, tests="ci")
                self.assertEqual((result.returncode, report["decision"]), (0, "merge"), result.stdout)

    def test_a_ci_failure_the_gate_saw_requires_a_review_of_the_repaired_head(self):
        cases = {"failed": ("FAILURE", True), "missing": ("SKIPPED", False)}
        for name, (conclusion, needed) in cases.items():
            with self.subTest(name=name):
                flow = f"review-saw-{name}"
                worktree, tip = self.ci_flow(flow)
                self.ci_pr(tip, [self.check_run(conclusion=conclusion)])
                self.assertEqual(self.decide(worktree, flow, tests="ci")[1]["decision"], "blocked")
                self.commit_file(worktree, flow, "docs/repair.md")
                self.ci_pr(git(worktree, "rev-parse", "HEAD"))
                answer = self.decide(worktree, flow, tests="ci")
                if needed: self.assert_needs_review(answer)
                else: self.assertEqual(answer[1]["decision"], "merge", answer[1])

        worktree, tip = self.merge_flow("review-saw-merge")
        self.gh_pr(tip, [self.check_run(conclusion="FAILURE")])
        self.assertIn("CI is failing", self.gate_merge(worktree, "review-saw-merge")[1]["reasons"][0])
        self.commit_file(worktree, "review-saw-merge", "docs/repair.md")
        self.run_full(worktree, "review-saw-merge")
        self.assert_needs_review(self.decide(worktree, "review-saw-merge"))

    # --- every way a merge could miss valid evidence for the final head ---

    def records(self, flow_id):
        return sorted((self.repo / ".git/.af/evidence" / flow_id).glob("gate-test-*.json"))

    def test_a_full_run_that_ends_abnormally_clears_an_earlier_pass(self):
        cases = {"bytes": ("printf '\\377\\376'; exit 1", 1), "exception": ("printf '\\377'; kill -9 $$", None),
                 "timeout": ("sleep 30", 124), "interrupted": ("kill -9 $PPID; sleep 1; exit 1", None)}
        for name, (body, code) in cases.items():
            with self.subTest(name=name):
                flow = f"end-{name}"
                self.write_gate_config(test_timeout_minutes=0.02 if name == "timeout" else 1)
                tree, _ = self.merge_flow(flow)
                self.assertEqual(self.decide(tree, flow)[1]["decision"], "merge")
                self.test_bin.write_text(f"#!/bin/sh\n{body}\n")
                failed = self.run_af("gate", "test", "--repo", tree, "--flow-id", flow, "--suite", "full")
                self.assertNotEqual(failed.returncode, 0, failed.stdout)
                if code is not None:
                    self.assertEqual(json.loads(failed.stdout)["exit_status"], code)
                self.test_bin.write_text("#!/bin/sh\nexit 0\n")
                self.assertEqual(len(self.records(flow)), 2)
                self.assertIs(json.loads(self.records(flow)[-1].read_text())["passed"], False)
                for run in (self.decide, self.gate_merge):
                    result, report = run(tree, flow)
                    self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
                    self.assertIn("no passing full-suite test run", report["reasons"][0])
                self.run_full(tree, flow)
                self.assertEqual(self.decide(tree, flow)[1]["decision"], "merge")

    def test_a_result_that_cannot_be_saved_leaves_an_unfinished_record(self):
        tree, _ = self.merge_flow("end-unsaved")
        directory = self.records("end-unsaved")[0].parent
        self.addCleanup(directory.chmod, 0o755)
        for code in (0, 1):
            with self.subTest(code=code):
                self.test_bin.write_text(f"#!/bin/sh\nchmod 555 '{directory}'\nexit {code}\n")
                tested = self.run_af("gate", "test", "--repo", tree, "--flow-id", "end-unsaved", "--suite", "full")
                directory.chmod(0o755)
                self.assertEqual(tested.returncode, code, tested.stderr)
                self.assertIn("warning", tested.stderr)
                last = json.loads(self.records("end-unsaved")[-1].read_text())
                self.assertEqual((last["passed"], last["exit_status"]), (False, None))
                self.assertEqual(self.decide(tree, "end-unsaved")[1]["decision"], "blocked")

    def test_the_logged_head_is_the_head_that_was_evaluated(self):
        """The branch moves while CI is read (decide) or while merge starts: the row keeps the evaluated head."""
        tree, tip = self.ci_flow("row-decide")
        self.ci_pr(tip, [self.check_run(conclusion="FAILURE")])
        self.on_gh_view(f"git -C '{tree}' commit -q --allow-empty -m later")
        result, report = self.decide(tree, "row-decide", tests="ci")
        self.assertEqual((report["decision"], report["head"]), ("blocked", tip), result.stderr)
        self.assertNotEqual(git(tree, "rev-parse", "HEAD"), tip)
        self.assertEqual(self.last_row("row-decide")[1:3] + self.last_row("row-decide")[4:],
                         ["gate-decide", "blocked", tip])

    def test_the_logged_head_of_a_merge_is_the_head_that_was_evaluated(self):
        real = shutil.which("git")
        for nth in (1, 2, 3):
            if nth > 1: self.doCleanups(); self.setUp()
            with self.subTest(nth=nth):
                flow = f"row-merge-{nth}"
                tree, _ = self.merge_flow(flow)
                count = self.base / f"count-{nth}"
                self.script_in_bin("git", f"""#!/bin/sh
{real} "$@"; code=$?
case "$*" in *"--verify --quiet refs/heads/af/{flow}"*) echo x >> '{count}'
  [ "$(wc -l < '{count}')" -ne {nth} ] || {real} -C '{tree}' commit -q --allow-empty -m later >/dev/null;; esac
exit $code
""")
                result, report = self.gate_merge(tree, flow)
                (self.bin / "git").unlink()
                # The third read is the last check itself: af still merges the commit it evaluated, not the later one.
                self.assertEqual(report["decision"], "merge" if nth == 3 else "blocked", report)
                self.assertEqual(self.last_row(flow)[4], report["head"], result.stderr)

    def script_in_bin(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def last_row(self, flow_id):
        return (self.repo / ".git/.af/evidence" / flow_id / "decisions.tsv").read_text().splitlines()[-1].split("\t")

    def on_gh_view(self, command, nth=1):
        """Run a shell command after the nth `gh pr view` was answered."""
        if not (self.bin / "gh.real").exists():
            (self.bin / "gh").rename(self.bin / "gh.real")
        self.script_in_bin("gh", f"""#!/bin/sh
'{self.bin}/gh.real' "$@"; code=$?
if [ "$1 $2" = "pr view" ] && [ "$(grep -c '^pr view' "$GH_LOG")" -eq {nth} ]; then {command}; fi >/dev/null
exit $code
""")

    def changes(self, tree, flow_id):
        """Shell commands for what can change after the evaluation: evidence, the branch, the remotes."""
        head = git(tree, "rev-parse", "HEAD")
        evidence = self.repo / ".git/.af/evidence" / flow_id
        saved = {}
        for name, record in {
                "failed run": {"scope": "full", "command": "fake-test full", "head": head, "exit_status": 1, "passed": False},
                "failed earlier head": {"scope": "full", "head": "0" * 40, "exit_status": 1, "passed": False}}.items():
            saved[name] = self.base / f"{flow_id}-{name.replace(' ', '-')}.json"
            saved[name].write_text(json.dumps(record))
        return {**{name: f"cp '{path}' '{evidence}/gate-test-99999999T000000000000Z.json'" for name, path in saved.items()},
                "branch moved": f"git -C '{tree}' commit -q --allow-empty -m later",
                "remote gone": f"git -C '{self.repo}' remote remove gh-fixture"}

    def assert_change_blocks(self, tree, flow_id, tests):
        head = git(self.repo, "rev-parse", "HEAD")
        result, report = self.gate_merge(tree, flow_id, tests=tests)
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stdout + result.stderr)
        self.assertNotIn("merge", report)
        self.assertNotIn("ci_evidence", report)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertFalse([call for call in self.gh_calls() if call.startswith(("pr merge", "api graphql"))])

    def test_a_change_after_the_evaluation_stops_a_remote_merge(self):
        names = ("failed run", "failed earlier head", "branch moved", "remote gone")
        for number, (tests, pending, name) in enumerate(
                (tests, pending, name) for tests, pending in (("pass", False), ("pass", True), ("ci", False)) for name in names):
            with self.subTest(tests=tests, pending=pending, name=name):
                self.doCleanups()
                self.setUp()
                flow = f"late-{number}"
                # A required check that still runs makes af ask for auto-merge; `--tests ci` already refuses it.
                rollup = [self.check_run()] + ([self.check_run("optional", "IN_PROGRESS", None)] if pending else [])
                if tests == "ci":
                    tree, tip = self.ci_flow(flow, local_test="fake-test full")
                    tested = self.run_af("gate", "test", "--repo", tree, "--flow-id", flow, "--suite", "local")
                    self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
                else:
                    tree, tip = self.merge_flow(flow)
                self.ci_pr(tip, rollup)
                if pending: self.required_checks(contexts=["optional"])
                self.on_gh_view(self.changes(tree, flow)[name], 1 if tests == "pass" else 2)
                self.assert_change_blocks(tree, flow, tests)

    def test_a_change_after_the_evaluation_stops_a_local_merge(self):
        real = shutil.which("git")
        for name in ("failed run", "failed earlier head", "branch moved", "remote added"):
            with self.subTest(name=name):
                flow = "late-local-" + name.replace(" ", "-")
                tree, _ = self.local_flow(flow)
                changes = {**self.changes(tree, flow),
                           "remote added": f"{real} -C '{self.repo}' remote add late https://example.invalid/x.git"}
                self.script_in_bin("git", f"""#!/bin/sh
{real} "$@"; code=$?
case " $* " in *" commit-tree "*) PATH="{os.path.dirname(real)}:$PATH"; {{ {changes[name]}; }} >/dev/null;; esac
exit $code
""")
                self.assert_change_blocks(tree, flow, "pass")
                (self.bin / "git").unlink()

    def test_only_a_clean_checkout_proves_a_local_test(self):
        tree, _ = self.ci_flow("clean-local", local_test="fake-test full")
        test = lambda: self.run_af("gate", "test", "--repo", tree, "--flow-id", "clean-local", "--suite", "local")
        self.assertEqual(test().returncode, 0)
        record = self.records("clean-local")[0]
        good = json.loads(record.read_text())
        for name, change in {"old format": None, "dirty": False, "not a boolean": "yes"}.items():
            with self.subTest(name=name):
                bad = {**good, "clean_checkout": change}
                if change is None: del bad["clean_checkout"]
                record.write_text(json.dumps(bad))
                self.assert_ci_blocked(tree, "clean-local", "no passing local_test run at the flow head")
        self.assertEqual(test().returncode, 0)
        self.assertEqual(self.decide(tree, "clean-local", tests="ci")[1]["decision"], "merge")

    def test_a_failure_of_any_suite_at_the_head_clears_the_full_pass_until_a_rerun(self):
        tree, _ = self.merge_flow("any-suite")
        self.test_bin.write_text("#!/bin/sh\nexit 1\n")
        self.run_af("gate", "test", "--repo", tree, "--flow-id", "any-suite", "--suite", "focused")
        self.test_bin.write_text("#!/bin/sh\nexit 0\n")
        self.assertEqual(self.decide(tree, "any-suite")[1]["decision"], "blocked")
        self.run_full(tree, "any-suite")
        (tree / "draft.md").write_text("draft\n")  # a dirty run proves nothing, but it is not a failure
        self.run_full(tree, "any-suite")
        (tree / "draft.md").unlink()
        self.assertEqual(self.decide(tree, "any-suite")[1]["decision"], "merge")

    def test_an_unreadable_test_record_counts_as_an_earlier_failure(self):
        worktree, tip = self.merge_flow("review-corrupt")
        record = next((self.repo / ".git").glob("**/review-corrupt/gate-test-*.json"))
        for text in ("{", "[]", "null"):
            with self.subTest(text=text):
                (record.parent / "gate-test-00000000T000000.json").write_text(text)
                self.assert_needs_review(self.decide(worktree, "review-corrupt"))
                self.assertEqual(self.decide(worktree, "review-corrupt", "--reviewed-head", tip)[1]["decision"], "merge")

    def test_ci_tests_are_refused_when_the_repository_did_not_enable_them(self):
        worktree, tip = self.merge_flow("ci-off")
        self.ci_pr(tip)
        self.assert_ci_blocked(worktree, "ci-off", "ci_evidence is not configured")
        self.assertEqual(self.gh_calls(), [])
        result, report = self.decide(worktree, "ci-off")
        self.assertEqual((result.returncode, report["decision"]), (0, "merge"))
        self.assertNotIn("ci_evidence", report)

    def test_ci_tests_replace_the_local_full_suite_when_everything_passed(self):
        worktree, tip = self.ci_flow("ci-green")
        self.required_checks(contexts=["unit"], rules=["legacy"])
        self.ci_pr(tip, [self.check_run(), self.check_run("unit"),
                         {"__typename": "StatusContext", "context": "legacy", "state": "SUCCESS"},
                         self.check_run("optional", conclusion="SKIPPED")])
        result, report = self.decide(worktree, "ci-green", tests="ci")
        self.assertEqual((result.returncode, report["decision"]), (0, "merge"), report)
        self.assertEqual(report["ci_evidence"], {"repo": "o/r", "pr": 7, "checks": ["gate", "legacy", "unit"],
                                                 "local_test": ""})
        self.assertIn("api repos/o/r/branches/main", self.gh_calls())
        log = next(self.repo.glob(".git/.af/evidence/ci-green/decisions.tsv"))
        self.assertIn("tests proven by CI on PR 7: gate, legacy, unit", log.read_text())
        result, report = self.gate_merge(worktree, "ci-green", tests="ci")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), report)
        self.assertIn(f"pr merge 7 --squash --match-head-commit {tip}", self.gh_calls())
        self.assertEqual(log.read_text().count("tests proven by CI on PR 7"), 2)
        self.assertFalse(self.test_log.exists() and "fake-test" in self.test_log.read_text())

    def test_ci_tests_need_the_configured_repository_and_an_open_pr_at_the_tip(self):
        worktree, tip = self.ci_flow("ci-pr")
        cases = [("sha", {"headRefOid": "0" * 40}, "is not at the flow head"),
                 ("no sha", {"headRefOid": None}, "is not at the flow head"),
                 ("repo", {"url": "https://github.com/o/other/pull/7"}, "is not in o/r"),
                 ("repo prefix", {"url": "https://github.com/o/r2/pull/7"}, "is not in o/r"),
                 ("host", {"url": "https://example.invalid/o/r/pull/7"}, "is not in o/r"),
                 ("no url", {"url": None}, "is not in o/r"),
                 ("closed", {"state": "CLOSED"}, "is not open")]
        for name, extra, reason in cases:
            with self.subTest(name):
                self.ci_pr(tip, **extra)
                self.assert_ci_blocked(worktree, "ci-pr", reason)

    def test_ci_tests_need_every_listed_and_required_check_to_succeed(self):
        worktree, tip = self.ci_flow("ci-checks", checks=["gate", "e2e"])
        gate, e2e = self.check_run(), self.check_run("e2e")
        cases = [("empty", [], "gate (missing)"), ("null", None, "gate (missing)"),
                 ("missing", [gate], "e2e (missing)"),
                 ("other name", [gate, self.check_run("e2e (1)")], "e2e (missing)"),
                 ("rerun pending", [gate, e2e, self.check_run("e2e", "QUEUED", "")], "e2e (QUEUED)"),
                 ("no conclusion", [gate, self.check_run("e2e", conclusion=None)], "e2e (unknown)")]
        cases += [(word, [gate, self.check_run("e2e", conclusion=word)], f"e2e ({word})") for word in
                  ("FAILURE", "SKIPPED", "CANCELLED", "NEUTRAL", "TIMED_OUT", "ACTION_REQUIRED", "STALE")]
        cases += [(word, [gate, self.check_run("e2e", word, "")], f"e2e ({word})") for word in
                  ("IN_PROGRESS", "QUEUED")]
        cases += [(f"context {word}", [gate, {"context": "e2e", "state": word}], f"e2e ({word})") for word in
                  ("PENDING", "EXPECTED", "FAILURE", "ERROR")]
        for name, rollup, reason in cases:
            with self.subTest(name):
                self.ci_pr(tip, rollup if rollup is not None else [])
                if rollup is None: self.ci_pr(tip, statusCheckRollup=None)
                self.assert_ci_blocked(worktree, "ci-checks", reason)
        for required in ({"contexts": ["unit"]}, {"rules": ["unit"]}):
            with self.subTest(required=required):
                self.required_checks(**required)
                self.ci_pr(tip, [gate, e2e])
                self.assert_ci_blocked(worktree, "ci-checks", "unit (missing)")

    def test_ci_tests_are_refused_when_github_cannot_be_read(self):
        worktree, tip = self.ci_flow("ci-unreadable")
        for name, broken, reason in (
                ("pr view fails", {"FAKE_GH_VIEW_EXIT": "1", "FAKE_GH_VIEW_ERR": "HTTP 502"}, "HTTP 502"),
                ("pr view bad json", {"FAKE_GH_VIEW_OUT": "nope"}, "invalid JSON"),
                ("pr view not an object", {"FAKE_GH_VIEW_OUT": "[]"}, "unexpected"),
                ("rollup not a list", {"FAKE_GH_VIEW_OUT": json.dumps({
                    "number": 7, "url": "https://github.com/o/r/pull/7", "state": "OPEN", "headRefOid": tip,
                    "baseRefName": "main", "statusCheckRollup": {"gate": "SUCCESS"}})}, "unexpected"),
                ("branch api fails", {"FAKE_GH_BRANCH_EXIT": "1", "FAKE_GH_BRANCH_ERR": "HTTP 403"}, "HTTP 403"),
                ("rules api fails", {"FAKE_GH_RULES_EXIT": "1", "FAKE_GH_RULES_ERR": "HTTP 500"}, "HTTP 500")):
            with self.subTest(name):
                saved = dict(self.env)
                self.env.update(broken)
                self.assert_ci_blocked(worktree, "ci-unreadable", reason)
                self.env = saved

    def test_ci_tests_need_a_passing_local_test_at_the_same_head(self):
        worktree, tip = self.ci_flow("ci-local", local_test="fake-test native")
        reason = "no passing local_test run at the flow head"
        def gate_test(suite):
            return self.run_af("gate", "test", "--repo", worktree, "--flow-id", "ci-local", "--suite", suite)
        self.assert_ci_blocked(worktree, "ci-local", reason)
        self.assertEqual(gate_test("full").returncode, 0)
        self.assert_ci_blocked(worktree, "ci-local", reason)

        self.assertEqual(gate_test("local").returncode, 0)
        self.assertIn("native", self.test_log.read_text())
        self.assertEqual(gate_test("focused").returncode, 0)  # a later run of another suite does not hide it
        result, report = self.decide(worktree, "ci-local", tests="ci")
        self.assertEqual((result.returncode, report["decision"]), (0, "merge"), report)
        self.assertEqual(report["ci_evidence"]["local_test"], "fake-test native")

        self.test_bin.write_text("#!/bin/sh\nexit 1\n")
        self.assertEqual(gate_test("local").returncode, 1)  # the latest local run decides
        self.assert_ci_blocked(worktree, "ci-local", reason)
        self.test_bin.write_text("#!/bin/sh\nexit 0\n")
        (worktree / "dirty.txt").write_text("x")
        gate_test("local")
        (worktree / "dirty.txt").unlink()
        self.assert_ci_blocked(worktree, "ci-local", reason)

        self.assertEqual(gate_test("local").returncode, 0)
        self.commit_file(worktree, "ci-local", "docs/more.md")
        self.ci_pr(git(worktree, "rev-parse", "HEAD"))
        self.assert_ci_blocked(worktree, "ci-local", reason)

    def test_ci_tests_are_refused_when_the_latest_evidence_is_unreadable(self):
        worktree, tip = self.ci_flow("ci-corrupt", local_test="fake-test native")
        self.assertEqual(self.run_af("gate", "test", "--repo", worktree, "--flow-id", "ci-corrupt",
                                     "--suite", "local").returncode, 0)
        newest = next(self.repo.glob(".git/.af/evidence/ci-corrupt")) / "gate-test-99999999T999999.json"
        for text in ("nope", "[]"):
            with self.subTest(text):
                newest.write_text(text)
                self.assert_ci_blocked(worktree, "ci-corrupt", "no passing local_test run at the flow head")

    def test_merge_waits_for_a_pending_check_that_ci_evidence_does_not_list(self):
        worktree, tip = self.ci_flow("ci-pending")
        self.ci_pr(tip, [self.check_run(), self.check_run("slow", status="IN_PROGRESS", conclusion="")])
        result, report = self.gate_merge(worktree, "ci-pending", tests="ci")
        self.assertEqual((result.returncode, report["merge"]), (4, "waiting_for_ci"), report)
        self.assertFalse([call for call in self.gh_calls() if call.startswith(("pr merge", "api graphql"))])

    def test_the_local_suite_needs_a_configured_command(self):
        for name, setup in (("unset", {}), ("none", {"ci_evidence": self.CI})):
            with self.subTest(name):
                self.write_gate_config(**setup)
                worktree = self.create_flow(f"ci-suite-{name}")
                result = self.run_af("gate", "test", "--repo", worktree, "--flow-id", f"ci-suite-{name}",
                                     "--suite", "local")
                self.assertEqual(result.returncode, 2)
                self.assertIn("ci_evidence.local_test is not configured", result.stdout)

    def test_ci_tests_are_checked_again_when_the_head_moves_after_the_decision(self):
        worktree, tip = self.ci_flow("ci-moved")
        self.assertEqual(self.decide(worktree, "ci-moved", tests="ci")[0].returncode, 0)
        self.commit_file(worktree, "ci-moved", "docs/more.md")
        self.assert_ci_blocked(worktree, "ci-moved", "is not at the flow head")
        self.ci_pr(git(worktree, "rev-parse", "HEAD"), [self.check_run(status="IN_PROGRESS", conclusion="")])
        self.assert_ci_blocked(worktree, "ci-moved", "gate (IN_PROGRESS)")

    def test_merge_checks_ci_again_on_the_pr_it_is_about_to_merge(self):
        worktree, tip = self.ci_flow("ci-again")
        green = self.env["FAKE_GH_VIEW_OUT"]
        for name, rollup, extra in (("skipped rerun", [self.check_run(conclusion="SKIPPED")], {}),
                                    ("gone", [], {}), ("other pr", None, {"number": 8, "url": "https://github.com/o/r/pull/8"})):
            with self.subTest(name):
                self.gh_log.unlink(missing_ok=True)
                self.ci_pr(tip, rollup, **extra)
                self.env.update(FAKE_GH_VIEW_LATER=self.env["FAKE_GH_VIEW_OUT"], FAKE_GH_VIEW_OUT=green)
                result, report = self.gate_merge(worktree, "ci-again", tests="ci")
                self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), report)
                self.assertIn("CI evidence changed", report["reasons"][0])
                self.assertFalse([call for call in self.gh_calls() if call.startswith("pr merge")])

    def test_merge_blocks_when_github_requires_another_check_after_the_decision(self):
        worktree, tip = self.ci_flow("ci-required-later")
        self.ci_pr(tip, [self.check_run(), self.check_run("unit")])
        before = self.env["FAKE_GH_BRANCH_OUT"]
        self.required_checks(contexts=["unit"])
        self.env.update(FAKE_GH_BRANCH_LATER=self.env["FAKE_GH_BRANCH_OUT"], FAKE_GH_BRANCH_OUT=before)
        result, report = self.gate_merge(worktree, "ci-required-later", tests="ci")
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), report)
        self.assertIn("CI evidence changed", report["reasons"][0])
        self.assertFalse([call for call in self.gh_calls() if call.startswith("pr merge")])

    MANUAL = "name: Release\non:\n  workflow_dispatch:\njobs: {}\n"
    ON_PR = "on: [pull_request]\njobs: {}\n"
    NOT_REGISTERED = ["CI has not registered checks and none are required"]

    def tip_workflows(self, worktree, flow_id, files):
        """Commit exactly these workflow files on the flow branch and open the PR at the new, tested tip."""
        self.commit_workflows(worktree, files)
        self.run_full(worktree, flow_id)
        tip = git(worktree, "rev-parse", "HEAD")
        self.gh_pr(tip)
        return tip

    def commit_workflows(self, checkout, files):
        folder = checkout / ".github" / "workflows"
        shutil.rmtree(folder, ignore_errors=True)
        for name, text in files.items():
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        git(checkout, "add", "-A")
        git(checkout, "commit", "-q", "--allow-empty", "-m", "workflows")

    def push_workflows(self, files, branch="main"):
        """The remote's branch gets exactly these workflow files; nothing in self.repo learns about it."""
        other = self.base / "workflow-clone"
        if not other.exists():
            git(self.base, "clone", "-q", str(self.base / "gh-fixture.git"), str(other))
            for key, value in (("user.email", "other@example.invalid"), ("user.name", "Other"),
                               ("core.hooksPath", str(self.hooks))):
                git(other, "config", key, value)
        git(other, "checkout", "-q", "-B", branch, "origin/main")
        self.commit_workflows(other, files)
        git(other, "push", "-q", "-f", "origin", branch)
        self.required_checks()
        return git(other, "rev-parse", "HEAD")

    def manual_flow(self, flow_id, head=None, base=None, path="docs/notes.md"):
        """A flow with an open PR without checks; its tip and the remote's main have a manual-only workflow by default."""
        worktree, _ = self.merge_flow(flow_id, path, full=False)
        tip = self.tip_workflows(worktree, flow_id, {"release.yml": self.MANUAL} if head is None else head)
        self.push_workflows({"release.yml": self.MANUAL} if base is None else base)
        return worktree, tip

    def assert_merged_without_checks(self, worktree, flow_id, tip, *extra):
        self.gh_log.unlink(missing_ok=True)
        result, report = self.gate_merge(worktree, flow_id, *extra)
        self.assertEqual((result.returncode, report.get("merge")), (0, "merged"), (report, result.stderr))
        self.assertIs(report["pr_checks"]["expected"], False)
        self.assertEqual([call.split(" --")[0] for call in self.gh_calls()][:4], [
            f"pr view af/{flow_id}", "api repos/{owner}/{repo}/branches/main",
            "api repos/{owner}/{repo}/rules/branches/main", "pr merge 7"])
        self.assertIn(f"pr merge 7 --squash --match-head-commit {tip}", self.gh_calls())
        return report

    def assert_waits_for_checks(self, worktree, flow_id, *why, extra=()):
        self.gh_log.unlink(missing_ok=True)
        result, report = self.gate_merge(worktree, flow_id, *extra)
        self.assertEqual((result.returncode, report.get("merge"), report["reasons"]),
                         (4, "waiting_for_ci", self.NOT_REGISTERED), (report, result.stderr))
        self.assertIs(report["pr_checks"]["expected"], True)
        for part in why: self.assertIn(part, report["pr_checks"]["why"])
        self.assert_nothing_merged()

    def test_merge_without_any_workflow_file_reports_no_pr_checks(self):
        worktree, tip = self.merge_flow("wf-none")
        result, report = self.gate_merge(worktree, "wf-none")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), report)
        self.assertNotIn("pr_checks", report)
        self.assertFalse([call for call in self.gh_calls() if call.startswith("api")])

    def test_merge_goes_on_when_every_workflow_is_manual(self):
        worktree, tip = self.manual_flow("wf-manual")
        report = self.assert_merged_without_checks(worktree, "wf-manual", tip)
        self.assertEqual(report["pr_checks"]["why"],
                         "every workflow file at the flow head, on main starts only by: workflow_dispatch")
        self.push_workflows({"a.yml": "on: [workflow_call, 'repository_dispatch']\n",
                             "b.yaml": "on:\n  schedule:\n    - cron: '0 0 * * *'\n"})
        report = self.assert_merged_without_checks(worktree, "wf-manual", tip)
        self.assertTrue(report["pr_checks"]["why"].endswith(
            ": repository_dispatch, schedule, workflow_call, workflow_dispatch"), report)
        self.env["FAKE_GH_STATE_OUT"] = json.dumps({"state": "OPEN"})
        report = self.gate_merge(worktree, "wf-manual")[1]
        self.assertEqual((report["merge"], report["pr_checks"]["expected"]), ("queued", False))

    def test_merge_of_a_manual_only_payment_change_needs_the_owner(self):
        self.write_gate_config(owner_approval_paths=["payments/"])
        worktree, tip = self.manual_flow("wf-manual-pay", path="payments/a.py")
        result, report = self.gate_merge(worktree, "wf-manual-pay")
        self.assertEqual((result.returncode, report["decision"]), (3, "owner"))
        self.assertNotIn("pr_checks", report)
        self.assertEqual(self.gh_calls(), [])
        self.assert_merged_without_checks(worktree, "wf-manual-pay", tip, "--owner-approved")

    def test_merge_waits_for_every_workflow_that_is_not_certainly_manual(self):
        worktree, tip = self.manual_flow("wf-uncertain")
        for label, text, why in (
                ("pull request", self.ON_PR, "starts on pull_request"), ("push", "on: push\n", "starts on push"),
                ("push to a branch", "on:\n  push:\n    branches: [main]\n", "starts on push"),
                ("manual and push", "on: [workflow_dispatch, push]\n", "starts on push"),
                ("workflow_run", "on:\n  workflow_run:\n    workflows: [x]\n", "starts on workflow_run"),
                ("unknown", "on: brand_new\n", "starts on brand_new"),
                ("unreadable", "on: {workflow_dispatch: }\n", "cannot read its `on`")):
            with self.subTest(label):
                self.push_workflows({"release.yml": self.MANUAL, "zz.yml": text})
                self.assert_waits_for_checks(worktree, "wf-uncertain", ".github/workflows/zz.yml on main", why)
        self.push_workflows({"release.yml": self.MANUAL, "README.md": "# Our workflows\n"})
        self.assert_waits_for_checks(worktree, "wf-uncertain", "README.md", "cannot read its `on`")
        self.push_workflows({"release.yml": self.MANUAL})
        self.tip_workflows(worktree, "wf-uncertain", {"release.yml": self.MANUAL, "ci.yml": self.ON_PR})
        self.assert_waits_for_checks(worktree, "wf-uncertain", ".github/workflows/ci.yml at the flow head", "pull_request")

    def test_merge_reads_workflow_files_as_git_stores_them(self):
        worktree, tip = self.manual_flow("wf-stored")
        folder = worktree / ".github" / "workflows"
        (folder / "link.yml").symlink_to("../../shared.yml")
        (folder / os.fsdecode("caf\u00e9 x.yml".encode())).write_text(self.MANUAL)
        git(worktree, "add", "-A")
        git(worktree, "update-index", "--add", "--cacheinfo", f"160000,{tip},.github/workflows/module")
        git(worktree, "commit", "-qm", "odd files")
        (folder / "module").mkdir()
        self.run_full(worktree, "wf-stored")
        self.gh_pr(git(worktree, "rev-parse", "HEAD"))
        self.assert_waits_for_checks(worktree, "wf-stored", "link.yml at the flow head", "cannot read its `on`")
        (folder / "link.yml").unlink()
        git(worktree, "commit", "-qam", "only the submodule")
        self.run_full(worktree, "wf-stored")
        self.gh_pr(git(worktree, "rev-parse", "HEAD"))
        self.assert_waits_for_checks(worktree, "wf-stored", "module at the flow head", "cannot read its `on`")
        # It has no blob to read, which is no failure of Git: required checks can still be waited for.
        self.required_checks(contexts=["unit"])
        result, report = self.gate_merge(worktree, "wf-stored")
        self.assertEqual((result.returncode, report["merge"]), (0, "auto"), report)
        self.assertNotIn("pr_checks", report)

    def test_merge_waits_when_the_pr_removes_the_pull_request_workflow(self):
        worktree, _ = self.manual_flow("wf-removed", head={}, base={"ci.yml": self.ON_PR})
        self.assert_waits_for_checks(worktree, "wf-removed", "ci.yml on main", "pull_request")
        self.tip_workflows(worktree, "wf-removed", {"release.yml": self.MANUAL})
        self.assert_waits_for_checks(worktree, "wf-removed", "ci.yml on main", "pull_request")
        self.tip_workflows(worktree, "wf-removed", {"ci.yml": self.MANUAL})
        self.assert_waits_for_checks(worktree, "wf-removed", "ci.yml on main", "pull_request")

    def test_merge_reads_the_default_branch_when_the_pr_has_another_base(self):
        worktree, tip = self.manual_flow("wf-other-base")
        dev = self.push_workflows({"release.yml": self.MANUAL}, branch="dev")
        self.gh_pr(tip, baseRefName="dev")
        answer = json.loads(self.env["FAKE_GH_BRANCH_OUT"])
        self.env["FAKE_GH_BRANCH_OUT"] = json.dumps({**answer, "commit": {"sha": dev}})
        result, report = self.gate_merge(worktree, "wf-other-base")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), report)
        self.assertIn("at the flow head, on dev, on main", report["pr_checks"]["why"])
        self.push_workflows({"target.yml": "on: pull_request_target\n"})
        self.env["FAKE_GH_BRANCH_OUT"] = json.dumps({**answer, "commit": {"sha": dev}})
        self.assert_waits_for_checks(worktree, "wf-other-base", "target.yml on main", "pull_request_target")

    def test_merge_waits_when_the_base_branch_cannot_be_proven(self):
        worktree, tip = self.manual_flow("wf-base")
        self.gh_pr(tip, baseRefName="gone")
        self.assert_waits_for_checks(worktree, "wf-base", "cannot read branch gone")
        self.gh_pr(tip)
        answer = json.loads(self.env["FAKE_GH_BRANCH_OUT"])
        for label, commit in (("missing", {}), ("null", {"commit": None}), ("no sha", {"commit": {}}),
                              ("not an object", {"commit": [1]}), ("different", {"commit": {"sha": "1" * 40}})):
            with self.subTest(label):
                del answer["commit"]
                answer.update(commit)
                self.env["FAKE_GH_BRANCH_OUT"] = json.dumps(answer)
                answer.setdefault("commit", None)
                self.assert_waits_for_checks(worktree, "wf-base", "main", "GitHub")

    def test_merge_waits_for_an_unreadable_base_even_without_any_workflow_file(self):
        worktree, tip = self.merge_flow("wf-base-none")
        self.gh_pr(tip, baseRefName="gone")
        self.assert_waits_for_checks(worktree, "wf-base-none", "cannot read branch gone")

    def assert_waits_for_unreadable_workflows(self, worktree, flow_id, *why, extra=()):
        """The same wait with a required check, which auto-merge would otherwise wait for, and without one."""
        self.required_checks(contexts=["unit"])
        self.gh_log.unlink(missing_ok=True)
        result, report = self.gate_merge(worktree, flow_id, *extra)
        self.assertEqual((result.returncode, report.get("merge")), (4, "waiting_for_ci"), (report, result.stderr))
        self.assertIs(report["pr_checks"]["expected"], True)
        for part in why: self.assertIn(part, report["pr_checks"]["why"])
        self.assertEqual(report["reasons"], ["CI has not registered checks and the workflow files could not be read: "
                                             + report["pr_checks"]["why"]])
        self.assert_nothing_merged()
        self.required_checks()
        self.assert_waits_for_checks(worktree, flow_id, *why, extra=extra)

    def test_merge_waits_for_an_unreadable_base_also_with_a_required_check(self):
        worktree, tip = self.manual_flow("wf-gone", head={"ci.yml": self.ON_PR})
        self.gh_pr(tip, baseRefName="gone")
        self.assert_waits_for_unreadable_workflows(worktree, "wf-gone", "cannot read branch gone")
        self.write_gate_config(owner_approval_paths=["payments/"])
        worktree, tip = self.manual_flow("wf-gone-pay", path="payments/a.py")
        self.gh_pr(tip, baseRefName="gone")
        self.assert_waits_for_unreadable_workflows(worktree, "wf-gone-pay", "cannot read branch gone", extra=("--owner-approved",))

    def test_merge_waits_for_an_unreadable_default_branch_also_with_a_required_check(self):
        worktree, tip = self.manual_flow("wf-no-default")
        fixture = shlex.quote(str(self.base / "gh-fixture.git"))
        # Only after the decision, which reads the default branch too.
        self.env["FAKE_GH_VIEW_RUN"] = f"git -C {fixture} symbolic-ref HEAD refs/heads/none"
        for contexts in (["unit"], []):
            git(self.base / "gh-fixture.git", "symbolic-ref", "HEAD", "refs/heads/main")
            self.required_checks(contexts=contexts)
            result, report = self.gate_merge(worktree, "wf-no-default")
            self.assertEqual((result.returncode, report.get("merge")), (4, "waiting_for_ci"), (report, result.stderr))
            self.assertIn("cannot read the default branch", report["pr_checks"]["why"])
            self.assert_nothing_merged()

    def test_merge_waits_for_a_missing_git_object_also_with_a_required_check(self):
        worktree, tip = self.manual_flow("wf-lost")
        remote = git(self.repo, "remote").split()[0]
        # The pull_request file sorts first: a failure of Git counts more than a cause found before it.
        for label, lost, why in (("blob", ".github/workflows/zz.yml", "zz.yml on main"),
                                 ("tree", ".github/workflows", "cannot read the workflow files on main")):
            with self.subTest(label):
                sha = self.push_workflows({"ci.yml": self.ON_PR, "zz.yml": f"# {label}\n{self.MANUAL}"})
                git(worktree, "fetch", "-q", remote, f"+refs/heads/main:refs/remotes/{remote}/main")
                name = git(worktree, "rev-parse", f"{sha}:{lost}")
                (self.repo / ".git" / "objects" / name[:2] / name[2:]).unlink()
                self.assert_waits_for_unreadable_workflows(worktree, "wf-lost", why)

    def test_merge_with_an_ordinary_cause_and_a_required_check_enables_auto_merge(self):
        worktree, tip = self.manual_flow("wf-ordinary")
        for label, text in (("pull request", self.ON_PR), ("unclear", "on: {push: }\n")):
            with self.subTest(label):
                self.push_workflows({"ci.yml": text})
                self.required_checks(contexts=["unit"])
                result, report = self.gate_merge(worktree, "wf-ordinary")
                self.assertEqual((result.returncode, report["merge"]), (0, "auto"), report)
                self.assertNotIn("pr_checks", report)

    def test_merge_without_checks_waits_for_a_rule_it_cannot_name(self):
        worktree, tip = self.manual_flow("wf-rules")
        for rule, why in (({}, "no readable type"), ({"type": None}, "no readable type"), ({"type": ["x"]}, "no readable type"),
                          ({"type": "required_status_checks"}, "rule of type required_status_checks"),
                          ({"type": "required_status_checks", "parameters": {"required_status_checks": []}},
                           "rule of type required_status_checks")):
            with self.subTest(rule=rule):
                self.env["FAKE_GH_RULES_OUT"] = json.dumps([[{"type": "deletion"}], [rule]])
                self.assert_waits_for_checks(worktree, "wf-rules", why)
        self.env["FAKE_GH_RULES_OUT"] = json.dumps([[{"type": "deletion"}]])
        self.assert_merged_without_checks(worktree, "wf-rules", tip)

    def test_merge_encodes_the_base_branch_in_both_endpoints(self):
        worktree, tip = self.manual_flow("wf-braces")
        sha = self.push_workflows({"release.yml": self.MANUAL}, branch="rel/x-{owner}#1%")
        self.gh_pr(tip, baseRefName="rel/x-{owner}#1%")
        self.env["FAKE_GH_BRANCH_OUT"] = json.dumps({"commit": {"sha": sha}, "protection": {}})
        result, report = self.gate_merge(worktree, "wf-braces")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), report)
        self.assertEqual([call for call in self.gh_calls() if call.startswith("api")], [
            "api repos/{owner}/{repo}/branches/rel/x-%7Bowner%7D%231%25",
            "api repos/{owner}/{repo}/rules/branches/rel/x-%7Bowner%7D%231%25 --paginate --slurp"])

    def test_merge_of_a_manual_only_repository_still_follows_required_checks(self):
        self.write_gate_config(owner_approval_paths=["payments/"])
        worktree, tip = self.manual_flow("wf-required")
        self.required_checks(contexts=["unit"])
        result, report = self.gate_merge(worktree, "wf-required")
        self.assertEqual((result.returncode, report["merge"]), (0, "auto"), report)
        self.assertNotIn("pr_checks", report)
        self.assertTrue(self.gh_calls()[-1].startswith("api graphql "))

        self.env.update(FAKE_GH_BRANCH_EXIT="1", FAKE_GH_BRANCH_ERR="HTTP 403")
        result, report = self.gate_merge(worktree, "wf-required")
        self.assertEqual((result.returncode, report["merge"], report["reasons"]), (4, "waiting_for_ci", ["HTTP 403"]))
        self.assertNotIn("pr_checks", report)
        for name in ("FAKE_GH_BRANCH_EXIT", "FAKE_GH_BRANCH_ERR"): del self.env[name]

        self.required_checks()
        for kind in ("workflows", "code_scanning", "code_quality"):
            with self.subTest(kind):
                self.env["FAKE_GH_RULES_OUT"] = json.dumps([[{"type": "pull_request"}], [{"type": kind}]])
                self.assert_waits_for_checks(worktree, "wf-required", f"rule of type {kind}")

        self.commit_file(worktree, "wf-required", "payments/a.py")
        self.run_full(worktree, "wf-required")
        self.gh_pr(git(worktree, "rev-parse", "HEAD"))
        self.required_checks(contexts=["unit"])
        self.gh_log.unlink()
        result, report = self.gate_merge(worktree, "wf-required", "--owner-approved")
        self.assertEqual((result.returncode, report["merge"]), (4, "waiting_for_ci"), report)
        self.assertIn("unit", report["reasons"][0])
        self.assertIn("run af gate merge again", report["reasons"][0])
        self.assertNotIn("pr_checks", report)
        self.assert_nothing_merged()

    def test_merge_of_a_manual_only_repository_blocks_when_the_head_moves_meanwhile(self):
        worktree, tip = self.manual_flow("wf-moving")
        self.env["FAKE_GH_RULES_RUN"] = f"git -C {shlex.quote(str(worktree))} commit -q --allow-empty -m moved"
        result, report = self.gate_merge(worktree, "wf-moving")
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), report)
        self.assertIn("moved after it was checked", report["reasons"][0])
        self.assertNotIn("pr_checks", report)
        self.assert_nothing_merged()

    def pay_and_plain(self, flow_id, full=True):
        """Two flows, one that changes payment code and one that does not: ((name, worktree, tip, options), ...)."""
        pay, pay_tip = self.merge_flow(f"{flow_id}-pay", "payments/a.py", full=full)
        plain, plain_tip = self.merge_flow(f"{flow_id}-plain", full=full)
        return (f"{flow_id}-pay", pay, pay_tip), (f"{flow_id}-plain", plain, plain_tip)

    def test_merge_of_a_payment_change_needs_every_finished_check_to_succeed(self):
        self.write_gate_config(owner_approval_paths=["payments/"])
        pay, plain = self.pay_and_plain("pay-skip")
        ok = self.check_run("ok")
        cases = {
            "lint (SKIPPED), unit (NEUTRAL)": [ok, self.check_run("lint", conclusion="SKIPPED"),
                                               self.check_run("unit", conclusion="NEUTRAL")],
            "lint (unknown)": [ok, self.check_run("lint", conclusion="")],
            "lint (BRAND_NEW)": [self.check_run("lint", conclusion="BRAND_NEW")],
            "ok (SKIPPED)": [ok, self.check_run("ok", conclusion="SKIPPED")],
            "legacy (unknown)": [{"__typename": "StatusContext", "context": "legacy", "state": ""}],
            "legacy (ODD)": [ok, {"__typename": "StatusContext", "context": "legacy", "state": "ODD"}],
        }
        for listed, rollup in cases.items():
            with self.subTest(listed):
                self.gh_log.unlink(missing_ok=True)
                self.gh_pr(pay[2], rollup)
                self.assertEqual(self.gate_merge(pay[1], pay[0])[0].returncode, 3)
                result, report = self.gate_merge(pay[1], pay[0], "--owner-approved")
                self.assertEqual((result.returncode, report["decision"], report["reasons"]), (
                    2, "blocked", [f"payment changes need every check to succeed: {listed}"]))
                self.assertNotIn("pr_checks", report)
                self.assert_nothing_merged()
                self.gh_pr(plain[2], rollup)
                result, report = self.gate_merge(plain[1], plain[0])
                self.assertEqual((result.returncode, report["merge"]), (0, "merged"), report)
        self.gh_pr(pay[2], [ok, {"__typename": "StatusContext", "context": "legacy", "state": "SUCCESS"}])
        result, report = self.gate_merge(pay[1], pay[0], "--owner-approved")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), report)

    def test_merge_with_a_failed_check_lists_every_outcome_of_a_payment_change(self):
        self.write_gate_config(owner_approval_paths=["payments/"])
        rollup = [self.check_run("unit", conclusion="FAILURE"), self.check_run("lint", conclusion="SKIPPED")]
        extra = {"pay-fail-pay": ["payment changes need every check to succeed: unit (FAILURE), lint (SKIPPED)"],
                 "pay-fail-plain": []}
        for flow_id, worktree, tip in self.pay_and_plain("pay-fail"):
            with self.subTest(flow_id):
                self.gh_pr(tip, rollup)
                result, report = self.gate_merge(worktree, flow_id, "--owner-approved")
                self.assertEqual((result.returncode, report["decision"], report["reasons"]),
                                 (2, "blocked", ["CI is failing: unit", *extra[flow_id]]))
        self.assert_nothing_merged()

    def test_merge_of_a_payment_change_never_enables_auto_merge_while_checks_run(self):
        self.write_gate_config(owner_approval_paths=["payments/"])
        pay, plain = self.pay_and_plain("pay-pending")
        running = [self.check_run("ok"), self.check_run("unit", "IN_PROGRESS", ""),
                   {"__typename": "StatusContext", "context": "legacy", "state": "PENDING"}]
        self.required_checks(contexts=["unit", "legacy"])
        self.gh_pr(pay[2], running)
        result, report = self.gate_merge(pay[1], pay[0], "--owner-approved")
        self.assertEqual((result.returncode, report["merge"]), (4, "waiting_for_ci"), report)
        self.assertIn("unit, legacy", report["reasons"][0])
        self.assertIn("run af gate merge again", report["reasons"][0])
        self.assertNotIn("pr_checks", report)
        self.gh_pr(pay[2], [*running, self.check_run("lint", conclusion="SKIPPED")])
        result, report = self.gate_merge(pay[1], pay[0], "--owner-approved")
        self.assertEqual((result.returncode, report["reasons"]),
                         (2, ["payment changes need every check to succeed: lint (SKIPPED)"]))
        self.assert_nothing_merged()
        self.gh_pr(plain[2], running)
        result, report = self.gate_merge(plain[1], plain[0])
        self.assertEqual((result.returncode, report["merge"]), (0, "auto"), report)

    def test_merge_of_a_payment_change_with_ci_tests_refuses_an_unlisted_skipped_check(self):
        self.write_gate_config(ci_evidence=self.CI, owner_approval_paths=["payments/"])
        for flow_id, worktree, tip in self.pay_and_plain("pay-ci", full=False):
            with self.subTest(flow_id):
                self.ci_pr(tip, [self.check_run(), self.check_run("lint", conclusion="SKIPPED")])
                result, report = self.gate_merge(worktree, flow_id, "--owner-approved", tests="ci")
                if flow_id.endswith("plain"):
                    self.assertEqual((result.returncode, report["merge"]), (0, "merged"), report)
                else:
                    self.assertEqual((result.returncode, report["reasons"]),
                                     (2, ["payment changes need every check to succeed: lint (SKIPPED)"]))
                    self.assert_nothing_merged()

    def test_ci_tests_change_neither_reviews_nor_owner_approval(self):
        self.write_gate_config(ci_evidence=self.CI, owner_approval_paths=["payments/"], high_risk_paths=["auth/"])
        for flow_id, path, decision, status in (("ci-owner", "payments/a.py", "owner", 3),
                                                ("ci-ask", "auth/a.py", "ask", 0)):
            with self.subTest(decision):
                worktree, tip = self.merge_flow(flow_id, path, full=False)
                self.ci_pr(tip)
                result, report = self.decide(worktree, flow_id, tests="ci")
                self.assertEqual((result.returncode, report["decision"]), (status, decision))
                result, report = self.gate_merge(worktree, flow_id, tests="ci")
                self.assertEqual((result.returncode, report["decision"]), (3, decision))
                self.assertFalse([call for call in self.gh_calls() if call.startswith("pr merge")])
                for reviews in ("fail", "pending"):
                    result, report = self.decide(worktree, flow_id, tests="ci", reviews=reviews)
                    self.assertEqual((result.returncode, report["reasons"]), (2, ["tests and reviews must pass"]))

    def test_ci_tests_do_not_apply_to_a_merge_without_a_remote(self):
        self.write_gate_config(ci_evidence=self.CI)
        worktree, tip = self.local_flow("ci-no-remote")
        self.assert_ci_blocked(worktree, "ci-no-remote", "without a Git remote")
        self.assertEqual(self.gh_calls(), [])
        result, report = self.gate_merge(worktree, "ci-no-remote")
        self.assertEqual((result.returncode, report["merge"]), (0, "merged"), report)

    PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
    LINK = "https://proof.example.invalid/1"
    SCREEN = {"visual_evidence": {"paths": ["ui/**/*.tsx", "!ui/**/*.test.tsx"]}}

    def screen_flow(self, flow_id, path="ui/home.tsx", local=False, **config):
        """A flow with a full pass at its tip that changed `path` in a project whose screen files are ui/**/*.tsx."""
        self.write_gate_config(**{**self.SCREEN, **config})
        tree, tip = (self.local_flow if local else self.merge_flow)(flow_id, path)
        self.pr_talk(tip, f"Proof: {self.LINK}")
        return tree, tip

    def pr_talk(self, tip, body="", comments=(), **extra):
        self.env["FAKE_GH_TALK_OUT"] = json.dumps({"number": 7, "headRefOid": tip, "body": body,
                                                   "comments": [{"body": text} for text in comments], **extra})

    def evidence_file(self, name, content):
        path = self.base / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return path

    def record_evidence(self, tree, flow_id, media=None, steps=None, link=LINK):
        media = [self.evidence_file("shot.png", self.PNG)] if media is None else media
        steps = self.evidence_file("steps-output", "opened the page\nsaved it\n") if steps is None else steps
        return self.run_af("gate", "evidence", "--repo", tree, "--flow-id", flow_id,
                           "--media", *media, "--steps", steps, "--link", link)

    def recorded(self, tree, flow_id, **options):
        result = self.record_evidence(tree, flow_id, **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def evidence_entries(self, flow_id):
        """Everything in the flow's evidence directory that is or could become visual evidence, drafts included."""
        directory = self.repo / ".git/.af/evidence" / flow_id
        return [path.name for path in directory.iterdir() if "visual" in path.name] if directory.exists() else []

    def assert_nothing_merged(self):
        self.assertFalse([call for call in self.gh_calls() if call.startswith(("pr merge", "api graphql"))])

    def assert_visual_blocked(self, tree, flow_id, reason, *extra):
        """Both decide and merge refuse with the reason and the next command, and nothing is merged."""
        head = git(self.repo, "rev-parse", "HEAD")
        self.gh_log.unlink(missing_ok=True)
        for run in (lambda: self.decide(tree, flow_id), lambda: self.gate_merge(tree, flow_id, *extra)):
            result, report = run()
            self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stderr)
            self.assertIn(reason, report["reasons"][-1])
            for part in ("af gate evidence --repo ", f"--flow-id {flow_id}", "--media", "--steps", "--link"):
                self.assertIn(part, report["reasons"][-1])
            self.assertNotIn("visual_evidence", report)
            self.assertNotIn("merge", report)
            self.assertEqual(result.stderr, "")
        self.assert_nothing_merged()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertTrue(tree.exists())

    def assert_not_recorded(self, result, flow_id, reason):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.evidence_entries(flow_id), [])

    def test_a_screen_change_needs_evidence_at_the_tip(self):
        for local in (False, True):
            with self.subTest(local=local):
                flow = f"visual-{local}".lower()
                tree, tip = self.screen_flow(flow, local=local)
                self.assert_visual_blocked(tree, flow, "no visual evidence is recorded")
                recorded = self.recorded(tree, flow)
                self.assertEqual((recorded["head"], recorded["link"]), (tip, self.LINK))
                self.assertEqual([(item["name"], item["kind"]) for item in recorded["files"]],
                                 [("media-1.png", "media"), ("steps.txt", "steps")])
                stored = Path(recorded["path"])
                self.assertEqual((stored / "media-1.png").read_bytes(), self.PNG)
                self.assertEqual(sorted(path.name for path in stored.iterdir()), ["media-1.png", "record.json", "steps.txt"])
                self.assertEqual(self.last_row(flow)[1:3] + self.last_row(flow)[4:], ["gate-evidence", "pass", tip])
                proof = {"head": tip, "link": self.LINK, "path": recorded["path"]}
                result, report = self.decide(tree, flow)
                self.assertEqual((result.returncode, report["decision"], report["reasons"]), (0, "merge", []), result.stderr)
                self.assertEqual((report["visual_evidence_paths"], report["visual_evidence"]), (["ui/home.tsx"], proof))
                result, report = self.gate_merge(tree, flow)
                self.assertEqual((result.returncode, report["merge"]), (0, "merged"), result.stdout)
                self.assertEqual(report["visual_evidence"], proof)
                talk = [call for call in self.gh_calls() if call.endswith("body,comments")]
                self.assertEqual(len(talk), 0 if local else 2)

    def test_changes_outside_the_screen_files_leave_every_answer_as_it_was(self):
        """The same commit is judged with and without the setting; only the config digest may differ."""
        answers = []
        for config in ({}, self.SCREEN):
            self.doCleanups()
            self.setUp()
            self.write_gate_config(**config)
            tree, tip = self.merge_flow("visual-other")
            result, report = self.decide(tree, "visual-other")
            merged, merge_report = self.gate_merge(tree, "visual-other")
            text = result.stdout + merged.stdout
            answers.append((result.returncode, merged.returncode, self.gh_calls()[0],
                            text.replace(tip, "TIP").replace(report["base"], "BASE")))
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0][:2], (0, 0))
        self.assertNotIn("visual", answers[0][3])

    def test_evidence_needs_the_setting_and_an_unchanged_config(self):
        self.write_gate_config()
        tree = self.create_flow("visual-off")
        self.assert_not_recorded(self.record_evidence(tree, "visual-off"), "visual-off", "visual_evidence is not configured")
        self.write_gate_config(**self.SCREEN)
        self.assert_not_recorded(self.record_evidence(tree, "visual-off"), "visual-off", "config changed since flow start")

    def test_evidence_accepts_images_and_videos_by_their_leading_bytes(self):
        tree, _ = self.screen_flow("visual-kinds")
        samples = {"jpg": b"\xff\xd8\xff\xe0rest", "gif": b"GIF89arest", "webp": b"RIFF\x04\0\0\0WEBPVP8 ",
                   "mp4": b"\0\0\0\x18ftypisom", "mov": b"\0\0\0\x14ftypqt  ", "heic": b"\0\0\0\x18ftypheic",
                   "webm": b"\x1a\x45\xdf\xa3\x01\x42\x82\x84webm", "mkv": b"\x1a\x45\xdf\xa3\x01\x42\x82\x88matroska"}
        media = [self.evidence_file(f"wrong-name-{kind}.txt", content) for kind, content in samples.items()]
        names = [item["name"] for item in self.recorded(tree, "visual-kinds", media=media)["files"]]
        self.assertEqual(names, [f"media-{number}.{kind}" for number, kind in enumerate(samples, 1)] + ["steps.txt"])

    def test_audio_is_no_evidence_but_every_video_brand_is(self):
        tree, _ = self.screen_flow("visual-audio")
        for brand in (b"M4A ", b"M4B ", b"M4P "):
            with self.subTest(brand=brand):
                audio = self.evidence_file("sound.mp4", b"\0\0\0\x18ftyp" + brand + b"\0\0\0\0mp42isom")
                self.assert_not_recorded(self.record_evidence(tree, "visual-audio", media=[audio]), "visual-audio",
                                         "--media file 1 is not a PNG, JPEG, GIF, WebP, MP4, MOV, HEIC, AVIF, Matroska or WebM file")
        # Phones and screen recorders use many brands, also ones af does not know, and may list M4A as a compatible one.
        brands = {b"isom": "mp4", b"mp42": "mp4", b"M4V ": "mp4", b"3gp5": "mp4", b"new1": "mp4", b"qt  ": "mov", b"avif": "avif"}
        media = [self.evidence_file(f"video-{number}", b"\0\0\0\x18ftyp" + brand + b"\0\0\0\0M4A isom")
                 for number, brand in enumerate(brands)]
        names = [item["name"] for item in self.recorded(tree, "visual-audio", media=media)["files"]]
        self.assertEqual(names, [f"media-{number}.{kind}" for number, kind in enumerate(brands.values(), 1)] + ["steps.txt"])

    def test_unusable_evidence_files_are_refused_and_leave_nothing_behind(self):
        tree, _ = self.screen_flow("visual-files")
        good = self.evidence_file("good.png", self.PNG)
        empty, text = self.evidence_file("empty", b""), self.evidence_file("fake.png", "just text\n")
        (self.base / "link").symlink_to(good)
        fifo, folder = self.base / "fifo", self.base / "folder"
        os.mkfifo(fifo)
        folder.mkdir()
        unusable = [empty, self.base / "missing", folder, self.base / "link", fifo, Path("/dev/null")]
        cases = [{"media": [path]} for path in (*unusable, text)] + [{"media": [good, self.base / "missing"]}]
        cases += [{"steps": path} for path in (*unusable, self.evidence_file("blank", " \n\t\n"), good,
                                              self.evidence_file("nul", b"ok\0ok"), self.evidence_file("latin", b"caf\xe9"))]
        for options in cases:
            with self.subTest(options=options):
                self.assert_not_recorded(self.record_evidence(tree, "visual-files", **options), "visual-files",
                                         "--" + next(iter(options)))
                self.assertEqual(self.last_row("visual-files")[1:3], ["gate-evidence", "fail"])
        for options in (["--media", good], ["--steps", text], ["--media", good, "--steps", text]):
            with self.subTest(options=options):
                result = self.run_af("gate", "evidence", "--repo", tree, "--flow-id", "visual-files", *options)
                self.assertEqual(result.returncode, 2)
                self.assertIn("required", result.stderr)
                self.assertEqual(self.evidence_entries("visual-files"), [])
        self.assert_visual_blocked(tree, "visual-files", "no visual evidence is recorded")

    def test_an_unusable_evidence_link_is_refused_without_repeating_it(self):
        tree, _ = self.screen_flow("visual-link")
        for link in ("", "x/hidden", "ftp://x/hidden", "https://", "https:///hidden", "https://x/hid den", "https://x/hidden\n",
                     "https://x/hidden\x07", "https://me:hidden@x/1", "https://[::1/hidden", "https://x:hidden/1",
                     "https://x/?access_token=hidden" + "a1" * 12):
            with self.subTest(link=link):
                result = self.record_evidence(tree, "visual-link", link=link)
                self.assert_not_recorded(result, "visual-link", "link")
                self.assertNotIn("hid", result.stdout + result.stderr + "".join(self.last_row("visual-link")))

    def test_evidence_belongs_to_exactly_one_commit(self):
        tree, _ = self.screen_flow("visual-commit")
        self.recorded(tree, "visual-commit")
        self.commit_file(tree, "visual-commit", "docs/more.md")
        self.run_full(tree, "visual-commit")
        self.gh_pr(git(tree, "rev-parse", "HEAD"))
        self.assert_visual_blocked(tree, "visual-commit", "recorded for another head")
        self.recorded(tree, "visual-commit")
        self.assertEqual(self.decide(tree, "visual-commit")[1]["decision"], "merge")

    def test_damaged_evidence_is_no_evidence(self):
        tree, tip = self.screen_flow("visual-damage")
        stored = Path(self.recorded(tree, "visual-damage")["path"])
        backup = self.base / "backup"
        shutil.copytree(stored, backup)
        good = json.loads((stored / "record.json").read_text())
        media, steps = good["files"]
        def replace_with_symlink():
            (stored / "media-1.png").unlink()
            (stored / "media-1.png").symlink_to(backup / "media-1.png")
        cases = {"changed": lambda: (stored / "media-1.png").write_bytes(self.PNG + b"!"),
                 "deleted": lambda: (stored / "steps.txt").unlink(), "symlink": replace_with_symlink,
                 "no record": lambda: (stored / "record.json").unlink(),
                 "bytes": lambda: (stored / "record.json").write_bytes(b"\xff\xfe")}
        texts = ["", "{", "[]", "null", "[" * 100000]
        texts += [json.dumps({**good, **change}) for change in (
            {"head": 5}, {"head": None}, {"link": ""}, {"link": 5}, {"link": None}, {"created_at": 1}, {"files": None},
            {"files": {}}, {"files": []}, {"files": [1]}, {"files": [{}]}, {"files": [media]}, {"files": [steps]},
            *({"files": [{**media, **bad}, steps]} for bad in (
                {"name": "../" + stored.name + "/media-1.png"}, {"name": str(stored / "media-1.png")}, {"name": []},
                {"name": ".."}, {"name": ""}, {"name": "a\0b"}, {"kind": []}, {"kind": "other"}, {"sha256": None})))]
        cases.update({text[:300]: lambda text=text: (stored / "record.json").write_text(text) for text in texts})
        for name, damage in cases.items():
            with self.subTest(name=name):
                shutil.rmtree(stored)
                shutil.copytree(backup, stored)
                damage()
                result, report = self.decide(tree, "visual-damage")
                self.assertEqual((result.returncode, report["decision"], result.stderr), (2, "blocked", ""))
                self.assertIn("damaged", report["reasons"][0])
        self.assert_visual_blocked(tree, "visual-damage", "damaged")
        # An intact older record does not excuse a damaged newer one, and recording again repairs the flow.
        shutil.copytree(backup, stored.with_name("visual-evidence-20000101T000000000000Z"))
        self.assert_visual_blocked(tree, "visual-damage", "damaged")
        self.recorded(tree, "visual-damage")
        self.assertEqual(self.gate_merge(tree, "visual-damage")[1]["merge"], "merged")

    def test_a_leftover_draft_is_not_evidence(self):
        tree, _ = self.screen_flow("visual-draft")
        stored = Path(self.recorded(tree, "visual-draft")["path"])
        stored.rename(stored.with_name("." + stored.name))
        self.assert_visual_blocked(tree, "visual-draft", "no visual evidence is recorded")

    def test_only_directories_named_like_a_record_are_evidence(self):
        tree, _ = self.screen_flow("visual-names-only")
        stored = Path(self.recorded(tree, "visual-names-only")["path"])
        for name in ("visual-evidence-notes.md", "visual-evidence-99999999T000000000000Z.md", "visual-evidence-99999999T000000000001Z"):
            stored.with_name(name).write_text("notes\n")
        stored.with_name("visual-evidence-old").mkdir()
        result, report = self.decide(tree, "visual-names-only")
        self.assertEqual((result.returncode, report["decision"]), (0, "merge"), report)
        self.assertEqual(report["visual_evidence"]["path"], str(stored))
        stored.with_name("visual-evidence-99999999T000000000002Z").mkdir()
        self.assert_visual_blocked(tree, "visual-names-only", "damaged")

    def test_deeply_nested_json_from_gh_blocks_the_evidence_merge(self):
        tree, _ = self.screen_flow("visual-deep")
        self.recorded(tree, "visual-deep")
        (self.bin / "gh").rename(self.bin / "gh.real")
        for query, reason in (("body,comments", "gh pr view returned invalid JSON"),
                              ("statusCheckRollup*", "no open pull request at the tested tip")):
            with self.subTest(query=query):
                # Too long for an environment variable, so this gh writes it itself.
                self.script_in_bin("gh", f"""#!/bin/sh
case "$*" in *{query}) head -c 3000000 /dev/zero | tr '\\0' '[';; *) exec '{self.bin}/gh.real' "$@";; esac
""")
                result = self.run_af("gate", "merge", "--repo", tree, "--flow-id", "visual-deep",
                                     "--tests", "pass", "--reviews", "pass")
                self.assertEqual((result.returncode, result.stderr), (2, ""))
                report = json.loads(result.stdout)
                self.assertEqual(report["decision"], "blocked")
                self.assertIn(reason, report["reasons"][0])
                self.assert_nothing_merged()

    def test_a_merge_needs_the_evidence_link_in_the_pr(self):
        tree, tip = self.screen_flow("visual-pr")
        self.recorded(tree, "visual-pr")
        def talk(**change):
            return json.dumps({**json.loads(self.env["FAKE_GH_TALK_OUT"]), **change})
        cases = [(talk(body=""), "gh pr comment 7 --body " + self.LINK), (talk(body=self.LINK + "0"), "gh pr comment 7"),
                 (talk(number=8), "another pull request"), (talk(headRefOid="0" * 40), "another pull request"),
                 *((text, "cannot read") for text in ("", "{", "[]", "null", talk(body=None), talk(comments=None),
                   talk(comments={}), talk(comments=["x"]), talk(comments=[{"body": None}]), talk(number=None)))]
        for pending in (False, True):
            self.gh_pr(tip, [self.check_run("unit", "IN_PROGRESS", None)] if pending else [])
            self.required_checks(contexts=["unit"])
            for answer, reason in cases:
                for later in (False, True):
                    with self.subTest(pending=pending, answer=answer, later=later):
                        good, self.env["FAKE_GH_TALK_LATER"] = self.env["FAKE_GH_TALK_OUT"], answer if later else ""
                        if later and not answer: continue
                        if not later: self.env["FAKE_GH_TALK_OUT"] = answer
                        self.gh_log.unlink(missing_ok=True)
                        result, report = self.gate_merge(tree, "visual-pr", "--owner-approved")
                        self.env.update(FAKE_GH_TALK_OUT=good, FAKE_GH_TALK_LATER="")
                        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stderr)
                        self.assertIn(reason, report["reasons"][0])
                        self.assertNotIn("merge", report)
                        self.assert_nothing_merged()
        self.env["FAKE_GH_TALK_EXIT"] = "1"
        self.assertIn("cannot read", self.gate_merge(tree, "visual-pr")[1]["reasons"][0])
        self.assert_nothing_merged()
        self.env["FAKE_GH_TALK_EXIT"] = "0"
        self.assertEqual(self.gate_merge(tree, "visual-pr")[1]["merge"], "auto")
        self.gh_pr(tip)
        self.pr_talk(tip, "no link here", ["first", f"[proof]({self.LINK})"])
        self.assertEqual(self.gate_merge(tree, "visual-pr")[1]["merge"], "merged")

    def test_failing_ci_is_reported_before_the_missing_link(self):
        tree, tip = self.screen_flow("visual-ci")
        self.recorded(tree, "visual-ci")
        self.gh_pr(tip, [self.check_run(conclusion="FAILURE")])
        self.pr_talk(tip)
        self.assertIn("CI is failing", self.gate_merge(tree, "visual-ci")[1]["reasons"][0])
        self.assertFalse([call for call in self.gh_calls() if call.endswith("body,comments")])

    def test_the_evidence_link_must_match_whole(self):
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        from gate import has_link
        link = "https://x/1"
        for text in ("{}", "[proof]({})", "[proof]({})and more", "<{}>", "see {}.", "see {}, then", "**{}**", "({}).", "`{}`",
                     '<a href="{}">x</a>', "{}請看", "{}。", "證據：{}，完成", "{}）", "really {}?", "{}0 and {}", "|{}|", "a\n{}\nb",
                     "_{}_", "*{}*", "~~{}~~", "證據**{}**。", "**_{}_**", "(**{}**)", "_{} is the proof_", "(see {}).", "{})",
                     "**[proof]({})**", '[proof]({} "title")', "[proof](<{}>)", "[{}]({})", "({} and more)", "{}_ and _{}_", "_{}"):
            with self.subTest(text=text): self.assertTrue(has_link(text.replace("{}", link), link))
        for text in ("", "{}0", "{}/2", "{}/", "{}?a=b", "{}.png", "{}#top", "{}-2", "{}_2", "{}%20", "{}&a", "{}...b", "{})b",
                     "{}_", "{}~", "{}*", "{}**", "[proof]({}_)", "[proof]({}~)", "[proof]({}*)", "[proof]({}.)", "[proof](_{}_)",
                     "({}_)", "({}.)", "<{}_>", "<{}.>", '<a href="{}_">x</a>', '<a href="{}.">x</a>', "**{}*", "*{}**",
                     "_{}*", "_{}__", "_{}_2", "~~{}~", "{}._", "{})_", "{})*", "{})~", "{})/2", "{}).png", "({})_", "({})b", "({})/2",
                     "https://other/_{}_", "https://other/?u=**{}**",
                     "http{}", "https://other/?u={}", "https://other/{}", "https://x/", "HTTPS://X/1"):
            with self.subTest(text=text): self.assertFalse(has_link(text.replace("{}", link), link))
        self.assertFalse(has_link("https://x/圖片", "https://x/圖"))
        self.assertTrue(has_link("https://x/圖。", "https://x/圖"))
        self.assertFalse(has_link("https://xa1", "https://x.1"))

    def test_a_link_target_or_url_that_only_holds_the_evidence_link_does_not_count(self):
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        from gate import has_link
        link = "https://proof.example/1"
        for text in ("[proof]( {} )", "[proof](\n{}\n)", "[proof]( <{}> 'title')", "[proof]({} (title))", "[proof]: {}", "[proof]: <{}> \"title\"",
                     "[proof][1]\n\n[1]:\n  {}\n", "<img src='{}'>", "<a class=x HREF = \"{}\">x</a>", "<a href={}>x</a>",
                     "[![shot](https://img.example/a.png)]({})", "- [ ] [proof]({})", "[a \\] b]({})", "[see https://other.example/]({})",
                     "[done]: [proof]({})", "[a](https://other.example/) {}", "[proof](https://other.example/1版) and {}", "<b>{}</b>",
                     "https://other.example/ {}", "proof:{}",
                     '<a href="{}">text</a>', '<a class="x" href=\'{}\' id=y>{}</a>', '<a href="{}">never closed', '<A\nHREF={}><b>x</b></A>',
                     '<a href="https://other.example/9">x</a> {}', '{} <a href="https://other.example/9">x</a>', '{}<a href="https://other.example/9">x',
                     '<a href="https://other.example/9">x<a href="{}">y</a>', '<a href="https://other.example/9"><img src="{}"></a>',
                     '<a name="top">{}</a>', '<a name="top"></a> [proof]({})', "<abbr>{}</abbr>", "a <a {}",
                     "<!-- note --> {}", "{} <!-- note -->", "{}<!-- note", "<!-- note -->{}<!-- {} -->", "<!--\n[\n-->\n[proof]({})",
                     '<!-- <a href="https://other.example/9"> --> {}'):
            with self.subTest(text=text): self.assertTrue(has_link(text.replace("{}", link), link))
        for text in ("[proof]( {}中文版)", "[proof](https://viewer.example/#url:{})", "[proof]({}中文版)", "[proof](\n{}中文版)", "[proof](<{}中文版>)",
                     "[proof]( <{}中文版> 'title')", "[proof](<https://viewer.example/ {}>)", "[proof](viewer:{})", "[proof]({}((a)))",
                     "[proof](https://viewer.example/((a:{})))", "[proof](https://viewer.example/(a:{}))", "[proof](https://viewer.example/ \"{}\")",
                     "[proof](https://viewer.example/ '\n{}')", "[proof]({}\\)a)", "[proof]: {}中文版", "[proof]: viewer:{}", "[proof]: <{}。>",
                     "[proof]: https://viewer.example/ \"{}\"", "[proof]:\n{}中文版", '<a href="{}中文版">x</a>', "<a href='viewer:{}'>x</a>",
                     '<a href=" https://viewer.example/#url:{}">x</a>', "<img src={}中文版>", '<a data-from="{}">x</a>', '<a href="{}',
                     "<{}中文版>", "<viewer:{}>", "<{}", "https://viewer.example/#url:{}", "HTTPS://viewer.example/#url:{}",
                     "www.viewer.example/#url:{}", "https://viewer.example/:{}", "https://viewer.example/，{}", "https://viewer.example/]({})",
                     "https://viewer.example/?href=\"{}\"", "https://viewer.example/|{}|", "https://viewer.example/>{}", "[{}](https://viewer.example/)",
                     '<a href="https://other.example/9">{}</a>', "<a href='https://other.example/9'>{}</a>", "<a href=https://other.example/9>{}</a>",
                     '<a class="x>y" href="https://other.example/9" id=z>see {} here</a>', '<a href="https://other.example/9"><b>{}</b> <i>{}</i></a>',
                     '<a\nhref = "https://other.example/9"\n>\n{}\n</a\n>', '<A HREF="https://other.example/9">{}</A>', '<a href="https://other.example/9">{}',
                     '<a href="https://other.example/9"><{}></a>', '<a href="https://other.example/9">\n[x]({})\n</a>', '<a href="https://other.example/9"">{}</a>',
                     '<a href="https://other.example/9" href="{}">x</a>', '<a title=" href={} " href="https://other.example/9">x</a>',
                     '<a href="{}0">{}</a>', '<a href="https://other.example/9">[x</a> {}](https://other.example/)',
                     '<a href="https://other.example/9">x<!-- </a> --> {}</a>',
                     "<!-- {} -->", "<!--{}-->", "<!-- [proof]({}) -->", '<!-- <a href="{}">x</a> -->', "<!--\nnote\n\n{}\n-->", "a <!-- {}", "<!-- a > b\n<{}>",
                     "<!-- a --> b <!-- [proof]({})", "<!-- [proof]: {} -->"):
            with self.subTest(text=text): self.assertFalse(has_link(text.replace("{}", link), link))
        self.assertTrue(has_link("[proof](https://x/a_(b))", "https://x/a_(b)"))
        self.assertFalse(has_link("[proof](https://x/a_(b))", "https://x/a_"))

    def test_the_evidence_link_is_looked_up_in_linear_time(self):
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        from gate import has_link
        link = "https://x/1"
        parts = ("[", "(", "<", "](", "](<", "]( ", "[(<", "]:", "]: ", "*", "_", " ", "\\", "a", ")", "]", '"', link, link + "0", link + "0 ",
                 "**" + link + "0 ", "[p](" + link + "0)", "](" + link + "(", '](x "', "](x '", "](x (", ' href="', " href='", " href=", " src ",
                 "<" + link, "<a:", "www.", "[a](b) ", link + ")" * 50, '[p](x "\\"',
                 "<a ", "<a>", '<a "', "<a '\"", "<a href=", '<a href="x">', "<a href=x>" + link + " ", "</a", "<!--", "<!-- ", "<!-- -->", "<img ",
                 *(part for sign in "\">|`{}^" for part in (sign, link + sign, sign + link + sign, link + sign * 50 + " ", link + sign + "*_.", link + sign + "版")))
        for part in parts:
            with self.subTest(part=part):
                text = part * (200_000 // len(part))
                started = time.process_time()
                has_link(text, link)
                has_link("[" + text, link)
                has_link(link + text, link)
                self.assertLess(time.process_time() - started, 3)

    def test_owner_approval_never_replaces_the_evidence(self):
        for number, (config, decision, status) in enumerate((
                ({"high_risk_paths": ["ui/"]}, "ask", 0), ({"auto_merge": False}, "ask", 0),
                ({"owner_approval_paths": ["ui/"]}, "owner", 3))):
            with self.subTest(config=config):
                flow = f"visual-owner-{number}"
                tree, _ = self.screen_flow(flow, **config)
                self.assert_visual_blocked(tree, flow, "no visual evidence is recorded", "--owner-approved")
                self.recorded(tree, flow)
                result, report = self.decide(tree, flow)
                self.assertEqual((result.returncode, report["decision"]), (status, decision))
                self.assertEqual(self.gate_merge(tree, flow)[0].returncode, 3)
                self.assertEqual(self.gate_merge(tree, flow, "--owner-approved")[1]["merge"], "merged")

    def test_a_missing_proof_is_added_after_an_existing_blocked_reason(self):
        tree, _ = self.screen_flow("visual-reasons")
        _, report = self.decide(tree, "visual-reasons", reviews="fail")
        self.assertEqual(report["reasons"][0], "tests and reviews must pass")
        self.assertIn("no visual evidence is recorded", report["reasons"][1])

    def test_deleted_and_renamed_screen_files_count_and_negated_ones_do_not(self):
        (self.repo / "ui").mkdir()
        for name in ("old.tsx", "moved.tsx"): (self.repo / "ui" / name).write_text(name * 20)
        git(self.repo, "add", "ui")
        git(self.repo, "commit", "-qm", "screens")
        self.write_gate_config(**self.SCREEN)
        tree = self.create_flow("visual-names")
        def decided():
            self.run_full(tree, "visual-names")
            return self.decide(tree, "visual-names")[1]
        self.commit_file(tree, "visual-names", "ui/home.test.tsx")
        self.assertEqual(decided()["decision"], "merge")
        git(tree, "mv", "ui/moved.tsx", "plain.txt")
        git(tree, "commit", "-qm", "rename")
        self.assertEqual((report := decided())["decision"], "blocked")
        self.assertEqual(report["visual_evidence_paths"], ["ui/moved.tsx"])
        git(tree, "rm", "-q", "ui/old.tsx")
        git(tree, "commit", "-qm", "delete")
        self.assertEqual(decided()["visual_evidence_paths"], ["ui/moved.tsx", "ui/old.tsx"])

    def test_a_directory_pattern_cannot_be_reopened(self):
        """The trap the documentation warns about: Git never looks inside an ignored directory again."""
        tree, _ = self.screen_flow("visual-trap", "src/ui/x.test.tsx",
                                   visual_evidence={"paths": ["src/ui/", "!src/ui/x.test.tsx"]})
        self.assertEqual(self.decide(tree, "visual-trap")[1]["visual_evidence_paths"], ["src/ui/x.test.tsx"])
        tree, _ = self.screen_flow("visual-no-trap", "src/ui/x.test.tsx",
                                   visual_evidence={"paths": ["src/ui/**/*.tsx", "!src/ui/**/*.test.tsx"]})
        self.assertEqual(self.decide(tree, "visual-no-trap")[1]["decision"], "merge")

    def test_a_secret_in_the_steps_is_refused_and_never_repeated(self):
        secret = "AKIA" + "Q7RT" * 4
        def refused(flow, text, reason):
            steps = self.evidence_file("leak", text)
            result = self.record_evidence(tree, flow, steps=steps)
            self.assert_not_recorded(result, flow, reason)
            log = (self.repo / ".git/.af/evidence" / flow / "decisions.tsv").read_text()
            self.assertIn("gate-evidence\tfail", log)
            self.assertNotIn(text.strip(), result.stdout + result.stderr + log)
            self.assertNotIn(secret, result.stdout + result.stderr + log)
        tree, _ = self.screen_flow("visual-leaks")
        # A gitleaks that finds nothing does not switch the built-in patterns off.
        self.fake_gitleaks()
        refused("visual-leaks", f"key {secret}\n", "secret pattern aws-access-key")
        self.script_in_bin("gitleaks", "#!/bin/sh\ngit diff --cached; git diff --cached >&2; exit 1\n")
        refused("visual-leaks", "only gitleaks knows this\n", "gitleaks found a secret")
        (self.bin / "gitleaks").unlink()
        self.disable_gitleaks()
        refused("visual-leaks", f"key {secret}\n", "secret pattern aws-access-key")

    def assert_leaves_no_trace(self, result, flow_id, *values):
        """No refused value is in the output, in decisions.tsv or anywhere else in the flow's evidence directory."""
        stored = [path for path in (self.repo / ".git/.af/evidence" / flow_id).rglob("*") if path.is_file()]
        self.assertIn("decisions.tsv", [path.name for path in stored])
        for value in values:
            self.assertNotIn(value, result.stdout + result.stderr)
            for path in stored: self.assertNotIn(value.encode(), path.read_bytes(), path)

    def test_credentials_in_the_steps_are_refused_with_and_without_gitleaks(self):
        tree, _ = self.screen_flow("visual-credentials")
        opaque, short = "q7Rt" + "Zx9Lm2Vb" * 3, "hun" + "ter2"
        basic, jwt = "dXNlcjpw" + "YXNzd29yZA==", ".".join(("eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxIn0", "c2ln" + "bmF0dXJl"))
        cases = [(f"Authorization: Bearer {opaque}", opaque), (f"authorization: bearer {short}", short), (f"sent Bearer {opaque}", opaque),
                 (f"-H 'Authorization: Basic {basic}'", basic), (f"used basic {basic}", basic), ("Authorization: Basic " + "dTpw", "dTpw"),
                 (f'{{"Authorization": "Bearer {opaque}"}}', opaque), (f"Bearer token\nBearer {opaque}", opaque),
                 (f"cookie session={jwt}; path=/", jwt), (f'{{\\"password\\": \\"{short}\\"}}', short),
                 (f'{{"password": "***", "secret" : "{short}"}}', short), (f'"password":\n  "\\"{short}"', short), (f'"password": "{short}', short)]
        cases += [(f'{{"{key}": "{short}"}}', short) for key in ("access_token", "refresh_token", "id_token", "password", "secret", "api_key",
                                                              "apikey", "client_secret", "accessToken", "PASSWORD")]
        for scanner in (self.fake_gitleaks, self.disable_gitleaks):
            scanner()
            for text, value in cases:
                with self.subTest(scanner=scanner.__name__, text=text):
                    result = self.record_evidence(tree, "visual-credentials", steps=self.evidence_file("leak", text + "\n"))
                    self.assert_not_recorded(result, "visual-credentials", "found in the --steps file")
                    self.assert_leaves_no_trace(result, "visual-credentials", value)
            (self.bin / "gitleaks").unlink(missing_ok=True)

    def test_every_named_credential_in_the_steps_is_refused(self):
        tree, _ = self.screen_flow("visual-named")
        opaque, short = "q7Rt" + "9Zk2" * 5, "hun" + "ter2"
        names = ("token", "access_token", "refresh-token", "idToken", "auth_token", "private_token", "session_token", "csrf_token", "bearer_token",
                 "api_key", "x-api-key", "secret", "client_secret", "private_key", "password", "passwd", "pwd", "sig", "signature", "session",
                 "sessionid", "SID", "X-Amz-Signature", "X-Amz-Security-Token", "X-Goog-Signature")
        cases = [(form.format(name=name, value=value), value) for name in names for form, value in (
            ('{{"{name}":"{value}"}}', short), ("GET https://x/1?a=b&{name}={value}&c=d", short))]
        cases += [(text.replace("{}", opaque), opaque) for text in (
            "Set-Cookie: sessionid={}; HttpOnly", "set-cookie: theme=dark, my_sid={}", '{"headers": "a: b\\r\\nSet-Cookie: appsecret={}"}',
            'Cookie: usertoken="{}"', '{"url": "/reset?token={}"}', '{"body": "{\\"token\\": \\"{}\\"}"}', "url: https://x/1#sid={}",
            "https://x/1?access%5Ftoken={}", "https://x/1?a=b&amp;token={}", "https://x/1?a=b\\u0026token={}", "GET /reset?token={}", "{'token': '{}'}",
            "password={}", "'token' => '{}'", "a=b,sid={}", "note: token={}", "?token={}#top", '"token":\n  "{}"')]
        cases += [(text.replace("{}", short), short) for text in (
            "password={}", "PASSWORD='{}'", 'password: "{}"', "Cookie: sid={}", "https://x/1#/done?token={}")]
        self.disable_gitleaks()
        for text, value in cases:
            with self.subTest(text=text):
                result = self.record_evidence(tree, "visual-named", steps=self.evidence_file("leak", text + "\n"))
                self.assert_not_recorded(result, "visual-named", "found in the --steps file")
                self.assert_leaves_no_trace(result, "visual-named", value)

    def test_ordinary_output_with_credential_names_is_no_secret(self):
        tree, _ = self.screen_flow("visual-ordinary")
        lines = ["Set-Cookie: theme=dark", "Set-Cookie: theme=dark; Path=/; Max-Age=3600; SameSite=Lax", "Set-Cookie: sessionid=; Max-Age=0",
                 "Set-Cookie: sessionid=***; HttpOnly", "Cookie: sid=<session id>; theme=dark", "Cookie: token=[REDACTED]", "Cookie: csrf=null",
                 "Set-Cookie: sessionid=deleted; Max-Age=0", '{"set-cookie": "theme=dark", "url": "/?author=Ann"}', "cookies: 3", "cookie banner closed",
                 '{"token": "***"}', '{"token": ""}', '{"token": null, "session": true, "password": false}', '{"tokens": 512}', '{"token": 512}',
                 '{"session": {"id": 5, "started": "2026-12-31"}}', '{"session": [1, 2, 20261231]}', '{"token_type": "Bearer"}',
                 "tokens: 512", "token: 512", "password: ok", "session: started", "session:\n  2026-12-31 opened", "signature: valid", "secret: <your secret>",
                 "token: ", "token=", "token=***", "(token=***).", "token=<token>", "token=$TOKEN", "token=${TOKEN}", "token={{token}}", "token=null",
                 "token=YOUR_TOKEN", "token = started", "GET /reset?token=<token>", "GET https://x/1?token=&a=b", "GET https://x/1?token=***&a=b#top",
                 "GET https://x/1?token=%3Ctoken%3E", "the session: it started", "password == confirmation", "design=q7Rt9Zk29Zk2"]
        for line in lines:
            with self.subTest(line=line):
                self.recorded(tree, "visual-ordinary", steps=self.evidence_file("fine", line + "\n"))

    def test_the_steps_are_scanned_in_linear_time(self):
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        from gate import scan_evidence_text
        for part in ("a", "token", "token ", "token:", "token: ", 'token:"', "token=<", '"token":', "cookie:", "cookie:[", "cookie ", "\\", '\\"', "%", "-", " ", "a=",
                     "eyJ", "eyJ.", ".eyJa", "\\n", "\\u5df2", '\\"token\\"', 'token" ', "token\\", "token]", "authorization\\", "basic ", "bearer a", "authorization:", "authorization=%"):
            with self.subTest(part=part):
                started = time.process_time()
                try: scan_evidence_text(part * (200_000 // len(part)), "the text")
                except RuntimeError: pass
                self.assertLess(time.process_time() - started, 3)

    def test_redacted_credentials_and_prose_are_no_secret(self):
        tree, _ = self.screen_flow("visual-redacted")
        lines = ["Authorization: Bearer ***", "Authorization: Bearer <token>", "Authorization: Bearer [REDACTED]", "Bearer <access-token>",
                 "Authorization: Bearer REDACTED", "Authorization: Bearer ${TOKEN}", "Authorization: Basic ***", "Bearer xxxxxxxxxxxxxxxxxxxxxxxx",
                 "Authorization: Bearer YOUR_ACCESS_TOKEN", "Authorization: Bearer token was accepted", "Authorization: Bearer ...",
                 "bearer token was accepted", "bearer token-based-authentication works", "WWW-Authenticate: Bearer realm=\"x\", error=\"invalid_token\"",
                 "basic authentication/authorization works", "basic functionality", "Basic checkout-flow-2026 passed",
                 '{"password": "***"}', '{"password": ""}', '{"access_token": "<redacted>", "secret": "[REDACTED]", "id_token": null}',
                 '{\\"password\\": \\"***\\", \\"name\\": \\"Ann\\"}', '"password": "••••••"', '"password_hint": "blue"',
                 "typed the password and a secret word", "eyJ is how a JWT starts"]
        for line in lines:
            with self.subTest(line=line):
                self.recorded(tree, "visual-redacted", steps=self.evidence_file("fine", line + "\n"))

    def test_a_link_with_credentials_is_refused_and_leaves_no_trace(self):
        tree, _ = self.screen_flow("visual-signed")
        value, jwt = "hun" + "ter2", ".".join(("eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxIn0", "c2ln" + "bmF0dXJl"))
        names = ("access_token", "refresh_token", "id_token", "token", "api_key", "apikey", "client_secret", "secret", "password", "sig",
                 "signature", "X-Amz-Signature", "x-amz-signature", "TOKEN", "api-key", "access%5Ftoken")
        links = [f"https://x/1?{name}={value}" for name in names]
        links += [f"https://x/1?a=b&token={value}", f"https://x/1#token={value}", f"https://x/1#/done?a=b&token={value}", f"https://x/1?a=b;sig={value}"]
        for scanner in (self.fake_gitleaks, self.disable_gitleaks):
            scanner()
            for link, hidden in [*((link, value) for link in links), (f"https://x/{jwt}/1", jwt)]:
                with self.subTest(scanner=scanner.__name__, link=link):
                    result = self.record_evidence(tree, "visual-signed", link=link)
                    self.assert_not_recorded(result, "visual-signed", "the evidence link")
                    self.assert_leaves_no_trace(result, "visual-signed", hidden)
            (self.bin / "gitleaks").unlink(missing_ok=True)
        for link in ("https://x/token/1", "https://x/1?token=", "https://x/1?tokens=5&design=signature#password", "https://x/1?a=sig#top"):
            with self.subTest(link=link): self.recorded(tree, "visual-signed", link=link)

    def test_a_link_uses_the_same_credential_names_as_the_steps(self):
        tree, _ = self.screen_flow("visual-link-names")
        value = "hun" + "ter2"
        self.disable_gitleaks()
        for name in ("auth_token", "private_token", "session-token", "csrfToken", "x-api-key", "private_key", "passwd", "pwd", "session", "sessionid", "sid"):
            for link in (f"https://x/1?{name}={value}", f"https://x/1#a=b&{name}={value}"):
                with self.subTest(link=link):
                    result = self.record_evidence(tree, "visual-link-names", link=link)
                    self.assert_not_recorded(result, "visual-link-names", "the evidence link")
                    self.assert_leaves_no_trace(result, "visual-link-names", value)

    def test_a_record_with_an_odd_head_or_time_is_damaged_and_never_repeated(self):
        tree, tip = self.screen_flow("visual-odd")
        stored = Path(self.recorded(tree, "visual-odd")["path"]) / "record.json"
        good = json.loads(stored.read_text())
        changes = [{"created_at": value} for value in ("", "oddvalue", "2026-12-31", "2026-12-31T10:00:00", "2026-13-31T10:00:00+00:00", None)]
        changes += [{"head": value} for value in ("", "oddvalue", "oddvalue" * 5, tip[:12], tip.upper().replace("0", "A"), tip + "\n", "f" * 41, "f" * 63)]
        for change in changes:
            with self.subTest(change=change):
                stored.write_text(json.dumps({**good, **change}))
                self.assert_visual_blocked(tree, "visual-odd", "damaged")
                for run in (self.decide, self.gate_merge):
                    result, _ = run(tree, "visual-odd")
                    self.assertNotIn("oddvalue", result.stdout + result.stderr)
                self.assertNotIn("oddvalue", (stored.parent.parent / "decisions.tsv").read_text())
        for head in ("f" * 40, "f" * 64):
            stored.write_text(json.dumps({**good, "head": head}))
            self.assert_visual_blocked(tree, "visual-odd", "recorded for another head (ffffffffffff)")

    def test_a_stored_link_with_credentials_is_damaged_and_never_repeated(self):
        tree, tip = self.screen_flow("visual-edited")
        stored = Path(self.recorded(tree, "visual-edited")["path"]) / "record.json"
        good, value = json.loads(stored.read_text()), "hun" + "ter2"
        jwt = ".".join(("eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxIn0", "c2ln" + "bmF0dXJl"))
        for link, hidden in ((f"https://x/1?token={value}", value), (f"https://x/{jwt}", jwt), ("https://x/AKIA" + "Q7RT" * 4, "Q7RT" * 4)):
            with self.subTest(link=link):
                stored.write_text(json.dumps({**good, "link": link}))
                self.pr_talk(tip, link)
                self.assert_visual_blocked(tree, "visual-edited", "damaged")
                for run in (self.decide, self.gate_merge):
                    result, _ = run(tree, "visual-edited")
                    self.assertNotIn(hidden, result.stdout + result.stderr)
                self.assertNotIn(hidden, (stored.parent.parent / "decisions.tsv").read_text())

    def test_only_the_files_af_writes_make_a_record(self):
        tree, _ = self.screen_flow("visual-shape")
        stored = Path(self.recorded(tree, "visual-shape")["path"])
        good = json.loads((stored / "record.json").read_text())
        media, steps = good["files"]
        def entry(name, kind, content):
            (stored / name).write_bytes(content)
            return {"name": name, "kind": kind, "sha256": hashlib.sha256(content).hexdigest()}
        text = (stored / "steps.txt").read_bytes()
        cases = {"one file twice": lambda: [{**steps, "kind": "media"}, steps], "same media twice": lambda: [media, media, steps],
                 "two steps": lambda: [media, steps, steps], "other steps name": lambda: [media, entry("log.txt", "steps", text)],
                 "other media name": lambda: [entry("shot.png", "media", self.PNG), steps],
                 "no number": lambda: [entry("media-.png", "media", self.PNG), steps],
                 "newline": lambda: [entry("media-1.png\n", "media", self.PNG), steps],
                 "text as media": lambda: [entry("media-2.png", "media", text), steps],
                 "wrong suffix": lambda: [entry("media-2.jpg", "media", self.PNG), steps],
                 "no suffix": lambda: [entry("media-2.None", "media", text), steps],
                 "blank steps": lambda: [media, entry("steps.txt", "steps", b" \n")],
                 "NUL in steps": lambda: [media, entry("steps.txt", "steps", b"ok\0")],
                 "steps not UTF-8": lambda: [media, entry("steps.txt", "steps", b"caf\xe9")]}
        for name, files in cases.items():
            with self.subTest(name=name):
                (stored / "steps.txt").write_bytes(text)
                (stored / "record.json").write_text(json.dumps({**good, "files": files()}))
                self.assert_visual_blocked(tree, "visual-shape", "damaged")
        (stored / "steps.txt").write_bytes(text)
        (stored / "record.json").write_text(json.dumps({**good, "files": [media, entry("media-12.png", "media", self.PNG), steps]}))
        self.assertEqual(self.decide(tree, "visual-shape")[1]["decision"], "merge")

    def test_gh_errors_are_not_repeated_when_the_evidence_link_is_looked_up(self):
        tree, _ = self.screen_flow("visual-gh-error")
        self.recorded(tree, "visual-gh-error")
        for change in ({"FAKE_GH_TALK_EXIT": "1", "FAKE_GH_TALK_ERR": "leaky detail"}, {"FAKE_GH_TALK_OUT": "leaky detail"}):
            with self.subTest(change=change):
                before = dict(self.env)
                self.env.update(change)
                result, report = self.gate_merge(tree, "visual-gh-error")
                self.env = before
                self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))
                self.assertIn("cannot read the body and comments of PR 7", report["reasons"][0])
                for part in ("leaky", "Expecting value"):
                    self.assertNotIn(part, result.stdout + result.stderr + "".join(self.last_row("visual-gh-error")))

    def test_a_failed_log_write_does_not_change_the_evidence_result(self):
        tree, tip = self.screen_flow("visual-log")
        log = self.repo / ".git/.af/evidence/visual-log/decisions.tsv"
        log.unlink(missing_ok=True)
        log.mkdir(parents=True)
        result = self.record_evidence(tree, "visual-log")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["head"], tip)
        self.assertIn("af: warning: decision not logged", result.stderr)
        self.assertEqual(len(self.evidence_entries("visual-log")), 1)
        shutil.rmtree(Path(json.loads(result.stdout)["path"]))
        result = self.record_evidence(tree, "visual-log", steps=self.evidence_file("blank", " \n"))
        self.assert_not_recorded(result, "visual-log", "af: --steps file must be UTF-8 text")
        self.assertIn("af: warning: decision not logged", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_steps_reach_the_evidence_directory_only_after_the_scan(self):
        tree, _ = self.screen_flow("visual-unscanned")
        steps, log = self.evidence_file("steps-output", "opened the page\n"), self.base / "scan"
        directory = self.repo / ".git/.af/evidence/visual-unscanned"
        # This scanner also changes the source, so only the scanned bytes may be stored.
        self.script_in_bin("gitleaks", f"#!/bin/sh\n{{ echo scanned; grep -rl 'opened the page' '{directory}'; }} > '{log}'\n"
                                       f"echo unscanned > '{steps}'\n")
        stored = Path(self.recorded(tree, "visual-unscanned", steps=steps)["path"])
        self.assertEqual(log.read_text(), "scanned\n")
        self.assertEqual((stored / "steps.txt").read_text(), "opened the page\n")

    def test_gitleaks_scans_the_steps_and_the_link_with_the_project_rules(self):
        self.write_gate_config(**self.SCREEN)
        tree = self.create_flow("visual-rules")
        self.commit_file(tree, "visual-rules", ".gitleaks.toml", "title = 'mine'\n")
        self.commit_file(tree, "visual-rules", ".gitleaksignore", "# mine\n")
        log = self.base / "scan"
        self.script_in_bin("gitleaks", f"#!/bin/sh\n{{ echo \"$*\"; git diff --cached; git status --porcelain; cat .gitleaks.toml; }} > '{log}'\n")
        self.recorded(tree, "visual-rules")
        seen = log.read_text()
        for part in ("protect --staged", "+opened the page", "+" + self.LINK, "?? .gitleaks.toml", "?? .gitleaksignore", "title = 'mine'"):
            self.assertIn(part, seen)

    def test_evidence_needs_a_clean_checkout_until_it_is_published(self):
        tree, tip = self.screen_flow("visual-dirty")
        (tree / "new.txt").write_text("x\n")
        git(tree, "config", "status.showUntrackedFiles", "no")
        self.assert_not_recorded(self.record_evidence(tree, "visual-dirty"), "visual-dirty", "uncommitted")
        (tree / "new.txt").unlink()
        (tree / "ui/home.tsx").write_text("edited\n")
        self.assert_not_recorded(self.record_evidence(tree, "visual-dirty"), "visual-dirty", "uncommitted")
        git(tree, "checkout", "-q", "--", "ui/home.tsx")
        # The scan runs in the middle of recording, so a fake scanner can change the worktree there.
        self.script_in_bin("gitleaks", f"#!/bin/sh\necho x > '{tree}/late.txt'\n")
        self.assert_not_recorded(self.record_evidence(tree, "visual-dirty"), "visual-dirty", "uncommitted")
        (tree / "late.txt").unlink()
        self.script_in_bin("gitleaks", f"#!/bin/sh\ngit -C '{tree}' commit -q --allow-empty -m later\n")
        self.assert_not_recorded(self.record_evidence(tree, "visual-dirty"), "visual-dirty", "moved")
        self.assertNotEqual(git(tree, "rev-parse", "HEAD"), tip)

    def test_evidence_damaged_after_the_decision_stops_the_merge(self):
        real = shutil.which("git")
        for number, (local, pending) in enumerate(((False, False), (False, True), (True, False))):
            for name in ("changed", "deleted", "newer"):
                with self.subTest(local=local, pending=pending, name=name):
                    flow = f"visual-late-{number}-{name}"
                    tree, tip = self.screen_flow(flow, local=local)
                    stored = Path(self.recorded(tree, flow)["path"])
                    newer = stored.with_name("visual-evidence-99999999T000000000000Z")
                    command = {"changed": f"echo x >> '{stored}/media-1.png'", "deleted": f"rm -r '{stored}'",
                               "newer": f"cp -R '{stored}' '{newer}'"}[name]
                    if local:
                        self.script_in_bin("git", f"""#!/bin/sh
{real} "$@"; code=$?
case " $* " in *" commit-tree "*) {command};; esac
exit $code
""")
                    else:
                        if pending:
                            self.gh_pr(tip, [self.check_run("unit", "IN_PROGRESS", None)])
                            self.required_checks(contexts=["unit"])
                        self.gh_log.unlink(missing_ok=True)
                        self.on_gh_view(command, 1)
                    head = git(self.repo, "rev-parse", "HEAD")
                    result, report = self.gate_merge(tree, flow)
                    for tool in ("git", "gh.real"): (self.bin / tool).unlink(missing_ok=True)
                    self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stdout + result.stderr)
                    self.assertIn("changed before the merge", report["reasons"][0])
                    if name == "newer":
                        self.assertIn("visual evidence was recorded again", report["reasons"][0])
                        self.assertIn("run af gate merge again", report["reasons"][0])
                    self.assertNotIn("visual_evidence", report)
                    self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
                    self.assert_nothing_merged()

    def gate_module(self):
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        import gate
        return gate

    # Every form is one credential in ordinary step output; {} is its value.
    LEAKS = {"names": ["DB_PASSWORD={}", "GITHUB_TOKEN={}", "NODE_AUTH_TOKEN={}", "STRIPE_SECRET_KEY={}", "AWS_SECRET_ACCESS_KEY={}", "PGPASSWORD={}", "export DB_PASSWORD='{}'",
                        "https://x/1?api_token={}", "https://x/1?download_token={}", "https://x/1?a=b&share_token={}", "https://x/1#access_key={}",
                        "https://x/1?X-Goog-Security-Token={}", '{"dbPassword": "{}"}', '{"stripe_secret_key":"{}"}', "spring.datasource.password={}",
                        "user[password]={}", "user%5Bpassword%5D={}", "password_confirmation={}", 'config["password"] = "{}"',
                        "next=https%3A%2F%2Fy%2F%3Ftoken%3D{}", "PASSWORD_2={}", 'password := "{}"', "connect.sid={}"],
             "authorization": ["Authorization: Token {}", "authorization: ApiKey {}", '"Authorization": "Token {}"', "-H 'Authorization: Token {}' -v",
                                'Authorization: Digest username="ann", realm="x", response="{}"', "Authorization: Custom {}", "Authorization: Token token={}",
                                "Authorization: AWS4-HMAC-SHA256 Credential=ann/x, SignedHeaders=host, Signature={}", "Proxy-Authorization: NTLM {}",
                                '{\\"Authorization\\": \\"Token {}\\"}', "Authorization: {}"],
             "cookie": ["Cookie: my_sid={}", "Set-Cookie: PHPSESSID={}"],
             "flags": ["login --password={}"]}
    OPAQUE_LEAKS = ["--api-key={}", "Authorization: {}", "Authorization: \"{}\""]

    def test_evidence_scan_refuses_every_realistic_credential_form(self):
        scan = self.gate_module().scan_evidence_text
        short, opaque = "hun" + "ter2", "q7Rt" + "9Zk2" * 5
        cases = [(form, value) for forms in self.LEAKS.values() for form in forms for value in (short, opaque)]
        cases += [(form, opaque) for form in self.OPAQUE_LEAKS]
        cases.append(("Authorization: Token {}", "sesame"))
        for form, value in cases:
            for text in (form.replace("{}", value), "opened\n" + form.replace("{}", value) + "\nsaved it\n"):
                with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, "^secret pattern [a-z-]+ found in the text$"):
                    scan(text, "the text")

    def test_evidence_scan_passes_redacted_forms(self):
        scan = self.gate_module().scan_evidence_text
        for form in [form for forms in self.LEAKS.values() for form in forms] + self.OPAQUE_LEAKS:
            for value in ("***", "<redacted>", "[REDACTED]", ""):
                if value == "<redacted>" and form.startswith("<"): continue
                with self.subTest(form=form, value=value): scan(form.replace("{}", value), "the text")

    def test_evidence_scan_passes_ordinary_step_output(self):
        scan = self.gate_module().scan_evidence_text
        sha, uuid = hashlib.sha1(b"x").hexdigest(), "123e4567-e89b-42d3-a456-426614174000"
        for text in (
                "password: ok", "password: required", "Password: Changed", "Password: can't be blank", "Password: 8 characters or more", "Password: 已變更，請重新登入",
                "tokens: 512", "max_tokens: 4096", "max_tokens=4096", '{"token_type": "Bearer", "token_count": "12"}', "password_hint=blue2", "token_count=12",
                "Set-Cookie: sidebar=collapsed", "Set-Cookie: inside=yes1; aside=b2; classid=42", "Cookie: author=Ann2", "x --password-file /run/x1", "pass the --token option",
                '{"name": "sidebar", "value": "open1"}', '[{"name": "theme", "value": "dark1"}, {"name": "sid", "value": "***"}]',
                '{"name": "sid"}, {"value": "dark1"}', '{"name": "author", "value": "Ann2"}', '{"name": ":authority", "value": "x1.test"}', '{"name": "www-authenticate", "value": "Basic realm1"}',
                '<input type="password" name="password">', '<input type="password" name="password" value="">', '<label for="password">Password:</label><input id="password">',
                '<label>Password: <input type="password"></label>', 'label: "Password"', 'input[type="password"]:focus { color: #a1b2c3 }', 'input[type="password"]:focus{color:#a1b2c3}',
                ".password:hover{color:red}", "#password:focus-visible { width: 12px }", "#token::before{content:'x1'}", "fill('#password', '***')", "fill('#password', '')",
                "fill('#email', 'ann2@x.test')", "getByLabel('Password').click()", "expect(locator('#password')).toHaveAttribute('type', 'password')", '["password", "sha256", "oauth2"]',
                "getByLabel('Email').fill('ann2@x.test')", "getByLabel('Password').fill(process.env.DB_PASSWORD)", '- textbox "Password" [ref=e12]', "waitFor('#password', 'visible')",
                "authorization: request was accepted", "Authorization: header is required", "Authorization: Token expired", "Authorization: Digest realm=\"x\"",
                "Access-Control-Allow-Headers: Authorization, Content-Type", '["Authorization", "Content-Type", "X-GitHub-Api-Version"]', "Authorization: Bearer ${accessToken}",
                "http://localhost:3000/@vite/client", "https://x:8443/a?mail=ann@x.test", "git@github.com:ann/x.git", "ssh://git@github.com/ann/x.git", "https://ann:***@x/1",
                "docker run -u 1000:1000 x", "git push -u origin main:main", "curl -u ann:*** https://x/", 'curl -u "$USER:$PASS" https://x/', "curl -sS -o out.json -w '%{http_code}' https://x/1",
                f"commit {sha}\nAuthor: Ann <ann@x.test>\nDate:   Thu Dec 31 17:50:18 2026 +0800\n\n    fix: rename token field", f"index {sha[:7]}..{sha[7:14]} 100644",
                f"{uuid} created at 2026-12-31T17:50:18.123Z", f'{{"id": "{uuid}", "name": "session list", "value": "3 items"}}',
                "* Connected to x (127.0.0.1) port 443\n> GET /login HTTP/2\n> Accept: */*\n< HTTP/2 200\n< content-type: text/html; charset=utf-8\n< etag: \"33a64df5\"\n",
                "Running 3 tests using 1 worker\n  ✓  1 [chromium] › login.spec.ts:12:3 › shows a wrong password message (1.2s)\n  3 passed (4.1s)\n",
                "- heading \"Sign in\" [level=1] [ref=e2]\n- textbox \"Email\" [ref=e3]: ann2@x.test\n- textbox \"Password\" [ref=e4]\n- button \"Sign in\" [ref=e5]"):
            with self.subTest(text=text): scan(text, "the text")

    def test_evidence_scan_time_stays_linear_for_the_newer_forms(self):
        scan = self.gate_module().scan_evidence_text
        for part in ("authorization", "authorization: ", "authorization: a ", "authorization: digest a=\"", "'authorization', ", "://", "://a:", "://a:b", "-u ", "curl -u a", "--token ",
                     "--password ", "-", "'", '"', "`", "'\"", "\\'", "\\\\", "fill(", "fill('", "fill('#a', ", "'password'", "'password' ", "('password',", "name='", 'name="a" ',
                     "name", "{", "}", "{}", "<a", "<a>", "{<a", '{"name":"sid"', '{"value":"a1"', '"a" [', '"a" [b]', "\t", "a\tTRUE\t", "%25", "%", "token]=", "[", "cookie", " -b "):
            with self.subTest(part=part):
                started = time.process_time()
                try: scan(part * (50_000 // len(part)), "the text")
                except RuntimeError: pass
                self.assertLess(time.process_time() - started, 1)

    def test_newer_credential_forms_leave_no_trace_in_the_evidence_directory(self):
        tree, _ = self.screen_flow("visual-forms")
        self.disable_gitleaks()
        value = "hun" + "ter2"
        text = "\n".join(forms[0].replace("{}", value + str(number)) for number, forms in enumerate(self.LEAKS.values()))
        for leak in (*text.split("\n"), text):
            with self.subTest(leak=leak):
                result = self.record_evidence(tree, "visual-forms", steps=self.evidence_file("leak", leak + "\n"))
                self.assert_not_recorded(result, "visual-forms", "found in the --steps file")
                self.assert_leaves_no_trace(result, "visual-forms", value)

    def test_evidence_steps_of_invisible_characters_are_blank(self):
        is_steps_text = self.gate_module().is_steps_text
        for text in ("\ufeff", "\ufeff \n\t", "\ufeff\ufeff", "\u200b\u200c\u200d\u2060", " \u200b\n", "\u00ad\u200e\u202a", "\u3164", "\u3000\ufe0f", "\x1b\x07"):
            with self.subTest(text=text): self.assertFalse(is_steps_text(text.encode()))
        for text in ("\ufeffopened", "ok", "已開啟", "\u200b1", "✓", "."):
            with self.subTest(text=text): self.assertTrue(is_steps_text(text.encode()))

    def test_a_longer_url_with_other_characters_is_not_the_evidence_link(self):
        has_link, link = self.gate_module().has_link, "https://proof.example/1"
        for sign in "/#&=%;:@!$,.'*+-_~()[]?":
            for more in ("版本=2", "版", "é", "，版", "」版"):
                with self.subTest(sign=sign, more=more): self.assertFalse(has_link(f"see {link}{sign}{more}", link))
        for text in ("({})版", "(see {})版", "_{}_版", "{}?.版", "{}??版", "{}?\u200b版", "{}?😀"):
            with self.subTest(text=text): self.assertFalse(has_link(text.replace("{}", link), link))
        for text in ("{}?", "{}? 版本", "{}?\n版本", "{}版本", "{}，版本", "{}?」", "「{}?」 好", "{}.", "**{}**版本", "({}).", "\"{}?\"", "{}?</b>"):
            with self.subTest(text=text): self.assertTrue(has_link(text.replace("{}", link), link))

    def test_the_pr_with_the_evidence_link_needs_a_whole_number(self):
        gate = self.gate_module()
        for number, answered, reason in ((1, True, "cannot read"), (True, 1, "cannot read"), (1, 1.0, "cannot read"), (1, 1, None)):
            answer = {"number": answered, "headRefOid": "a" * 40, "body": self.LINK, "comments": []}
            with self.subTest(number=number, answered=answered), mock.patch.object(gate, "gh_json", return_value=answer):
                problem = gate.pr_link_problem(self.repo, "x", {"number": number}, "a" * 40, self.LINK)
                self.assertIn(reason, problem) if reason else self.assertIsNone(problem)

    def test_a_longer_link_in_the_pr_stops_both_kinds_of_evidence_merge(self):
        tree, tip = self.screen_flow("visual-longer")
        self.recorded(tree, "visual-longer")
        self.pr_talk(tip, f"Proof: {self.LINK}?版本=2")
        self.required_checks(contexts=["unit"])
        for checks in ([], [self.check_run("unit", "IN_PROGRESS", None)]):
            with self.subTest(checks=checks):
                self.gh_pr(tip, checks)
                self.assertIn("does not show the evidence link", self.gate_merge(tree, "visual-longer")[1]["reasons"][0])
                self.assert_nothing_merged()

    def test_a_record_json_that_is_no_regular_file_is_damaged_evidence(self):
        tree, _ = self.screen_flow("visual-special")
        stored = Path(self.recorded(tree, "visual-special")["path"]) / "record.json"
        stored.rename(self.base / "record.json")
        stored.symlink_to(self.base / "record.json")
        self.assertIn("damaged", self.decide(tree, "visual-special")[1]["reasons"][0])
        stored.unlink()
        os.mkfifo(stored)
        result = subprocess.run([str(ROOT / "bin/af"), "gate", "decide", "--repo", tree, "--flow-id", "visual-special", "--tests", "pass", "--reviews", "pass"],
                                cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertIn("damaged", json.loads(result.stdout)["reasons"][0])

    def test_evidence_published_during_its_verification_stops_the_merge(self):
        gate = self.gate_module()
        real = gate.visual_record_intact
        args = argparse.Namespace(tests="pass", reviews="pass", reviewed_head=None, owner_approved=False)
        for pending in (False, True):
            for nth in (1, 2):
                with self.subTest(pending=pending, nth=nth):
                    args.flow_id = flow = f"visual-race-{pending}-{nth}".lower()
                    tree, tip = self.screen_flow(flow)
                    if pending:
                        self.gh_pr(tip, [self.check_run("unit", "IN_PROGRESS", None)])
                        self.required_checks(contexts=["unit"])
                    stored, calls = Path(self.recorded(tree, flow)["path"]), []
                    newer = stored.with_name("visual-evidence-99999999T000000000000Z")
                    def verify(directory, record):
                        calls.append(directory)
                        intact = real(directory, record)
                        if len(calls) == nth:
                            shutil.copytree(stored, newer)
                            (newer / "record.json").write_text(json.dumps({**record, "link": self.LINK + "/other"}))
                        return intact
                    self.gh_log.unlink(missing_ok=True)
                    with mock.patch.object(gate, "visual_record_intact", verify), mock.patch.dict(os.environ, self.env, clear=True):
                        result, status = gate.merge_flow(self.repo, args)
                    self.assertTrue(newer.exists())
                    self.assertEqual((status, result["decision"]), (2, "blocked"), result)
                    self.assertIn("recorded again" if nth == 2 else "does not show the evidence link", result["reasons"][0])
                    self.assert_nothing_merged()

    def test_evidence_that_keeps_changing_blocks_instead_of_looping(self):
        gate = self.gate_module()
        tree, tip = self.screen_flow("visual-busy")
        stored, calls = Path(self.recorded(tree, "visual-busy")["path"]), []
        def verify(directory, record):
            calls.append(directory)
            shutil.copytree(stored, stored.with_name(f"visual-evidence-99999999T{len(calls):012}Z"))
            return True
        with mock.patch.object(gate, "visual_record_intact", verify):
            proof, problem, _ = gate.visual_evidence(self.repo, tree, "visual-busy", tip)
        self.assertIsNone(proof)
        self.assertIn("keeps changing", problem)
        self.assertLess(len(calls), 10)

    def test_escaped_text_in_the_steps_does_not_stall_the_scan(self):
        """Ordinary JSON step output; in a process of its own, because a hang must end the test."""
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); from gate import scan_evidence_text as scan\n"
                "for text in ('ok\\n' * 25, 'ok\\n' * 20000, '已開啟頁面，已儲存' * 5, '已開啟頁面，已儲存' * 5000, 'a \"b\" \\\\ c\\n' * 5000):\n"
                "    scan(json.dumps({'out': text}), 'the text'); scan(json.dumps(json.dumps({'out': text})), 'the text')")
        try:
            result = subprocess.run([sys.executable, "-c", code, str(ROOT / "lib")], capture_output=True, text=True, timeout=5)
        except subprocess.TimeoutExpired:
            self.fail("the scan of escaped text does not end")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    # Backtracks for years on STALL.
    ENDLESS = re.compile(r"(?:a|a)*b")
    STALL = "a" * 80

    def test_a_scan_that_does_not_end_is_interrupted_and_refused(self):
        gate = self.gate_module()
        calls = []
        def mine(*_): calls.append(1)
        old = signal.signal(signal.SIGALRM, mine)
        self.addCleanup(signal.signal, signal.SIGALRM, old)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        with mock.patch.object(gate, "SCAN_SECONDS", 0.2), mock.patch.object(gate, "JWT", self.ENDLESS):
            for text in (self.STALL, "fine"):
                signal.setitimer(signal.ITIMER_REAL, 100, 7)
                started = time.monotonic()
                if text == "fine": gate.scan_evidence_text(text, "the text")
                else:
                    with self.assertRaisesRegex(RuntimeError, "^the scan of the text took longer than 0.2 seconds"):
                        gate.scan_evidence_text(text, "the text")
                self.assertLess(time.monotonic() - started, 2)
                self.assertIs(signal.getsignal(signal.SIGALRM), mine)
                left, interval = signal.setitimer(signal.ITIMER_REAL, 0)
                self.assertTrue(90 < left <= 100 and interval == 7, (left, interval))
            with self.assertRaisesRegex(RuntimeError, "took longer"): gate.check_link("https://x/" + self.STALL)
        # Other errors restore them too.
        with self.assertRaisesRegex(RuntimeError, "aws-access-key"): gate.scan_evidence_text("AKIA" + "Q7RT" * 4, "the text")
        self.assertIs(signal.getsignal(signal.SIGALRM), mine)
        self.assertEqual((signal.setitimer(signal.ITIMER_REAL, 0), calls), ((0.0, 0.0), []))

    def test_a_scan_without_a_timer_is_refused(self):
        gate, errors = self.gate_module(), []
        def scan():
            try: gate.scan_evidence_text("fine", "the text")
            except RuntimeError as exc: errors.append(str(exc))
        thread = threading.Thread(target=scan)
        thread.start()
        thread.join()
        with mock.patch.object(gate, "signal", argparse.Namespace()): scan()
        self.assertEqual(len(errors), 2)
        for error in errors: self.assertIn("cannot limit the time", error)

    def test_a_stalled_scan_stores_nothing_and_blocks_the_merge(self):
        gate = self.gate_module()
        tree, tip = self.screen_flow("visual-stall")
        shot, steps = self.evidence_file("shot.png", self.PNG), self.evidence_file("stall", self.STALL + "\n")
        def evidence(path, link=self.LINK):
            argv = ["af", "gate", "evidence", "--repo", str(tree), "--flow-id", "visual-stall", "--media", str(shot), "--steps", str(path), "--link", link]
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, self.env, clear=True), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                import af
                code = af.main()
            return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())
        self.fake_gitleaks()
        with mock.patch.object(gate, "SCAN_SECONDS", 0.2), mock.patch.object(gate, "JWT", self.ENDLESS):
            for result in (evidence(steps), evidence(shot, "https://x/" + self.STALL)):
                self.assert_not_recorded(result, "visual-stall", "took longer than 0.2 seconds")
                self.assert_leaves_no_trace(result, "visual-stall", self.STALL)
        self.script_in_bin("gitleaks", "#!/bin/sh\nexec sleep 5\n")
        with mock.patch.object(gate, "SCAN_SECONDS", 0.2):
            started = time.monotonic()
            self.assert_not_recorded(evidence(steps), "visual-stall", "gitleaks took longer than 0.2 seconds")
            self.assertLess(time.monotonic() - started, 3)
        answer = {"number": 7, "headRefOid": tip, "body": self.STALL, "comments": []}
        with mock.patch.object(gate, "SCAN_SECONDS", 0.2), mock.patch.object(gate, "LINK_TOKEN", self.ENDLESS), \
                mock.patch.object(gate, "gh_json", return_value=answer):
            problem = gate.pr_link_problem(tree, "visual-stall", {"number": 7}, tip, self.LINK)
        self.assertIn("took longer than 0.2 seconds", problem)
        self.assertNotIn(self.STALL, problem)
        stored = Path(self.recorded_with(tree, "visual-stall")["path"])
        with mock.patch.object(gate, "SCAN_SECONDS", 0.2), mock.patch.object(gate, "JWT", re.compile(r"(?:p|p)*b|(?:[a-z./:0-9]|[a-z./:0-9])*%")):
            self.assertIn("the stored evidence link could not be checked", gate.visual_evidence(self.repo, tree, "visual-stall", tip)[1], stored)

    def recorded_with(self, tree, flow_id):
        self.fake_gitleaks()
        return self.recorded(tree, flow_id)

    def test_working_directories_and_references_to_variables_are_no_credentials(self):
        scan = self.gate_module().scan_evidence_text
        for text in ("PWD=/tmp/x", "OLDPWD=/tmp/x", "PWD='/tmp/x y'", '{"PWD": "/tmp/x"}', "HOME=/x\\nPWD=/tmp/x", "token=$TOKEN2", "token=${TOKEN_2}", "token=$accessToken",
                     '"token": "$accessToken"', "https://x/1?token=$TOKEN2&a=b", "Authorization: Bearer $TOKEN2", "Authorization: Bearer ${TOKEN_2}",
                     "Authorization: Token $accessToken", "Authorization: $accessToken2026"):
            with self.subTest(text=text): scan(text, "the text")
        value = "hun" + "ter2"
        for text in ("PWD={}", "OLDPWD={}", "Uid=ann;Pwd={}", "Pwd=/{}", "DB_PWD=/{}", "token=$a-{}", "token=${a}{}"):
            with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, "credential-field"): scan(text.replace("{}", value), "the text")

    def test_a_link_with_a_preview_pass_or_nested_credentials_is_refused(self):
        gate, value = self.gate_module(), "hun" + "ter2"
        links = [f"https://x/1?{name}={value}" for name in (
            "x-vercel-protection-bypass", "X_VERCEL_PROTECTION_BYPASS", "x%2Dvercel%2Dprotection%2Dbypass", "_vercel_share", "_Vercel-Share", "%5Fvercel%5Fshare",
            "authBypass", "bypass", "authorization", "cookie")]
        links += [f"https://x/1#/a?b=c&_vercel_share={value}", f"https://x/1?a=b;_vercel_share={value}", f"https://x/1?next=https%3A%2F%2Fy%2F%3F_vercel_share%3D{value}",
                  f"https://x/1?next=https://ann:{value}@y/", f"https://x/1?next=https%3A%2F%2Fann%3A{value}%40y%2F", f"https://ann:{value}@x/1", f"https://{value}@x/1",
                  f"https://x/1?q=password:{value}", f"https://x/1?token=${value}", f"https://x/1?pwd=/{value}", f"https://x/1?pwd=/{value}#top"]
        for link in links:
            with self.subTest(link=link):
                with self.assertRaises((RuntimeError, ValueError)) as caught: gate.check_link(link)
                self.assertNotIn(value, str(caught.exception))
        for link in ("https://x/1?_vercel_share=", "https://x/bypass/1", "https://x/1?bypassed=yes", "https://x/1?share=1", "https://x/@ann/1", "https://x/1?mail=ann@x.test"):
            with self.subTest(link=link): gate.check_link(link)

    def test_a_preview_pass_is_refused_in_new_and_stored_links_without_repeating_it(self):
        tree, tip = self.screen_flow("visual-pass")
        value = "hun" + "ter2"
        links = [f"https://x/1?x-vercel-protection-bypass={value}", f"https://x/1?a=b&_vercel_share={value}"]
        for link in links:
            result = self.record_evidence(tree, "visual-pass", link=link)
            self.assert_not_recorded(result, "visual-pass", "the evidence link")
            self.assert_leaves_no_trace(result, "visual-pass", value)
        stored = Path(self.recorded(tree, "visual-pass")["path"]) / "record.json"
        good = json.loads(stored.read_text())
        for link in links:
            stored.write_text(json.dumps({**good, "link": link}))
            self.pr_talk(tip, link)
            self.assert_visual_blocked(tree, "visual-pass", "damaged")
            for run in (self.decide, self.gate_merge):
                result, _ = run(tree, "visual-pass")
                self.assertNotIn(value, result.stdout + result.stderr)
            self.assertNotIn(value, (stored.parent.parent / "decisions.tsv").read_text())

    def test_the_host_of_a_link_must_be_valid(self):
        check = self.gate_module().check_link
        for host in ("<invalid>", "%", ".", "..", "a..b", ".a", "-a.test", "a-.test", "a b", "a|b", "a\"b", "a\\b", "a*b", "1.2.3", "1.2.3.4.5", "256.1.1.1", "[::1", "[x]", "[]",
                     "a" * 64 + ".test", ".".join(["a" * 60] * 5), "％", "＜a＞"):
            with self.subTest(host=host), self.assertRaisesRegex(ValueError, "^the evidence link must be"): check(f"https://{host}/x")
        for host in ("localhost", "localhost:3000", "127.0.0.1", "127.0.0.1:8080", "[::1]", "[2001:db8::1]:8443", "x", "a.test.", "my_app.x.test", "a--b.test",
                     "xn--fsqu00a.test", "例子.測試", "bücher.example", "ตัวอย่าง.ไทย", "उदाहरण.भारत:8443", "1.example"):
            with self.subTest(host=host): check(f"https://{host}/x")

    def test_text_that_can_go_on_with_the_link_is_no_proof(self):
        has_link, link = self.gate_module().has_link, "https://proof.example/1"
        for text in ("[{}中文版.png]({}中文版.png)", "{}影片.mp4", "{}新版?lang=zh", "{}新版/2", "{}版=2", "{}版&a", "{}版#top", "{}版%20", "{}版2", "{}，版.png", "{}?」.png", "{}。png",
                     "**{}**版.png", "({})，完成.png", "({})版", "({})b", "**({})**b", "**({})_", "({})**",
                     "[{} proof](https://other.example/)", "[see {} here](https://other.example/)", "[a [b] {}版](https://other.example/)", "[{} x][1]", "[{} x]: https://other.example/", "[{} x]\n\n[{} x]: https://other.example/",
                     "![{} x](https://other.example/a.png)", "[{} \\] x](https://other.example/)", "[{}版](https://other.example/) and [b](https://c.example/)"):
            with self.subTest(text=text): self.assertFalse(has_link(text.replace("{}", link), link))
        for text in ("{}請看", "{}請看 2.png", "{}，完成。", "{}（完成）", "{}，完成\n2", "**({})**", "({})，完成", "({})。下一步", "**({})**，完成", "_({})_", "**({})**。", "({}).", "(**{}**)",
                     "[{} proof]({})", "[{} x](https://other.example/) {}", "[a] {} [b](https://other.example/)", "- [x] {} [b](https://other.example/)", "[{}]", "[note: {} ] and (more)"):
            with self.subTest(text=text): self.assertTrue(has_link(text.replace("{}", link), link))

    def test_link_text_and_longer_links_stop_the_direct_and_the_auto_merge(self):
        tree, tip = self.screen_flow("visual-text")
        self.recorded(tree, "visual-text")
        self.required_checks(contexts=["unit"])
        for checks, body in (([], f"[{self.LINK}中文版.png]({self.LINK}中文版.png)"), ([self.check_run("unit", "IN_PROGRESS", None)], f"{self.LINK}新版?lang=zh")):
            with self.subTest(body=body):
                self.gh_pr(tip, checks)
                self.pr_talk(tip, body)
                self.assertIn("does not show the evidence link", self.gate_merge(tree, "visual-text")[1]["reasons"][0])
                self.assert_nothing_merged()

    def test_a_url_that_goes_on_after_a_quote_bracket_or_bar_is_not_the_evidence_link(self):
        has_link, link = self.gate_module().has_link, "https://proof.example/1"
        def check(expected, sign, *texts):
            for text in texts:
                text = text.replace("{}", link).replace("Q", sign)
                with self.subTest(sign=sign, text=text): self.assertEqual(has_link(text, link), expected)
        for sign in "\">|`{}^":
            check(False, sign, *(f"see {{}}{more}" for more in (
                "Qx", "Q2", "Q/x", "Q?a=b", "Q#top", "Q%20", "Q&a", "Q=1", "Q-2", "QQv2", "?Qx", ".Qx", "Q.x", "Q_x", "Q*x", "Q~x", "Q_Qx", "Q**.x",
                "Q中文版.png", "Q版?lang=zh", "Q?版本=2", "?Q版", "?」Q版", "Q_版", "Q**版.png", "_Qx", "**Q")))
            check(True, sign, "{}Q", "{}Q.", "{}Q, then text", "(see {}Q)", "{}Q**", "{}Q_", "{}Q請看", "{}Q請看 2.png", "{}Q，完成", "{}Q通過Q", "{}Q。", "{}?Q", "{}QQ", "{}Q\nx", "{}Q</b>")
        check(True, "", "<{}>", '"{}"', "'{}'", "|{}|", "`{}`", '"{}".', '("{}")', '"{}", then text', '**"{}"**', '_"{}"_', '"{}"**', '"{}"請看', "|{}|通過|", "{{}}",
              "**`{}`**", "| {} | ok |", "**{}**\"")
        check(False, "", "{}?，*", "{};」_", "{}?」|*")
        # A link that is not ASCII could go on with any letter.
        for text, expected in (("https://x/圖|片", False), ("https://x/圖|", True), ("|https://x/圖| 片", True)):
            with self.subTest(text=text): self.assertEqual(has_link(text, "https://x/圖"), expected)

    # Names that count only in a link, and only when they are the whole name.
    LINK_ONLY = ("auth", "code", "key", "pass", "resourcekey")

    def link_only_links(self, name, value):
        encoded = "".join(f"%{ord(char):02X}" for char in name)
        return (f"https://x/1?{name}={value}", f"https://x/1?a=b&{name.upper()}={value}", f"https://x/1#{name}={value}", f"https://x/1#/a?b=c&{name}={value}",
                f"https://x/1?{encoded}={value}", f"https://x/1#{encoded}={value}", f"https://x/1?next=https%3A%2F%2Fy%2F%3F{name}%3D{value}",
                f"https://x/1?next=https%3A%2F%2Fy%2F%23{name}%3D{value}")

    def test_a_link_with_a_whole_credential_name_of_its_own_is_refused(self):
        tree, _ = self.screen_flow("visual-whole-names")
        value = "hun" + "ter2"
        self.disable_gitleaks()
        for name in self.LINK_ONLY:
            for link in self.link_only_links(name, value):
                with self.subTest(link=link):
                    result = self.record_evidence(tree, "visual-whole-names", link=link)
                    self.assert_not_recorded(result, "visual-whole-names", "the evidence link has a credential in it")
                    self.assert_leaves_no_trace(result, "visual-whole-names", value)
        gate = self.gate_module()
        with self.assertRaises(ValueError): gate.check_link(f"https://x/1?resource_key={value}")
        for name in ("keyword", "keywords", "postcode", "zipcode", "passenger", "author", "authors", "keys", "codes", "encode", "encoded", "monkey",
                     "bypassed", "passed", "compass", "oauth", "resourcekeys", "code2", "hotkey"):
            for link in self.link_only_links(name, value):
                with self.subTest(link=link): gate.check_link(link)
        for name in self.LINK_ONLY:
            with self.subTest(name=name):
                for link in (f"https://x/1?{name}=", f"https://x/1?{name}", f"https://x/{name}/1", f"https://x/1#{name}"): gate.check_link(link)
                gate.scan_evidence_text(f"{name}={value}", "the text")  # only a link is checked for these names

    def test_a_stored_link_with_a_whole_credential_name_is_damaged_and_never_repeated(self):
        tree, tip = self.screen_flow("visual-edited-names")
        stored = Path(self.recorded(tree, "visual-edited-names")["path"]) / "record.json"
        good, value = json.loads(stored.read_text()), "hun" + "ter2"
        for name in self.LINK_ONLY:
            link = f"https://x/1?{name}={value}"
            with self.subTest(link=link):
                stored.write_text(json.dumps({**good, "link": link}))
                self.pr_talk(tip, link)
                self.assert_visual_blocked(tree, "visual-edited-names", "damaged")
                for run in (self.decide, self.gate_merge):
                    result, _ = run(tree, "visual-edited-names")
                    self.assertNotIn(value, result.stdout + result.stderr)
                self.assertNotIn(value, (stored.parent.parent / "decisions.tsv").read_text())

    def test_a_stored_link_that_cannot_be_scanned_in_time_is_not_called_damaged(self):
        gate = self.gate_module()
        tree, tip = self.screen_flow("visual-slow")
        stored = Path(self.recorded(tree, "visual-slow")["path"]) / "record.json"
        link = "https://x/" + self.STALL
        stored.write_text(json.dumps({**json.loads(stored.read_text()), "link": link}))
        self.pr_talk(tip, link)
        args = argparse.Namespace(tests="pass", reviews="pass", reviewed_head=None, owner_approved=True, flow_id="visual-slow")
        no_timer = argparse.Namespace(**{name: getattr(signal, name) for name in ("SIGINT", "SIGTERM")})
        again = ("run the same gate command again", "another link", "af gate evidence --repo ", "--link URL")
        elsewhere = ("run af gate from its command line on a system with SIGALRM, such as macOS or Linux",)
        cases = (("took longer than 0.2 seconds", {"SCAN_SECONDS": 0.2, "JWT": self.ENDLESS}, again, elsewhere),
                 ("cannot limit the time", {"signal": no_timer}, elsewhere, again))
        for cause, changes, present, absent in cases:
            with self.subTest(cause=cause), mock.patch.multiple(gate, **changes), mock.patch.dict(os.environ, self.env, clear=True):
                for result, status in (gate.evaluate(self.repo, args)[:2], gate.merge_flow(self.repo, args)):
                    self.assertEqual((status, result["decision"]), (2, "blocked"))
                    reason = result["reasons"][-1]
                    for part in ("the stored evidence link could not be checked: ", cause, *present): self.assertIn(part, reason)
                    for part in ("damaged", *absent): self.assertNotIn(part, reason)
                    self.assertNotIn(self.STALL, json.dumps(result))
                self.assert_nothing_merged()
        # A credential stays damage, and so does the limit's plain error stay a RuntimeError for the other callers.
        stored.write_text(json.dumps({**json.loads(stored.read_text()), "link": "https://x/AKIA" + "Q7RT" * 4}))
        self.assert_visual_blocked(tree, "visual-slow", "damaged")

    def locked(self, path, mode=0):
        """Take the permissions of path away until the end of the test, or until the returned function is called."""
        before = os.stat(path).st_mode & 0o7777
        restore = lambda: os.chmod(path, before) if os.path.exists(path) else None
        self.addCleanup(restore)
        os.chmod(path, mode)
        return restore

    def assert_unreadable(self, path, result, report):
        self.assertEqual((result.returncode, report["decision"], result.stderr), (2, "blocked", ""))
        reason = report["reasons"][-1]
        for part in ("the visual evidence cannot be read", str(path), "Permission denied", "make it readable for you, then run the same gate command again"):
            self.assertIn(part, reason)
        for part in ("damaged", "keeps changing", "no visual evidence is recorded"): self.assertNotIn(part, reason)
        self.assertNotIn("visual_evidence", report)
        self.assert_nothing_merged()

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_evidence_without_permissions_is_reported_as_unreadable(self):
        tree, _ = self.screen_flow("visual-locked")
        stored = Path(self.recorded(tree, "visual-locked")["path"])
        for name, mode in (("", 0), ("", 0o100), ("", 0o400), ("record.json", 0), ("media-1.png", 0), ("steps.txt", 0), ("..", 0o300)):
            path = stored / name if name != ".." else stored.parent
            with self.subTest(name=name, mode=mode):
                restore = self.locked(path, mode)
                try:
                    for run in (self.decide, self.gate_merge): self.assert_unreadable(path, *run(tree, "visual-locked"))
                finally:
                    restore()
        # Other kinds of files stay damage, whatever their permissions are.
        (stored / "media-1.png").unlink()
        for make in (os.mkfifo, os.mkdir):
            with self.subTest(make=make.__name__):
                make(stored / "media-1.png")
                restore = self.locked(stored / "media-1.png")
                self.assert_visual_blocked(tree, "visual-locked", "damaged")
                restore()
                (os.rmdir if make is os.mkdir else os.unlink)(stored / "media-1.png")

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_evidence_that_becomes_unreadable_before_the_merge_stops_it(self):
        for nth in (1, 2, 3):  # after the evaluation, and after the first and the last look at the link
            for name in ("", "record.json"):
                with self.subTest(nth=nth, name=name):
                    flow = f"visual-lock-{nth}-{name[:6]}".strip("-")
                    tree, _ = self.screen_flow(flow)
                    path = Path(self.recorded(tree, flow)["path"]) / name
                    self.addCleanup(lambda path=path: path.exists() and path.chmod(0o700))
                    self.gh_log.unlink(missing_ok=True)
                    self.on_gh_view(f"chmod 000 '{path}'", nth)
                    result, report = self.gate_merge(tree, flow)
                    (self.bin / "gh.real").unlink()
                    path.chmod(0o700)
                    self.assertEqual((result.returncode, report["decision"], result.stderr), (2, "blocked", ""), report)
                    self.assertIn("changed before the merge: ", report["reasons"][0])
                    if nth < 3 or not name: self.assert_unreadable(path, result, report)
                    self.assertNotIn("visual_evidence", report)
                    self.assert_nothing_merged()

    def test_a_failing_diff_blocks_without_any_configured_pattern(self):
        self.write_gate_config()
        tree, _ = self.merge_flow("diff-fails")
        real = shutil.which("git")
        self.script_in_bin("git", f"""#!/bin/sh
case " $* " in *" diff --no-renames --name-only -z "*..*) echo 'fatal: cannot read the tree' >&2; exit 128;; esac
exec {real} "$@"
""")
        for run in (self.decide, self.gate_merge):
            result, report = run(tree, "diff-fails")
            self.assertEqual((result.returncode, report["decision"]), (2, "blocked"), result.stderr)
            self.assertIn("cannot check changed paths: ", report["reasons"][0])
        self.assert_nothing_merged()
        gate = self.gate_module()
        (self.bin / "git").unlink()
        with mock.patch.object(gate.tempfile, "TemporaryDirectory", side_effect=AssertionError("no throwaway repository")):
            self.assertEqual(gate.high_risk_paths(tree, [], "HEAD~1"), [])

    def test_a_cut_off_major_brand_is_no_video(self):
        media_suffix = self.gate_module().media_suffix
        for brand, suffix in ((b"", None), (b"i", None), (b"iso", None), (b"isom", "mp4"), (b"qt  ", "mov")):
            with self.subTest(brand=brand):
                self.assertEqual(media_suffix(self.evidence_file("clip", b"\0\0\0\x18ftyp" + brand)), suffix)

    def test_a_record_file_that_changes_during_the_verification_is_noticed(self):
        gate = self.gate_module()
        tree, tip = self.screen_flow("visual-moving")
        media = [self.evidence_file(f"{name}.png", self.PNG + name.encode()) for name in ("one", "two")]
        stored = Path(self.recorded(tree, "visual-moving", media=media)["path"])
        backup = self.base / "backup"
        shutil.copytree(stored, backup)
        def replace(name, content):
            (stored / "new").write_bytes(content)
            os.replace(stored / "new", stored / name)
        good = json.loads((stored / "record.json").read_text())
        first = lambda: (stored / "media-1.png").unlink()
        steps = lambda: replace("steps.txt", b"something else\n")
        real_hash, real_check = gate.file_sha256, gate.is_steps_text
        for name, damage, at in (("first image", first, "media-2.png"), ("record", lambda: replace("record.json", b"{}"), "media-2.png"),
                                 ("steps", steps, "media-2.png"), ("steps after their hash", steps, "steps.txt"), ("extra file", lambda: replace("more", b"x"), "media-2.png")):
            with self.subTest(name=name):
                shutil.rmtree(stored)
                shutil.copytree(backup, stored)
                done = []
                def once(where):
                    if where == at and not done:
                        done.append(where)
                        damage()
                def hashed(path):
                    digest = real_hash(path)
                    once(path.name)
                    return digest
                def checked(content):
                    result = real_check(content)
                    once("steps.txt")
                    return result
                with mock.patch.object(gate, "file_sha256", hashed), mock.patch.object(gate, "is_steps_text", checked):
                    proof, problem = gate.visual_evidence(self.repo, tree, "visual-moving", tip)[:2]
                self.assertTrue(done)
                if name == "extra file": self.assertIsNone(problem)
                else: self.assertIn("damaged", problem)
        # A record that changes every time ends in a refusal.
        shutil.rmtree(stored)
        shutil.copytree(backup, stored)
        def touched(path):
            replace("record.json", json.dumps(good).encode())
            return real_hash(path)
        with mock.patch.object(gate, "file_sha256", touched):
            self.assertIn("keeps changing", gate.visual_evidence(self.repo, tree, "visual-moving", tip)[1])

    def test_a_change_during_or_after_the_last_verification_stops_every_merge(self):
        gate = self.gate_module()
        real, real_link = gate.visual_record_intact, gate.pr_link_problem
        args = argparse.Namespace(tests="pass", reviews="pass", reviewed_head=None, owner_approved=False)
        for kind in ("direct", "auto", "local"):
            args.flow_id = flow = f"visual-last-{kind}"
            tree, tip = self.screen_flow(flow, local=kind == "local")
            if kind == "auto":
                self.gh_pr(tip, [self.check_run("unit", "IN_PROGRESS", None)])
                self.required_checks(contexts=["unit"])
            stored, before = Path(self.recorded(tree, flow)["path"]), git(self.repo, "rev-parse", "HEAD")
            failure, talk = stored.with_name("gate-test-99999999T000000000000Z.json"), self.env["FAKE_GH_TALK_OUT"]
            failed = {"scope": "full", "command": "fake-test full", "head": tip, "exit_status": 1, "passed": False}
            changes = {"failed test": (lambda: failure.write_text(json.dumps(failed)), failure.unlink, "no passing full-suite test run"),
                       "moved head": (lambda: git(tree, "commit", "-q", "--allow-empty", "-m", "later"), lambda: git(tree, "reset", "-q", "--hard", tip), "moved after it was checked"),
                       "damaged": (lambda: (stored / "media-1.png").write_bytes(self.PNG + b"!"), lambda: (stored / "media-1.png").write_bytes(self.PNG), "damaged"),
                       "no link": (lambda: os.environ.update(FAKE_GH_TALK_OUT=talk.replace(self.LINK, "")), lambda: None, "does not show the evidence link"),
                       "damaged late": (lambda: (stored / "media-1.png").write_bytes(self.PNG + b"!"), lambda: (stored / "media-1.png").write_bytes(self.PNG), "visual evidence changed")}
            for name, (change, undo, reason) in changes.items():
                if kind == "local" and name in ("no link", "damaged late"): continue
                with self.subTest(kind=kind, name=name):
                    calls = []
                    def verify(directory, record):
                        intact = real(directory, record)
                        calls.append("verified")
                        if calls.count("verified") == 2 and name != "damaged late": change()
                        return intact
                    def look(*values):
                        problem = real_link(*values)
                        calls.append("looked")
                        if calls.count("looked") == 2 and name == "damaged late": change()
                        return problem
                    self.gh_log.unlink(missing_ok=True)
                    with mock.patch.object(gate, "visual_record_intact", verify), mock.patch.object(gate, "pr_link_problem", look), \
                            mock.patch.dict(os.environ, self.env, clear=True):
                        result, status = gate.merge_flow(self.repo, args)
                    undo()
                    self.assertEqual((status, result["decision"]), (2, "blocked"), result)
                    self.assertIn(reason, result["reasons"][0])
                    self.assertNotIn("merge", result)
                    self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
                    self.assert_nothing_merged()

    def test_nothing_is_hashed_or_asked_after_the_last_check(self):
        gate, order = self.gate_module(), []
        import worktree
        args = argparse.Namespace(tests="pass", reviews="pass", reviewed_head=None, owner_approved=False, flow_id="visual-order")
        tree, tip = self.screen_flow("visual-order")
        self.recorded(tree, "visual-order")
        def noted(name, real):
            def call(*values, **options):
                order.append(name if name != "gh" else " ".join(values[1:3]))
                return real(*values, **options)
            return call
        names = {"file_sha256": "hash", "run_gh": "gh", "test_problem": "tests", "review_problem": "reviews", "flow_head": "head", "flow_remotes": "remotes"}
        with contextlib.ExitStack() as patches:
            for name, label in names.items(): patches.enter_context(mock.patch.object(gate, name, noted(label, getattr(gate, name))))
            patches.enter_context(mock.patch.object(worktree, "network_git", noted("network", worktree.network_git)))
            patches.enter_context(mock.patch.dict(os.environ, self.env, clear=True))
            self.assertEqual(gate.merge_flow(self.repo, args)[0]["merge"], "merged")
        order = order[:order.index("pr merge")]
        self.assertIn("network", order)
        self.assertEqual(order[-5:], ["pr view", "head", "remotes", "tests", "reviews"])
        self.assertEqual(order[-6], "hash")

    def test_the_steps_are_private_from_the_start(self):
        tree, _ = self.screen_flow("visual-private")
        steps, log = self.evidence_file("steps-output", "opened the page\n"), self.base / "modes"
        steps.chmod(0o644)
        self.script_in_bin("gitleaks", f"#!/bin/sh\nls -l steps.txt > '{log}'\n")
        result = subprocess.run([str(ROOT / "bin/af"), "gate", "evidence", "--repo", tree, "--flow-id", "visual-private", "--media",
                                 self.evidence_file("shot.png", self.PNG), "--steps", steps, "--link", self.LINK],
                                cwd=self.repo, env=self.env, capture_output=True, text=True, umask=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(log.read_text().startswith("-rw-------"), log.read_text())
        self.assertEqual((Path(json.loads(result.stdout)["path"]) / "steps.txt").stat().st_mode & 0o777, 0o600)
        # Not even for a moment: the file is created with its final mode.
        gate, target = self.gate_module(), self.base / "created"
        old = os.umask(0)
        try:
            with mock.patch.object(gate.os, "fchmod"): gate.write_private(target, b"x")
        finally: os.umask(old)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        old = os.umask(0o277)
        try: gate.write_private(self.base / "narrow", b"x")
        finally: os.umask(old)
        self.assertEqual((self.base / "narrow").stat().st_mode & 0o777, 0o600)

    def test_af_never_publishes_the_steps(self):
        marker = "steps-marker-only-on-this-machine"
        for pending in (False, True):
            with self.subTest(pending=pending):
                flow = f"visual-quiet-{pending}".lower()
                tree, tip = self.screen_flow(flow)
                if pending:
                    self.gh_pr(tip, [self.check_run("unit", "IN_PROGRESS", None)])
                    self.required_checks(contexts=["unit"])
                (self.bin / "gh").rename(self.bin / "gh.real")
                sent = self.base / f"sent-{flow}"
                self.script_in_bin("gh", f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{sent}'\ncat >> '{sent}'\nexec '{self.bin}/gh.real' \"$@\"\n")
                def run(action, *options):
                    result = subprocess.run([str(ROOT / "bin/af"), "gate", action, "--repo", tree, "--flow-id", flow, *options],
                                            cwd=self.repo, env=self.env, capture_output=True, text=True, input="")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertNotIn(marker, result.stdout + result.stderr)
                    return json.loads(result.stdout)
                stored = Path(run("evidence", "--media", self.evidence_file("shot.png", self.PNG), "--steps", self.evidence_file("steps", marker + "\n"),
                                  "--link", self.LINK)["path"])
                self.assertIn(marker, (stored / "steps.txt").read_text())
                run("decide", "--tests", "pass", "--reviews", "pass")
                self.assertEqual(run("merge", "--tests", "pass", "--reviews", "pass")["merge"], "auto" if pending else "merged")
                self.assertIn("body,comments", sent.read_text())
                for text in (sent.read_text(), (stored / "record.json").read_text(), (stored.parent / "decisions.tsv").read_text()):
                    self.assertNotIn(marker, text)
                (self.bin / "gh.real").rename(self.bin / "gh")

    def test_decide_returns_exit_two_for_failed_checks_and_zero_for_merge(self):
        worktree = self.create_flow("gate-exit-status")
        for tests, reviews in (("fail", "pass"), ("pass", "fail")):
            result = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "gate-exit-status",
                                 "--tests", tests, "--reviews", reviews)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(json.loads(result.stdout)["decision"], "blocked")

        self.run_full(worktree, "gate-exit-status")
        merged = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "gate-exit-status",
                             "--tests", "pass", "--reviews", "pass")
        self.assertEqual(merged.returncode, 0, merged.stderr)
        self.assertEqual(json.loads(merged.stdout)["decision"], "merge")

    def test_decide_with_flow_id_reads_committed_changes_from_flow_branch(self):
        self.config.write_text(json.dumps({"tests": {"focused": "fake-test focused", "full": "fake-test full"},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": ["src/auth"]}))
        worktree = self.create_flow("gate-flow-head")
        status = self.run_af("state", "status", "--repo", str(self.repo), "--flow-id", "gate-flow-head")
        self.assertEqual(json.loads(status.stdout)["worktree_path"], str(worktree))
        target = worktree / "src" / "auth" / "token.py"
        target.parent.mkdir(parents=True)
        target.write_text("value = 1\n")
        committed = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-flow-head",
                                "--message", "commit flow risk", "--paths", "src/auth/token.py")
        self.assertEqual(committed.returncode, 0, committed.stderr)
        self.run_full(worktree, "gate-flow-head")
        decision = self.run_af("gate", "decide", "--repo", str(self.repo), "--flow-id", "gate-flow-head",
                               "--tests", "pass", "--reviews", "pass")
        self.assertEqual(decision.returncode, 0, decision.stderr)
        result = json.loads(decision.stdout)
        self.assertEqual(result["decision"], "ask")
        self.assertEqual(result["high_risk_paths"], ["src/auth/token.py"])

    def test_high_risk_paths_follow_git_check_ignore_for_slash_patterns(self):
        patterns = ["src/auth", "src/auth/", "db/*", "config/secrets", "a/**/b",
                    "**/secrets", "/db/*.sql", "ignored/"]
        self.config.write_text(json.dumps({"tests": {"focused": "fake-test focused", "full": "fake-test full"},
                                           "require_reflection": False, "auto_merge": True, "high_risk_paths": patterns}))
        worktree = self.create_flow("gate-patterns")
        paths = ["src/auth/token.py", "db/migrations/1.sql", "config/secrets/client.json",
                 "a/x/b/file.txt", "nested/secrets/key.txt", "db/direct.sql", "nested/db/direct.sql",
                 "ignored/secret.txt"]
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("\n".join(patterns) + "\n")
        for path in paths:
            target = worktree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixture\n")
        tracked_paths = [path for path in paths if not path.startswith("ignored/")]
        git(worktree, "add", "-f", *tracked_paths)
        git(worktree, "commit", "-qm", "add risk pattern fixtures")
        expected = subprocess.run(
            ["git", "-C", str(self.repo), "check-ignore", "--no-index", "-z", "--stdin"],
            input=("\0".join(tracked_paths) + "\0").encode(), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=True).stdout.decode().split("\0")
        expected = sorted(path for path in expected if path)
        self.run_full(worktree, "gate-patterns")
        decision = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "gate-patterns",
                               "--tests", "pass", "--reviews", "pass")
        self.assertEqual(decision.returncode, 0, decision.stderr)
        result = json.loads(decision.stdout)
        self.assertEqual(result["high_risk_paths"], expected)
        self.assertEqual(result["decision"], "ask" if expected else "merge")

    def test_commit_scans_explicit_paths_and_commits_only_the_requested_file(self):
        self.fake_gitleaks()
        worktree = self.create_flow("gate-selected")
        (worktree / "safe.txt").write_text("ordinary content\n")
        (worktree / "other.txt").write_text("also changed\n")
        result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-selected",
                             "--message", "commit selected path", "--paths", "safe.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["paths"], ["safe.txt"])
        changed = git(worktree, "show", "--pretty=format:", "--name-only", "HEAD").splitlines()
        self.assertEqual(changed, ["safe.txt"])
        self.assertTrue((worktree / "other.txt").exists())
        self.assertIn("protect --staged", self.test_log.read_text())

    def test_commit_accepts_internal_relative_symlink_and_scans_link_text(self):
        self.disable_gitleaks()
        worktree = self.create_flow("gate-relative-link")
        (worktree / "target.txt").write_text("safe target\n")
        (worktree / "alias.txt").symlink_to("target.txt")
        (worktree / "link.txt").symlink_to("alias.txt")
        result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-relative-link",
                             "--message", "commit internal symlink", "--paths", "link.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(worktree, "show", "HEAD:link.txt"), "alias.txt")

        (worktree / "secret-link").symlink_to("ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789")
        before = git(worktree, "rev-parse", "HEAD")
        refused = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-relative-link",
                              "--message", "reject secret in symlink text", "--paths", "secret-link")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("secret pattern github-token", refused.stderr.lower())
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), before)
        self.assertEqual(git(worktree, "diff", "--cached", "--name-only"), "")

    def test_commit_accepts_parent_relative_directory_symlink_inside_worktree(self):
        self.disable_gitleaks()
        target = self.repo / "agents" / "x"
        target.mkdir(parents=True)
        (target / "README.md").write_text("agent skill fixture\n")
        git(self.repo, "add", "agents/x/README.md")
        git(self.repo, "commit", "-qm", "add internal directory target")
        worktree = self.create_flow("gate-parent-relative-link")
        skills = worktree / "skills"
        skills.mkdir()
        (skills / "x").symlink_to("../agents/x")

        result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-parent-relative-link",
                             "--message", "commit internal sibling directory symlink", "--paths", "skills/x")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(worktree, "show", "HEAD:skills/x"), "../agents/x")
        self.assertTrue((worktree / "skills" / "x").resolve().is_dir())

    def test_commit_refuses_unsafe_symlinks_and_restores_the_index(self):
        worktree = self.create_flow("gate-unsafe-links")
        (worktree / "preserved.txt").write_text("already staged\n")
        git(worktree, "add", "preserved.txt")
        original_index = git(worktree, "diff", "--cached", "--binary")
        cases = [
            ("absolute-link", "/etc/passwd"),
            ("escaping-link", "../../outside"),
        ]
        before = git(worktree, "rev-parse", "HEAD")
        for name, target in cases:
            (worktree / name).symlink_to(target)
            result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-unsafe-links",
                                 "--message", "refuse unsafe symlink", "--paths", name)
            self.assertNotEqual(result.returncode, 0, name)
            self.assertIn("symlink", result.stderr.lower(), name)
            self.assertIn("target", result.stderr.lower(), name)
            self.assertEqual(git(worktree, "rev-parse", "HEAD"), before)
            self.assertEqual(git(worktree, "diff", "--cached", "--binary"), original_index, name)
            (worktree / name).unlink()

    def test_commit_refuses_symlink_escape_through_an_intermediate_symlink(self):
        worktree = self.create_flow("gate-intermediate-escape")
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "file").write_text("outside\n")
        (worktree / "inner").symlink_to("../outside")
        outer = worktree / "outer"
        outer.symlink_to("inner/file")
        target = Path(os.readlink(outer))
        self.assertFalse(target.is_absolute())
        self.assertNotIn("..", target.parts)
        (worktree / "preserved.txt").write_text("already staged\n")
        git(worktree, "add", "preserved.txt")
        original_index = git(worktree, "diff", "--cached", "--binary")
        before = git(worktree, "rev-parse", "HEAD")

        result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-intermediate-escape",
                             "--message", "refuse nested symlink escape", "--paths", "outer")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symlink target escapes the worktree", result.stderr.lower())
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), before)
        self.assertEqual(git(worktree, "diff", "--cached", "--binary"), original_index)

    def test_commit_ignores_a_preexisting_token_on_an_unchanged_line(self):
        self.disable_gitleaks()
        token = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
        fixture = self.repo / "existing_fixture.py"
        fixture.write_text(f"fixture = '{token}'\nvalue = 0\n")
        git(self.repo, "add", "existing_fixture.py")
        git(self.repo, "commit", "-qm", "add preexisting fake fixture")
        worktree = self.create_flow("gate-added-lines-existing")
        (worktree / "existing_fixture.py").write_text(f"fixture = '{token}'\nvalue = 1\n")
        result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-added-lines-existing",
                             "--message", "change unrelated fixture line", "--paths", "existing_fixture.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(token, git(worktree, "show", "HEAD:existing_fixture.py"))

    def test_commit_rejects_tokens_on_added_lines_and_in_new_files(self):
        self.disable_gitleaks()
        fixture = self.repo / "fixture.py"
        fixture.write_text("value = 0\n")
        git(self.repo, "add", "fixture.py")
        git(self.repo, "commit", "-qm", "add fixture")
        worktree = self.create_flow("gate-added-lines-reject")
        token = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
        before = git(worktree, "rev-parse", "HEAD")
        (worktree / "fixture.py").write_text(f"value = 0\nGITHUB_TOKEN = '{token}'\n")
        added = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-added-lines-reject",
                            "--message", "reject added token", "--paths", "fixture.py")
        self.assertNotEqual(added.returncode, 0)
        self.assertIn("secret pattern github-token", added.stderr.lower())
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), before)
        self.assertEqual(git(worktree, "diff", "--cached", "--name-only"), "")

        (worktree / "fixture.py").write_text("value = 0\n")
        (worktree / "new_fixture.py").write_text(f"GITHUB_TOKEN = '{token}'\n")
        new_file = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-added-lines-reject",
                               "--message", "reject token in new file", "--paths", "new_fixture.py")
        self.assertNotEqual(new_file.returncode, 0)
        self.assertIn("secret pattern github-token", new_file.stderr.lower())
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), before)
        self.assertEqual(git(worktree, "diff", "--cached", "--name-only"), "")

    def test_gitleaks_scans_the_staged_index(self):
        self.fake_gitleaks()
        worktree = self.create_flow("gate-gitleaks")
        (worktree / "review.txt").write_text("ordinary text\n")
        result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-gitleaks",
                             "--message", "use gitleaks", "--paths", "review.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["secret_scan"], "gitleaks")
        self.assertEqual(self.test_log.read_text().strip(), "protect --staged")

    def test_fallback_secret_scan_blocks_common_key_patterns_without_committing(self):
        isolated_path = self.base / "without-gitleaks"
        isolated_path.mkdir()
        for name, target in (("bash", shutil.which("bash")), ("python3", shutil.which("python3")),
                             ("env", "/usr/bin/env"), ("git", "/usr/bin/git"),
                             ("dirname", "/usr/bin/dirname")):
            (isolated_path / name).symlink_to(target)
        self.env["PATH"] = str(isolated_path)
        worktree = self.create_flow("gate-secret")
        secret_file = worktree / "leak.txt"
        secret_file.write_text("api_key=abcdefghijklmnopqrstuvwxyz123456\n")
        before = git(worktree, "rev-parse", "HEAD")
        result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-secret",
                             "--message", "must not commit", "--paths", "leak.txt")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("secret pattern", result.stderr.lower())
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), before)

    def test_gitleaks_failure_and_auto_merge_disabled_both_stop(self):
        self.fake_gitleaks(exit_code=1)
        worktree = self.create_flow("gate-hook")
        (worktree / "review.txt").write_text("ordinary text\n")
        result = self.run_af("gate", "commit", "--repo", str(worktree), "--flow-id", "gate-hook",
                             "--message", "scanner refusal", "--paths", "review.txt")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(git(worktree, "status", "--porcelain"), "?? review.txt")

        self.config.write_text(json.dumps({"tests": {"focused": "fake-test focused", "full": "fake-test full"},
                                           "require_reflection": False, "auto_merge": False, "high_risk_paths": []}))
        worktree = self.create_flow("gate-auto-merge")
        self.run_full(worktree, "gate-auto-merge")
        decision = self.run_af("gate", "decide", "--repo", worktree, "--flow-id", "gate-auto-merge",
                               "--tests", "pass", "--reviews", "pass")
        self.assertEqual(json.loads(decision.stdout)["decision"], "ask")


    # --- a test run that is stopped takes its processes with it ---

    def is_live(self, pid):
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], text=True, stdout=subprocess.PIPE).stdout.strip()
        return bool(state) and not state.startswith("Z")

    def wait_until(self, check, message):
        deadline = time.monotonic() + WAIT
        while not check():
            self.assertLess(time.monotonic(), deadline, message)
            time.sleep(0.05)

    def tree_pid(self, folder, role):
        return int((folder / f"{role}.pid").read_text())

    def kill_tree(self, folder):
        for path in folder.glob("*.pid"):
            # The command line names this test's folder, so a pid that was given to another process is left alone.
            shown = subprocess.run(["ps", "-o", "command=", "-p", path.read_text().strip()], text=True, stdout=subprocess.PIPE)
            if str(folder) in shown.stdout:
                with contextlib.suppress(ProcessLookupError): os.kill(int(path.read_text()), signal.SIGKILL)

    def tree_command(self, name, mode):
        """A shell command that starts a child and a grandchild, and the folder where all three write their pids."""
        folder = self.base / f"tree-{name}"
        folder.mkdir()
        self.addCleanup(self.kill_tree, folder)
        script = folder / "tree.py"
        script.write_text(PROCESS_TREE)
        trap = "trap '' TERM INT HUP; " if mode == "stubborn" else ""
        words = " ".join(shlex.quote(str(word)) for word in (sys.executable, script, folder, "child", mode))
        return f"{trap}echo $$ > {shlex.quote(str(folder / 'shell.pid'))}; {words}; exit $?", folder

    def start_gate(self, name, command, suite="full", expire="", grace="", ignored=""):
        self.write_gate_config(tests={"full": command}, test_timeout_minutes=WAIT / 60)
        worktree = self.create_flow(name)
        process = subprocess.Popen([sys.executable, "-c", GATE_DRIVER, str(ROOT / "lib"), str(expire), str(grace),
                                    str(int(ignored or 0)), "gate", "test", "--repo", str(worktree), "--flow-id", name,
                                    "--suite", suite], cwd=self.repo, env=self.env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def end():
            if process.poll() is None: process.kill()
            process.stdout.close()
            process.stderr.close()
            process.wait()
        self.addCleanup(end)
        return process, worktree

    def start_tree(self, name, mode="polite", expire=None, **options):
        """`gate test` on a process tree, once all of it runs; `expire` names the file that lets the timeout pass."""
        command, folder = self.tree_command(name, mode)
        process, worktree = self.start_gate(name, command, expire=folder / expire if expire else "", **options)
        self.wait_until(lambda: (folder / "grandchild.pid").exists() or process.poll() is not None, "the tests did not start")
        self.assertTrue((folder / "grandchild.pid").exists(), "af ended before the tests had started")
        return process, worktree, folder

    def end_of(self, process):
        try:
            return process.communicate(timeout=2 * WAIT)  # longer than the configured test timeout
        except subprocess.TimeoutExpired:
            self.fail("af did not end")

    def assert_tree_gone(self, folder, roles=("shell", "child", "grandchild")):
        for role in roles:
            self.wait_until(lambda: not self.is_live(self.tree_pid(folder, role)), f"the {role} still runs")

    def assert_timed_out(self, process, flow):
        output, errors = self.end_of(process)
        self.assertEqual(process.returncode, 124, output + errors)
        report, record = json.loads(output), json.loads(self.records(flow)[-1].read_text())
        for result in (report, record):
            self.assertEqual((result["exit_status"], result["timed_out"], result["passed"]), (124, True, False))
        return record

    def assert_unfinished(self, worktree, flow):
        record = json.loads(self.records(flow)[-1].read_text())
        self.assertEqual((record["exit_status"], record["passed"]), (None, False))
        result, report = self.decide(worktree, flow)
        self.assertEqual((result.returncode, report["decision"]), (2, "blocked"))

    def test_a_timeout_stops_every_process_of_the_run_and_no_other(self):
        unrelated = subprocess.Popen(["sleep", "600"])
        self.addCleanup(unrelated.wait)
        self.addCleanup(unrelated.kill)
        # With this grace period the test only ends in time when af does not wait for all of it.
        process, _, folder = self.start_tree("stop-polite", expire="grandchild.pid", grace=3600)
        self.assert_timed_out(process, "stop-polite")
        self.assert_tree_gone(folder)
        self.assertEqual([(folder / f"{role}.signal").read_text() for role in ("child", "grandchild")],
                         [str(int(signal.SIGTERM))] * 2)
        self.assertIsNone(unrelated.poll())

    def test_a_timeout_kills_processes_that_ignore_the_signal(self):
        process, _, folder = self.start_tree("stop-stubborn", "stubborn", expire="grandchild.pid", grace=0.5)
        self.assert_timed_out(process, "stop-stubborn")
        self.assert_tree_gone(folder)

    def test_a_child_may_clean_up_after_its_shell_died_and_its_output_is_kept(self):
        process, _, folder = self.start_tree("stop-cleanup", "cleanup", expire="grandchild.pid", grace=600)
        self.wait_until((folder / "stopping").exists, "the child got no signal")
        self.assert_tree_gone(folder, ["shell"])
        (folder / "go").touch()
        tail = self.assert_timed_out(process, "stop-cleanup")["output_tail"]
        self.assertTrue((folder / "cleaned").exists())
        self.assertIn("child started", tail)
        self.assertEqual(tail.count("x" * 2000), 150)
        self.assertEqual(tail[-1], "cleaned up")
        self.assert_tree_gone(folder)

    def test_a_process_that_left_the_group_and_holds_the_pipe_does_not_block_af(self):
        process, _, folder = self.start_tree("stop-escaped", "escaped", expire="grandchild.pid")
        self.assertIn("grandchild started", self.assert_timed_out(process, "stop-escaped")["output_tail"])
        self.assert_tree_gone(folder, ["shell", "child"])
        self.assertTrue(self.is_live(self.tree_pid(folder, "grandchild")))

    def test_a_signal_to_af_stops_the_tests_and_leaves_the_record_unfinished(self):
        for number, received, status in ((signal.SIGTERM, signal.SIGTERM, 143), (signal.SIGHUP, signal.SIGTERM, 129),
                                         (signal.SIGQUIT, signal.SIGTERM, 131),
                                         (signal.SIGINT, signal.SIGINT, -signal.SIGINT)):
            with self.subTest(signal=number):
                flow = f"signal-{int(number)}"
                temporary = self.base / f"tmp-{flow}"
                temporary.mkdir()
                self.env["TMPDIR"] = str(temporary)
                process, worktree, folder = self.start_tree(flow, suite="related", grace=3600)
                self.assertTrue(list(temporary.glob("af-related-*")))
                process.send_signal(number)
                output, errors = self.end_of(process)
                self.assertEqual(process.returncode, status, output + errors)
                self.assert_tree_gone(folder)
                self.assertEqual([(folder / f"{role}.signal").read_text() for role in ("child", "grandchild")],
                                 [str(int(received))] * 2)
                self.assertEqual(list(temporary.glob("af-related-*")), [])
                self.assert_unfinished(worktree, flow)

    def test_a_second_signal_does_not_break_the_cleanup(self):
        process, worktree, folder = self.start_tree("signal-twice", "cleanup", grace=600)
        process.send_signal(signal.SIGTERM)
        self.wait_until((folder / "stopping").exists, "the child got no signal")
        process.send_signal(signal.SIGINT)
        process.send_signal(signal.SIGTERM)
        (folder / "go").touch()
        output, errors = self.end_of(process)
        self.assertEqual(process.returncode, 143, output + errors)
        self.assertTrue((folder / "cleaned").exists())
        self.assert_tree_gone(folder)
        self.assert_unfinished(worktree, "signal-twice")

    def test_a_signal_that_was_ignored_on_entry_stays_ignored(self):
        process, _, folder = self.start_tree("signal-ignored", ignored=signal.SIGHUP)
        process.send_signal(signal.SIGHUP)
        (folder / "finish").touch()
        output, errors = self.end_of(process)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual(list(folder.glob("*.signal")), [])

    def test_a_normal_end_leaves_background_processes_alone(self):
        command, folder = self.tree_command("normal", "polite")
        pid = shlex.quote(str(folder / "grandchild.pid"))
        process, _ = self.start_gate("normal", f"({command}) > /dev/null 2>&1 & until [ -f {pid} ]; do sleep 0.1; done")
        output, errors = self.end_of(process)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertTrue(all(self.is_live(self.tree_pid(folder, role)) for role in ("child", "grandchild")))
        # A signal is handled some time after it was sent; only once both have ended is a missing file a proof.
        (folder / "finish").touch()
        self.assert_tree_gone(folder, ["child", "grandchild"])
        self.assertEqual(list(folder.glob("*.signal")), [])

    def test_a_normal_end_still_waits_for_a_background_process_that_holds_the_pipe(self):
        command, folder = self.tree_command("holds-pipe", "polite")
        shell = shlex.quote(str(folder / "main.pid"))
        process, _ = self.start_gate("holds-pipe", f"echo $$ > {shell}; ({command}) & exit 3")
        self.wait_until((folder / "grandchild.pid").exists, "the tests did not start")
        self.assert_tree_gone(folder, ["main"])
        self.assertIsNone(process.poll())
        (folder / "finish").touch()
        output, errors = self.end_of(process)
        self.assertEqual(process.returncode, 3, output + errors)
        self.assertIn("grandchild finished", json.loads(self.records("holds-pipe")[-1].read_text())["output_tail"])

    def test_run_command_restores_handlers_and_stops_the_tests_on_any_error(self):
        gate = self.gate_module()
        numbers = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
        before = [signal.getsignal(number) for number in numbers]
        self.assertEqual(gate.run_command(self.base, "echo out; echo err >&2; kill -9 $$", WAIT),
                         (-signal.SIGKILL, False, "out\nerr\n"))
        command, folder = self.tree_command("error", "polite")
        def clock():
            if (folder / "grandchild.pid").exists(): raise OSError("clock failed")
            return time.monotonic()
        with mock.patch.object(gate, "time", types.SimpleNamespace(monotonic=clock)):
            with self.assertRaisesRegex(OSError, "clock failed"):
                gate.run_command(self.base, command, WAIT)
        self.assert_tree_gone(folder)
        self.assertEqual([signal.getsignal(number) for number in numbers], before)

if __name__ == "__main__":
    unittest.main()
