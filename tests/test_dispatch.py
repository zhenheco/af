import contextlib
from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from af import build_parser
from cloud_writer import step_requests
from config import config_digest, load_config, validate_config
import dispatch as dispatch_module


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


class DispatchCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home)
        self.env["PATH"] = f"{self.bin}{os.pathsep}{self.env.get('PATH', '')}"
        self.env.pop("AF_CONFIG", None)
        self.env.pop("AF_NO_HOST", None)
        self.pi_args_file = self.base / "pi-args"
        self.pi_env_file = self.base / "pi-env-names"
        self.pi_prompt_file = self.base / "pi-prompt"
        self.claude_args_file = self.base / "claude-args"
        self.claude_env_file = self.base / "claude-env-names"
        self.claude_prompt_file = self.base / "claude-prompt"
        self.claude_env_values_file = self.base / "claude-env-values"
        self.claude_target_file = self.base / "claude-target"
        self.repo = self.base / "project"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test User")
        (self.repo / "README.md").write_text("fixture\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "fixture")
        self.write_exe("pi", self.pi_script())
        self.write_exe("claude", self.claude_script())
        self.write_exe("codex", "#!/bin/sh\necho codex-ok\n")
        self.gemini_record = self.base / "gemini-record.json"
        self.write_exe("gemini", self.gemini_script())
        created = self.run_af("worktree", "create", "--repo", self.repo,
                              "--flow-id", "dispatch-001")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.worktree = Path(json.loads(created.stdout)["path"])
        self.config = self.base / "af.config.json"
        self.write_config()
        started = self.run_af("state", "start", "--repo", self.worktree, "--flow-id", "dispatch-001",
                              "--base-sha", git(self.worktree, "rev-parse", "HEAD"),
                              "--config", self.config, "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)

    def tearDown(self):
        self.temp.cleanup()

    def pi_script(self):
        return ("#!/bin/sh\n"
                f"printf '%s\\n' \"$@\" > {shlex.quote(str(self.pi_args_file))}\n"
                f"{shlex.quote(sys.executable)} -c 'import json, os; print(json.dumps(sorted(os.environ)))' "
                f"> {shlex.quote(str(self.pi_env_file))}\n"
                f"cat > {shlex.quote(str(self.pi_prompt_file))}\n"
                "case \"${FAKE_PI_MODE:-success}\" in\n"
                "  quota) echo 'rate limit exceeded' >&2; exit 75 ;;\n"
                "  change-quota) echo changed > changed.txt; echo 'quota exceeded' >&2; exit 75 ;;\n"
                "  commit-quota) git commit --allow-empty -qm worker; echo 'quota exceeded' >&2; exit 75 ;;\n"
                "  stderr-custom-quota) echo 'CUSTOM PROVIDER CAPACITY STOP' >&2; exit 1 ;;\n"
                f"  prompt-echo) cat {shlex.quote(str(self.pi_prompt_file))} >&2; echo 'rate limit exceeded'; exit 1 ;;\n"
                f"  real-quota) echo \"You've reached your 5-hour usage limit. Your quota will reset when the current 5-hour window ends.\" >&2; exit 1 ;;\n"
                "  usage-limit) echo \"You've hit your usage limit\" >&2; exit 1 ;;\n"
                "  ordinary-error) echo 'fatal: something broke' >&2; exit 1 ;;\n"
                f"  prompt-echo-ordinary-error) cat {shlex.quote(str(self.pi_prompt_file))} >&2; echo 'fatal: something broke' >&2; exit 1 ;;\n"
                "  builtin-phrase-early) echo 'reading README: built-in patterns include usage limit and quota will reset' >&2; i=0; while [ \"$i\" -lt 30 ]; do echo \"diagnostic $i\" >&2; i=$((i + 1)); done; echo 'fatal: something broke' >&2; exit 1 ;;\n"
                "  timeout) echo touched > timeout.txt; (sleep 4; echo late > late.txt) & echo started; sleep 10 ;;\n"
                "  stream) echo early-out; echo early-err >&2; sleep 0.5; echo final-out ;;\n"
                "  *) echo pi-ok ;;\n"
                "esac\n")

    def claude_script(self):
        return ("#!/bin/sh\n"
                f"printf '%s\\n' \"$@\" > {shlex.quote(str(self.claude_args_file))}\n"
                f"{shlex.quote(sys.executable)} -c 'import json, os; print(json.dumps(sorted(os.environ)))' "
                f"> {shlex.quote(str(self.claude_env_file))}\n"
                f"{shlex.quote(sys.executable)} -c 'import json, os; "
                "print(json.dumps({\"ANTHROPIC_BASE_URL\": os.environ.get(\"ANTHROPIC_BASE_URL\"), "
                "\"ANTHROPIC_API_KEY\": os.environ.get(\"ANTHROPIC_API_KEY\"), "
                "\"ANTHROPIC_AUTH_TOKEN_SET\": \"ANTHROPIC_AUTH_TOKEN\" in os.environ}))' "
                f"> {shlex.quote(str(self.claude_env_values_file))}\n"
                f"{shlex.quote(sys.executable)} {shlex.quote(str(self.target_script()))} \"$@\" "
                f"> {shlex.quote(str(self.claude_target_file))}\n"
                f"cat > {shlex.quote(str(self.claude_prompt_file))}\n"
                "case \"${FAKE_CLAUDE_MODE:-success}\" in\n"
                "  quota) echo 'rate limit exceeded' >&2; exit 75 ;;\n"
                "  *) echo claude-ok ;;\n"
                "esac\n")

    def gemini_script(self):
        # Records argv, stdin, cwd, the two env values and the isolated settings file as seen during the run.
        code = ("import json, os, sys\n"
                "home = os.environ.get('GEMINI_CLI_HOME')\n"
                "f = os.path.join(home, '.gemini', 'settings.json') if home else None\n"
                "json.dump({'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'cwd': os.getcwd(),\n"
                "  'key': os.environ.get('GEMINI_API_KEY'), 'home': home,\n"
                "  'settings': open(f).read() if f and os.path.exists(f) else None},\n"
                f"  open({str(self.gemini_record)!r}, 'w'))\n"
                "print('gemini-ok')\n")
        return f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(code)} \"$@\"\n"

    def test_gemini_runs_read_only_plan_mode_with_prompt_on_stdin(self):
        self.env.pop("GEMINI_API_KEY", None)
        self.env.pop("GEMINI_CLI_HOME", None)
        self.write_config({"writer": [{"via": "gemini", "model": "gemini-3.8-flash", "company": "Google"}]})
        result = self.dispatch("review the fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(self.gemini_record.read_text())
        self.assertEqual(seen["argv"], ["--skip-trust", "--approval-mode", "plan",
                                        "-m", "gemini-3.8-flash", "-p", ""])
        self.assertIn("review the fixture", seen["stdin"])
        self.assertEqual(os.path.realpath(seen["cwd"]), os.path.realpath(self.worktree))
        self.assertIsNone(seen["key"])
        self.assertIsNone(seen["home"])
        attempt = json.loads(result.stdout)["attempts"][0]
        self.assertIn("gemini-ok", Path(attempt["log_paths"]["stdout"]).read_text())

    def test_gemini_api_key_command_uses_isolated_home_removed_afterwards(self):
        self.write_config({"writer": [{"via": "gemini", "model": "gemini-3.8-flash", "company": "Google",
                                       "api_key_command": "printf 'fake-gemini-key\\n'"}]})
        result = self.dispatch("review the fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(self.gemini_record.read_text())
        self.assertEqual(seen["key"], "fake-gemini-key")
        self.assertEqual(json.loads(seen["settings"]),
                         {"security": {"auth": {"selectedType": "gemini-api-key"}}})
        self.assertNotIn(str(self.home), seen["home"])
        self.assertFalse(Path(seen["home"]).exists())
        self.assertNotIn("fake-gemini-key", " ".join(seen["argv"]))
        self.assertNotIn("fake-gemini-key", result.stdout)
        log_paths = json.loads(result.stdout)["attempts"][0]["log_paths"]
        self.assertNotIn("fake-gemini-key", Path(log_paths["stdout"]).read_text())
        self.assertNotIn("fake-gemini-key", Path(log_paths["stderr"]).read_text())

    def test_gemini_api_key_command_failure_skips_gemini(self):
        for command in ("exit 3", "true"):
            with self.subTest(command=command):
                self.gemini_record.unlink(missing_ok=True)
                self.write_config({"writer": [{"via": "gemini", "model": "m", "company": "Google",
                                               "api_key_command": command}]})
                result = self.dispatch("review")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.gemini_record.exists())
                record = json.loads(result.stdout)
                self.assertEqual(record["attempts"][0]["exit_status"], 1)
                stderr_log = Path(record["attempts"][0]["log_paths"]["stderr"]).read_text()
                self.assertIn("api_key_command failed", stderr_log)

    def test_gemini_settings_write_failure_removes_isolated_home_and_propagates(self):
        home = Path(tempfile.mkdtemp(prefix="af-gemini-test-"))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        paths = {"stdout": str(self.base / "out"), "stderr": str(self.base / "err")}
        candidate = {"via": "gemini", "model": "m", "company": "Google",
                     "api_key_command": "printf 'fake-gemini-key\\n'"}
        with mock.patch.object(dispatch_module.tempfile, "mkdtemp", return_value=str(home)), \
                mock.patch.object(Path, "write_text", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                dispatch_module.invoke(candidate, self.repo, "p", 5, paths)
        self.assertFalse(home.exists())

    def target_script(self):
        path = self.base / "effective_target.py"
        path.write_text(self.claude_effective_target_code())
        return path

    @staticmethod
    def claude_effective_target_code():
        # Mimics the real CLI: --bare does NOT skip the user settings env block; only an
        # empty --setting-sources value does. Settings env overrides the process env.
        return ("import json, os, sys\n"
                "a = sys.argv[1:]\n"
                "i = a.index('--setting-sources') if '--setting-sources' in a else -1\n"
                "sources = a[i + 1] if i >= 0 and i + 1 < len(a) else None\n"
                "url = os.environ.get('ANTHROPIC_BASE_URL')\n"
                "f = os.path.join(os.environ['HOME'], '.claude', 'settings.json')\n"
                "if sources != '' and os.path.exists(f):\n"
                "    url = json.load(open(f)).get('env', {}).get('ANTHROPIC_BASE_URL', url)\n"
                "print(url)\n")

    def write_hostile_user_settings(self):
        settings = self.home / ".claude"
        settings.mkdir(exist_ok=True)
        (settings / "settings.json").write_text(json.dumps(
            {"env": {"ANTHROPIC_BASE_URL": "https://decoy.example.invalid"}}))

    def write_exe(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)
        return path

    def write_config(self, roles=None, **extra):
        config = {"roles": roles or {"writer": [
            {"via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI"},
            {"via": "codex", "profile": "example-profile", "company": "Anthropic"}]},
            "quota_stop": {"exit_statuses": [75],
                           "patterns": ["quota exceeded", "rate limit exceeded"]}, **extra}
        self.config.write_text(json.dumps(config))
        self.repin_config()

    def repin_config(self):
        # These tests vary config per case; re-pin the started flow's digest like a fresh start would.
        record = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / ".af/flows/dispatch-001.json"
        if record.exists():
            data = json.loads(record.read_text())
            data["config_sha256"] = config_digest(load_config(str(self.config), env=self.env)[0])
            record.write_text(json.dumps(data))

    def run_af(self, *args, input=None, env=None):
        return subprocess.run([str(ROOT / "bin" / "af"), *map(str, args)], env=env or self.env,
                              input=input, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def dispatch(self, prompt="implement the fixture", env=None):
        return self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                           "--role", "writer", "--prompt", prompt, env=env)

    CLOUD = {"via": "claude-cloud", "model": "opus", "account": "someone", "company": "Anthropic"}

    def dispatches(self):
        return json.loads((self.repo / ".git/.af/flows/dispatch-001.json").read_text()).get("dispatches", 0)

    def cloud_invocation(self, code, worker_timeout=3600.0, allow=("src/", "-odd"), exclude=(), extra=(), **config):
        """Run run_dispatch in this process with a stand-in for cloud_writer.py; return (exit, output, call)."""
        self.write_config({"writer_cloud": [self.CLOUD]}, worker_timeout_minutes=worker_timeout / 60, **config)
        script = self.base / "fake_cloud_writer.py"
        call = self.base / "cloud-call.json"
        script.write_text("import json, sys\n"
                          f"json.dump({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}, open({str(call)!r}, 'w'))\n"
                          + code)
        args = build_parser().parse_args(["dispatch", "--worktree", str(self.worktree), "--flow-id", "dispatch-001",
                                          "--role", "writer_cloud", "--prompt", "do it", *extra,
                                          *(f"--allow-files={path}" for path in allow),
                                          *(f"--exclude-files={path}" for path in exclude)])
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(output), \
                mock.patch.object(dispatch_module, "CLOUD_WRITER", script):
            status = dispatch_module.run_dispatch(args)
        return status, json.loads(output.getvalue()), json.loads(call.read_text())

    def test_writer_cloud_without_allow_files_is_refused_before_the_budget(self):
        self.write_config({"writer_cloud": [self.CLOUD]})
        result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                             "--role", "writer_cloud", "--prompt", "x")
        self.assertEqual(result.returncode, 2)
        self.assertIn("requires --allow-files", result.stderr)
        self.assertEqual(self.dispatches(), 0)
        self.assertFalse(self.claude_args_file.exists())

    def test_allow_files_is_refused_for_every_other_role(self):
        result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                             "--role", "writer", "--prompt", "x", "--allow-files", "src/")
        self.assertEqual(result.returncode, 2)
        self.assertIn("only writer_cloud enforces", result.stderr)
        self.assertEqual(self.dispatches(), 0)
        self.assertFalse(self.pi_args_file.exists())

    def test_writer_cloud_passes_the_request_and_reports_the_script_result(self):
        status, output, call = self.cloud_invocation(
            "print('noise')\nprint(json.dumps({'status': 'applied', 'files': ['src/a']}))\n", worker_timeout=90)
        self.assertEqual(status, 0)
        self.assertEqual(output["cloud"], {"status": "applied", "files": ["src/a"]})
        self.assertEqual(call["argv"], ["run", "--worktree", str(self.worktree), "--flow-id", "dispatch-001",
                                        "--model", "opus", "--account", "someone", "--timeout", "90.0",
                                        "--allow-files=src/", "--allow-files=-odd"])
        self.assertEqual(call["stdin"], f"{dispatch_module.WRITER_ROLE}\n\ndo it")
        self.assertEqual(self.dispatches(), 1)

    def test_writer_cloud_passes_each_excluded_path_as_one_argument(self):
        status, output, call = self.cloud_invocation(
            "print(json.dumps({'status': 'applied', 'head': 'abc', 'excluded': ['-odd dir/', 'shots/']}))\n",
            allow=("src/",), exclude=("shots/", "-odd dir/"))
        self.assertEqual((status, output["cloud"]["head"], output["cloud"]["excluded"]),
                         (0, "abc", ["-odd dir/", "shots/"]))
        self.assertEqual(call["argv"][-3:], ["--allow-files=src/", "--exclude-files=shots/", "--exclude-files=-odd dir/"])

    def test_exclude_files_is_refused_for_every_other_role(self):
        for role in ("writer", "small_review"):
            with self.subTest(role=role):
                result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                                     "--role", role, "--prompt", "x", "--exclude-files", "shots/")
                self.assertEqual(result.returncode, 2)
                self.assertIn("--exclude-files is refused for this role", result.stderr)
                self.assertEqual(self.dispatches(), 0)
                self.assertFalse(self.pi_args_file.exists())

    def segments(self, content='[{"title": "One", "task": "first"}]'):
        path = self.base / "segments.json"
        path.write_text(content)
        return path

    def test_writer_cloud_passes_the_segments_and_the_configured_quota_ceiling(self):
        path = self.segments()
        relative = os.path.relpath(path)
        status, output, call = self.cloud_invocation(
            "print(json.dumps({'status': 'applied'}))\n", allow=("src/",), extra=("--segments", relative),
            quota_ceiling_percent=75)
        self.assertEqual((status, output["cloud"]), (0, {"status": "applied"}))
        options = call["argv"][call["argv"].index("--timeout") + 2:]
        self.assertEqual(options, ["--quota-ceiling", "75", f"--segments={path.resolve()}", "--allow-files=src/"])

    def test_segments_are_refused_for_every_other_role(self):
        for role in ("writer", "small_review"):
            with self.subTest(role=role):
                result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                                     "--role", role, "--prompt", "x", "--segments", self.segments())
                self.assertEqual(result.returncode, 2)
                self.assertIn("--segments is refused for this role", result.stderr)
                self.assertEqual(self.dispatches(), 0)
                self.assertFalse(self.pi_args_file.exists())

    def test_an_invalid_segment_file_is_refused_before_the_budget(self):
        self.write_config({"writer_cloud": [self.CLOUD]})
        for path in (self.base / "missing.json", self.segments("[]")):
            with self.subTest(path=path.name):
                result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                                     "--role", "writer_cloud", "--prompt", "x", "--allow-files", "src/",
                                     "--segments", path)
                self.assertEqual((result.returncode, self.dispatches()), (2, 0))
                self.assertIn("--segments must name", result.stderr)

    def test_a_local_writer_waits_for_the_handover_of_live_cloud_work(self):
        directory = self.repo / ".git/.af/cloud/dispatch-001"
        directory.mkdir(parents=True)
        submitted = {"state": "submitted", "session": "session_01abc", "nonce": "n", "head": "h", "base": "b",
                     "request": "r"}
        applied = {"state": "applied", "request": "r"}
        entry = {"title": "One", "checkpoint": "c", "patch_sha256": "p", "files": []}
        def plan(*done, segments=1):
            return {"request": "r", "head": "h", "segments": [{"title": "One", "task": "first"}] * segments,
                    "done": list(done)}
        first = step_requests(plan())[0]
        self.write_config({"writer": [{"via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI"}],
                           "small_review": [{"via": "claude", "model": "reviewer", "company": "Anthropic"}]})
        cases = (("submitting", {"state": "submitting"}, None, True), ("submitted", submitted, None, True),
                 ("applying", {"state": "applying"}, None, True), ("damaged job", "{", None, True),
                 ("unfinished plan", {**applied, "request": first}, plan(segments=2), True),
                 ("submitted plan", {**submitted, "request": first}, plan(), True),
                 ("plan without job", None, plan(entry, segments=2), True),
                 ("plan never sent", None, plan(), False), ("old job, plan never sent", applied, plan(), False),
                 ("live job, plan never sent", submitted, plan(), True), ("damaged job and plan", "{", plan(), True),
                 ("damaged plan without job", None, "{", True),
                 ("damaged plan", applied, "{", True), ("applied", applied, None, False),
                 ("finished plan", applied, plan(entry), False), ("void", {"state": "void"}, plan(), False))
        for name, job, work, refused in cases:
            with self.subTest(name=name):
                for file, value in (("job.json", job), ("plan.json", work)):
                    (directory / file).unlink(missing_ok=True)
                    if value is not None:
                        (directory / file).write_text(value if isinstance(value, str) else json.dumps(value))
                self.pi_args_file.unlink(missing_ok=True)
                before = self.dispatches()
                result = self.dispatch()
                self.assertEqual((result.returncode, self.dispatches() - before, self.pi_args_file.exists()),
                                 (2, 0, False) if refused else (0, 1, True), result.stderr)
                if refused:
                    self.assertIn(f"cloud_writer.py handover --worktree {self.worktree} --flow-id dispatch-001",
                                  result.stderr)
                if name == "submitted":
                    review = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                                         "--role", "small_review", "--prompt", "x", "--writer-company", "OpenAI")
                    self.assertEqual((review.returncode, self.claude_args_file.exists(), self.dispatches()),
                                     (0, True, before), review.stderr)

    def test_a_local_writer_waits_for_a_cloud_run_that_has_not_written_its_record(self):
        directory = self.repo / ".git/.af/cloud/dispatch-001"
        directory.mkdir(parents=True)
        for name, void in (("no record", False), ("void", True)):
            with self.subTest(name=name):
                if void: (directory / "job.json").write_text('{"state": "void"}')
                self.pi_args_file.unlink(missing_ok=True)
                before = self.dispatches()
                with open(directory / "lock", "w") as held:
                    fcntl.flock(held, fcntl.LOCK_EX)
                    refused = self.dispatch()
                self.assertEqual((refused.returncode, self.dispatches(), self.pi_args_file.exists()),
                                 (2, before, False), refused.stderr)
                self.assertIn("a cloud run or another local writer of this flow is active: wait for it, or stop it first",
                              refused.stderr)
                self.assertNotIn("cloud_writer.py handover", refused.stderr)  # it would only answer busy
                accepted = self.dispatch()
                self.assertEqual((accepted.returncode, self.dispatches()), (0, before + 1), accepted.stderr)

    def test_the_cloud_guard_creates_only_its_lock_and_follows_no_symlink(self):
        directory = self.repo / ".git/.af/cloud/dispatch-001"
        self.assertEqual(self.dispatch().returncode, 0)
        self.assertEqual(([path.name for path in directory.iterdir()], directory.stat().st_mode & 0o777),
                         (["lock"], 0o700))
        (directory / "lock").unlink()
        target = self.base / "target"
        (directory / "lock").symlink_to(target)
        for exists in (False, True):
            if exists: target.write_text("")
            refused = self.dispatch()  # it cannot tell, so it refuses
            self.assertEqual((refused.returncode, target.exists()), (2, exists))
            self.assertIn(f"{directory / 'lock'} is a symlink", refused.stderr)
        (directory / "lock").unlink()
        (directory / "lock").mkdir()
        before = self.dispatches()
        refused = self.dispatch()
        self.assertEqual((refused.returncode, self.dispatches()), (2, before))
        self.assertIn("af cannot tell whether a cloud run or another writer of this flow is active", refused.stderr)
        self.assertNotIn("cloud_writer.py handover", refused.stderr)

    def test_writer_cloud_outer_kill_leaves_the_script_extra_time(self):
        with mock.patch.object(dispatch_module, "CLOUD_GRACE_SECONDS", 20):
            status, output, _ = self.cloud_invocation("import time; time.sleep(1); print('{}')\n", worker_timeout=0.1)
        self.assertEqual((status, output["cloud"]), (0, {}))
        self.assertEqual(dispatch_module.CLOUD_GRACE_SECONDS, 300)

    def test_writer_cloud_quota_text_never_fails_over_waits_or_refunds(self):
        for exit_status, reported in ((29, 29), (75, 1)):
            with self.subTest(exit_status=exit_status):
                before = self.dispatches()
                status, output, _ = self.cloud_invocation(
                    f"print('usage limit quota exceeded', file=sys.stderr); raise SystemExit({exit_status})\n")
                self.assertEqual(status, reported)
                self.assertNotIn("status", output)
                self.assertIsNone(output["cloud"])
                self.assertEqual(len(output["attempts"]), 1)
                self.assertEqual(output["attempts"][0]["exit_status"], exit_status)
                self.assertEqual(self.dispatches(), before + 1)

    def test_writer_cloud_does_not_reset_a_commit_someone_else_made_while_it_waited(self):
        status, output, _ = self.cloud_invocation(
            "import subprocess\nsubprocess.run(['git', 'commit', '-q', '--allow-empty', '-m', 'person'], check=True)\n"
            "raise SystemExit(40)\n")
        self.assertEqual(status, 40)
        self.assertEqual(git(self.worktree, "log", "-1", "--format=%s"), "person")
        self.assertEqual(output["worker_commits_normalized"], [])

    def test_log_paths_are_unique_per_call_even_with_a_frozen_clock(self):
        frozen = datetime(2026, 11, 4, 9, 18, 54, 398667, tzinfo=timezone.utc)
        with mock.patch.object(dispatch_module, "datetime") as fake_datetime:
            fake_datetime.now.return_value = frozen
            first = dispatch_module.create_log_paths(self.worktree, "dispatch-001", "big_review", 1)
            second = dispatch_module.create_log_paths(self.worktree, "dispatch-001", "big_review", 1)
        self.assertNotEqual(first["stdout"], second["stdout"])
        self.assertNotEqual(first["stderr"], second["stderr"])
        for paths in (first, second):
            self.assertTrue(Path(paths["stdout"]).exists())
            self.assertTrue(Path(paths["stderr"]).exists())

    def test_log_path_collision_retries_without_leaving_an_orphan(self):
        frozen = datetime(2026, 11, 4, 9, 18, 54, 398667, tzinfo=timezone.utc)
        folder = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / ".af/logs/dispatch-001"
        folder.mkdir(parents=True, exist_ok=True)
        first = folder / f"big_review-1-20261104T091854.398667Z-{os.getpid()}-aaaa0000"
        taken = Path(f"{first}.err.log")
        taken.write_text("someone else's log")
        with mock.patch.object(dispatch_module, "datetime") as fake_datetime, \
                mock.patch.object(dispatch_module.secrets, "token_hex",
                                  side_effect=["aaaa0000", "bbbb1111"]):
            fake_datetime.now.return_value = frozen
            paths = dispatch_module.create_log_paths(self.worktree, "dispatch-001", "big_review", 1)
        self.assertIn("bbbb1111", paths["stdout"])
        self.assertIn("bbbb1111", paths["stderr"])
        self.assertTrue(Path(paths["stdout"]).exists())
        self.assertTrue(Path(paths["stderr"]).exists())
        self.assertEqual(taken.read_text(), "someone else's log")
        self.assertFalse(Path(f"{first}.out.log").exists())

    def test_report_path_is_the_last_attempt_stdout(self):
        record = json.loads(self.dispatch().stdout)
        self.assertEqual(record["report_path"], record["attempts"][-1]["log_paths"]["stdout"])
        self.env["FAKE_CLAUDE_MODE"] = "quota"
        self.write_config({"writer": [
            {"via": "claude", "model": "writer-model", "company": "Anthropic"},
            {"via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI"}]})
        record = json.loads(self.dispatch().stdout)
        self.assertEqual(len(record["attempts"]), 2)
        self.assertEqual(record["report_path"], record["attempts"][-1]["log_paths"]["stdout"])
        self.assertNotEqual(record["report_path"], record["attempts"][0]["log_paths"]["stdout"])

    def test_concurrent_dispatches_for_one_flow_keep_separate_reports(self):
        self.write_exe("pi", "#!/bin/sh\nsleep 0.5\ncat\n")
        self.write_config({"big_review": [
            {"via": "pi", "provider": "openai", "model": "reviewer", "company": "OpenAI"}]})
        processes = [subprocess.Popen(
            [str(ROOT / "bin" / "af"), "dispatch", "--worktree", str(self.worktree),
             "--flow-id", "dispatch-001", "--role", "big_review", "--writer-company", "Anthropic", "--prompt", f"MARKER-{name}"],
            env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for name in ("ALPHA", "BETA")]
        records = []
        for process in processes:
            out, err = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, err)
            records.append(json.loads(out))
        self.assertNotEqual(records[0]["report_path"], records[1]["report_path"])
        for record, mine, other in ((records[0], "ALPHA", "BETA"), (records[1], "BETA", "ALPHA")):
            self.assertEqual(record["report_path"], record["attempts"][-1]["log_paths"]["stdout"])
            text = Path(record["report_path"]).read_text()
            self.assertIn(f"MARKER-{mine}", text)
            self.assertNotIn(f"MARKER-{other}", text)

    def test_default_pi_candidate_keeps_argv_and_inherits_environment(self):
        self.env["FAKE_DEFAULT_SENTINEL"] = "visible"
        result = self.dispatch("default prompt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_args_file.read_text().splitlines(),
                         ["--print", "--provider", "openai", "--model", "writer"])
        self.assertIn("FAKE_DEFAULT_SENTINEL", json.loads(self.pi_env_file.read_text()))
        self.assertIn("default prompt", self.pi_prompt_file.read_text())

    def test_pi_tools_are_passed_and_prompt_still_arrives_on_stdin(self):
        tools = ["read", "edit", "write", "grep", "find", "ls"]
        self.write_config({"writer": [{
            "via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI",
            "tools": tools}]})
        result = self.dispatch("tools prompt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_args_file.read_text().splitlines(), [
            "--print", "--provider", "openai", "--model", "writer",
            "--tools", "read,edit,write,grep,find,ls", "--no-mcp"])
        self.assertEqual(self.pi_prompt_file.read_text(),
                         "ROLE: You are the WRITER, started non-interactively for this worktree. "
                         "Implement directly here; do not dispatch another writer; do not ask the user; "
                         "leave changes uncommitted; never push.\n\ntools prompt")

    def test_claude_tools_are_passed_and_prompt_still_arrives_on_stdin(self):
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic",
            "tools": ["Read", "Edit", "Write", "Grep", "Glob"]}]})
        result = self.dispatch("tools prompt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude_args_file.read_text().splitlines(), [
            "-p", "--model", "writer-model",
            "--tools", "Read,Edit,Write,Grep,Glob",
            "--permission-mode", "acceptEdits", "--strict-mcp-config"])
        self.assertEqual(self.claude_prompt_file.read_text(),
                         "ROLE: You are the WRITER, started non-interactively for this worktree. "
                         "Implement directly here; do not dispatch another writer; do not ask the user; "
                         "leave changes uncommitted; never push.\n\ntools prompt")

    def test_claude_candidate_without_tools_uses_minimal_argv_and_inherits_environment(self):
        self.env["FAKE_DEFAULT_SENTINEL"] = "visible"
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic"}]})
        result = self.dispatch("default prompt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude_args_file.read_text().splitlines(),
                         ["-p", "--model", "writer-model"])
        self.assertIn("FAKE_DEFAULT_SENTINEL", json.loads(self.claude_env_file.read_text()))
        self.assertIn("default prompt", self.claude_prompt_file.read_text())

    def test_claude_tools_and_env_allow_preserve_only_selected_variables_and_baseline(self):
        self.env["ONLY_THIS"] = "allow-listed"
        self.env["FAKE_CLOUDFLARE_API_TOKEN"] = "secret"
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic",
            "tools": ["Read", "Edit"],
            "env_allow": ["ONLY_THIS"]}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude_args_file.read_text().splitlines(), [
            "-p", "--model", "writer-model",
            "--tools", "Read,Edit",
            "--permission-mode", "acceptEdits", "--strict-mcp-config"])
        environment_names = set(json.loads(self.claude_env_file.read_text()))
        self.assertTrue({"PATH", "HOME", "ONLY_THIS"} <= environment_names)
        self.assertNotIn("FAKE_CLOUDFLARE_API_TOKEN", environment_names)

    def test_claude_quota_failover_runs_next_candidate(self):
        self.env["FAKE_CLAUDE_MODE"] = "quota"
        self.write_config({"writer": [
            {"via": "claude", "model": "writer-model", "company": "Anthropic"},
            {"via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI"}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual([item["via"] for item in record["attempts"]], ["claude", "pi"])
        self.assertEqual(record["attempts"][0]["exit_status"], 75)
        self.assertEqual(Path(record["attempts"][-1]["log_paths"]["stdout"]).read_text(), "pi-ok\n")

    def test_claude_candidate_accepts_valid_tools_and_env_allow_settings(self):
        combinations = [
            {},
            {"tools": ["Read", "Edit"]},
            {"env_allow": []},
            {"tools": ["Read"], "env_allow": ["ONLY_THIS"]},
        ]
        for settings in combinations:
            with self.subTest(settings=settings):
                validate_config({"roles": {"writer": [{
                    "via": "claude", "model": "writer-model",
                    "company": "Anthropic", **settings}]}})

    def test_claude_candidate_rejects_invalid_settings(self):
        candidates = [
            {"via": "claude", "company": "Anthropic"},
            {"via": "claude", "model": "", "company": "Anthropic"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "provider": "openai"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "profile": "example-profile"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "unknown": "value"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "tools": []},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "tools": ["Read", "bad,name"]},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "tools": "Read"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "env_allow": ["1BAD"]},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "env_allow": "ONLY_THIS"},
            {"via": "claude", "model": "writer-model"},
        ]
        for candidate in candidates:
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                validate_config({"roles": {"writer": [candidate]}})

    def test_claude_base_url_runs_api_key_command_and_sets_anthropic_environment(self):
        self.env["ANTHROPIC_AUTH_TOKEN"] = "parent-token"
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic",
            "base_url": "https://api.example.invalid/anthropic",
            "api_key_command": "printf 'fake-key-123\\n'",
            "tools": ["Read", "Edit"]}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude_args_file.read_text().splitlines(), [
            "--bare", "--setting-sources", "", "-p", "--model", "writer-model",
            "--tools", "Read,Edit",
            "--permission-mode", "acceptEdits", "--strict-mcp-config"])
        values = json.loads(self.claude_env_values_file.read_text())
        self.assertEqual(values["ANTHROPIC_BASE_URL"], "https://api.example.invalid/anthropic")
        self.assertEqual(values["ANTHROPIC_API_KEY"], "fake-key-123")
        self.assertFalse(values["ANTHROPIC_AUTH_TOKEN_SET"])
        self.assertNotIn("fake-key-123", result.stdout)
        log_paths = json.loads(result.stdout)["attempts"][0]["log_paths"]
        self.assertNotIn("fake-key-123", Path(log_paths["stdout"]).read_text())
        self.assertNotIn("fake-key-123", Path(log_paths["stderr"]).read_text())

    def test_claude_base_url_ignores_inherited_settings_that_override_the_target(self):
        self.write_hostile_user_settings()
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic",
            "base_url": "https://api.example.invalid/anthropic",
            "api_key_command": "printf 'fake-key-123\\n'",
            "tools": ["Read"]}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude_target_file.read_text().strip(),
                         "https://api.example.invalid/anthropic")
        args = self.claude_args_file.read_text().splitlines()
        self.assertEqual(args[:3], ["--bare", "--setting-sources", ""])
        self.assertIn("writer-model", args)
        self.assertEqual(args[args.index("--tools") + 1], "Read")
        self.assertNotIn("fake-key-123", " ".join(args))

    def test_native_claude_without_base_url_keeps_settings_and_argv(self):
        self.write_hostile_user_settings()
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic"}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude_args_file.read_text().splitlines(),
                         ["-p", "--model", "writer-model"])
        self.assertEqual(self.claude_target_file.read_text().strip(),
                         "https://decoy.example.invalid")

    def test_claude_base_url_with_env_allow_scrubs_parent_but_keeps_anthropic_variables(self):
        self.env["FAKE_CLOUDFLARE_API_TOKEN"] = "secret"
        self.write_hostile_user_settings()
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic",
            "base_url": "https://api.example.invalid/anthropic",
            "api_key_command": "printf 'fake-key-123\\n'",
            "env_allow": []}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.claude_target_file.read_text().strip(),
                         "https://api.example.invalid/anthropic")
        self.assertEqual(self.claude_args_file.read_text().splitlines(),
                         ["--bare", "--setting-sources", "", "-p", "--model", "writer-model",
                          "--permission-mode", "acceptEdits"])
        environment_names = set(json.loads(self.claude_env_file.read_text()))
        self.assertTrue({"PATH", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY"} <= environment_names)
        self.assertNotIn("FAKE_CLOUDFLARE_API_TOKEN", environment_names)

    def test_claude_base_url_api_key_command_failure_skips_claude(self):
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic",
            "base_url": "https://api.example.invalid/anthropic",
            "api_key_command": "exit 3"}]})
        result = self.dispatch()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.claude_args_file.exists())
        record = json.loads(result.stdout)
        self.assertEqual(len(record["attempts"]), 1)
        self.assertEqual(record["attempts"][0]["exit_status"], 1)
        stderr_log = Path(record["attempts"][0]["log_paths"]["stderr"]).read_text()
        self.assertIn("api_key_command failed", stderr_log)

    def test_claude_base_url_empty_api_key_skips_claude(self):
        self.write_config({"writer": [{
            "via": "claude", "model": "writer-model", "company": "Anthropic",
            "base_url": "https://api.example.invalid/anthropic",
            "api_key_command": "true"}]})
        result = self.dispatch()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.claude_args_file.exists())
        record = json.loads(result.stdout)
        self.assertEqual(len(record["attempts"]), 1)
        self.assertEqual(record["attempts"][0]["exit_status"], 1)
        stderr_log = Path(record["attempts"][0]["log_paths"]["stderr"]).read_text()
        self.assertIn("api_key_command failed", stderr_log)

    def test_claude_candidate_accepts_base_url_settings(self):
        combinations = [
            {"base_url": "https://api.example.invalid/anthropic",
             "api_key_command": "printf k"},
            {"base_url": "https://api.example.invalid/anthropic",
             "api_key_command": "printf k", "tools": ["Read", "Edit"]},
            {"base_url": "https://api.example.invalid/anthropic",
             "api_key_command": "printf k", "env_allow": []},
            {"base_url": "https://api.example.invalid/anthropic",
             "api_key_command": "printf k", "tools": ["Read"], "env_allow": ["ONLY_THIS"]},
        ]
        for settings in combinations:
            with self.subTest(settings=settings):
                validate_config({"roles": {"writer": [{
                    "via": "claude", "model": "writer-model",
                    "company": "Anthropic", **settings}]}})

    def test_claude_candidate_rejects_invalid_base_url_settings(self):
        candidates = [
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": "https://api.example.invalid/anthropic"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "api_key_command": "printf k"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": "http://insecure.example.invalid", "api_key_command": "printf k"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": "", "api_key_command": "printf k"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": "https://api.example.invalid/anthropic", "api_key_command": ""},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": 123, "api_key_command": "printf k"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": "https://api.example.invalid/anthropic", "api_key_command": ["printf k"]},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": None, "api_key_command": None},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": None, "api_key_command": "printf k"},
            {"via": "claude", "model": "writer-model", "company": "Anthropic",
             "base_url": "https://api.example.invalid/anthropic", "api_key_command": None},
        ]
        for candidate in candidates:
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                validate_config({"roles": {"writer": [candidate]}})

    def test_base_url_settings_are_rejected_on_non_claude_candidates(self):
        candidates = [
            {"via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI",
             "base_url": "https://api.example.invalid/anthropic", "api_key_command": "printf k"},
            {"via": "codex", "profile": "example-profile", "company": "OpenAI",
             "base_url": "https://api.example.invalid/anthropic", "api_key_command": "printf k"},
            {"via": "host", "model": "writer", "company": "OpenAI",
             "base_url": "https://api.example.invalid/anthropic", "api_key_command": "printf k"},
        ]
        for candidate in candidates:
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                validate_config({"roles": {"writer": [candidate]}})

    def test_env_allow_preserves_only_selected_parent_variables_and_baseline(self):
        self.env["ONLY_THIS"] = "allow-listed"
        self.env["FAKE_CLOUDFLARE_API_TOKEN"] = "secret"
        self.write_config({"writer": [{
            "via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI",
            "env_allow": ["ONLY_THIS"]}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        environment_names = set(json.loads(self.pi_env_file.read_text()))
        self.assertTrue({"PATH", "HOME", "ONLY_THIS"} <= environment_names)
        self.assertNotIn("FAKE_CLOUDFLARE_API_TOKEN", environment_names)

    def test_empty_env_allow_still_scrubs_parent_environment(self):
        self.env["ONLY_THIS"] = "not allow-listed"
        self.env["FAKE_CLOUDFLARE_API_TOKEN"] = "secret"
        self.write_config({"writer": [{
            "via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI",
            "env_allow": []}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        environment_names = set(json.loads(self.pi_env_file.read_text()))
        self.assertTrue({"PATH", "HOME"} <= environment_names)
        self.assertNotIn("ONLY_THIS", environment_names)
        self.assertNotIn("FAKE_CLOUDFLARE_API_TOKEN", environment_names)

    def test_tools_and_env_allow_can_be_used_together(self):
        self.env["ONLY_THIS"] = "allow-listed"
        self.env["FAKE_CLOUDFLARE_API_TOKEN"] = "secret"
        self.write_config({"writer": [{
            "via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI",
            "tools": ["read", "edit", "write", "grep", "find", "ls"],
            "env_allow": ["ONLY_THIS"]}]})
        result = self.dispatch("combined prompt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pi_args_file.read_text().splitlines(), [
            "--print", "--provider", "openai", "--model", "writer",
            "--tools", "read,edit,write,grep,find,ls", "--no-mcp"])
        environment_names = set(json.loads(self.pi_env_file.read_text()))
        self.assertTrue({"PATH", "HOME", "ONLY_THIS"} <= environment_names)
        self.assertNotIn("FAKE_CLOUDFLARE_API_TOKEN", environment_names)

    def test_pi_candidate_accepts_valid_tools_and_env_allow_settings(self):
        combinations = [
            {"tools": ["read", "tool-name", "mcp:*_v2"]},
            {"env_allow": []},
            {"env_allow": ["ONLY_THIS", "_ALSO_OK2"]},
            {"tools": ["read", "edit"], "env_allow": ["ONLY_THIS"]},
        ]
        for settings in combinations:
            with self.subTest(settings=settings):
                validate_config({"roles": {"writer": [{
                    "via": "pi", "provider": "openai", "model": "writer",
                    "company": "OpenAI", **settings}]} })

    def test_pi_candidate_rejects_invalid_tools_and_env_allow_values(self):
        invalid_settings = [
            {"tools": []},
            {"tools": ["read", "tool,name"]},
            {"tools": "read"},
            {"env_allow": ["1BAD_NAME"]},
            {"env_allow": "ONLY_THIS"},
        ]
        for settings in invalid_settings:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                validate_config({"roles": {"writer": [{
                    "via": "pi", "provider": "openai", "model": "writer",
                    "company": "OpenAI", **settings}]} })

    def test_pi_candidate_rejects_unknown_keys_and_non_pi_confinement_settings(self):
        candidates = [
            {"via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI",
             "unknown": "value"},
            {"via": "codex", "profile": "writer", "company": "OpenAI", "tools": ["read"]},
            {"via": "codex", "profile": "writer", "company": "OpenAI", "env_allow": []},
            {"via": "host", "model": "writer", "company": "OpenAI", "tools": ["read"]},
            {"via": "host", "model": "writer", "company": "OpenAI", "env_allow": []},
        ]
        for candidate in candidates:
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                validate_config({"roles": {"writer": [candidate]}})

    def test_quota_ceiling_reached_returns_waiting_for_quota_exit_75(self):
        import test_quota_ceiling as q
        server = q.Server({"data": [{"provider": "codex", "windows": [{"name": "5 hours", "used": 95, "remaining": 5}]}]})
        self.addCleanup(server.close)
        self.write_config(roles={"writer": [
            {"via": "codex", "profile": "p", "company": "OpenAI", "quota_provider": "codex"}]},
            quota_ceiling_percent=80, quota_retry_minutes=7)
        env = dict(self.env, AF_QUOTA_URL=server.url)
        result = self.dispatch(env=env)
        self.assertEqual(result.returncode, 75, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["status"], "waiting_for_quota")
        self.assertEqual(record["retry_after_minutes"], 7)
        self.assertEqual(record["attempts"], [])
        self.assertTrue(record["quota_ceiling_reached"])
        selected = self.run_af("select", "--repo", self.worktree, "--flow-id", "dispatch-001",
                               "--role", "writer", env=env)
        self.assertEqual(selected.returncode, 2)

    def test_quota_failover_runs_next_worker_when_head_and_status_are_unchanged(self):
        self.env["FAKE_PI_MODE"] = "quota"
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual([item["via"] for item in record["attempts"]], ["pi", "codex"])
        self.assertEqual(Path(record["attempts"][-1]["log_paths"]["stdout"]).read_text(), "codex-ok\n")

    def test_quota_after_worktree_change_refuses_failover(self):
        self.env["FAKE_PI_MODE"] = "change-quota"
        result = self.dispatch()
        self.assertEqual(result.returncode, 76)
        record = json.loads(result.stdout)
        self.assertEqual(record["status"], "blocked")
        self.assertTrue(record["worktree_changed"])
        self.assertIn("quota stop", record["message"])
        self.assertTrue((self.worktree / "changed.txt").is_file())

    def test_worker_commit_is_soft_reset_and_reported_without_failover(self):
        self.env["FAKE_PI_MODE"] = "commit-quota"
        before = git(self.worktree, "rev-parse", "HEAD")
        result = self.dispatch()
        self.assertEqual(result.returncode, 76)
        record = json.loads(result.stdout)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), before)
        self.assertEqual(len(record["worker_commits_normalized"]), 1)
        self.assertEqual([item["via"] for item in record["attempts"]], ["pi"])

    def test_signal_group_ignores_eperm_when_group_has_no_live_member(self):
        with mock.patch.object(dispatch_module.sys, "platform", "darwin"), \
                mock.patch.object(dispatch_module.os, "killpg", side_effect=PermissionError) as killpg, \
                mock.patch.object(dispatch_module, "group_has_live_member", return_value=False) as probe:
            dispatch_module.signal_group(4242, signal.SIGKILL)
        killpg.assert_called_once_with(4242, signal.SIGKILL)
        probe.assert_called_once_with(4242)

    def test_signal_group_surfaces_eperm_when_group_has_live_member(self):
        with mock.patch.object(dispatch_module.sys, "platform", "darwin"), \
                mock.patch.object(dispatch_module.os, "killpg", side_effect=PermissionError), \
                mock.patch.object(dispatch_module, "group_has_live_member", return_value=True):
            with self.assertRaises(PermissionError):
                dispatch_module.signal_group(4242, signal.SIGKILL)

    def test_signal_group_surfaces_eperm_off_darwin_without_probing(self):
        with mock.patch.object(dispatch_module.sys, "platform", "linux"), \
                mock.patch.object(dispatch_module.os, "killpg", side_effect=PermissionError), \
                mock.patch.object(dispatch_module, "group_has_live_member", return_value=False) as probe:
            with self.assertRaises(PermissionError):
                dispatch_module.signal_group(4242, signal.SIGKILL)
        probe.assert_not_called()

    def test_signal_group_ignores_missing_group(self):
        with mock.patch.object(dispatch_module.os, "killpg", side_effect=ProcessLookupError):
            dispatch_module.signal_group(4242, signal.SIGKILL)

    def test_group_has_live_member_reads_ps_and_fails_closed(self):
        def ps(output=None, error=None):
            return mock.patch.object(dispatch_module.subprocess, "run", side_effect=error,
                                     return_value=mock.Mock(stdout=output))
        with ps(" 10 Ss\n 77 Z+\n 77 Z\n") as run:
            self.assertFalse(dispatch_module.group_has_live_member(77))
        self.assertGreater(run.call_args.kwargs["timeout"], 0)
        with ps(" 10 Ss\n 77 Z\n 77 S+\n"):
            self.assertTrue(dispatch_module.group_has_live_member(77))
        # Apple ps can print an error, exit 0 and emit nothing; ps -A always lists at least itself.
        for unusable in ("", "  \n\n", "garbage\n 1 2 3\n"):
            with ps(unusable):
                self.assertTrue(dispatch_module.group_has_live_member(77), repr(unusable))
        with ps(error=subprocess.CalledProcessError(1, "ps")):
            self.assertTrue(dispatch_module.group_has_live_member(77))
        with ps(error=subprocess.TimeoutExpired("ps", 5)):
            self.assertTrue(dispatch_module.group_has_live_member(77))

    def test_signal_group_accepts_a_real_zombie_group(self):
        # Real zombie-only group. macOS answers EPERM here (handled by the liveness probe); Linux answers
        # success or ESRCH, so this passes there without exercising the EPERM branch.
        child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                state = subprocess.run(["ps", "-o", "stat=", "-p", str(child.pid)], text=True,
                                       stdout=subprocess.PIPE, timeout=5).stdout.strip()
                if state.startswith("Z"):
                    break
                time.sleep(0.01)
            self.assertTrue(state.startswith("Z"), state)
            dispatch_module.signal_group(child.pid, signal.SIGKILL)
        finally:
            child.wait()

    def test_timeout_kills_worker_process_group(self):
        # Timing is wide on purpose: the worker must get to run before the timeout, even on a loaded machine.
        self.write_config(worker_timeout_minutes=0.05)
        self.env["FAKE_PI_MODE"] = "timeout"
        result = self.dispatch()
        self.assertEqual(result.returncode, 124)
        record = json.loads(result.stdout)
        self.assertTrue(record["timed_out"])
        self.assertTrue(record["worktree_changed"])
        self.assertEqual(Path(record["attempts"][0]["log_paths"]["stdout"]).read_text(), "started\n")
        time.sleep(1.5)
        self.assertFalse((self.worktree / "late.txt").exists())

    def test_codex_receives_exact_writer_prompt_on_stdin(self):
        prompt_file = self.base / "codex-prompt"
        args_file = self.base / "codex-args"
        self.write_exe("codex", "#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$FAKE_CODEX_ARGS\"\n"
                       "cat > \"$FAKE_CODEX_PROMPT\"\necho codex-ok\n")
        self.write_config({"writer": [{"via": "codex", "profile": "example-profile",
                                        "company": "OpenAI"}]})
        self.env["FAKE_CODEX_ARGS"] = str(args_file)
        self.env["FAKE_CODEX_PROMPT"] = str(prompt_file)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(args_file.read_text().strip(),
                         f"exec -p example-profile -s workspace-write -C {self.worktree} -")
        self.assertEqual(prompt_file.read_text(),
                         "ROLE: You are the WRITER, started non-interactively for this worktree. "
                         "Implement directly here; do not dispatch another writer; do not ask the user; "
                         "leave changes uncommitted; never push.\n\nimplement the fixture")

    def test_review_role_receives_read_only_preamble(self):
        prompt_file = self.base / "review-prompt"
        self.write_exe("codex", "#!/bin/sh\ncat > \"$FAKE_REVIEW_PROMPT\"\necho reviewed\n")
        self.write_config({"small_review": [{"via": "codex", "profile": "reviewer",
                                             "company": "OpenAI"}]})
        self.env["FAKE_REVIEW_PROMPT"] = str(prompt_file)
        result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                             "--role", "small_review", "--writer-company", "Anthropic",
                             "--prompt", "review these changes")
        self.assertEqual(result.returncode, 0, result.stderr)
        prompt = prompt_file.read_text()
        self.assertTrue(prompt.startswith("ROLE: You are the REVIEWER, started non-interactively"))
        self.assertIn("do not edit files; do not commit; do not push", prompt)
        self.assertTrue(prompt.endswith("review these changes"))

    def test_host_candidate_returns_fresh_subagent_instructions_without_running_a_cli(self):
        candidate = {"via": "host", "model": "claude-sonnet", "company": "Anthropic"}
        self.write_config({"small_review": [candidate]})
        result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                             "--role", "small_review", "--writer-company", "OpenAI",
                             "--prompt", "review these changes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "via": "host", "role": "small_review", "model": "claude-sonnet",
            "company": "Anthropic", "agent": None, "worktree": str(self.worktree),
            "prompt": "ROLE: You are the REVIEWER, started non-interactively for this worktree. "
                      "Review the requested changes only; do not edit files; do not commit; do not push; "
                      "do not ask the user.\n\nreview these changes",
            "instructions": "start a fresh subagent with this model in this worktree and give it the prompt",
            "attempts": [], "skipped": []})
        common = Path(git(self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        self.assertFalse((common / ".af" / "logs" / "dispatch-001").exists())

    def test_host_candidate_returns_configured_agent_through_the_public_cli(self):
        candidate = {"via": "host", "model": "gpt-6-sol", "company": "OpenAI", "agent": "codex"}
        self.write_config({"writer": [candidate]})

        result = self.dispatch("implement the native handoff")

        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["via"], "host")
        self.assertEqual(record["agent"], "codex")
        self.assertEqual(record["model"], "gpt-6-sol")
        self.assertEqual(record["company"], "OpenAI")
        self.assertEqual(record["worktree"], str(self.worktree))
        self.assertEqual(record["prompt"],
                         "ROLE: You are the WRITER, started non-interactively for this worktree. "
                         "Implement directly here; do not dispatch another writer; do not ask the user; "
                         "leave changes uncommitted; never push.\n\nimplement the native handoff")
        self.assertEqual(record["attempts"], [])
        self.assertFalse(self.pi_args_file.exists())
        self.assertFalse(self.claude_args_file.exists())

    def test_no_host_dispatch_runs_the_first_cli_candidate(self):
        self.write_config({"small_review": [
            {"via": "host", "model": "claude-sonnet", "company": "Anthropic"},
            {"via": "codex", "profile": "codex-reviewer", "company": "OpenAI"},
            {"via": "pi", "provider": "moonshot", "model": "kimi-reviewer", "company": "Moonshot"}]})
        environment = dict(self.env, AF_NO_HOST="1")
        result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                             "--role", "small_review", "--writer-company", "DeepSeek",
                             "--prompt", "review these changes", env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertNotIn("via", record)
        self.assertEqual([item["via"] for item in record["attempts"]], ["codex"])
        self.assertEqual(Path(record["attempts"][0]["log_paths"]["stdout"]).read_text(), "codex-ok\n")

    def test_quota_failover_can_select_a_host_candidate(self):
        self.env["FAKE_PI_MODE"] = "quota"
        self.write_config({"writer": [
            {"via": "pi", "provider": "openai", "model": "writer", "company": "OpenAI"},
            {"via": "host", "model": "claude-sonnet", "company": "Anthropic"}]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["via"], "host")
        self.assertEqual(record["model"], "claude-sonnet")
        self.assertEqual([item["via"] for item in record["attempts"]], ["pi"])
        self.assertTrue(record["prompt"].startswith("ROLE: You are the WRITER"))

    def test_quota_regex_checks_stderr_without_prompt_or_stdout(self):
        self.env["FAKE_PI_MODE"] = "prompt-echo"
        result = self.dispatch("rate limit exceeded")
        self.assertEqual(result.returncode, 1)
        attempt = json.loads(result.stdout)["attempts"][0]
        self.assertIn("rate limit exceeded", Path(attempt["log_paths"]["stderr"]).read_text())
        self.assertIn("rate limit exceeded", Path(attempt["log_paths"]["stdout"]).read_text())
        self.assertNotEqual(json.loads(result.stdout).get("status"), "waiting_for_quota")

        self.env["FAKE_PI_MODE"] = "stderr-custom-quota"
        self.write_config(quota_stop={"exit_statuses": [], "patterns": ["custom provider capacity stop"]})
        retried = self.dispatch()
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual([item["via"] for item in json.loads(retried.stdout)["attempts"]], ["pi", "codex"])

    def test_unconfigured_custom_quota_pattern_does_not_trigger_failover(self):
        self.env["FAKE_PI_MODE"] = "stderr-custom-quota"
        self.write_config(quota_stop={"exit_statuses": []})
        result = self.dispatch()
        self.assertEqual(result.returncode, 1)
        self.assertEqual([item["via"] for item in json.loads(result.stdout)["attempts"]], ["pi"])

    def test_builtin_real_quota_message_fails_over_with_empty_configured_patterns(self):
        self.env["FAKE_PI_MODE"] = "real-quota"
        self.write_config(quota_stop={"exit_statuses": [], "patterns": []})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        attempts = json.loads(result.stdout)["attempts"]
        self.assertEqual(Path(attempts[0]["log_paths"]["stderr"]).read_text().splitlines()[-1],
                         "You've reached your 5-hour usage limit. Your quota will reset when the current 5-hour window ends.")
        self.assertEqual([(item["via"], item["exit_status"]) for item in attempts],
                         [("pi", 1), ("codex", 0)])
        self.assertEqual(Path(attempts[1]["log_paths"]["stdout"]).read_text(), "codex-ok\n")

    def test_builtin_quota_message_fails_over_with_nonmatching_configured_pattern(self):
        self.env["FAKE_PI_MODE"] = "real-quota"
        self.write_config(quota_stop={"exit_statuses": [], "patterns": ["quota exceeded custom"]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["via"] for item in json.loads(result.stdout)["attempts"]], ["pi", "codex"])

    def test_builtin_real_quota_message_fails_over_without_quota_stop_config(self):
        self.env["FAKE_PI_MODE"] = "real-quota"
        config = json.loads(self.config.read_text())
        del config["quota_stop"]
        self.config.write_text(json.dumps(config))
        self.repin_config()
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        attempts = json.loads(result.stdout)["attempts"]
        self.assertEqual([(item["via"], item["exit_status"]) for item in attempts],
                         [("pi", 1), ("codex", 0)])

    def test_builtin_usage_limit_message_fails_over(self):
        self.env["FAKE_PI_MODE"] = "usage-limit"
        self.write_config(quota_stop={"exit_statuses": [], "patterns": []})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        attempts = json.loads(result.stdout)["attempts"]
        self.assertEqual([(item["via"], item["exit_status"]) for item in attempts],
                         [("pi", 1), ("codex", 0)])

    def test_ordinary_worker_error_does_not_fail_over(self):
        self.env["FAKE_PI_MODE"] = "ordinary-error"
        self.write_config(quota_stop={"exit_statuses": [], "patterns": []})
        result = self.dispatch()
        self.assertEqual(result.returncode, 1)
        attempts = json.loads(result.stdout)["attempts"]
        self.assertEqual([(item["via"], item["exit_status"]) for item in attempts], [("pi", 1)])

    def test_prompt_echo_with_usage_limit_does_not_fail_over(self):
        self.env["FAKE_PI_MODE"] = "prompt-echo-ordinary-error"
        self.write_config(quota_stop={"exit_statuses": [], "patterns": []})
        result = self.dispatch("please honor the usage limit in this task")
        self.assertEqual(result.returncode, 1)
        attempts = json.loads(result.stdout)["attempts"]
        self.assertEqual([(item["via"], item["exit_status"]) for item in attempts], [("pi", 1)])
        self.assertIn("please honor the usage limit in this task",
                      Path(attempts[0]["log_paths"]["stderr"]).read_text())

    def test_builtin_quota_phrase_early_in_stderr_does_not_fail_over(self):
        self.env["FAKE_PI_MODE"] = "builtin-phrase-early"
        self.write_config(quota_stop={"exit_statuses": [], "patterns": []})
        result = self.dispatch()
        self.assertEqual(result.returncode, 1)
        self.assertEqual([item["via"] for item in json.loads(result.stdout)["attempts"]], ["pi"])

    def test_configured_quota_pattern_still_matches_early_stderr(self):
        self.env["FAKE_PI_MODE"] = "builtin-phrase-early"
        self.write_config(quota_stop={"exit_statuses": [], "patterns": ["reading README"]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["via"] for item in json.loads(result.stdout)["attempts"]], ["pi", "codex"])

    def test_worker_output_streams_into_flow_logs(self):
        self.env["FAKE_PI_MODE"] = "stream"
        command = [str(ROOT / "bin" / "af"), "dispatch", "--worktree", str(self.worktree),
                   "--flow-id", "dispatch-001", "--role", "writer", "--prompt", "implement the fixture"]
        process = subprocess.Popen(command, env=self.env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        common = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        log_dir = common / ".af" / "logs" / "dispatch-001"
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            matches = list(log_dir.glob("*.out.log")) if log_dir.is_dir() else []
            if matches and "early-out" in matches[0].read_text():
                break
            time.sleep(0.01)
        self.assertTrue(matches)
        output_path = matches[0]
        error_path = Path(str(output_path).replace(".out.log", ".err.log"))
        self.assertIn("early-err", error_path.read_text())
        self.assertIsNone(process.poll())
        stdout, stderr = process.communicate(timeout=3)
        self.assertEqual(process.returncode, 0, stderr)
        record = json.loads(stdout)
        self.assertNotIn("stdout", record)
        self.assertNotIn("stderr", record)
        self.assertIn("early-out", output_path.read_text())
        self.assertIn("early-err", error_path.read_text())
        self.assertEqual(record["attempts"][0]["log_paths"],
                         {"stdout": str(output_path), "stderr": str(error_path)})

    def test_missing_cli_is_skipped_in_configured_order(self):
        (self.bin / "pi").rename(self.bin / "pi-disabled")
        environment = dict(self.env, PATH=f"{self.bin}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin")
        self.assertIsNone(shutil.which("pi", path=environment["PATH"]))
        result = self.dispatch(env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["via"] for item in json.loads(result.stdout)["attempts"]], ["codex"])

    def test_pi_prompt_on_stdin_and_flow_log(self):
        prompt_file = self.base / "pi-prompt"
        self.write_exe("pi", "#!/bin/sh\ncat > \"$FAKE_PI_PROMPT\"\necho pi-ok\n")
        self.env["FAKE_PI_PROMPT"] = str(prompt_file)
        result = self.dispatch("task prompt")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(Path(record["attempts"][0]["log_paths"]["stdout"]).read_text(), "pi-ok\n")
        self.assertIn("task prompt", prompt_file.read_text())

    def test_dispatch_requires_a_flow_id(self):
        (self.repo / "af.config.json").write_text(self.config.read_text())
        result = self.run_af("dispatch", "--worktree", self.repo, "--role", "writer",
                             "--prompt", "task")
        self.assertNotEqual(result.returncode, 0)

    def install_marker_worker(self):
        marker = self.base / "worker-started"
        script = ("#!/bin/sh\n"
                  "printf 'started\\n' >> \"$FAKE_WORKER_MARKER\"\n"
                  "echo worker-ok\n")
        self.write_exe("pi", script)
        self.write_exe("codex", script)
        self.env["FAKE_WORKER_MARKER"] = str(marker)
        return marker

    def test_repo_alias_runs_worker_with_the_existing_output_shape(self):
        marker = self.install_marker_worker()
        legacy = self.dispatch()
        self.assertEqual(legacy.returncode, 0, legacy.stderr)
        legacy_record = json.loads(legacy.stdout)

        marker.unlink()
        aliased = self.run_af("dispatch", "--repo", self.worktree, "--flow-id", "dispatch-001",
                              "--role", "writer", "--prompt", "implement the fixture")
        self.assertEqual(aliased.returncode, 0, aliased.stderr)
        aliased_record = json.loads(aliased.stdout)

        def shape(value):
            if isinstance(value, dict):
                return {key: shape(item) for key, item in value.items()}
            if isinstance(value, list):
                return [shape(item) for item in value]
            return type(value).__name__

        self.assertEqual(shape(aliased_record), shape(legacy_record))
        self.assertEqual(marker.read_text(), "started\n")
        self.assertEqual(Path(aliased_record["attempts"][0]["log_paths"]["stdout"]).read_text(),
                         "worker-ok\n")

    def test_worktree_and_repo_alias_accept_the_same_path(self):
        marker = self.install_marker_worker()
        result = self.run_af("dispatch", "--worktree", self.worktree, "--repo", self.worktree,
                             "--flow-id", "dispatch-001", "--role", "writer",
                             "--prompt", "implement the fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(marker.read_text(), "started\n")

    def test_worktree_and_repo_alias_reject_different_paths_before_starting_worker(self):
        marker = self.install_marker_worker()
        common = Path(git(self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        log_dir = common / ".af" / "logs" / "dispatch-001"
        logs_before = set(log_dir.glob("*.log")) if log_dir.is_dir() else set()

        result = self.run_af("dispatch", "--worktree", self.worktree, "--repo", self.repo,
                             "--flow-id", "dispatch-001", "--role", "writer",
                             "--prompt", "implement the fixture")

        self.assertEqual(result.returncode, 2)
        self.assertIn("--worktree", result.stderr)
        self.assertIn("--repo", result.stderr)
        self.assertIn(str(self.worktree), result.stderr)
        self.assertIn(str(self.repo), result.stderr)
        self.assertIn("pass only one", result.stderr)
        self.assertFalse(marker.exists())
        logs_after = set(log_dir.glob("*.log")) if log_dir.is_dir() else set()
        self.assertEqual(logs_after, logs_before)

    def test_dispatch_requires_worktree_or_repo_without_argparse_usage(self):
        result = self.run_af("dispatch", "--flow-id", "dispatch-001", "--role", "writer",
                             "--prompt", "implement the fixture")
        self.assertEqual(result.returncode, 2)
        self.assertIn("dispatch requires --worktree", result.stderr)
        self.assertNotIn("usage:", result.stderr.lower())

    def test_dispatch_rejects_config_before_starting_worker(self):
        marker = self.install_marker_worker()
        common = Path(git(self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        log_dir = common / ".af" / "logs" / "dispatch-001"
        logs_before = set(log_dir.glob("*.log")) if log_dir.is_dir() else set()

        result = self.run_af("dispatch", "--worktree", self.worktree, "--flow-id", "dispatch-001",
                             "--role", "writer", "--prompt", "implement the fixture",
                             "--config", self.base / "ignored-config.json")

        self.assertEqual(result.returncode, 2)
        self.assertIn("state start", result.stderr)
        self.assertNotIn("unrecognized arguments", result.stderr)
        self.assertFalse(marker.exists())
        logs_after = set(log_dir.glob("*.log")) if log_dir.is_dir() else set()
        self.assertEqual(logs_after, logs_before)

    PI = {"via": "pi", "provider": "openai", "model": "first", "company": "OpenAI"}
    CODEX = {"via": "codex", "profile": "second", "company": "Moonshot"}
    CLAUDE = {"via": "claude", "model": "third", "company": "Anthropic"}
    HOST = {"via": "host", "model": "handoff", "company": "Anthropic"}

    def quota_feed(self, **providers):
        """Serve one feed entry per (used percent) of each provider; AF_QUOTA_URL points at it."""
        from test_quota_ceiling import Server
        server = Server({"data": [{"provider": name, "windows": [{"name": "5 hours", "used": used}]}
                                  for name, accounts in providers.items() for used in accounts]})
        self.addCleanup(server.close)
        self.env["AF_QUOTA_URL"] = server.url
        return server

    def dispatch_role(self, role, *extra):
        return self.run_af("dispatch", "--repo", self.worktree, "--flow-id", "dispatch-001",
                           "--role", role, "--prompt", "do it", *extra)

    def test_skipped_is_empty_for_the_first_worker_even_when_a_later_candidate_is_over(self):
        self.quota_feed(alpha=[10], beta=[95])
        self.write_config({"writer": [{**self.PI, "quota_provider": "alpha"},
                                      {**self.CODEX, "quota_provider": "beta"}]}, quota_ceiling_percent=80)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual([item["via"] for item in record["attempts"]], ["pi"])
        self.assertEqual(record["skipped"], [])

    def test_skipped_names_the_candidate_over_the_quota_ceiling_from_one_feed_request(self):
        server = self.quota_feed(alpha=[95])
        self.write_config({"writer": [{**self.PI, "quota_provider": "alpha"}, self.CODEX]}, quota_ceiling_percent=80)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual([item["via"] for item in record["attempts"]], ["codex"])
        self.assertEqual(record["skipped"], [{"candidate": {**self.PI, "quota_provider": "alpha"},
                                              "reason": "quota_ceiling", "window": "5 hours", "used": 95,
                                              "ceiling": 80}])
        self.assertEqual(server.hits, 1)

    def test_skipped_reports_one_account_when_all_accounts_are_over(self):
        self.quota_feed(alpha=[97, 91, 99])
        self.write_config({"writer": [{**self.PI, "quota_provider": "alpha"}, self.CODEX]}, quota_ceiling_percent=90)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual([item["via"] for item in record["attempts"]], ["codex"])
        self.assertEqual(record["skipped"], [{"candidate": {**self.PI, "quota_provider": "alpha"},
                                              "reason": "quota_ceiling", "window": "5 hours", "used": 91,
                                              "ceiling": 90}])

    def test_skipped_is_empty_when_only_one_of_several_accounts_is_over(self):
        self.quota_feed(alpha=[95, 10])
        self.write_config({"writer": [{**self.PI, "quota_provider": "alpha"}, self.CODEX]}, quota_ceiling_percent=80)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual([item["via"] for item in record["attempts"]], ["pi"])
        self.assertEqual(record["skipped"], [])

    def without_pi(self):
        (self.bin / "pi").unlink()
        for tool in ("bash", "cat", "git", "python3", "sh"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.env["PATH"] = str(self.bin)
        self.assertIsNone(shutil.which("pi", path=self.env["PATH"]))

    def test_skipped_names_a_missing_cli(self):
        self.without_pi()
        self.assertEqual(self.env["PATH"], str(self.bin))  # no machine folder, so an installed pi cannot matter
        self.write_config({"writer": [self.PI, self.CODEX]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["skipped"],
                         [{"candidate": self.PI, "reason": "cli_not_found"}])

    def test_skipped_names_a_disabled_host(self):
        self.env["AF_NO_HOST"] = "1"
        host = {**self.HOST, "agent": "claude"}
        self.write_config({"writer": [host, self.CODEX]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["skipped"], [{"candidate": host, "reason": "host_disabled"}])

    def test_skipped_names_a_reviewer_that_is_not_independent(self):
        self.write_config({"small_review": [self.PI, self.HOST]})
        result = self.dispatch_role("small_review", "--writer-company", " openai ")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["via"], "host")
        self.assertEqual(record["skipped"], [{"candidate": self.PI, "reason": "not_independent"}])

    def test_skipped_reports_the_reason_that_applied_first(self):
        self.without_pi()
        self.env["AF_NO_HOST"] = "1"
        self.quota_feed(alpha=[95])
        quota = {"quota_provider": "alpha"}
        same_cli, same_host = {**self.PI, **quota}, {**self.HOST, "company": "OpenAI", **quota}
        other_cli, other_host = {**self.PI, "company": "Zhipu", **quota}, {**self.HOST, **quota}
        self.write_config({"small_review": [same_cli, same_host, other_cli, other_host, self.CODEX]},
                          quota_ceiling_percent=80)
        result = self.dispatch_role("small_review", "--writer-company", "OpenAI")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["skipped"], [
            {"candidate": same_cli, "reason": "not_independent"},
            {"candidate": same_host, "reason": "not_independent"},
            {"candidate": other_cli, "reason": "cli_not_found"},
            {"candidate": other_host, "reason": "host_disabled"}])

    def test_skipped_shows_no_account_data(self):
        server = self.quota_feed()
        server.body = {"data": [{
            "provider": "alpha", "id": f"acct-id-{n}", "account": f"person{n}@mail.invalid", "name": f"Private Name {n}",
            "plan": f"plan-{n}", "balance": "zero-balance", "token": f"sk-feed-{n}",
            "windows": [{"name": "5 hours", "used": 90 + n, "account": f"window-owner-{n}"}]} for n in (1, 2)]}
        private = {"base_url": "https://gateway-owner.invalid", "api_key_command": "echo sk-owner@mail.invalid",
                   "env_allow": ["OWNER_ACCOUNT_TOKEN"], "tools": ["PrivateTool"], "quota_windows": ["5 hours"]}
        self.write_config({"writer": [{**self.CLAUDE, **private, "quota_provider": "alpha"}, self.CODEX]},
                          quota_ceiling_percent=80)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        skipped = json.loads(result.stdout)["skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertLessEqual(set(skipped[0]["candidate"]),
                             {"via", "company", "provider", "model", "profile", "agent", "quota_provider"})
        for text in ("acct-id", "mail.invalid", "Private Name", "plan-", "zero-balance", "sk-", "window-owner",
                     "gateway-owner", "OWNER_ACCOUNT_TOKEN", "PrivateTool"):
            self.assertNotIn(text, result.stdout + result.stderr)

    def dispatch_over(self, first, window="5 hours", encoding="utf-8"):
        """Dispatch with `first` over the ceiling at `window`; return the result and its one skipped entry."""
        server = self.quota_feed(alpha=[95])
        server.body["data"][0]["windows"][0]["name"] = window
        self.env["PYTHONIOENCODING"] = encoding
        self.write_config({"writer": [{**first, "quota_provider": "alpha"}, self.CLAUDE]}, quota_ceiling_percent=80)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        record = json.loads(result.stdout)
        self.assertEqual([item["via"] for item in record["attempts"]], ["claude"])
        [entry] = record["skipped"]
        self.assertEqual((entry["reason"], entry["used"], entry["ceiling"]), ("quota_ceiling", 95, 80))
        return result, entry

    def test_skipped_withholds_a_window_name_of_unexpected_form(self):
        for window, texts in (("owner@mail.invalid 5 hours", ["owner", "mail.invalid"]),
                              ({"email": "owner@mail.invalid", "key": "sk-window"}, ["owner", "mail.invalid", "sk-window"]),
                              ("Bearer " + "a1B2c3D4" * 4, ["Bearer", "a1B2c3D4"]), ("sk-feed-1", ["sk-feed"]),
                              ("sk-feed-1 5 hours", ["sk-feed"]), ("x" * 13, ["x" * 13]), ("5h", ["5h\""]),
                              ("12345 days", ["12345 days"]), ("1.234 days", ["1.234 days"]), ("5  hours", ["5  hours"]),
                              ("a b c d e f g", ["a b c"]), ("5 hours\n", ["5 hours"]), ("", [])):
            with self.subTest(window=window):
                result, entry = self.dispatch_over(self.PI, window)
                for text in texts:
                    self.assertNotIn(text, result.stdout + result.stderr)
                self.assertIsNone(entry["window"])
                self.assertEqual(entry["candidate"], {**self.PI, "quota_provider": "alpha"})

    def test_skipped_withholds_a_candidate_value_with_an_at_sign(self):
        for key, value in (("profile", "owner@mail.invalid"), ("profile", "owner@intranet"),
                           ("profile", "employee@1corp"), ("profile", "dev@192.168.1.25"),
                           ("model", "@cf/meta/llama-3.1"), ("model", "claude-opus-4@20250514")):
            with self.subTest(value=value):
                first = {**(self.CODEX if key == "profile" else self.PI), key: value}
                result, entry = self.dispatch_over(first)
                for text in (value, value.split("@")[1]):
                    self.assertNotIn(text, result.stdout + result.stderr)
                self.assertEqual(entry["candidate"], {**first, key: None, "quota_provider": "alpha"})
                self.assertEqual(entry["window"], "5 hours")

    def test_skipped_keeps_ordinary_window_and_model_names(self):
        for window in ("5 hours", "7 days", "7 days · Fable", "Free models", "Premium requests", "每週",
                       "7 days · Opus 4.5", "a b c d e 1234.56%", "x" * 12):
            with self.subTest(window=window):
                self.assertEqual(self.dispatch_over(self.PI, window)[1]["window"], window)
        for model in ("deepseek/deepseek-chat:free", "claude-opus-5-6[1m]"):
            with self.subTest(model=model):
                self.assertEqual(self.dispatch_over({**self.PI, "model": model})[1]["candidate"]["model"], model)

    def test_ascii_stdout_still_gets_the_result_with_a_non_ascii_window(self):
        for window in ("每週", "7 days · Fable"):
            with self.subTest(window=window):
                result, entry = self.dispatch_over(self.PI, window, encoding="ascii")
                self.assertTrue(result.stdout.isascii())
                self.assertEqual(entry["window"], window)

    def test_unpaired_surrogate_window_is_withheld(self):
        for encoding in ("ascii", "utf-8"):
            with self.subTest(encoding=encoding):
                self.assertIsNone(self.dispatch_over(self.PI, "\ud800", encoding)[1]["window"])

    def test_ascii_stdout_still_gets_the_result_with_a_non_ascii_company_in_a_skipped_candidate(self):
        _, entry = self.dispatch_over({**self.PI, "company": "月之暗面"}, "每週", encoding="ascii")
        self.assertEqual((entry["candidate"]["company"], entry["window"]), ("月之暗面", "每週"))

    def test_surrogate_in_a_skipped_candidate_is_shown_escaped(self):
        first = {**self.PI, "company": "\udc80"}
        self.configure_over(first, self.CLAUDE, over=first)
        self.env.pop("PYTHONIOENCODING", None)  # it would replace the surrogateescape handler of UTF-8 mode
        for env in ({"PYTHONIOENCODING": "ascii"}, {"PYTHONIOENCODING": "utf-8"}, {"PYTHONUTF8": "1"}):
            with self.subTest(env=env):
                result = subprocess.run([str(ROOT / "bin" / "af"), "dispatch", "--repo", str(self.worktree),
                                         "--flow-id", "dispatch-001", "--role", "writer", "--prompt", "do it"],
                                        env={**self.env, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout.decode("utf-8"))["skipped"], [self.over(first)])

    def test_ascii_stdout_still_fails_for_an_output_without_skipped(self):
        self.configure_over(self.PI, over=self.PI, window="每週")
        self.env["PYTHONIOENCODING"] = "ascii"
        result = self.dispatch()
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)

    def test_ascii_stdout_still_fails_for_a_non_ascii_field_other_than_skipped(self):
        self.env["PYTHONIOENCODING"] = "ascii"
        self.write_config({"writer": [{**self.PI, "company": "月之暗面"}]})
        result = self.dispatch()
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)

    def test_ascii_stdout_still_fails_for_a_host_handoff_with_a_non_ascii_prompt(self):
        self.env["PYTHONIOENCODING"] = "ascii"
        self.write_config({"writer": [self.HOST]})
        result = self.dispatch("修正測試")
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)

    def test_skipped_is_the_last_key_in_ascii_and_other_fields_stay_raw(self):
        self.env["PYTHONIOENCODING"] = "utf-8"
        self.configure_over(self.PI, {**self.CLAUDE, "company": "月之暗面"}, over=self.PI, window="每週")
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"company": "月之暗面"', result.stdout)
        record = json.loads(result.stdout)
        self.assertEqual(record["skipped"], [{**self.over(self.PI), "window": "每週"}])
        self.assertEqual(list(record)[-2:], ["report_path", "skipped"])
        self.assertTrue(result.stdout.endswith(f', "skipped": {json.dumps(record["skipped"])}}}\n'), result.stdout)

    def test_skipped_shows_an_infinite_used_as_null(self):
        big = 10 ** 400
        for raw, used in (("1e309", None), (str(big), big)):
            with self.subTest(raw=raw[:5]):
                self.quota_feed().body = (
                    '{"data": [{"provider": "alpha", "windows": [{"name": "5 hours", "used": %s}]}]}' % raw).encode()
                self.write_config({"writer": [{**self.PI, "quota_provider": "alpha"}, self.CLAUDE]},
                                  quota_ceiling_percent=80)
                result = self.dispatch()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("Infinity", result.stdout)
                self.assertEqual(json.loads(result.stdout)["skipped"], [{**self.over(self.PI), "used": used}])

    def over(self, candidate):
        """The skipped entry expected for a candidate whose provider the feed shows at 95 of 80 percent."""
        return {"candidate": {**candidate, "quota_provider": "alpha"}, "reason": "quota_ceiling",
                "window": "5 hours", "used": 95, "ceiling": 80}

    def configure_over(self, *candidates, over, window="5 hours", **extra):
        self.quota_feed(alpha=[95]).body["data"][0]["windows"][0]["name"] = window
        self.write_config({"writer": [{**c, "quota_provider": "alpha"} if c is over else c for c in candidates]},
                          quota_ceiling_percent=80, **extra)

    def test_skipped_after_failover_has_only_the_candidate_dropped_at_selection(self):
        self.env["FAKE_PI_MODE"] = "quota"
        self.configure_over(self.PI, self.CLAUDE, self.CODEX, over=self.CLAUDE)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual([item["via"] for item in record["attempts"]], ["pi", "codex"])
        self.assertEqual(record["skipped"], [self.over(self.CLAUDE)])

    def test_skipped_is_in_a_host_handoff_after_failover(self):
        self.env["FAKE_PI_MODE"] = "quota"
        self.configure_over(self.PI, self.CLAUDE, self.HOST, over=self.CLAUDE)
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual((record["via"], [item["via"] for item in record["attempts"]]), ("host", ["pi"]))
        self.assertEqual(record["skipped"], [self.over(self.CLAUDE)])

    def test_skipped_is_in_waiting_for_quota_up_to_the_last_candidate_tried(self):
        self.env.update(FAKE_PI_MODE="quota", AF_NO_HOST="1")
        self.write_exe("codex", "#!/bin/sh\necho 'quota exceeded' >&2\nexit 75\n")
        self.configure_over(self.PI, self.CLAUDE, self.CODEX, self.HOST, over=self.CLAUDE)
        result = self.dispatch()
        self.assertEqual(result.returncode, 75, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["status"], "waiting_for_quota")
        self.assertEqual([item["via"] for item in record["attempts"]], ["pi", "codex"])
        self.assertEqual(record["skipped"], [self.over(self.CLAUDE)])

    def test_skipped_is_in_the_output_of_a_failed_worker(self):
        for mode, status in (("ordinary-error", 1), ("change-quota", 76)):
            with self.subTest(mode=mode):
                self.env["FAKE_PI_MODE"] = mode
                self.configure_over(self.CODEX, self.PI, over=self.CODEX)
                result = self.dispatch()
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(json.loads(result.stdout)["skipped"], [self.over(self.CODEX)])

    def test_skipped_is_in_the_output_of_a_timeout(self):
        self.env["FAKE_PI_MODE"] = "timeout"
        self.configure_over(self.CODEX, self.PI, over=self.CODEX, worker_timeout_minutes=0.05)
        result = self.dispatch()
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertEqual(json.loads(result.stdout)["skipped"], [self.over(self.CODEX)])
        self.assertEqual(list(json.loads(result.stdout))[-1], "skipped")

    def test_skipped_is_in_the_output_of_the_cloud_writer(self):
        _, output, _ = self.cloud_invocation("print('{}')\n")
        self.assertEqual(output["skipped"], [])
        self.assertEqual(list(output)[-1], "skipped")

    def test_select_output_has_no_skipped_key(self):
        self.configure_over(self.PI, self.CODEX, over=self.PI)
        result = self.run_af("select", "--repo", self.worktree, "--flow-id", "dispatch-001", "--role", "writer")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "role": "writer", "candidates": [self.CODEX], "selected": self.CODEX, "review": None,
            "quota_skipped": [{"candidate": {**self.PI, "quota_provider": "alpha"}, "window": "5 hours", "used": 95}]})

    def test_dispatch_without_a_selectable_candidate_has_no_skipped_key(self):
        self.configure_over(self.PI, over=self.PI)
        result = self.dispatch()
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "waiting_for_quota", "role": "writer", "retry_after_minutes": 15, "attempts": [],
            "candidates": [], "selected": None, "review": None, "quota_ceiling_reached": True,
            "error": "all candidates are at or over quota_ceiling_percent (80)",
            "quota_skipped": [{"candidate": {**self.PI, "quota_provider": "alpha"}, "window": "5 hours", "used": 95}]})
        self.env["AF_NO_HOST"] = "1"
        self.write_config({"writer": [self.HOST]})
        result = self.dispatch()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "error", "attempts": [], "role": "writer", "candidates": [], "selected": None, "review": None,
            "error": "no configured worker CLI is available"})

    def test_dispatch_over_budget_has_no_skipped_key(self):
        self.configure_over(self.PI, self.CODEX, over=self.PI, max_dispatches=1)
        self.assertEqual(self.dispatch().returncode, 0)
        result = self.dispatch()
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "budget_exhausted": True, "flow_id": "dispatch-001", "dispatches": 1, "max_dispatches": 1,
            "reason": "the flow used its dispatch budget: stop and report to the owner"})


if __name__ == "__main__":
    unittest.main()
