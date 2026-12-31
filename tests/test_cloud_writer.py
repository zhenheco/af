import base64
from datetime import datetime, timedelta, timezone
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import pty
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest import mock
import zlib


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "lib" / "cloud_writer.py"
sys.path.insert(0, str(ROOT / "lib"))
import cloud_writer
from dispatch import RESERVED_EXIT_STATUSES

FLOW = "cloud-1"
SECRET = "SECRET-TOKEN"
TEAM = "Sample Crew"
USER = f"someone@example.invalid \u00b7 {TEAM}"

def ago(seconds):
    """A readAt as magpie writes it."""
    return (datetime.now(timezone(timedelta(hours=8))) - timedelta(seconds=seconds)).isoformat()

FAKE_CLAUDE = r'''
import base64, glob, gzip, hashlib, json, os, re, signal, subprocess, sys, time, uuid
from pathlib import Path

home = Path(os.environ["HOME"])
fake = home / "fake"
mode = json.loads((fake / "mode.json").read_text())
argv = sys.argv[1:]
names = sorted(os.environ)
os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"  # the cloud does not have this machine's git configuration
kind = "auth" if argv[:1] == ["auth"] else "cloud" if "--cloud" in argv else "poll"
with open(fake / "calls.jsonl", "a") as log:
    log.write(json.dumps({"kind": kind, "argv": argv, "env": names, "cwd": os.getcwd(),
                          "listing": sorted(os.listdir(".")), "tty": os.isatty(0),
                          "ttys": [os.ttyname(fd) if os.isatty(fd) else None for fd in range(3)],
                          "config": os.environ.get("CLAUDE_CONFIG_DIR")}) + "\n")

def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

def for_segment(prompt):
    for title, changes in mode.get("segments", {}).items():
        if f": {title}\n" in prompt: mode.update(changes)

def auth():
    if mode.get("auth_hang"):
        time.sleep(60)
    if "auth_text" in mode:
        print(mode["auth_text"]); return 0
    status = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "email": "someone@example.invalid",
              "orgName": "Sample Crew"}
    status.update(mode.get("auth", {}))
    print(json.dumps(status))
    return 0 if status["loggedIn"] else 1

def say(text):
    sys.stdout.write(text + "\r\n")
    sys.stdout.flush()

def record_consent():
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    path.parent.mkdir(exist_ok=True)
    if "config_text" in mode:
        path.write_text(mode["config_text"]); return
    config = json.loads(path.read_text()) if path.exists() else {
        "oauthAccount": {"emailAddress": "someone@example.invalid"}}
    config.setdefault("projects", {}).setdefault(os.getcwd(), {}).update(
        mode.get("consent", {"hasTrustDialogAccepted": True, "hasAgreedToCloudUpload": True}))
    path.write_text(json.dumps(config))

def cloud():
    if not os.isatty(0):
        return 1
    for_segment(argv[argv.index("--cloud") + 1])
    submit = mode.get("submit", "ok")
    if submit == "trust":
        say("\x1b[1mTrust\x1b[1Cthis\x1b[1Cfolder?\x1b[0m"); time.sleep(60)
    if submit == "upload":
        say("Upload\x1b[1Cthis repository\x1b[3Cto Anthropic?"); time.sleep(60)
    if mode.get("record", True):
        record_consent()
    if "exit" in mode:
        say(mode.get("text", "bye")); return mode["exit"]
    if submit == "hang":
        time.sleep(60)
    if submit == "quota":
        say("You've hit your usage limit"); return 1
    if submit == "say":
        say(mode["text"]); return 1
    if submit == "login":
        say("Not logged in. Please run /login"); return 1
    if submit == "silent":
        say("something else"); return 1
    session = "session_01" + uuid.uuid4().hex[:12]
    clone = fake / "cloud" / session
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", ".", str(clone)], check=True)
    (fake / "cloud" / f"{session}.prompt").write_text(argv[argv.index("--cloud") + 1])
    if submit == "kill_parent":
        os.kill(os.getppid(), signal.SIGKILL); return 0
    say("\x1b[32mCreated cloud session:\x1b[0m A title")
    say(f"View: https://claude.ai/code/{session}?from=cli")
    sys.stdout.write("Resume with: claude --teleport " + session[:14]); sys.stdout.flush(); time.sleep(0.05)
    say(session[14:])
    if submit == "two_ids":
        say("Resume with: claude --teleport session_01other")
    if submit == "linger":
        time.sleep(60)
    return 0

def raw_export(patch, nonce, base):
    data = base64.b64encode(gzip.compress(patch)).decode()
    parts = [data[i:i + 20000] for i in range(0, len(data), 20000)]
    digest = lambda value: hashlib.sha256(value).hexdigest()
    return [" ".join(map(str, ["AF-EXPORT-META", nonce, base, digest(patch), len(patch),
                               digest(data.encode()), len(data), len(parts)]))] + [
        f"AF-EXPORT-CHUNK {nonce} {i} {digest(part.encode())} {part}" for i, part in enumerate(parts)]

def export(clone, prompt):
    nonce = re.search(r"af-export-([0-9a-f]+)\.patch", prompt).group(1)
    base = git(clone, "rev-parse", "HEAD")
    if "raw_patch" in mode:
        return raw_export(mode["raw_patch"].encode(), nonce, base)
    blocks = re.findall(r"```bash\n(.*?)\n```", prompt, re.S)
    run = lambda command: subprocess.run(["bash", "-c", command], cwd=clone, capture_output=True, text=True).stdout
    try:
        outputs = [run(blocks[0])]
        found = re.search(r"^AF-EXPORT-META .* (\d+)$", outputs[0], re.M)
        for index in range(int(found.group(1)) if found else 0):
            assert blocks[1].endswith(" 0")
            outputs.append(run(blocks[1][:-1] + str(index)))
    finally:
        for name in glob.glob(f"/tmp/af-export-{nonce}.*"):
            os.unlink(name)
    assert all(len(text) < 30000 for text in outputs)
    return outputs

def tamper(outputs):
    how = mode.get("tamper")
    if how == "none": return []
    if how == "drop": return outputs[:-1]
    if how == "swap":
        first, second = outputs[1].split(" "), outputs[2].split(" ")
        first[2], second[2] = second[2], first[2]
        return [outputs[0], " ".join(first), " ".join(second), *outputs[3:]]
    if how == "alter":
        last = outputs[-1].rstrip("\n")
        return [*outputs[:-1], last[:-9] + ("A" if last[-9] != "A" else "B") + last[-8:]]
    if how == "surrogate": return [*outputs[:-1], outputs[-1].rstrip("\n")[:-1] + "\ud800"]
    if how == "base":
        fields = outputs[0].split(" "); fields[2] = "0" * len(fields[2])
        return [" ".join(fields), *outputs[1:]]
    if how == "patch_hash":
        fields = outputs[0].split(" "); fields[3] = "0" * 64
        return [" ".join(fields), *outputs[1:]]
    return outputs

def poll():
    session = argv[argv.index("--teleport") + 1]
    for_segment((fake / "cloud" / f"{session}.prompt").read_text())
    fetch = mode.get("fetch", "ok")
    if fetch == "not_found":
        print(f"Session not found: {session}", file=sys.stderr); return 1
    if fetch == "fail":
        print("network trouble", file=sys.stderr); return 1
    if fetch == "quota":
        print("usage limit reached", file=sys.stderr); return 1
    if fetch == "login":
        print("Please run /login", file=sys.stderr); return 1
    if mode.get("host_commit"):
        git(mode["host_commit"], "commit", "-q", "--allow-empty", "-m", "person")
    local = str(uuid.uuid4())
    if fetch == "bad_id": local = "../../escape"
    counter = fake / "polls"
    count = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(count))
    clone = fake / "cloud" / session
    prompt = (fake / "cloud" / f"{session}.prompt").read_text()
    lines = [{"type": "user", "message": {"role": "user", "content": prompt}},
             {"type": "assistant", "message": {"model": "opus", "stop_reason": "tool_use", "content": []}}]
    synthetic = lambda text: {"type": "assistant", "message": {"model": "<synthetic>", "stop_reason": "stop_sequence",
                                                               "content": [{"type": "text", "text": text}]}}
    if fetch == "running" or count <= mode.get("running", 0):
        lines.append(synthetic("No response requested."))
    elif "api_error" in mode:
        lines.append(synthetic(mode["api_error"]))
    else:
        cache = fake / "cloud" / f"{session}.outputs"
        if not cache.exists():
            subprocess.run(["bash", "-ec", mode.get("work", "echo two >> src/a.txt")], cwd=clone, check=True)
            cache.write_text(json.dumps(tamper(export(clone, prompt))))
        for index, text in enumerate(json.loads(cache.read_text())):
            content = text if index % 2 else [{"type": "text", "text": text}]
            lines.append({"type": "user", "isSidechain": mode.get("sidechain", False),
                          "message": {"content": [{"type": "tool_result", "content": content}]}})
        lines.append({"type": "assistant", "message": {"model": "opus", "stop_reason": "end_turn",
                                                       "content": [{"type": "text", "text": mode.get("last_words", "done")}]}})
        lines.append(synthetic("No response requested."))
    lines.append({"type": "assistant", "isSidechain": True, "message": {"model": "opus", "stop_reason": "end_turn"}})
    lines.append({"type": "user", "isMeta": True, "message": {"content": "<command-name>/cost</command-name>"}})
    lines.append({"type": "system", "subtype": "local_command"})
    if fetch not in ("missing", "bad_id"):
        folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{local}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
    print(json.dumps({"type": "result", "session_id": local}))
    return 0

raise SystemExit({"auth": auth, "cloud": cloud, "poll": poll}[kind]())
'''

FAKE_GITLEAKS = r'''
import json, os, subprocess, sys
from pathlib import Path

fake = Path(os.environ["HOME"]) / "fake"
mode = json.loads((fake / "mode.json").read_text()).get("gitleaks", "ok")
argv = sys.argv[1:]
bare = argv[1]
value = lambda name: argv[argv.index(name) + 1]
git = lambda *args: subprocess.run(["git", "-C", bare, *args], capture_output=True, text=True, errors="replace").stdout
with open(fake / "gitleaks.jsonl", "a") as log:
    log.write(json.dumps({"argv": argv, "bare": git("rev-parse", "--is-bare-repository").strip(),
                          "attributes": (Path(bare) / "info/attributes").read_text(),
                          "config": Path(value("--config")).read_text(),
                          "env": sorted(os.environ), "listing": os.listdir(".")}) + "\n")
if mode == "crash":
    raise SystemExit(1)
found = [{"RuleID": "x"}] if "SECRET-TOKEN" in git("log", "-p", "--all") else []
report = "{" if mode == "bad_report" else json.dumps([{"RuleID": "x"}] if mode == "disagree" else found)
if mode != "no_report":
    Path(value("--report-path")).write_text(report)
if mode != "no_count":
    print(f"{0 if mode == 'zero' else 1} commits scanned.", file=sys.stderr)
raise SystemExit(42 if found else 0)
'''


LIMIT_MESSAGES = ("You've hit your session limit · resets 3pm", "You've hit your weekly limit",
                  "You've hit your Opus limit", "You've hit your Sonnet limit · resets 3pm",
                  "You've hit your Haiku limit", "You've hit your Fable limit", "You've hit your Sonnet 4.5 limit",
                  "Request rejected (429)")


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def new_file_patch(name):
    return (f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
            "@@ -0,0 +1 @@\n+x\n")


class CloudFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.fake = self.home / "fake"
        (self.fake / "cloud").mkdir(parents=True)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        for name in ("git", "bash", "sh", "python3", "ln", "mv", "rm", "mkdir", "chmod", "ps"):
            (self.bin / name).symlink_to(shutil.which(name))
        for name, code in (("claude", FAKE_CLAUDE), ("gitleaks", FAKE_GITLEAKS)):
            (self.bin / name).write_text(f"#!{sys.executable}\n{code}")
            (self.bin / name).chmod(0o755)
        self.tmp = self.base / "tmp"
        self.tmp.mkdir()
        self.env = {"HOME": str(self.home), "PATH": str(self.bin), "TMPDIR": str(self.tmp), "USER": "tester",
                    "PYTHONDONTWRITEBYTECODE": "1", "AF_CLOUD_POLL_SECONDS": "0.02",
                    "AF_QUOTA_URL": (self.base / "quota.json").as_uri()}
        self.quota(self.quota_row())
        repo = self.base / "project"
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "config", "user.email", "test@example.invalid")
        git(repo, "config", "user.name", "Test User")
        (self.base / "no-hooks").mkdir()
        git(repo, "config", "core.hooksPath", str(self.base / "no-hooks"))
        (repo / "leaked.txt").write_text(f"{SECRET}\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "old history")
        (repo / "leaked.txt").unlink()
        (repo / "src/locked").mkdir(parents=True)
        for name, text in (("README.md", "fixture\n"), ("other.txt", "other\n"), (".gitignore", "*.log\n"),
                           ("src/a.txt", "one\n"), ("src/old.txt", "old\nold\nold\n"), ("src/tool.sh", "echo\n"),
                           ("src/locked/keep.txt", "keep\n")):
            (repo / name).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "fixture")
        self.worktree = self.base / "tree"
        git(repo, "worktree", "add", "-q", "-b", f"af/{FLOW}", str(self.worktree))
        self.job = repo / ".git/.af/cloud" / FLOW / "job.json"
        self.upload = self.home / ".local/share/af/cloud-upload/repo"
        self.mode()

    def mode(self, **settings):
        (self.fake / "mode.json").write_text(json.dumps(settings))

    def quota_row(self, five=10, seven=20, **changes):
        return {"provider": "claude", "user": USER, "readAt": ago(0), "windows": [
            {"name": "5 hours", "used": five}, {"name": "7 days", "used": seven},
            {"name": "7 days · Fable", "used": 100}], **changes}

    def quota(self, *rows):
        (self.base / "quota.json").write_text(json.dumps({"data": rows}))

    def command(self, *allow, exclude=(), timeout=60, flow=FLOW, runner=(str(SCRIPT),), extra=()):
        return [sys.executable, *runner, "run", "--worktree", str(self.worktree), "--flow-id", flow,
                "--model", "opus", "--account", "someone", "--timeout", str(timeout),
                *extra, *(f"--allow-files={path}" for path in allow or ("src/",)),
                *(f"--exclude-files={path}" for path in exclude)]

    def run_cloud(self, *allow, prompt="do it", **options):
        completed = subprocess.run(self.command(*allow, **options), input=prompt.encode(), env=self.env,
                                   capture_output=True, timeout=120)
        return self.parsed(completed.returncode, completed.stdout.decode(), completed.stderr.decode())

    def parsed(self, code, stdout, stderr=""):
        self.assertTrue(stdout.strip(), stderr)
        result = json.loads(stdout.strip().splitlines()[-1])
        self.assertEqual(code, cloud_writer.EXIT_CODES[result["status"]], result)
        self.assertNotIn("example.invalid", stdout + stderr)
        self.assertNotIn(TEAM, stdout + stderr)
        self.assertNotIn(SECRET, stdout + stderr)
        self.assertNotIn("Traceback", stderr)
        return result

    def calls(self, kind="cloud"):
        path = self.fake / "calls.jsonl"
        logged = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [call for call in logged if call["kind"] == kind]

    def scans(self):
        return [json.loads(line) for line in (self.fake / "gitleaks.jsonl").read_text().splitlines()]

    def state(self):
        return json.loads(self.job.read_text())["state"] if self.job.exists() else None

    def files(self):
        found = {}
        for folder, folders, names in os.walk(self.worktree):
            for name in folders + names:
                path = Path(folder, name)
                info = path.lstat()
                content = (os.readlink(path) if path.is_symlink() else
                           path.read_bytes() if stat.S_ISREG(info.st_mode) else None)
                found[str(path.relative_to(self.worktree))] = (info.st_mode, content)
        return found

    def index(self):
        return Path(git(self.worktree, "rev-parse", "--path-format=absolute", "--git-path", "index")).read_bytes()

    def fingerprint(self):
        return (self.files(), self.index(), git(self.worktree, "rev-parse", "HEAD"),
                git(self.worktree, "symbolic-ref", "HEAD"))

    def assert_stop(self, status, clouds, *allow, state="submitted", again=None, **options):
        """Stop with status and touch nothing; the same command run again submits nothing more."""
        before = self.fingerprint()
        result = self.run_cloud(*allow, **options)
        self.assertEqual(result["status"], status, result)
        self.assertEqual(self.fingerprint(), before)
        self.assertEqual(len(self.calls()), clouds)
        self.assertEqual(self.state(), state if clouds else None)
        self.assertEqual(self.run_cloud(*allow, **options)["status"], again or status)
        self.assertEqual(self.fingerprint(), before)
        self.assertEqual(len(self.calls()), clouds)
        self.assertEqual([path.name for path in self.tmp.iterdir()], [])
        return result

    def tree(self, repo, commit="HEAD"):
        listed = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-z", commit], check=True, capture_output=True)
        return dict(reversed(line.split("\t", 1)) for line in listed.stdout.decode().split("\0")[:-1])

    def record(self, **changes):
        record = json.loads(self.job.read_text())
        if changes: self.job.write_text(json.dumps({**record, **changes}))
        return record

    def handover(self, flow=FLOW):
        done = subprocess.run([sys.executable, str(SCRIPT), "handover", "--worktree", str(self.worktree),
                               "--flow-id", flow], env=self.env, capture_output=True, timeout=60)
        return self.parsed(done.returncode, done.stdout.decode(), done.stderr.decode())

    def patched(self, code):
        """Return a runner that executes code, which may replace parts of cloud_writer, before main."""
        return ("-c", f"import os, sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer\n{code}\n"
                      "raise SystemExit(cloud_writer.main())")

    def out_of_time(self, when="unfinished"):
        """Return a runner whose clock stands still until an event and then is exactly --timeout later, however slow the
        machine is: once a fetched transcript was "unfinished", or once the client that submits has "started".
        A deadline other than start + --timeout ends the runner without a result, which run_cloud never accepts."""
        return self.patched("import time, types\nfrom pathlib import Path\n"
                            f"calls = Path({str(self.fake / 'calls.jsonl')!r})\n"
                            "real, unfinished = cloud_writer.finished, []\n"
                            "def finished(*args):\n"
                            "    done = real(*args)\n"
                            "    if not done: unfinished.append(True)\n"
                            "    return done\n"
                            "def started():\n"
                            "    lines = calls.read_text().splitlines(True) if calls.exists() else []\n"
                            "    return any(line.startswith('{\"kind\": \"cloud\"') and line.endswith('\\n') for line in lines)\n"
                            f"late = {'started' if when == 'started' else 'lambda: unfinished'}\n"
                            "cloud_writer.finished = finished\n"
                            "start, timeout = time.monotonic(), float(sys.argv[sys.argv.index('--timeout') + 1])\n"
                            "cloud_writer.time = types.SimpleNamespace(\n"
                            "    sleep=time.sleep, monotonic=lambda: start + timeout if late() else start)\n"
                            "real_step = cloud_writer.run_step\n"
                            "def run_step(*args):\n"
                            "    *_, deadline, _ = args\n"
                            "    if deadline != start + timeout:\n"  # SystemExit: main() reports an Exception as a result
                            "        raise SystemExit(f'the deadline is {deadline}, not {start + timeout}')\n"
                            "    return real_step(*args)\n"
                            "cloud_writer.run_step = run_step")

    def af(self, *args):
        return [sys.executable, str(ROOT / "lib/af.py"), *map(str, args)]

    def start_flow(self, pi, *writers, **config):
        """Record a flow with these pi models as local writers and pi (Python code) as the client."""
        path = self.base / "af.config.json"
        path.write_text(json.dumps({"roles": {
            "writer": [{"via": "pi", "provider": "p", "model": name, "company": "Other"} for name in writers or ("m",)],
            "small_review": [{"via": "pi", "provider": "p", "model": "review", "company": "Reviewer"}],
            "writer_cloud": [{"via": "claude-cloud", "model": "opus", "account": "someone", "company": "Anthropic"}]},
            **config}))
        (self.bin / "pi").write_text(f"#!{sys.executable}\n{pi}")
        (self.bin / "pi").chmod(0o755)
        started = subprocess.run(self.af("state", "start", "--repo", self.worktree, "--flow-id", FLOW, "--base-sha",
                                         git(self.worktree, "rev-parse", "HEAD"), "--config", path, "--chain", "tdd"),
                                 env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(started.returncode, 0, started.stderr)

    def dispatch(self, role="writer", *extra, prompt="shared"):
        return subprocess.run(self.dispatch_command(role, *extra, prompt=prompt), env=self.env, capture_output=True,
                              text=True, timeout=120)

    def dispatch_command(self, role="writer", *extra, prompt="shared"):
        return self.af("dispatch", "--worktree", self.worktree, "--flow-id", FLOW, "--role", role, "--prompt", prompt, *extra)

    def timed_out_dispatch_command(self, event):
        """Return a dispatch command whose worker timeout passes once the file event exists, not after real time."""
        code = ("import subprocess, sys\nfrom pathlib import Path\n"
                f"sys.path.insert(0, {str(ROOT / 'lib')!r})\nimport af\n"
                "real = subprocess.Popen.communicate\n"
                "def communicate(self, input=None, timeout=None):\n"
                "    if timeout != 3600: return real(self, input, timeout)\n"  # the default worker_timeout_minutes
                "    while True:\n"
                "        try: return real(self, input, 0.02)\n"
                "        except subprocess.TimeoutExpired:\n"
                f"            if Path({str(event)!r}).exists(): raise\n"
                "            input = None\n"  # Popen refuses to be given it twice
                "subprocess.Popen.communicate = communicate\n"
                "raise SystemExit(af.main())")
        return [sys.executable, "-c", code, *self.dispatch_command()[2:]]

    def dispatches(self):
        return json.loads((self.job.parents[2] / "flows" / f"{FLOW}.json").read_text()).get("dispatches", 0)

    def wait_for(self, ready, *processes, seconds=60):
        """Wait until ready() holds; fail when time is up or, with its output, when a process ends before that."""
        end = time.monotonic() + seconds
        while not ready():
            for process in processes:
                if process.poll() is not None and not ready():
                    self.fail(f"a process ended early with status {process.returncode}: {process.communicate()}")
            self.assertLess(time.monotonic(), end, "waited too long")
            time.sleep(0.02)



class CloudWriterTests(CloudFixture):
    # --- happy paths -------------------------------------------------------------------------

    def test_applies_binary_delete_rename_new_nested_and_mode_changes_without_touching_the_index(self):
        (self.worktree / "README.md").write_text("unrelated dirty work\n")
        index, head = self.index(), git(self.worktree, "rev-parse", "HEAD")
        self.mode(running=2, work="echo two >> src/a.txt; mv src/old.txt src/renamed.txt; chmod +x src/tool.sh\n"
                                  "mkdir -p src/deep/er; printf '\\000\\001\\377' > src/deep/er/data.bin\n"
                                  "rm src/locked/keep.txt; echo 'spaced' > 'src/ä name.txt'")
        result = self.run_cloud()
        self.assertEqual(result["status"], "applied", result)
        self.assertEqual(result["files"], sorted([
            "src/a.txt", "src/deep/er/data.bin", "src/locked/keep.txt", "src/old.txt", "src/renamed.txt",
            "src/tool.sh", "src/ä name.txt"]))
        self.assertEqual((self.worktree / "src/a.txt").read_text(), "one\ntwo\n")
        self.assertEqual((self.worktree / "src/deep/er/data.bin").read_bytes(), b"\0\1\xff")
        self.assertTrue(os.access(self.worktree / "src/tool.sh", os.X_OK))
        self.assertFalse((self.worktree / "src/old.txt").exists())
        self.assertFalse((self.worktree / "src/locked/keep.txt").exists())
        self.assertEqual((self.worktree / "README.md").read_text(), "unrelated dirty work\n")
        self.assertEqual((self.index(), git(self.worktree, "rev-parse", "HEAD")), (index, head))
        self.assertEqual((self.state(), len(self.calls()), len(self.calls("poll"))), ("applied", 1, 3))
        self.assertEqual(result["job"], str(self.job))
        self.assertEqual(result["session"], json.loads(self.job.read_text())["session"])
        self.assertEqual(len(result["patch_sha256"]), 64)

    def test_an_applied_job_allows_a_new_submission(self):
        self.assertEqual(self.run_cloud()["status"], "applied")
        git(self.worktree, "commit", "-qam", "step one")
        self.assertEqual(self.run_cloud(prompt="next")["status"], "applied")
        self.assertEqual(len(self.calls()), 2)

    def test_an_applied_job_is_not_sent_again_for_the_identical_request(self):
        first = self.run_cloud()
        self.assertEqual(first["status"], "applied")
        before, record, polls = self.fingerprint(), self.job.read_bytes(), len(self.calls("poll"))
        again = self.run_cloud()
        self.assertEqual((again["status"], again["session"]), ("already_applied", first["session"]), again)
        self.assertEqual((self.fingerprint(), self.job.read_bytes()), (before, record))
        self.assertEqual((len(self.calls()), len(self.calls("poll"))), (1, polls))
        self.mode(work="echo x > src/new.txt")
        self.assertEqual(self.run_cloud(prompt="other")["status"], "applied")
        self.assertEqual(len(self.calls()), 2)

    def test_uploads_one_parentless_commit_without_old_history_or_uncommitted_work(self):
        (self.worktree / "src/a.txt").write_text("not committed\n")
        self.mode(work="echo new > src/new.txt")
        result = self.run_cloud()
        self.assertEqual(result["status"], "applied", result)
        clone = self.fake / "cloud" / result["session"]
        self.assertEqual(git(clone, "rev-list", "--all", "--count"), "1")
        self.assertEqual(git(clone, "rev-parse", "HEAD^{tree}"), git(self.worktree, "rev-parse", "HEAD^{tree}"))
        objects = git(clone, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
        self.assertNotIn(git(self.worktree, "rev-parse", "HEAD~1:leaked.txt"), objects)
        self.assertNotIn("Test User", git(clone, "log", "--format=%an%cn%ae%s"))
        self.assertEqual(self.calls()[0]["cwd"], str(self.upload))
        self.assertEqual(list(self.upload.iterdir()), [])
        self.assertEqual(stat.S_IMODE(self.upload.stat().st_mode), 0o700)

    def test_client_runs_with_a_clean_environment_and_the_prompt_carries_the_rules(self):
        self.env.update({"ANTHROPIC_API_KEY": "x", "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CONFIG_DIR": "/nowhere",
                         "GIT_DIR": "/nowhere", "GITLEAKS_CONFIG": "/nowhere"})
        result = self.run_cloud("src/", "other.txt")
        self.assertEqual(result["status"], "applied", result)
        for kind in ("auth", "cloud", "poll"):
            for call in self.calls(kind):
                self.assertLessEqual(set(call["env"]) - {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"},
                                     {"HOME", "PATH", "USER", "LANG", "LC_ALL", "TERM", "TMPDIR", "CLAUDE_CONFIG_DIR"})
                self.assertEqual(call["config"], str(self.home / ".claude-cloud"))
        submit, poll = self.calls()[0], self.calls("poll")[0]
        self.assertEqual(submit["argv"][:3], ["--model", "opus", "--cloud"])
        self.assertTrue(submit["tty"])
        self.assertEqual(poll["argv"], ["--setting-sources", "user", "--teleport", result["session"],
                                        "-p", "/cost", "--output-format", "json"])
        self.assertEqual((poll["listing"], poll["tty"]), ([], False))
        for text in ("do it", "- src/", "- other.txt", "Do not commit"):
            self.assertIn(text, submit["argv"][3])

    def test_files_are_private_and_transcript_copies_are_removed(self):
        self.mode(running=2)
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertEqual(stat.S_IMODE(self.job.parent.stat().st_mode), 0o700)
        for name in ("job.json", "transcript.jsonl"):
            self.assertEqual(stat.S_IMODE((self.job.parent / name).stat().st_mode), 0o600)
        self.assertEqual(list((self.home / ".claude-cloud/projects").iterdir()), [])
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_several_chunks_are_joined(self):
        self.mode(work="python3 -c \"import random; random.seed(1); "
                       "open('src/big.bin', 'wb').write(random.randbytes(40000))\"")
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertEqual((self.worktree / "src/big.bin").stat().st_size, 40000)

    def test_export_commands_ignore_python_modules_in_the_repository(self):
        self.mode(work="echo 'raise SystemExit(1)' > src/gzip.py; echo 'raise SystemExit(1)' > base64.py; rm base64.py;"
                       "echo 'raise SystemExit(1)' > hashlib.py")
        self.assertEqual(self.run_cloud("src/", "hashlib.py")["status"], "applied")

    # --- request, job record and locks -------------------------------------------------------

    def test_exit_codes_are_distinct_and_never_reserved(self):
        codes = [code for status, code in cloud_writer.EXIT_CODES.items() if status not in ("applied", "setup_done", "handed_over")]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertFalse(set(codes) & (RESERVED_EXIT_STATUSES | {0, 1}))
        self.assertLess(max(codes), 126)

    def test_bad_allow_lists_and_arguments_are_refused(self):
        for entry in ("", "/etc/x", "/", "..", "../x", "src/../x", "./src", "src//x", ".git/config", "src/.GIT/x", "a\nb"):
            with self.subTest(entry=entry):
                self.assert_stop("invalid_request", 0, entry)
        self.assert_stop("invalid_request", 0, prompt="  ")
        self.assert_stop("invalid_request", 0, timeout="nan")
        self.assert_stop("invalid_request", 0, flow="../x")
        self.assertEqual(self.calls("auth"), [])

    def test_a_worktree_on_another_branch_is_refused(self):
        git(self.worktree, "switch", "-qc", "elsewhere")
        self.assert_stop("head_moved", 0)

    def test_second_runner_and_busy_upload_directory(self):
        import fcntl
        self.job.parent.mkdir(parents=True, mode=0o700)
        self.upload.parent.mkdir(parents=True, mode=0o700)
        for lock in (self.job.parent / "lock", self.upload.parent / "repo.lock"):
            with self.subTest(lock=lock.name), open(lock, "w") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                self.assert_stop("busy", 0)

    def test_changed_request_while_pending_is_refused(self):
        self.mode(fetch="fail")
        self.assertEqual(self.run_cloud()["status"], "fetch_failed")
        self.mode()
        self.assertEqual(self.run_cloud(prompt="other")["status"], "pending_job")
        self.assertEqual(self.run_cloud("src/", "other.txt")["status"], "pending_job")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertEqual(len(self.calls()), 1)

    def test_a_damaged_or_applying_record_never_submits(self):
        self.job.parent.mkdir(parents=True, mode=0o700)
        for text, status in (("{", "submission_unknown"), ('{"state": "odd"}', "submission_unknown"),
                             ('{"state": "submitted"}', "submission_unknown"),
                             ('{"state": "applied"}', "submission_unknown"),
                             ('{"state": "submitting"}', "submission_unknown"), ('{"state": "applying"}', "apply_failed")):
            with self.subTest(text=text):
                self.job.write_text(text)
                self.assertEqual(self.run_cloud()["status"], status)
                self.assertEqual(self.job.read_text(), text)
        self.assertEqual(self.calls(), [])

    def test_an_unexpected_exception_changes_nothing_and_never_submits_again(self):
        def broken(name):
            return ("-c", f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer\n"
                          f"def fail(*args, **kwargs): raise RuntimeError({SECRET!r})\n"
                          f"cloud_writer.{name} = fail; raise SystemExit(cloud_writer.main())")
        with self.subTest("the client ended without a session"):
            self.mode(submit="silent")
            result = self.assert_stop("internal_error", 1, state="submitting", again="submission_unknown",
                                      runner=broken("classify"))
            self.assertEqual(result["message"], "unexpected RuntimeError")
        self.job.unlink()
        (self.fake / "calls.jsonl").unlink()
        with self.subTest("the session is recorded"):
            self.mode()
            self.assert_stop("internal_error", 1, runner=broken("read_export"))
            self.assertEqual(self.run_cloud()["status"], "applied")
            self.assertEqual(len(self.calls()), 1)

    # --- account -----------------------------------------------------------------------------

    def test_account_checks(self):
        for auth, status in (({"loggedIn": False}, "login_expired"),
                             ({"email": "someone.else@example.invalid"}, "account_mismatch"),
                             ({"email": "Someone@example.invalid"}, "account_mismatch"),
                             ({"email": None}, "account_mismatch"),
                             ({"authMethod": "api_key"}, "account_mismatch"),
                             ({"apiProvider": "bedrock"}, "account_mismatch")):
            with self.subTest(auth=auth):
                self.mode(auth=auth)
                self.assert_stop(status, 0)

    def test_account_is_checked_again_before_a_resumed_fetch(self):
        self.mode(fetch="fail")
        self.run_cloud()
        polls = len(self.calls("poll"))
        self.mode(auth={"email": "other@example.invalid"})
        self.assertEqual(self.run_cloud()["status"], "account_mismatch")
        self.assertEqual(len(self.calls("poll")), polls)

    # --- snapshot and scan -------------------------------------------------------------------

    def test_secrets_in_head_stop_even_when_the_repository_hides_them(self):
        (self.worktree / "src/key.txt").write_text(f"{SECRET} gitleaks:allow\n")
        (self.worktree / ".gitattributes").write_text("*.txt -diff\n")
        (self.worktree / ".gitleaks.toml").write_text("[allowlist]\npaths = ['.*']\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "hidden")
        self.assertIn("1", self.assert_stop("secrets_found", 0)["message"])
        scan = self.scans()[0]
        argv = scan["argv"]
        self.assertEqual((scan["bare"], scan["attributes"], scan["listing"]), ("true", "* !diff\n", []))
        self.assertIn("useDefault = true", scan["config"])
        self.assertEqual(argv[0], "git")
        for flag in ("--ignore-gitleaks-allow", "--log-opts=--all", "--redact"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--exit-code") + 1], "42")
        self.assertEqual(list(self.upload.iterdir()), [])

    def test_secret_in_the_prompt_or_allow_list_stops(self):
        self.assert_stop("secrets_found", 0, prompt=f"use {SECRET}")
        self.assert_stop("secrets_found", 0, f"src/{SECRET}")

    @unittest.skipUnless(shutil.which("gitleaks"), "gitleaks is not installed")
    def test_the_real_gitleaks_finds_a_token_the_repository_marks_as_not_diffable(self):
        (self.bin / "gitleaks").unlink()
        (self.bin / "gitleaks").symlink_to(shutil.which("gitleaks"))
        token = "gh" + "p_" + hashlib.sha256(b"not a real token").hexdigest()[:36]  # no scanner may flag this file
        (self.worktree / "src/key.txt").write_text(f"token = {token}\n")
        (self.worktree / ".gitattributes").write_text("* -diff\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "hidden")
        self.assertNotIn(token, json.dumps(self.assert_stop("secrets_found", 0)))

    def test_a_snapshot_with_a_remote_or_an_unexpected_object_is_not_sent(self):
        for name, extra in (("remote", "'remote', 'add', 'origin', '/nowhere'"),
                            ("object", "'hash-object', '-w', '--stdin', stdin=b'stray'")):
            with self.subTest(name=name):
                result = self.assert_stop("snapshot_failed", 0, runner=self.around_git(
                    "reset", after=f"real(args[0], {extra})"))
                self.assertIn("not one clean commit", result["message"])

    def test_scan_that_cannot_be_trusted_stops(self):
        for how in ("zero", "crash", "bad_report", "disagree", "no_report", "no_count"):
            with self.subTest(how=how):
                self.mode(gitleaks=how)
                self.assert_stop("scan_failed", 0)
        (self.bin / "gitleaks").unlink()
        self.assert_stop("scan_failed", 0)

    def test_oversize_repository_or_prompt_stops(self):
        runner = ("-c", f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer; "
                        "cloud_writer.MAX_BUNDLE_BYTES = 100; raise SystemExit(cloud_writer.main())")
        self.assert_stop("too_large", 0, runner=runner)
        self.assert_stop("too_large", 0, prompt="x" * 100_000)

    def test_upload_directory_that_is_not_ours_is_left_alone(self):
        self.upload.mkdir(parents=True)
        (self.upload / "mine.txt").write_text("mine")
        self.assert_stop("snapshot_failed", 0)
        self.assertEqual((self.upload / "mine.txt").read_text(), "mine")
        shutil.rmtree(self.upload)
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        self.upload.symlink_to(elsewhere)
        self.assert_stop("snapshot_failed", 0)
        self.env["AF_CLOUD_UPLOAD_DIR"] = "relative"
        self.assert_stop("invalid_request", 0)

    def test_hooks_and_filters_do_not_run(self):
        marker = self.base / "ran"
        hooks = self.base / "hooks"
        hooks.mkdir()
        for name in ("post-checkout", "reference-transaction", "post-index-change"):
            (hooks / name).write_text(f"#!/bin/sh\necho > '{marker}'\n")
            (hooks / name).chmod(0o755)
        (self.home / ".gitconfig").write_text(
            f"[core]\n\thooksPath = {hooks}\n[filter \"x\"]\n\tsmudge = sh -c 'echo > {marker}'\n")
        (self.worktree / ".gitattributes").write_text("*.txt filter=x\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "attributes")
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertFalse(marker.exists())

    # --- submission --------------------------------------------------------------------------

    def test_consent_dialogs_are_not_answered_and_leave_no_job(self):
        for dialog in ("trust", "upload"):
            with self.subTest(dialog=dialog):
                self.mode(submit=dialog)
                calls = len(self.calls())
                result = self.run_cloud()
                self.assertEqual((result["status"], self.state()), ("setup_required", None))
                self.assertEqual(len(self.calls()), calls + 1)
        self.mode()
        self.assertEqual(self.run_cloud()["status"], "applied")

    def test_submissions_without_one_session_are_never_repeated(self):
        for how, status in (("quota", "quota_exhausted"), ("login", "login_expired"), ("silent", "submission_unknown"),
                            ("two_ids", "submission_unknown"), ("hang", "submission_unknown")):
            with self.subTest(how=how):
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.mode(submit=how)
                self.assert_stop(status, 1, state="submitting", again="submission_unknown",
                                 runner=self.out_of_time("started") if how == "hang" else (str(SCRIPT),))

    def test_a_task_that_mentions_limits_is_not_read_as_a_quota_stop(self):
        self.mode(submit="quota")
        self.assertEqual(self.run_cloud(prompt="handle the usage limit; also: you've hit your limit")["status"],
                         "submission_unknown")
        self.job.unlink()
        self.mode(submit="say", text="You've hit your rate limit")
        self.assertEqual(self.run_cloud(prompt="add a rate limit")["status"], "submission_unknown")

    def test_documented_limit_messages_while_submitting_stop_and_block_a_resend(self):
        for text in LIMIT_MESSAGES:
            with self.subTest(text=text):
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.mode(submit="say", text=text)
                self.assert_stop("quota_exhausted", 1, state="submitting", again="submission_unknown")

    def test_a_task_that_quotes_a_limit_message_is_not_read_as_a_quota_stop(self):
        for text in LIMIT_MESSAGES:
            with self.subTest(text=text):
                self.job.unlink(missing_ok=True)
                self.mode(submit="say", text=text)
                self.assertEqual(self.run_cloud(prompt=f"show a banner for: {text}")["status"], "submission_unknown")

    def test_killed_between_submission_and_record_never_submits_again(self):
        self.mode(submit="kill_parent")
        completed = subprocess.run(self.command(), input=b"do it", env=self.env, capture_output=True)
        self.assertEqual((completed.returncode, self.state()), (-signal.SIGKILL, "submitting"))
        self.mode()
        self.assertEqual(self.run_cloud()["status"], "submission_unknown")
        self.assertEqual(len(self.calls()), 1)

    def interrupted(self, ready):
        process = subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=self.env, text=True)
        process.stdin.write("do it")
        process.stdin.close()
        process.stdin = None
        self.addCleanup(process.kill)  # does nothing once the process has ended
        try:
            self.wait_for(ready, process)
        finally:  # SIGTERM also when the event never came: the writer then stops its client
            process.terminate()
            stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(self.parsed(process.returncode, stdout, stderr)["status"], "interrupted")

    def test_sigterm_during_submission_keeps_the_record(self):
        self.mode(submit="hang")
        self.interrupted(self.calls)
        self.assertEqual(self.state(), "submitting")
        self.mode()
        self.assertEqual(self.run_cloud()["status"], "submission_unknown")
        self.assertEqual(len(self.calls()), 1)

    def test_sigterm_while_waiting_then_resume_fetches_the_same_session(self):
        self.mode(fetch="running")
        self.interrupted(lambda: self.calls("poll"))
        session = json.loads(self.job.read_text())["session"]
        self.mode()
        result = self.run_cloud()
        self.assertEqual((result["status"], result["session"]), ("applied", session))
        self.assertEqual(len(self.calls()), 1)

    # --- waiting and fetching ----------------------------------------------------------------

    def test_timeout_keeps_the_session_for_a_later_run(self):
        self.mode(fetch="running")
        self.assert_stop("timeout", 1, runner=self.out_of_time())
        self.mode()
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertEqual(len(self.calls()), 1)

    def test_fetch_stops(self):
        for fetch, status, polls in (("not_found", "fetch_failed", 1), ("fail", "fetch_failed", 5),
                                     ("bad_id", "fetch_failed", 5), ("quota", "quota_exhausted", 1),
                                     ("login", "login_expired", 1), ("missing", "transcript_missing", 1)):
            with self.subTest(fetch=fetch):
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.mode(fetch=fetch)
                self.assert_stop(status, 1)
                self.assertEqual(len(self.calls("poll")), 2 * polls)

    def test_api_errors_in_the_transcript(self):
        for text, status in (("Claude usage limit reached", "quota_exhausted"),
                             ("Please run /login", "login_expired"), ("API Error: 500", "cloud_error")):
            with self.subTest(text=text):
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.mode(api_error=text)
                self.assertNotIn(text, self.assert_stop(status, 1)["message"])

    def test_documented_limit_messages_at_the_end_of_the_transcript(self):
        for text in LIMIT_MESSAGES:
            with self.subTest(text=text):
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.mode(api_error=text)
                self.assertNotIn(text, self.assert_stop("quota_exhausted", 1)["message"])

    def test_a_finished_session_that_talks_about_limits_is_applied(self):
        self.mode(last_words="The banner now says: " + "; ".join(LIMIT_MESSAGES))
        self.assertEqual(self.run_cloud()["status"], "applied")

    # --- export ------------------------------------------------------------------------------

    def test_export_that_is_absent_or_damaged(self):
        big = "python3 -c \"import random; random.seed(1); open('src/big.bin', 'wb').write(random.randbytes(40000))\""
        for settings, status in (({"tamper": "none"}, "no_export"), ({"sidechain": True}, "no_export"),
                                 ({"work": "true"}, "no_export"), ({"tamper": "drop"}, "integrity_failed"),
                                 ({"tamper": "swap"}, "integrity_failed"), ({"tamper": "alter"}, "integrity_failed"),
                                 ({"tamper": "surrogate"}, "integrity_failed"),
                                 ({"tamper": "base"}, "integrity_failed"), ({"tamper": "patch_hash"}, "integrity_failed"),
                                 ({"work": big.replace("40000", "200000")}, "too_large")):
            with self.subTest(settings=settings):
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.mode(**{"work": big, **settings})
                self.assert_stop(status, 1)

    def test_a_patch_over_the_size_limit_is_refused_without_being_unpacked(self):
        def digest(value): return hashlib.sha256(value).hexdigest()
        patch = b"x" * 5000
        data = base64.b64encode(gzip.compress(patch))
        rows = (f"AF-EXPORT-META n base {digest(patch)} {len(patch)} {digest(data)} {len(data)} 1\n"
                f"AF-EXPORT-CHUNK n 0 {digest(data)} {data.decode()}")
        lines = [("user", {}, {"content": [{"type": "tool_result", "content": rows}]})]
        sizes, real = [], zlib.decompressobj

        class Inflater:
            def __init__(self, **options): self.inner = real(**options)
            def __getattr__(self, name): return getattr(self.inner, name)
            def decompress(self, *args):
                sizes.append(len(output := self.inner.decompress(*args)))
                return output

        with mock.patch.object(cloud_writer.zlib, "decompressobj", Inflater):
            with mock.patch.object(cloud_writer, "MAX_PATCH_BYTES", len(patch)):
                self.assertEqual(cloud_writer.read_export(lines, "n", "base"), patch)
            for limit in (len(patch) - 1, 100):
                with self.subTest(limit=limit), mock.patch.object(cloud_writer, "MAX_PATCH_BYTES", limit):
                    with self.assertRaises(cloud_writer.Stop) as stop:
                        cloud_writer.read_export(lines, "n", "base")
                    self.assertEqual(stop.exception.status, "integrity_failed")
                    self.assertLessEqual(sizes[-1], limit + 1)

    # --- verification and apply --------------------------------------------------------------

    def around_git(self, *command, before="pass", after="pass"):
        """Return a runner that executes a statement before and after the git command with exactly these words
        ("apply" stands for the real apply, which has the patch as its only argument)."""
        return ("-c", f"import os, sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer\n"
                      "from pathlib import Path\n"
                      "real = cloud_writer.git\n"
                      "def git(*args, **kwargs):\n"
                      f"    hit = args[1:{len(command) + 1}] == {command!r} and (args[1] != 'apply' or len(args) == "
                      f"{len(command) + 2})\n"
                      "    root = Path(args[0])\n"
                      f"    if hit: {before}\n"
                      "    value = real(*args, **kwargs)\n"
                      f"    if hit: {after}\n"
                      "    return value\n"
                      "cloud_writer.git = git\n"
                      "raise SystemExit(cloud_writer.main())")

    def fresh_job(self):
        self.job.unlink(missing_ok=True)
        (self.fake / "calls.jsonl").unlink(missing_ok=True)
        git(self.worktree, "reset", "-q", "--hard")
        git(self.worktree, "clean", "-qfdx")

    def test_a_file_somebody_creates_just_before_the_apply_survives_the_rollback(self):
        self.mode(work="echo two >> src/a.txt; mkdir -p src/deep; echo x > src/deep/new.txt")
        new = self.worktree / "src/deep/new.txt"
        folder = "(root / 'src/deep').mkdir(); "
        for name, create in (("content", "(root / 'src/deep/new.txt').write_text('mine\\n')"),
                             ("mode", "(root / 'src/deep/new.txt').write_text('x\\n'); "
                                      "(root / 'src/deep/new.txt').chmod(0o755)"),
                             ("symlink", "(root / 'src/deep/new.txt').symlink_to('mine')")):
            with self.subTest(name=name):
                self.fresh_job()
                before = self.files()
                result = self.run_cloud(runner=self.around_git("apply", before=folder + create))
                self.assertTrue(os.path.lexists(new), f"the file of the user is gone: {result}")
                self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
                self.assertIn("so did the rollback: inspect", result["message"])
                if name == "symlink": self.assertEqual(os.readlink(new), "mine")
                else: self.assertEqual((new.read_text(), os.access(new, os.X_OK)),
                                       ("mine\n", False) if name == "content" else ("x\n", True))
                after = self.files()
                self.assertEqual({path: after[path] for path in before}, before)

    def test_a_rollback_removes_what_was_applied_and_keeps_what_was_replaced(self):
        self.mode(work="echo two >> src/a.txt; mkdir -p src/deep; echo x > src/deep/new.txt; echo x > src/more.txt")
        before = self.files()
        result = self.run_cloud(runner=self.around_git(
            "apply", after="(root / 'src/deep/new.txt').write_text('mine\\n'); raise RuntimeError"))
        self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
        after = self.files()
        self.assertEqual(after.pop("src/deep/new.txt", (0, "gone"))[1], b"mine\n")
        after.pop("src/deep")
        self.assertEqual(after, before)

    def assert_kept(self, result, before, path, expected):
        """The stop asks for an inspection, path is as somebody left it and every other path is as before."""
        after = self.files()
        self.assertEqual(after.pop(path, None), expected, result)
        self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
        self.assertIn("so did the rollback: inspect", result["message"])
        before = {name: value for name, value in before.items() if name != path}
        self.assertEqual(after, before)

    def test_a_tracked_file_somebody_changes_around_the_apply_survives_the_rollback(self):
        self.mode(work="echo two >> src/a.txt; rm src/old.txt; chmod +x src/tool.sh; echo x > src/new.txt")
        file, script = stat.S_IFREG | 0o644, stat.S_IFREG | 0o755
        (self.base / "link").symlink_to("mine")
        link = (self.base / "link").lstat().st_mode
        a, old = "(root / 'src/a.txt')", "(root / 'src/old.txt')"
        for name, when, change, path, mode, content in (
                ("edited", "before", f"{a}.write_text('mine\\n')", "src/a.txt", file, b"mine\n"),
                ("symlink", "before", f"{a}.unlink(); {a}.symlink_to('mine')", "src/a.txt", link, "mine"),
                ("mode, nothing applied", "before", f"{a}.chmod(0o755); raise RuntimeError", "src/a.txt", script,
                 b"one\n"),
                ("deleted by the patch, edited", "before", f"{old}.write_text('mine\\n')", "src/old.txt", file,
                 b"mine\n"),
                ("edited after", "after", f"{a}.write_text('mine\\n')", "src/a.txt", file, b"mine\n"),
                ("removed after", "after", f"{a}.unlink()", "src/a.txt", None, None),
                ("recreated after", "after", f"{old}.write_text('mine\\n')", "src/old.txt", file, b"mine\n")):
            with self.subTest(name=name):
                self.fresh_job()
                before = self.files()
                result = self.run_cloud(runner=self.around_git("apply", **{when: change}))
                self.assert_kept(result, before, path, (mode, content) if mode else None)

    def test_a_rollback_does_not_follow_a_folder_somebody_replaced(self):
        self.mode(work="echo two >> src/a.txt; echo two >> src/locked/keep.txt; rm src/old.txt")
        mine = self.base / "mine"
        mine.mkdir()
        before = self.files()
        for name, content in (("empty", None), ("patch content", "keep\ntwo\n")):
            with self.subTest(name=name):
                self.fresh_job()
                if content: (mine / "keep.txt").write_text(content)
                result = self.run_cloud(runner=self.around_git(
                    "apply", after="(root / 'src/locked').rename(root.parent / 'moved'); "
                                   f"(root / 'src/locked').symlink_to({str(mine)!r}); raise RuntimeError"))
                self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
                self.assertEqual({path.name: path.read_text() for path in mine.iterdir()},
                                 {"keep.txt": content} if content else {})
                after = self.files()
                for path in ("src/a.txt", "src/old.txt"): self.assertEqual(after.get(path), before[path])
                (self.worktree / "src/locked").unlink()
                shutil.rmtree(self.base / "moved")

    def test_a_rollback_restores_modified_files_with_converted_line_ends_modes_and_deletions(self):
        (self.worktree / ".gitattributes").write_text("*.txt text eol=crlf\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "attributes")
        for name in ("a.txt", "old.txt"): (self.worktree / "src" / name).unlink()
        self.fresh_job()
        self.mode(work="printf 'two\\r\\n' >> src/a.txt; rm src/old.txt; chmod +x src/tool.sh; rm src/locked/keep.txt")
        before = self.fingerprint()
        self.assertEqual(before[0]["src/a.txt"][1], b"one\r\n")
        seen = self.fake / "seen"
        result = self.run_cloud(runner=self.around_git(
            "apply", after=f"Path({str(seen)!r}).write_bytes((root / 'src/a.txt').read_bytes()); raise RuntimeError"))
        self.assertEqual((result["status"], self.state()), ("apply_failed", "submitted"), result)
        self.assertEqual(seen.read_bytes(), b"one\r\ntwo\r\n")
        self.assertEqual(self.fingerprint(), before)

    def test_a_rollback_does_not_overwrite_a_file_that_appears_meanwhile(self):
        root = self.base / "plain"
        root.mkdir()
        real = cloud_writer.read_file

        def read_file(path):
            found = real(path)
            if path.name == "a" and found is None: path.write_text("mine\n")
            return found

        old = (b"old\n", 0o644)
        with mock.patch.object(cloud_writer, "read_file", read_file):
            self.assertFalse(cloud_writer.restore(root, {"a": old, "b": old}, {}, {"a": None, "b": None}, False))
        self.assertEqual([(root / name).read_text() for name in "ab"], ["mine\n", "old\n"])

    def test_a_rollback_knows_an_added_file_with_converted_line_ends(self):
        (self.worktree / ".gitattributes").write_text("*.txt text eol=crlf\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "attributes")
        self.fresh_job()
        self.mode(work="echo x > src/new.txt; echo x > src/new.sh; chmod +x src/new.sh")
        before = self.fingerprint()
        seen = self.fake / "seen"
        result = self.run_cloud(runner=self.around_git(
            "apply", after=f"Path({str(seen)!r}).write_bytes((root / 'src/new.txt').read_bytes()); raise RuntimeError"))
        self.assertEqual((result["status"], self.state()), ("apply_failed", "submitted"), result)
        self.assertEqual(seen.read_bytes(), b"x\r\n")
        self.assertEqual(self.fingerprint(), before)

    def test_a_patch_that_fits_head_but_not_the_worktree_stops_before_the_apply(self):
        # A test double: record_before already stops every real state found so far that would fail this check.
        result = self.assert_stop("apply_failed", 1, runner=self.around_git(
            "apply", "--check", before="raise cloud_writer.GitError('apply', b'')"))
        self.assertIn("does not apply to the worktree; nothing was changed", result["message"])

    def test_files_that_cannot_be_prepared_have_their_own_message(self):
        (self.worktree / ".gitattributes").write_text("*.sm filter=broken\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "attributes")
        git(self.worktree, "config", "filter.broken.smudge", "false")
        git(self.worktree, "config", "filter.broken.required", "true")
        self.mode(work="echo x > src/new.sm")
        result = self.assert_stop("apply_failed", 1)
        self.assertIn("could not be prepared; nothing was changed", result["message"])
        self.assertNotIn("does not apply", result["message"])

    def test_a_path_that_is_changed_and_changed_back_is_never_written(self):
        def section(name, old, new):
            return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-{old}\n+{new}\n"

        def file(name, mode, line):
            old, new, sign, hunk = (("/dev/null", f"b/{name}", "+", "-0,0 +1") if mode == "new" else
                                    (f"a/{name}", "/dev/null", "-", "-1 +0,0"))
            return (f"diff --git a/{name} b/{name}\n{mode} file mode 100644\n--- {old}\n+++ {new}\n@@ {hunk} @@\n"
                    f"{sign}{line}\n")

        def flip(name, old, new):
            return f"diff --git a/{name} b/{name}\nold mode {old}\nnew mode {new}\n"

        def state(path):
            info = path.stat()
            return info.st_ino, info.st_mtime_ns, info.st_mode, path.read_text()

        edits = section("other.txt", "other", "evil") + section("other.txt", "evil", "other")
        for name, path, content, detour in (
                ("clean", "other.txt", "other\n", edits),
                ("edited", "other.txt", "other\nmine\n", edits),
                ("deleted then recreated", "other.txt", "other\n",
                 file("other.txt", "deleted", "other") + file("other.txt", "new", "other")),
                ("mode flipped twice", "other.txt", "other\n",
                 flip("other.txt", "100644", "100755") + flip("other.txt", "100755", "100644"))):
            with self.subTest(name=name):
                self.fresh_job()
                outside = self.worktree / path
                if name == "edited": outside.write_text(content)
                os.utime(outside, ns=(10**18, 10**18))
                self.mode(raw_patch=section("src/a.txt", "one", "two") + detour)
                before = state(outside)
                self.assertEqual(before[3], content)
                result = self.run_cloud()
                self.assertEqual(state(outside), before, result)
                self.assertEqual((result["status"], result.get("files")), ("applied", ["src/a.txt"]), result)
                self.assertEqual((self.worktree / "src/a.txt").read_text(), "two\n")
        with self.subTest(name="added then deleted"):  # git removes before it writes, so the file is left: a real change
            self.fresh_job()
            self.mode(raw_patch=section("src/a.txt", "one", "two") + file("extra.txt", "new", "evil")
                      + file("extra.txt", "deleted", "evil"))
            self.assertIn("outside --allow-files", self.assert_stop("scope_violation", 1)["message"])
            self.assertFalse(os.path.lexists(self.worktree / "extra.txt"))

    def test_the_checked_patch_shows_a_submodule_the_configuration_ignores(self):
        def link(commit): return "update-index", "--add", "--cacheinfo", f"160000,{commit * 40},sub"
        modules = '[submodule "sub"]\n\tpath = sub\n\turl = ./sub\n'
        for name, text in (("repository", modules), (".gitmodules", modules + "\tignore = all\n")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                (self.worktree / ".gitmodules").write_text(text)
                git(self.worktree, "add", ".gitmodules")
                git(self.worktree, *link("1"))
                git(self.worktree, "commit", "-qm", f"submodule {name}")
                if name == "repository": git(self.worktree, "config", "submodule.sub.ignore", "all")
                work, head = Path(temporary), git(self.worktree, "rev-parse", "HEAD")
                base = cloud_writer.snapshot_commit(self.worktree, f"{head}^{{tree}}")
                tree = cloud_writer.scratch_tree(self.worktree, {"head": head, "base": base}, work)
                cloud_writer.git(self.worktree, *link("2"), env={"GIT_INDEX_FILE": str(work / "index")})
                patch = cloud_writer.checked_patch(self.worktree, tree, work).decode()
                if name == "repository": git(self.worktree, "config", "--unset", "submodule.sub.ignore")
                self.assertIn(f"-Subproject commit {'1' * 40}\n+Subproject commit {'2' * 40}\n", patch)

    def test_repository_diff_settings_do_not_change_what_arrives(self):
        source = self.worktree / "src"
        (self.worktree / ".gitattributes").write_text("*.txt diff=odd\n*.forced diff\n")
        (source / "old.bin").write_bytes(bytes(range(256)) * 8)
        (source / "crlf.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
        (source / "same.txt").write_text("same\n" * 30)
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "more files")
        work = ("printf 'one\\nno newline' > src/a.txt; rm src/old.txt; chmod +x src/tool.sh; : > src/empty\n"
                "printf 'one\\r\\n2\\nthree\\r\\n' > src/crlf.txt; printf '\\000\\001\\377' >> src/old.bin\n"
                "printf 'a\\000b\\n\\377' > src/new.forced; printf '\\000\\n' > src/new.bin; chmod +x src/new.bin\n"
                "echo x > 'src/ä name.txt'; echo x > 'src/ two  spaces '; echo x > $'src/tab\\t\"quote\\\\.txt'\n"
                "{ for i in 1 2 3 4 5 6 7 8 9 10 11 12; do echo same; done; echo new; "
                "for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18; do echo same; done; } > src/same.txt")
        for number, settings in enumerate((
                {"diff.noprefix": "true"}, {"diff.mnemonicPrefix": "true"},
                {"diff.srcPrefix": "x/", "diff.dstPrefix": "y/"},
                {"diff.external": "false", "diff.odd.command": "false"},
                {"diff.odd.textconv": "echo converted; :", "diff.odd.binary": "true"},
                {"diff.context": "0", "diff.renames": "copies", "color.ui": "always", "color.diff": "always",
                 "diff.suppressBlankEmpty": "true", "core.abbrev": "4"})):
            with self.subTest(settings=settings):
                self.fresh_job()
                (self.fake / "polls").unlink(missing_ok=True)
                for name, value in settings.items(): git(self.worktree, "config", name, value)
                try:
                    self.mode(work=work)
                    result = self.run_cloud(prompt=f"do it {number}")
                finally:
                    for name in settings: git(self.worktree, "config", "--unset", name)
                self.assertEqual(result["status"], "applied", result)
                clone = self.fake / "cloud" / result["session"] / "src"
                def content(folder):
                    return {str(path.relative_to(folder)): (path.read_bytes(), os.access(path, os.X_OK))
                            for path in folder.rglob("*") if path.is_file()}
                self.assertEqual(content(source), content(clone))
                self.assertEqual(len(result["files"]), 12)

    def test_head_moved_between_the_check_and_the_apply(self):
        files = self.files()
        result = self.run_cloud(runner=self.around_git(
            "apply", "--check", after="real(root, '-c', 'user.name=p', '-c', 'user.email=p@localhost', "
                                      "'commit', '-q', '--allow-empty', '-m', 'person')"))
        self.assertEqual((result["status"], self.state()), ("head_moved", "submitted"), result)
        self.assertEqual((self.files(), git(self.worktree, "log", "-1", "--format=%s")), (files, "person"))

    PERSON_COMMITS = ("real(root, '-c', 'user.name=p', '-c', 'user.email=p@localhost', "
                      "'commit', '-q', '--allow-empty', '-m', 'person')")

    def after_applying(self, statement):
        """Return a runner that executes a statement right after the job was saved as `applying`."""
        return self.patched("save, real = cloud_writer.Job.save, cloud_writer.git\n"
                            "def saved(job, **changes):\n"
                            "    save(job, **changes)\n"
                            f"    root = {str(self.worktree)!r}\n"
                            f"    if changes['state'] == 'applying': {statement}\n"
                            "cloud_writer.Job.save = saved")

    def test_head_moved_around_the_apply_leaves_nothing_applied(self):
        self.mode(work="echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep; echo x > src/deep/new.txt")
        switch = "real(root, 'checkout', '-q', '-B', 'elsewhere')"
        for name, runner in (("after the save", self.after_applying(self.PERSON_COMMITS)),
                             ("branch after the save", self.after_applying(switch)),
                             ("during the apply", self.around_git("apply", after=self.PERSON_COMMITS)),
                             ("branch during the apply", self.around_git("apply", after=switch)),
                             ("before a failed apply", self.around_git("apply", before=self.PERSON_COMMITS + "; raise OSError"))):
            with self.subTest(name=name):
                self.fresh_job()
                head, before = git(self.worktree, "rev-parse", "HEAD"), self.files()
                result = self.run_cloud(runner=runner)
                self.assertEqual((result["status"], self.state()), ("head_moved", "submitted"), result)
                self.assertEqual(self.files(), before)
                git(self.worktree, "checkout", "-q", "-B", f"af/{FLOW}", head)
                self.assertEqual((self.run_cloud()["status"], len(self.calls())), ("applied", 1))

    def before_applied(self, statement):
        """Return a runner that executes a statement after the last check, right before `applied` is saved."""
        return self.patched("save, real = cloud_writer.Job.save, cloud_writer.git\n"
                            "def saved(job, **changes):\n"
                            f"    root = {str(self.worktree)!r}\n"
                            f"    if changes['state'] == 'applied': {statement}\n"
                            "    save(job, **changes)\n"
                            "cloud_writer.Job.save = saved")

    SWITCH = "real(root, 'checkout', '-q', '-B', 'elsewhere')"

    def test_head_moved_right_before_applied_is_saved_is_rolled_back(self):
        self.mode(work="echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep; echo x > src/deep/new.txt")
        for name, statement in (("commit", self.PERSON_COMMITS), ("branch", self.SWITCH)):
            with self.subTest(name=name):
                self.fresh_job()
                head, before = git(self.worktree, "rev-parse", "HEAD"), self.files()
                result = self.run_cloud(runner=self.before_applied(statement))
                self.assertEqual((result["status"], self.state()), ("head_moved", "submitted"), result)
                self.assertEqual(self.files(), before)
                git(self.worktree, "checkout", "-q", "-B", f"af/{FLOW}", head)
                self.assertEqual((self.run_cloud()["status"], len(self.calls())), ("applied", 1))

    def before_rollback(self, statement, *, limit=False):
        """Return a runner that executes a statement right before the checks of a rollback. With limit, git is killed
        while it writes a file of more than 100,000 bytes, so that the apply itself stops half way."""
        return self.patched("import resource\n"
                            "from pathlib import Path\n"
                            "check, real = cloud_writer.still_uncommitted, cloud_writer.git\n"
                            "def before(root, *args):\n"
                            f"    {statement}\n"
                            "    return check(root, *args)\n"
                            "def git(*args, **options):\n"
                            f"    if {limit} and args[1] == 'apply' and len(args) == 3:\n"
                            "        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
                            "        resource.setrlimit(resource.RLIMIT_FSIZE, (100_000, resource.RLIM_INFINITY))\n"
                            "    return real(*args, **options)\n"
                            "cloud_writer.still_uncommitted, cloud_writer.git = before, git")

    BIG = "python3 -c \"open('src/{}', 'w').write('one\\n' + 'y\\n' * 200_000)\"; "

    def moved_and_half_way(self, work, statement):
        """Yield the result of a rollback after HEAD moved and of one after git was killed in the middle of its work."""
        for name, more, runner in (
                ("HEAD moved", "", self.before_applied(f"import pathlib; root = pathlib.Path(root); "
                                                       f"{self.PERSON_COMMITS}; {statement}")),
                ("half way", self.BIG.format("z.txt"), self.before_rollback(statement, limit=True))):
            git(self.worktree, "checkout", "-q", "-f", "-B", f"af/{FLOW}", self.start)
            self.fresh_job()
            self.mode(work=more + work)
            yield name, self.run_cloud(runner=runner)

    def assert_nothing_rolled_back(self, name, result, expected):
        """The stop asks for an inspection and every file of the patch is still as the apply, or somebody, left it."""
        after = self.files()
        self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
        self.assertIn("so did the rollback: inspect", result["message"])
        self.assertEqual({path: after.get(path) for path in expected}, expected)
        self.assertNotIn("src/old.txt", after)
        if name == "half way": self.assertEqual(len(after["src/z.txt"][1]), 100_000)

    PLAIN, SCRIPT = stat.S_IFREG | 0o644, stat.S_IFREG | 0o755

    def test_the_rollback_leaves_everything_when_somebody_renamed_a_path_without_staging_it(self):
        self.start = git(self.worktree, "rev-parse", "HEAD")
        work = ("echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep; echo x > src/deep/new.txt; "
                "echo x > src/a\u00e9.txt")
        kept = {"src/a.txt": (self.PLAIN, b"one\ntwo\n"), "src/deep/new.txt": (self.PLAIN, b"x\n"),
                "src/a\u00e9.txt": (self.PLAIN, b"x\n")}
        for old, new in (("src/deep/new.txt", "src/deep/New.txt"), ("src/a.txt", "src/A.txt"),
                         ("src/deep", "src/Deep"), ("src", "Src"), ("src/a\u00e9.txt", "src/ae\u0301.txt")):
            # by a third name: a case-sensitive APFS ignores a rename to another Unicode form of the same name
            for name, result in self.moved_and_half_way(work, f"os.rename(root / {old!r}, root / 'src-'); "
                                                              f"os.rename(root / 'src-', root / {new!r})"):
                with self.subTest(name=name, old=old, new=new):
                    if old == "src":  # as the disk spells it; back again for the comparison and the next case
                        self.assertIn("Src", os.listdir(self.worktree))
                        os.rename(self.worktree / "Src", self.worktree / "src")
                        self.assert_nothing_rolled_back(name, result, kept)
                    else:
                        self.assert_nothing_rolled_back(name, result, {
                            new + path.removeprefix(old) if path == old or path.startswith(old + "/") else path: value
                            for path, value in kept.items()})

    def test_the_rollback_leaves_everything_when_somebody_changed_the_mode_of_an_applied_file(self):
        self.start = git(self.worktree, "rev-parse", "HEAD")
        work = "echo two >> src/a.txt; rm src/old.txt; echo x > src/new.txt; chmod +x src/tool.sh"
        kept = {"src/a.txt": (self.PLAIN, b"one\ntwo\n"), "src/new.txt": (self.PLAIN, b"x\n"),
                "src/tool.sh": (self.SCRIPT, b"echo\n")}
        for path, mode in (("src/a.txt", 0o600), ("src/new.txt", 0o600), ("src/tool.sh", 0o700), ("src/a.txt", 0o755)):
            for name, result in self.moved_and_half_way(work, f"(root / {path!r}).chmod({mode})"):
                with self.subTest(name=name, path=path, mode=oct(mode)):
                    self.assert_nothing_rolled_back(name, result, {**kept, path: (stat.S_IFREG | mode, kept[path][1])})

    def test_the_rollback_leaves_everything_when_a_folder_is_gone_or_cannot_be_read(self):
        self.start = git(self.worktree, "rev-parse", "HEAD")
        locked = self.worktree / "src/locked"
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
        work = "echo two >> src/a.txt; rm src/old.txt; echo two >> src/locked/keep.txt"
        kept = {"src/a.txt": (self.PLAIN, b"one\ntwo\n")}
        for statement in ("(root / 'src/locked').rename(root / 'elsewhere')", "(root / 'src/locked').chmod(0o300)"):
            if "chmod" in statement and os.geteuid() == 0: continue  # root reads every directory
            for name, result in self.moved_and_half_way(work, statement):
                with self.subTest(name=name, statement=statement):
                    if locked.exists(): locked.chmod(0o755)
                    self.assert_nothing_rolled_back(name, result, kept)
                    self.assertEqual(locked.exists(), "chmod" in statement)

    def test_a_spelling_from_before_the_apply_does_not_stop_the_rollback(self):
        work = ("echo two >> src/a.txt; rm src/old.txt; rm src/locked/keep.txt; mkdir -p src/deep; "
                "echo x > src/deep/new.txt; echo x > src/more/new.txt")
        (self.worktree / "src/more").mkdir()
        (self.worktree / "src/more/one.txt").write_text("one\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "more")
        self.start = git(self.worktree, "rev-parse", "HEAD")
        def spell():
            for old, new in (("a.txt", "A.txt"), ("locked", "Locked"), ("more", "More")):
                old, new = self.worktree / "src" / old, self.worktree / "src" / new
                if (self.worktree / "SRC").exists(): old.rename(new)
                elif old.is_dir(): shutil.copytree(old, new)  # this disk holds both side by side
                else: new.write_text("mine\n")
        def spelled(): return sorted((path.casefold(), value) for path, value in self.files().items())
        for name, runner in (("HEAD moved", self.before_applied(self.PERSON_COMMITS)),
                             ("half way", self.before_rollback("pass", limit=True))):
            with self.subTest(name=name):
                git(self.worktree, "checkout", "-q", "-f", "-B", f"af/{FLOW}", self.start)
                self.fresh_job()
                self.mode(work=work + ("; " + self.BIG.format("z.txt") if name == "half way" else ""))
                spell()
                before = spelled()
                result = self.run_cloud(runner=runner)
                self.assertEqual((result["status"], self.state()), (
                    "head_moved" if name == "HEAD moved" else "apply_failed", "submitted"), result)
                self.assertEqual(spelled(), before)
                self.assertIn("More", os.listdir(self.worktree / "src"))

    def test_an_apply_killed_half_way_is_rolled_back_with_the_file_git_had_only_begun(self):
        for name, big in (("new", "big.txt"), ("changed", "a.txt")):
            with self.subTest(name=name):
                self.fresh_job()
                self.mode(work="rm src/old.txt; mkdir -p src/deep; echo x > src/deep/new.txt; chmod +x src/tool.sh; "
                               "rm src/locked/keep.txt; " + self.BIG.format(big))
                before, seen = self.fingerprint(), self.fake / "seen"
                result = self.run_cloud(runner=self.before_rollback(
                    f"Path({str(seen)!r}).write_text(str((root / 'src/{big}').stat().st_size))", limit=True))
                self.assertEqual((result["status"], self.state()), ("apply_failed", "submitted"), result)
                self.assertEqual((seen.read_text(), self.fingerprint()), ("100000", before))

    def test_a_file_that_made_git_refuse_the_patch_is_not_taken_for_one_git_had_only_begun(self):
        self.mode(work="echo two >> src/a.txt; echo x > src/new.txt")
        for path in ("src/new.txt", "src/a.txt"):
            with self.subTest(path=path):
                self.fresh_job()
                before = self.files()
                result = self.run_cloud(runner=self.around_git("apply", before=f"(root / {path!r}).write_text('')"))
                self.assert_kept(result, before, path, (self.PLAIN, b""))

    def with_umask(self, umask, runner):
        return "-c", f"import os; os.umask({umask})\n{runner[1]}"

    def test_the_rollback_works_with_every_umask(self):
        self.start = git(self.worktree, "rev-parse", "HEAD")
        work = ("echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep; echo x > src/deep/new.sh; "
                "chmod +x src/deep/new.sh src/tool.sh; rm src/locked/keep.txt; ")
        for umask in (0o000, 0o002, 0o027, 0o077):
            for name, more, runner, status in (
                    ("HEAD moved", "", self.before_applied(self.PERSON_COMMITS), "head_moved"),
                    ("half way", self.BIG.format("z.txt"), self.before_rollback("pass", limit=True), "apply_failed")):
                with self.subTest(umask=oct(umask), name=name):
                    git(self.worktree, "checkout", "-q", "-f", "-B", f"af/{FLOW}", self.start)
                    self.fresh_job()
                    self.mode(work=work + more)
                    before = self.files()
                    result = self.run_cloud(runner=self.with_umask(umask, runner))
                    self.assertEqual((result["status"], self.state()), (status, "submitted"), result)
                    self.assertEqual(self.files(), before)

    def test_the_computed_mode_is_the_one_git_writes(self):
        self.mode(work="echo two >> src/a.txt; echo two >> src/run.sh; chmod +x src/tool.sh; chmod -x src/plain.sh; "
                       "echo x > src/new.txt; echo x > src/new.sh; chmod +x src/new.sh")
        for name in ("run.sh", "plain.sh"):
            (self.worktree / "src" / name).write_text("echo\n")
            (self.worktree / "src" / name).chmod(0o755)
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "scripts")
        seen = self.fake / "seen"
        runner = self.patched("import json\n"
                              "real = cloud_writer.written_files\n"
                              "def written_files(*args):\n"
                              "    written = real(*args)\n"
                              f"    with open({str(seen)!r}, 'w') as stream:\n"
                              "        json.dump({path: mode for path, (_, mode) in written.items()}, stream)\n"
                              "    return written\n"
                              "cloud_writer.written_files = written_files")
        for umask in (0o000, 0o002, 0o022, 0o027, 0o077):
            for file_mode, shared in (("true", "umask"), ("false", "umask"), ("true", "group"), ("true", "0640")):
                with self.subTest(umask=oct(umask), file_mode=file_mode, shared=shared):
                    self.fresh_job()
                    git(self.worktree, "config", "core.fileMode", file_mode)
                    git(self.worktree, "config", "core.sharedRepository", shared)
                    for name in ("a.txt", "run.sh"):  # what the file had before does not matter
                        path = self.worktree / "src" / name
                        path.chmod(path.stat().st_mode & 0o700)
                    self.assertEqual(self.run_cloud(runner=self.with_umask(umask, runner))["status"], "applied")
                    computed = json.loads(seen.read_text())
                    self.assertEqual(computed, {path: stat.S_IMODE((self.worktree / path).stat().st_mode)
                                                for path in computed})
                    self.assertEqual({mode for mode in computed.values()}, {0o666 & ~umask, 0o777 & ~umask})

    def test_a_record_of_applied_that_cannot_be_written_is_rolled_back(self):
        self.mode(work="echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep; echo x > src/deep/new.txt")
        before = self.files()
        result = self.run_cloud(runner=self.with_errors(
            write=f"if name == 'job.json' and b'\"applied\"' in data: {self.FULL}",
            applied="open(root + '/applied', 'w')"))
        self.assertEqual((result["status"], self.state(), self.live()), ("apply_failed", "submitted", True), result)
        self.assertIn("the job record could not be written", result["message"])
        self.assertEqual((self.files(), self.spare()), (before, []))

    def test_a_run_killed_while_it_rolls_back_an_applied_job_does_not_look_finished(self):
        runner = self.before_applied(f"{self.PERSON_COMMITS}; cloud_writer.restore = lambda *args: os._exit(9)")
        killed = subprocess.run(self.command(runner=runner), env=self.env, input=b"do it", capture_output=True,
                                timeout=120)
        self.assertEqual((killed.returncode, self.state()), (9, "applying"), killed.stderr)

    def test_the_rollback_leaves_what_somebody_wrote_staged_or_committed_right_before_applied(self):
        self.mode(work="echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep; echo x > src/deep/new.txt")
        stage = "real(root, 'add', '-A')"
        for name, statement, text in (
                ("written", f"{self.PERSON_COMMITS}; open(root + '/src/a.txt', 'w').write('mine')", "mine"),
                ("staged", f"{self.PERSON_COMMITS}; {stage}", "one\ntwo\n"),
                ("committed", f"{stage}; {self.PERSON_COMMITS}", "one\ntwo\n")):
            with self.subTest(name=name):
                self.fresh_job()
                head = git(self.worktree, "rev-parse", "HEAD")
                result = self.run_cloud(runner=self.before_applied(statement))
                self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
                self.assertIn("so did the rollback: inspect", result["message"])
                self.assertEqual((self.worktree / "src/a.txt").read_text(), text)
                if name != "written":
                    self.assertEqual((self.worktree / "src/deep/new.txt").read_text(), "x\n")
                    self.assertFalse((self.worktree / "src/old.txt").exists())
                if name == "committed": self.assertEqual(git(self.worktree, "status", "--porcelain"), "")
                self.assertEqual(git(self.worktree, "log", "-1", "--format=%s"), "person")
                git(self.worktree, "checkout", "-q", "-f", "-B", f"af/{FLOW}", head)

    def stage(self, name, text):
        """Put a file into the index alone, so that a disk that ignores case can hold another spelling of it."""
        (self.base / "staged").write_text(text)
        blob = git(self.worktree, "hash-object", "-w", str(self.base / "staged"))
        git(self.worktree, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")

    def test_the_rollback_leaves_a_file_somebody_staged_or_committed_in_another_spelling(self):
        head = git(self.worktree, "rev-parse", "HEAD")
        stage = "real(root, 'add', '-A')"
        for name, old, new, commit in (
                ("file committed", "src/deep/new.txt", "src/deep/New.txt", True),
                ("file staged", "src/deep/new.txt", "src/deep/New.txt", False),
                ("folder committed", "src/deep", "src/Deep", True),
                ("folder staged", "src/deep", "src/Deep", False),
                ("Unicode committed", "src/stra\u00dfe\u00e9.txt", "src/STRASSEE\u0301.txt", True)):
            with self.subTest(name=name):
                git(self.worktree, "checkout", "-q", "-f", "-B", f"af/{FLOW}", head)
                self.fresh_job()
                # The only file of the patch: another one, staged under its own name, would hide the mistake.
                self.mode(work="mkdir -p src/deep; echo x > " + (old if old.endswith(".txt") else f"{old}/new.txt"))
                rename = f"os.rename(root + {'/' + old!r}, root + {'/' + new!r}); {stage}"
                result = self.run_cloud(runner=self.before_applied(
                    f"{rename}; {self.PERSON_COMMITS}" if commit else f"{self.PERSON_COMMITS}; {rename}"))
                found = self.worktree / new / ("new.txt" if name.startswith("folder") else "")
                self.assertTrue(found.exists(), f"the file of the user is gone: {result}")
                self.assertEqual((found.read_text(), found.name in os.listdir(found.parent)), ("x\n", True))
                self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
                self.assertIn("so did the rollback: inspect", result["message"])
                if commit: self.assertEqual(git(self.worktree, "status", "--porcelain"), "")

    def test_a_spelling_staged_before_the_apply_counts_only_when_it_changed(self):
        head = git(self.worktree, "rev-parse", "HEAD")
        self.mode(work="echo x > src/new.txt")  # the only file, as above
        for name, statement, expected in (
                ("unchanged", self.SWITCH, ("head_moved", "submitted")),
                ("committed", self.PERSON_COMMITS, ("head_moved", "submitted")),
                ("changed", f"{self.PERSON_COMMITS}; real(root, 'add', '-A')", ("apply_failed", "applying"))):
            with self.subTest(name=name):
                git(self.worktree, "checkout", "-q", "-f", "-B", f"af/{FLOW}", head)
                self.fresh_job()
                self.stage("src/New.txt", "mine\n")
                self.stage("unrelated.txt", "mine\n")
                before = self.files()
                result = self.run_cloud(runner=self.before_applied(statement))
                self.assertEqual((result["status"], self.state()), expected, result)
                if name == "changed": self.assertEqual((self.worktree / "src/new.txt").read_text(), "x\n")
                else: self.assertEqual(self.files(), before)

    def test_a_spelling_that_was_in_head_before_the_apply_does_not_block_the_rollback(self):
        self.stage("src/A.txt", "mine\n")
        git(self.worktree, "commit", "-qm", "two spellings")
        committed, staged = cloud_writer.tree_entries(self.worktree, "HEAD"), cloud_writer.index_entries(self.worktree)
        def same(): return cloud_writer.still_uncommitted(self.worktree, committed, staged, {"src/a.txt": None})
        self.assertTrue(same())
        self.stage("src/A.txt", "other\n")
        self.assertFalse(same())
        git(self.worktree, "rm", "-qf", "--cached", "src/A.txt")
        self.assertTrue(same())
        self.stage("SRC/a.txt", "mine\n")
        self.assertFalse(same())

    # Statements for with_errors: ENOSPC for every write of a record, or for the writes of one file.
    FULL = "raise OSError(errno.ENOSPC, 'full')"

    def with_errors(self, *, write="pass", replace="pass", sync="pass", applied="pass"):
        """Return a runner that executes a statement before each write of a file called name, each rename of a file
        called name and each sync of a directory, and one right after `applied` is in place. saved is True from then."""
        return self.patched("import errno\n"
                            "write_private, sync_directory, replace = (\n"
                            "    cloud_writer.write_private, cloud_writer.sync_directory, os.replace)\n"
                            f"real, root, saved, count = cloud_writer.git, {str(self.worktree)!r}, False, 0\n"
                            "def write(path, data):\n"
                            "    name = path.name\n"
                            f"    {write}\n"
                            "    write_private(path, data)\n"
                            "def rename(source, target):\n"
                            "    global saved\n"
                            "    name = os.path.basename(source)\n"
                            f"    {replace}\n"
                            "    replace(source, target)\n"
                            "    if name == '.job.json.tmp' and b'\"applied\"' in open(target, 'rb').read():\n"
                            "        saved = True\n"
                            f"        {applied}\n"
                            "def sync(path):\n"
                            "    global count\n"
                            f"    {sync}\n"
                            "    sync_directory(path)\n"
                            "cloud_writer.write_private, cloud_writer.sync_directory, os.replace = write, sync, rename")

    def spare(self):
        return [path.name for path in self.job.parent.iterdir() if "spare" in path.name]

    def live(self):
        return cloud_writer.cloud_work_is_live(self.job.parent)

    def test_a_full_disk_after_applied_was_saved_does_not_leave_applied(self):
        for name, errors, expected in (
                # The rename back needs no space, the files are rolled back; only `submitted` cannot be written.
                ("no record can be written", {"write": f"if saved: {self.FULL}", "applied": self.PERSON_COMMITS},
                 ("internal_error", "applying")),
                ("the sync after the rename fails", {"sync": f"if saved and not count: count = 1; {self.FULL}"},
                 ("apply_failed", "submitted"))):
            with self.subTest(name=name):
                self.fresh_job()
                before = self.files()
                result = self.run_cloud(runner=self.with_errors(**errors))
                self.assertEqual((self.state(), self.live()), (expected[1], True), result)
                self.assertEqual((result["status"], self.files(), self.spare()), (expected[0], before, []), result)

    def test_without_a_spare_record_applied_is_never_saved(self):
        for name, write, expected in (
                ("the spare alone", f"if name == 'job.spare.json': {self.FULL}", ("apply_failed", "submitted")),
                ("every write from then on", f"if name == 'job.spare.json' or count: count = 1; {self.FULL}",
                 ("internal_error", "applying"))):
            with self.subTest(name=name):
                self.fresh_job()
                before = self.files()
                result = self.run_cloud(runner=self.with_errors(
                    write=f"global count\n    {write}", applied="open(root + '/applied', 'w')"))
                self.assertEqual((result["status"], self.state(), self.files()), (*expected, before), result)
        self.job.write_text(json.dumps({**self.record(), "state": "submitted"}))
        self.assertEqual((self.run_cloud()["status"], len(self.calls()), self.spare()), ("applied", 1, []))

    def test_a_record_that_cannot_be_set_back_keeps_the_files_and_names_what_to_inspect(self):
        for name, errors, state in (
                ("rename", {"replace": f"if name == 'job.spare.json': {self.FULL}"}, "applied"),
                ("sync after the rename", {"sync": f"if saved: {self.FULL}"}, "applying")):
            with self.subTest(name=name):
                self.fresh_job()
                head = git(self.worktree, "rev-parse", "HEAD")
                result = self.run_cloud(runner=self.with_errors(applied=self.PERSON_COMMITS, **errors))
                self.assertEqual((result["status"], self.state()), ("apply_failed", state), result)
                self.assertEqual((self.worktree / "src/a.txt").read_text(), "one\ntwo\n")
                for part in (str(self.worktree), str(self.job), "may still say applied"):
                    self.assertIn(part, result["message"])
                git(self.worktree, "checkout", "-q", "-f", "-B", f"af/{FLOW}", head)

    def test_a_spare_record_of_a_killed_run_is_never_read_and_does_not_block_the_next_run(self):
        killed = subprocess.run(self.command(runner=self.with_errors(applied="os._exit(9)")), env=self.env,
                                input=b"do it", capture_output=True, timeout=120)
        self.assertEqual((killed.returncode, self.state(), self.spare()), (9, "applied", ["job.spare.json"]))
        self.assertEqual((self.live(), self.run_cloud()["status"], self.handover()["status"]),
                         (False, "already_applied", "invalid_request"))
        git(self.worktree, "reset", "-q", "--hard")
        old = self.record()["nonce"]
        self.job.unlink()
        self.assertEqual((self.live(), self.handover()["status"]), (False, "invalid_request"))
        result = self.run_cloud(runner=self.with_errors(applied=self.PERSON_COMMITS + "; os._exit(9)", write=(
            f"if name == 'job.spare.json': {self.FULL}")))  # the old spare is no substitute for an own one
        self.assertEqual((result["status"], self.state(), len(self.calls())), ("apply_failed", "submitted", 2), result)
        self.job.with_name("job.spare.json").write_text(json.dumps({"state": "applying", "nonce": old}))
        result = self.run_cloud(runner=self.with_errors(applied=self.PERSON_COMMITS, write=f"if saved: {self.FULL}"))
        self.assertEqual((self.state(), self.record()["nonce"] != old, self.spare()), ("applying", True, []), result)
        self.assertIn("request", self.record())

    def test_no_spare_record_is_left_after_a_success_and_one_that_stays_is_no_failure(self):
        self.assertEqual((self.run_cloud()["status"], self.spare()), ("applied", []))
        self.fresh_job()
        result = self.run_cloud(runner=self.patched(
            "unlink = cloud_writer.Path.unlink\n"
            "def fail(path, **options):\n"
            "    if path.name == 'job.spare.json': raise PermissionError\n"
            "    unlink(path, **options)\n"
            "cloud_writer.Path.unlink = fail"))
        self.assertEqual((result["status"], self.state(), self.spare()), ("applied", "applied", ["job.spare.json"]))

    def test_head_moved_before_the_apply_does_not_touch_what_somebody_changed(self):
        result = self.run_cloud(runner=self.after_applying(
            f"{self.PERSON_COMMITS}; open(root + '/src/a.txt', 'w').write('mine')"))
        self.assertEqual((result["status"], self.state()), ("head_moved", "submitted"), result)
        self.assertEqual((self.worktree / "src/a.txt").read_text(), "mine")

    def test_head_moved_during_the_apply_with_a_failed_rollback_asks_for_an_inspection(self):
        result = self.run_cloud(runner=self.around_git(
            "apply", after=f"{self.PERSON_COMMITS}; (root / 'src/a.txt').write_text('mine')"))
        self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
        self.assertIn("so did the rollback: inspect", result["message"])
        self.assertEqual((self.worktree / "src/a.txt").read_text(), "mine")

    def test_a_check_of_head_that_breaks_around_the_apply_leaves_the_job_submitted(self):
        for call in (3, 4, 5):  # after the save, after the apply, after `applied`
            with self.subTest(call=call):
                self.fresh_job()
                before = self.files()
                result = self.run_cloud(runner=self.patched(
                    "real, state, calls = cloud_writer.check_head, cloud_writer.Job.save, []\n"
                    "def save(job, **changes):\n"
                    "    state(job, **changes)\n"
                    "    if changes['state'] == 'applying': calls.extend([1, 2])\n"
                    "def check(*args):\n"
                    "    if calls: calls.append(0)\n"
                    f"    if len(calls) == {call}: raise OSError\n"
                    "    real(*args)\n"
                    "cloud_writer.check_head, cloud_writer.Job.save = check, save"))
                self.assertEqual((result["status"], self.state(), self.files()), ("apply_failed", "submitted", before))
                self.assertEqual((self.run_cloud()["status"], len(self.calls())), ("applied", 1))

    def test_signals_during_the_apply_are_ignored(self):
        for number in cloud_writer.SIGNALS:
            for when in ("before", "after"):
                with self.subTest(signal=number.name, when=when):
                    self.fresh_job()
                    result = self.run_cloud(runner=self.around_git(
                        "apply", **{when: f"os.kill(os.getpid(), {int(number)})"}))
                    self.assertEqual((result["status"], self.state()), ("applied", "applied"), result)
                    self.assertEqual((self.worktree / "src/a.txt").read_text(), "one\ntwo\n")

    def each_job(self, cases, status, *allow, **options):
        for name, settings in cases.items():
            with self.subTest(name=name):
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.mode(**settings)
                self.assert_stop(status, 1, *allow, **options)

    def test_changes_outside_the_list_are_refused(self):
        self.each_job({
            "add": {"work": "echo x > new.txt; echo x >> src/a.txt"},
            "delete": {"work": "rm other.txt"},
            "rename out": {"work": "mv src/old.txt old.txt"},
            "rename in": {"work": "mv other.txt src/other.txt"},
            "chmod": {"work": "chmod +x other.txt"},
            "symlink": {"work": "ln -s /etc src/link"},
            "file to symlink": {"work": "rm src/a.txt; ln -s /etc src/a.txt"},
            "through a symlink": {"raw_patch": "diff --git a/src/l b/src/l\nnew file mode 120000\n--- /dev/null\n"
                                               "+++ b/src/l\n@@ -0,0 +1 @@\n+/tmp\n\\ No newline at end of file\n"
                                               + new_file_patch("src/l/x")},
            "submodule": {"raw_patch": "diff --git a/src/sub b/src/sub\nnew file mode 160000\n--- /dev/null\n+++ b/src/sub\n"
                                       "@@ -0,0 +1 @@\n+Subproject commit " + "1" * 40 + "\n"},
            "parent": {"raw_patch": new_file_patch("../evil")},
            "inner parent": {"raw_patch": new_file_patch("src/../../evil")},
            "git dir": {"raw_patch": new_file_patch(".git/hooks/x")},
            "nested git dir": {"raw_patch": new_file_patch("src/.GIT/x")},
            "absolute": {"raw_patch": new_file_patch("/evil")},
            "wrong case": {"raw_patch": new_file_patch("SRC/new.txt")},
        }, "scope_violation")

    def test_exact_file_entries_do_not_match_prefixes(self):
        self.each_job({"sibling": {"work": "echo x > src/a.txt.bak"}}, "scope_violation", "src/a.txt")

    def test_touched_paths_must_be_clean(self):
        def dirty(): (self.worktree / "src/a.txt").write_text("mine\n")
        def staged():
            dirty(); git(self.worktree, "add", "src/a.txt"); (self.worktree / "src/a.txt").write_text("one\n")
        def mode_only(): (self.worktree / "src/a.txt").chmod(0o755)
        def gone(): (self.worktree / "src/a.txt").unlink()
        def untracked(): (self.worktree / "src/new.txt").write_text("mine\n")
        def ignored(): (self.worktree / "src/new.log").write_text("mine\n")
        def file_parent(): (self.worktree / "src/deep").write_text("mine\n")
        def link_parent(): (self.worktree / "src/deep").symlink_to(self.base)
        def intent():
            untracked(); git(self.worktree, "add", "-N", "src/new.txt"); (self.worktree / "src/new.txt").unlink()
        add = lambda name: f"mkdir -p src/deep; echo x > {name}"
        for prepare, work in ((dirty, "echo x >> src/a.txt"), (staged, "echo x >> src/a.txt"),
                              (mode_only, "echo x >> src/a.txt"), (gone, "echo x >> src/a.txt"),
                              (untracked, add("src/new.txt")), (intent, add("src/new.txt")),
                              (ignored, add("src/new.log") + "; git add -f src/new.log"),
                              (file_parent, add("src/deep/x")), (link_parent, add("src/deep/x"))):
            with self.subTest(prepare=prepare.__name__):
                git(self.worktree, "reset", "-q", "--hard")
                git(self.worktree, "clean", "-qfdx")
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                prepare()
                self.mode(work=work)
                self.assert_stop("worktree_conflict", 1)

    def test_head_moved_while_waiting(self):
        self.mode(host_commit=str(self.worktree))
        files = self.files()
        self.assertEqual(self.run_cloud()["status"], "head_moved")
        self.assertEqual((self.files(), git(self.worktree, "log", "-1", "--format=%s")), (files, "person"))
        self.assertEqual(self.run_cloud()["status"], "pending_job")
        self.assertEqual(len(self.calls()), 1)

    def test_patch_that_does_not_apply(self):
        self.mode(raw_patch="diff --git a/src/a.txt b/src/a.txt\n--- a/src/a.txt\n+++ b/src/a.txt\n@@ -1 +1 @@\n-zero\n+two\n")
        self.assert_stop("apply_failed", 1)

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_apply_that_fails_half_way_is_rolled_back_and_can_be_resumed(self):
        locked = self.worktree / "src/locked"
        locked.chmod(0o555)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
        self.mode(work="echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep/er; echo x > src/deep/er/new.txt;"
                       "chmod +x src/tool.sh; echo x > src/locked/new.txt")
        self.assert_stop("apply_failed", 1)
        locked.chmod(0o755)
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertEqual(len(self.calls()), 1)

    def broken_after_apply(self, *names):
        """Return a runner in which each named function raises once the patch is really in the worktree."""
        return ("-c", f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer\n"
                      "from pathlib import Path\n"
                      f"applied = Path({str(self.fake / 'really-applied')!r})\n"
                      "def wrap(name, real):\n"
                      "    def call(*args, **kwargs):\n"
                      f"        if applied.exists() and name in {names!r}: raise RuntimeError({SECRET!r})\n"
                      "        value = real(*args, **kwargs)\n"
                      "        if name == 'git' and args[1] == 'apply' and len(args) == 3:\n"
                      "            applied.write_text((Path(args[0]) / 'src/a.txt').read_text())\n"
                      f"            if {names!r}[0] in ('git', 'apply'): raise RuntimeError({SECRET!r})\n"
                      "        return value\n"
                      "    return call\n"
                      "for name in ('git', 'matches', 'directory_mode'):\n"
                      "    setattr(cloud_writer, name, wrap(name, getattr(cloud_writer, name)))\n"
                      "raise SystemExit(cloud_writer.main())")

    def test_an_unexpected_exception_while_applying_is_rolled_back(self):
        applied = self.fake / "really-applied"
        for name in ("apply", "matches"):  # "apply": only this git call raises
            with self.subTest(raises=name):
                self.job.unlink(missing_ok=True)
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                applied.unlink(missing_ok=True)
                git(self.worktree, "reset", "-q", "--hard")
                git(self.worktree, "clean", "-qfdx")
                self.mode(work="echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep; echo x > src/deep/new.txt")
                before = self.fingerprint()
                for _ in range(2):
                    result = self.run_cloud(runner=self.broken_after_apply(name))
                    self.assertEqual(applied.read_text(), "one\ntwo\n")
                    self.assertEqual(self.fingerprint(), before)
                    self.assertEqual((result["status"], self.state()), ("apply_failed", "submitted"), result)
                    self.assertIn("rolled back", result["message"])
                    self.assertEqual(len(self.calls()), 1)
                    applied.unlink()
                self.assertEqual(self.run_cloud()["status"], "applied")
                self.assertEqual(len(self.calls()), 1)

    def test_an_unexpected_exception_in_the_rollback_asks_for_an_inspection(self):
        # Without git nobody can tell whether the applied files belong to somebody's commit by now: they stay.
        for names in (("matches", "directory_mode"), ("git",)):
            with self.subTest(raises=names):
                self.fresh_job()
                (self.fake / "really-applied").unlink(missing_ok=True)
                result = self.run_cloud(runner=self.broken_after_apply(*names))
                self.assertEqual((result["status"], self.state()), ("apply_failed", "applying"), result)
                self.assertIn("so did the rollback: inspect", result["message"])
                self.assertEqual((self.worktree / "src/a.txt").read_text(), "one\ntwo\n")
                self.assertEqual(self.run_cloud()["status"], "apply_failed")
                self.assertEqual(len(self.calls()), 1)

    def test_user_git_configuration_does_not_change_the_apply(self):
        (self.home / ".gitconfig").write_text("[apply]\n\twhitespace = fix\n[core]\n\tautocrlf = true\n")
        self.mode(work="printf 'trail  \\n' >> src/a.txt")
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertEqual((self.worktree / "src/a.txt").read_bytes(), b"one\ntrail  \n")

    # --- excluded paths ----------------------------------------------------------------------

    SHOTS = ("shots/", "docs/run.sh")

    def add_shots(self):
        """Commit files a test can exclude, and a folder a glob would confuse with another one."""
        for name, data in (("shots/a.png", b"\x89PNG\0a"), ("shots/deep/b.png", b"\x89PNG\0b"),
                           ("docs/run.sh", b"echo run\n"), ("docs/guide.txt", b"guide\n"), ("docs/\u00e9.txt", b"e\n"),
                           ("app/[id]/page.txt", b"bracket\n"), ("app/i/page.txt", b"letter\n")):
            path = self.worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (self.worktree / "docs/run.sh").chmod(0o755)
        (self.worktree / "link").symlink_to("shots")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "shots")

    def test_excluded_entries_are_checked_before_the_account(self):
        self.add_shots()
        for text, entries in (
                ("--exclude-files takes", ("", "/etc/x", "/", "..", "../x", "shots/../x", "./shots/", "shots//a.png",
                                           ".git/config", "shots/.GIT/x", "a\nb")),
                ("wildcards", ("*", "shots/*.png", "shots/a.pn?")),
                ("not in HEAD", ("nope.txt", "nope/", "shots", "shots/a.png/", "SHOTS/", "shots/A.png",
                                 "docs/e\u0301.txt", "link/a.png", "link/", "app/[i]/")),
                ("symlink", ("link",))):
            for entry in entries:
                with self.subTest(entry=entry):
                    result = self.assert_stop("invalid_request", 0, exclude=("docs/guide.txt", entry))
                    self.assertIn(text, result["message"])
        self.assertEqual(self.calls("auth"), [])

    def test_a_bracket_in_an_excluded_entry_is_literal(self):
        self.add_shots()
        result = self.run_cloud(exclude=("app/[id]/",))
        self.assertEqual(result["status"], "applied", result)
        uploaded = self.tree(self.fake / "cloud" / result["session"])
        self.assertEqual([name for name in uploaded if name.startswith("app/")], ["app/i/page.txt"])

    def test_an_allowed_path_may_not_overlap_an_excluded_one(self):
        self.add_shots()
        for allow, exclude in (("shots/", "shots/a.png"), ("shots/a.png", "shots/"), ("shots/", "shots/"),
                               ("docs/run.sh", "docs/run.sh"), ("shots", "shots/"), ("docs/run.sh/", "docs/run.sh"),
                               ("docs/run.sh/x", "docs/run.sh"), ("Shots/new.png", "shots/"), ("DOCS/", "docs/run.sh"),
                               ("docs/e\u0301.txt", "docs/\u00e9.txt"), ("docs/E\u0301.TXT", "docs/\u00e9.txt")):
            with self.subTest(allow=allow, exclude=exclude):
                result = self.assert_stop("invalid_request", 0, "src/", allow, exclude=(exclude,))
                self.assertIn("overlap", result["message"])
        self.assertEqual(self.calls("auth"), [])

    def test_overlap_compares_whole_components_as_macos_does(self):
        composed, decomposed = (unicodedata.normalize(form, "\u00e9") for form in ("NFC", "NFD"))
        for one, other, expected in (("a/", "a/b", True), ("a", "a/", True), ("a/b", "a/bc", False), ("a/", "ab", False),
                                     ("A/B", "a/b/c", True), (composed, decomposed.upper(), True), ("a/b", "b", False)):
            with self.subTest(one=one, other=other):
                self.assertEqual(cloud_writer.overlaps(one, other), expected)
                self.assertEqual(cloud_writer.overlaps(other, one), expected)

    def test_a_list_that_is_ambiguous_without_case_is_refused(self):
        self.add_shots()
        blob = git(self.worktree, "rev-parse", "HEAD:other.txt")
        for name, exclude in (("Shots/a.png", "shots/"), ("docs/RUN.sh", "docs/run.sh")):
            git(self.worktree, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
            git(self.worktree, "commit", "-qm", "two spellings")
            with self.subTest(name=name):
                result = self.assert_stop("invalid_request", 0, exclude=(exclude,))
                self.assertIn("ambiguous", result["message"])
        self.assertEqual(self.calls("auth"), [])

    def test_the_upload_is_head_without_the_excluded_paths_and_their_blobs(self):
        self.add_shots()
        result = self.run_cloud(exclude=self.SHOTS)
        self.assertEqual(result["status"], "applied", result)
        clone = self.fake / "cloud" / result["session"]
        head, uploaded = self.tree(self.worktree), self.tree(clone)
        left_out = {name: head.pop(name) for name in ("shots/a.png", "shots/deep/b.png", "docs/run.sh")}
        self.assertEqual(uploaded, head)
        objects = git(clone, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
        for entry in left_out.values(): self.assertNotIn(entry.split()[2], objects)
        self.assertEqual(git(clone, "rev-list", "--all", "--count"), "1")

    def test_a_snapshot_that_lacks_more_than_the_excluded_paths_is_not_sent(self):
        self.add_shots()
        for name, change in (("one more", "'--force-remove', 'other.txt'"),
                             ("one kept", "'--add', '--cacheinfo', '100644,' + cloud_writer.git_text("
                                          "args[0], 'rev-parse', %r) + ',shots/a.png'"
                                          % (git(self.worktree, "rev-parse", "HEAD") + ":shots/a.png"))):
            with self.subTest(name=name):
                result = self.assert_stop("snapshot_failed", 0, exclude=self.SHOTS, runner=self.around_git(
                    "update-index", after=f"real(args[0], 'update-index', {change})"))
                self.assertIn("HEAD without the excluded paths", result["message"])

    def test_a_result_is_applied_and_the_excluded_files_stay_untouched(self):
        self.add_shots()
        git(self.worktree, "config", "i18n.commitEncoding", "ISO-8859-1")  # must not change the recomputed base
        (self.worktree / "shots/a.png").write_bytes(b"local edit")
        (self.worktree / "shots/deep/b.png").chmod(0o755)
        paths = [self.worktree / name for name in ("shots/a.png", "shots/deep/b.png", "docs/run.sh")]
        for path in paths: os.utime(path, ns=(10**18, 10**18))
        before = self.files()
        self.mode(work="echo two >> src/a.txt; echo x > src/new.txt; rm src/old.txt")
        result = self.run_cloud(exclude=self.SHOTS)
        self.assertEqual((result["status"], result["files"]), ("applied", ["src/a.txt", "src/new.txt", "src/old.txt"]), result)
        after = self.files()
        for name in ("src/a.txt", "src/new.txt", "src/old.txt"):
            before.pop(name, None)
            after.pop(name, None)
        self.assertEqual(after, before)
        self.assertEqual([path.stat().st_mtime_ns for path in paths], [10**18] * 3)
        self.assertTrue(os.access(paths[2], os.X_OK))

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_a_failed_apply_with_excluded_paths_is_rolled_back_and_can_be_resumed(self):
        self.add_shots()
        (self.worktree / "docs/run.sh").write_text("echo local edit\n")
        (self.worktree / "docs/run.sh").chmod(0o755)
        (self.worktree / "notes.txt").write_text("untracked\n")
        locked = self.worktree / "src/locked"
        locked.chmod(0o555)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
        self.mode(work="echo two >> src/a.txt; rm src/old.txt; mkdir -p src/deep/er; echo x > src/deep/er/new.txt;"
                       "chmod +x src/tool.sh; echo x > src/locked/new.txt")
        seen = self.fake / "seen"
        runner = ("-c", f"import json, sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer\n"
                        "real = cloud_writer.restore\n"
                        "def restore(root, files, *rest):\n"
                        "    found = {path: (root / path).read_text() if (root / path).exists() else None for path in files}\n"
                        "    done = real(root, files, *rest)\n"
                        f"    with open({str(seen)!r}, 'a') as stream: print(json.dumps([found, done]), file=stream)\n"
                        "    return done\n"
                        "cloud_writer.restore = restore\n"
                        "raise SystemExit(cloud_writer.main())")
        # compares content and mode of every local file
        result = self.assert_stop("apply_failed", 1, exclude=self.SHOTS, runner=runner)
        self.assertIn("was rolled back", result["message"])
        rollbacks = [json.loads(line) for line in seen.read_text().splitlines()] if seen.exists() else []
        self.assertEqual(len(rollbacks), 2, "each of the two runs must change files and then roll back")
        for found, done in rollbacks:
            self.assertEqual((found["src/a.txt"], found["src/old.txt"], found["src/deep/er/new.txt"]),
                             ("one\ntwo\n", None, "x\n"))
            self.assertIsNone(found["src/locked/new.txt"])  # the read-only directory is what stopped git
            self.assertIs(done, True)
        locked.chmod(0o755)
        before = self.files()
        result = self.run_cloud(exclude=self.SHOTS)
        self.assertEqual((result["status"], len(self.calls())), ("applied", 1), result)
        after = self.files()
        self.assertEqual({path for path in {*before, *after} if before.get(path) != after.get(path)},
                         {"src/a.txt", "src/old.txt", "src/deep", "src/deep/er", "src/deep/er/new.txt", "src/tool.sh",
                          "src/locked/new.txt"})

    def add_submodule(self, path="sub"):
        """Commit a gitlink at path, with its repository on disk."""
        sub = self.worktree / path
        sub.mkdir(parents=True)
        git(sub, "init", "-q")
        (sub / "file.txt").write_text("inside\n")
        git(sub, "add", "-A")
        git(sub, "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", f"core.hooksPath={self.base / 'no-hooks'}",
            "commit", "-qm", "inside")
        with open(self.worktree / ".gitmodules", "a") as modules:
            modules.write(f'[submodule "{path}"]\n\tpath = {path}\n\turl = ./{path}\n')
        git(self.worktree, "add", ".gitmodules", path)
        git(self.worktree, "commit", "-qm", "submodule")

    def test_an_excluded_submodule_is_not_uploaded_and_stays_untouched(self):
        self.add_submodule()
        head, before, index = self.tree(self.worktree), self.files(), self.index()
        self.assertTrue(head["sub"].startswith("160000 commit "), head)
        result = self.run_cloud(exclude=("sub",))
        self.assertEqual((result["status"], result["files"]), ("applied", ["src/a.txt"]), result)
        self.assertEqual(self.tree(self.fake / "cloud" / result["session"]),
                         {path: entry for path, entry in head.items() if path != "sub"})
        self.assertEqual((self.tree(self.worktree), self.index()), (head, index))
        after = self.files()
        self.assertEqual(after.pop("src/a.txt")[1], b"one\ntwo\n")
        before.pop("src/a.txt")
        self.assertEqual(after, before)

    def test_a_submodule_in_another_form_gets_its_own_message(self):
        self.add_submodule()
        self.add_submodule("vendor/sub")
        for allow, entry, module in (("src/", "sub/", "sub"), ("src/", "sub/file.txt", "sub"), ("src/", "sub/deep/", "sub"),
                                     ("src/", "sub/deep/x", "sub"), ("vendor/sub/src/", "vendor/sub/tests/", "vendor/sub")):
            with self.subTest(entry=entry):
                message = self.assert_stop("invalid_request", 0, allow, exclude=(entry,))["message"]
                for text in (f"--exclude-files {entry} ", "a submodule is one entry in HEAD",
                             "its files are not part of this repo and are not uploaded",
                             f"name it as `{module}`, without a trailing /",
                             "--allow-files must then not contain the submodule or a path below it"):
                    self.assertIn(text, message)
        for entry in ("SUB/", "subway/", "sub.txt"):
            with self.subTest(entry=entry):
                self.assertIn(f"--exclude-files {entry} is not in HEAD; the spelling must be exact and a directory must "
                              "end in /", self.assert_stop("invalid_request", 0, exclude=(entry,))["message"])
        self.assertEqual(self.calls("auth"), [])

    def test_a_result_that_touches_an_excluded_path_is_refused_as_a_whole(self):
        self.add_shots()
        self.each_job({name: {"work": f"echo two >> src/a.txt; {work}"} for name, work in {
            "add the excluded file": "mkdir -p docs; printf 'echo run\\n' > docs/run.sh; chmod +x docs/run.sh",
            "other content": "mkdir -p docs; echo evil > docs/run.sh",
            "other mode": "mkdir -p docs; printf 'echo run\\n' > docs/run.sh",
            "add below the folder": "mkdir shots; echo x > shots/new.png",
            "folder becomes a file": "echo x > shots",
            "file becomes a folder": "mkdir -p docs/run.sh; echo x > docs/run.sh/x",
            "rename into": "mkdir shots; mv src/old.txt shots/old.txt",
            "symlink": "mkdir shots; ln -s /etc shots/a.png",
            "folder becomes a symlink": "ln -s src shots",
            "other case": "mkdir SHOTS; echo x > SHOTS/a.png",
            "other case of a file": "mkdir -p docs; echo x > docs/RUN.SH",
        }.items()}, "scope_violation", exclude=self.SHOTS)

    def test_a_patch_that_needs_an_excluded_file_is_refused_as_a_whole(self):
        self.add_shots()
        good = "diff --git a/src/a.txt b/src/a.txt\n--- a/src/a.txt\n+++ b/src/a.txt\n@@ -1 +1 @@\n-one\n+two\n"
        header = good + "diff --git a/docs/run.sh b/docs/run.sh\n"
        self.each_job({
            "delete": {"raw_patch": header + "deleted file mode 100755\n--- a/docs/run.sh\n+++ /dev/null\n"
                                             "@@ -1 +0,0 @@\n-echo run\n"},
            "mode": {"raw_patch": header + "old mode 100755\nnew mode 100644\n"},
            "change": {"raw_patch": header + "--- a/docs/run.sh\n+++ b/docs/run.sh\n@@ -1 +1 @@\n-echo run\n+evil\n"},
        }, "apply_failed", exclude=self.SHOTS)

    def test_check_scope_refuses_excluded_paths_whatever_the_allow_list_says(self):
        added, removed = ("000000", "100644", "0", "1"), ("100644", "000000", "1", "0")
        everything = ["shots/", "shots", "SHOTS/", "docs/", "docs/run.sh", "docs/RUN.sh", "docs/run.sh/", "src/"]
        for path, change in (("shots/a.png", added), ("shots/a.png", removed), ("shots/a.png", ("100755", "100644", "1", "1")),
                             ("shots/new", added), ("shots", added), ("SHOTS/a.png", added), ("docs/run.sh", removed),
                             ("docs/RUN.sh", added), ("docs/run.sh/x", added), ("shots/l", ("000000", "120000", "0", "1"))):
            with self.subTest(path=path, change=change):
                changes = {"src/a.txt": ("100644", "100644", "1", "2"), path: change}
                with self.assertRaises(cloud_writer.Stop) as stop:
                    cloud_writer.check_scope(changes, everything, list(self.SHOTS))
                self.assertEqual(stop.exception.status, "scope_violation")
                self.assertIn("--exclude-files", stop.exception.message)
        cloud_writer.check_scope({"docs/guide.txt": added}, everything, list(self.SHOTS))

    def test_only_an_excluded_file_escapes_the_scan(self):
        self.add_shots()
        (self.worktree / "shots/key.txt").write_text(f"{SECRET}\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "finding")
        self.assertIn("snapshot", self.assert_stop("secrets_found", 0, exclude=("docs/run.sh",))["message"])
        self.assertEqual(self.run_cloud(exclude=self.SHOTS)["status"], "applied")

    def test_a_finding_in_the_excluded_list_itself_stops(self):
        name = f"shots/{SECRET}.txt"
        self.add_shots()
        (self.worktree / name).write_text("x\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "finding in a name")
        before = self.fingerprint()
        # Not through run_cloud: the result repeats the list of the caller, so here it does contain the text.
        completed = subprocess.run(self.command(exclude=(name,)), input=b"do it", env=self.env, capture_output=True)
        result = json.loads(completed.stdout)
        self.assertEqual((result["status"], result["excluded"]), ("secrets_found", [name]))
        self.assertIn("in the prompt", result["message"])
        self.assertNotIn(SECRET, result["message"])
        self.assertEqual((self.fingerprint(), self.calls(), self.state()), (before, [], None))

    def test_the_size_limit_counts_the_reduced_copy(self):
        self.add_shots()
        (self.worktree / "shots/big.bin").write_bytes(hashlib.shake_256(b"big").digest(50_000))
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "big")
        def limit(size):
            return ("-c", f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer; "
                          f"cloud_writer.MAX_BUNDLE_BYTES = {size}; raise SystemExit(cloud_writer.main())")
        self.assert_stop("too_large", 0, runner=limit(20_000), exclude=("docs/run.sh",))
        self.assert_stop("too_large", 0, runner=limit(100), exclude=self.SHOTS)
        self.assertEqual(self.run_cloud(runner=limit(20_000), exclude=self.SHOTS)["status"], "applied")

    def test_the_prompt_names_the_commit_and_the_excluded_paths(self):
        self.add_shots()
        self.assertEqual(self.run_cloud(exclude=self.SHOTS)["status"], "applied")
        prompt = self.calls()[0]["argv"][3]
        rules = prompt[prompt.index("Rules for this cloud session"):prompt.index("Export step 1")]
        for text in (f"commit {git(self.worktree, 'rev-parse', 'HEAD')} of the project without these paths",
                     "\n- docs/run.sh\n- shots/\n", "Do not create or change", "only the tests the task names",
                     "as a missing file", "change, skip or weaken"):
            self.assertIn(text, rules)

    def test_the_prompt_without_a_list_is_unchanged(self):
        self.assertEqual(self.run_cloud()["status"], "applied")
        record = self.record()
        prompt = self.calls()[0]["argv"][3].replace(record["nonce"], "NONCE").replace(record["base"], "BASE")
        self.assertEqual(hashlib.sha256(prompt.encode()).hexdigest(),
                         "17f7045c7fd97c1e09560c0d742fd5726c96750d15d72e46811791ad38d1dfe8")

    def test_the_record_and_the_result_name_head_and_the_excluded_paths(self):
        self.add_shots()
        head = git(self.worktree, "rev-parse", "HEAD")
        expected = (head, sorted(self.SHOTS))
        def shown(value): return value["head"], value["excluded"]
        self.mode(auth={"loggedIn": False})
        self.assertEqual(shown(self.run_cloud(exclude=self.SHOTS)), expected)
        self.mode()
        self.assertEqual(shown(self.run_cloud(exclude=("nope",))), (head, ["nope"]))
        self.assertEqual(shown(self.run_cloud(exclude=("../x",))), (None, ["../x"]))
        with mock.patch.object(self, "worktree", self.worktree / "src"):
            below = self.run_cloud(exclude=self.SHOTS)
        self.assertIn("must be the worktree root", below["message"])
        self.assertEqual((below["status"], shown(below)), ("invalid_request", (None, sorted(self.SHOTS))))
        applied = self.run_cloud(exclude=self.SHOTS)
        self.assertEqual((applied["status"], shown(applied), shown(self.record())), ("applied", expected, expected))
        self.mode(auth={"loggedIn": False})  # the finished job is not the job of another request
        self.assertEqual(shown(self.run_cloud()), (head, []))
        self.mode(work="echo x > src/new.txt")
        self.assertEqual(shown(self.run_cloud()), (head, []))
        self.assertEqual(shown(self.record()), (head, []))

    def test_a_job_with_excluded_paths_is_resumed_with_the_recorded_list(self):
        self.add_shots()
        self.mode(fetch="running")
        first = self.assert_stop("timeout", 1, runner=self.out_of_time(), exclude=self.SHOTS)
        self.mode()
        before = self.fingerprint()
        for other in ((), ("shots/",), (*self.SHOTS, "docs/guide.txt")):
            with self.subTest(other=other):
                result = self.run_cloud(exclude=other)
                self.assertEqual((result["status"], result["excluded"]), ("pending_job", sorted(self.SHOTS)), result)
                self.assertEqual((self.fingerprint(), len(self.calls())), (before, 1))
        result = self.run_cloud(exclude=reversed(self.SHOTS))
        self.assertEqual((result["status"], result["session"]), ("applied", first["session"]), result)
        self.assertEqual((result["excluded"], len(self.calls())), (sorted(self.SHOTS), 1))

    def test_a_changed_excluded_list_in_the_record_never_applies(self):
        self.add_shots()
        self.mode(fetch="running")
        self.run_cloud(runner=self.out_of_time(), exclude=self.SHOTS)
        self.mode()
        before, original = self.fingerprint(), self.job.read_text()
        for status, lists in (("integrity_failed", ([], ["shots/"], ["docs/run.sh", "shots"], [*self.SHOTS, "docs/guide.txt"],
                                                    ["\ud800"])),
                              ("submission_unknown", ("shots/", None, {"shots/": 1}, ["shots/", 1]))):
            for changed in lists:
                with self.subTest(changed=changed):
                    self.job.write_text(original)
                    self.record(excluded=changed)
                    result = self.run_cloud(exclude=self.SHOTS)
                    self.assertEqual(result["status"], status)
                    self.assertEqual((self.fingerprint(), len(self.calls())), (before, 1))
                    if status == "submission_unknown":  # unreadable record: the result shows the request instead
                        self.assertEqual((result["head"], result["excluded"]),
                                         (json.loads(original)["head"], sorted(self.SHOTS)))
        self.job.write_text(original)
        self.assertEqual(self.run_cloud(exclude=self.SHOTS)["status"], "applied")

    def test_a_record_of_the_version_without_excluded_paths_is_resumed(self):
        self.mode(fetch="running")
        self.run_cloud(runner=self.out_of_time())
        record = self.record()
        record.pop("excluded")
        self.assertEqual(record["request"], hashlib.sha256(json.dumps(
            ["do it", ["src/"], "opus", record["head"]]).encode()).hexdigest())
        self.job.write_text(json.dumps(record))
        self.mode()
        result = self.run_cloud()
        self.assertEqual((result["status"], result["excluded"], len(self.calls())), ("applied", [], 1), result)

    # --- setup -------------------------------------------------------------------------------

    def run_setup(self, *runner):
        """Run setup on a terminal; return its result and everything the terminal showed."""
        master, slave = pty.openpty()
        self.terminal = os.ttyname(slave)
        process = subprocess.Popen([sys.executable, *(runner or (str(SCRIPT),)), "setup"], env=self.env, stdin=slave,
                                   stdout=slave, stderr=slave)
        os.close(slave)
        output = b""
        while True:
            try: data = os.read(master, 65536)
            except OSError: break
            if not data: break
            output += data
        os.close(master)
        return self.parsed(process.wait(), output.decode()), output.decode()

    def test_setup_needs_a_terminal_and_uploads_one_harmless_file(self):
        command = [sys.executable, str(SCRIPT), "setup"]
        refused = subprocess.run(command, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(self.parsed(refused.returncode, refused.stdout)["status"], "setup_required")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.run_setup()[0]["status"], "setup_done")
        call, = self.calls()
        self.assertEqual((call["argv"], call["cwd"], call["tty"]),
                         (["--cloud", "Reply with OK and stop."], str(self.upload), True))
        self.assertEqual(call["ttys"], [self.terminal] * 3)  # no relay through another terminal
        self.assertEqual(len(call["listing"]), 2)
        self.assertEqual(list(self.upload.iterdir()), [])
        self.assertEqual(self.calls("auth"), [])

    TRUST, UPLOAD = "hasTrustDialogAccepted", "hasAgreedToCloudUpload"

    def test_setup_tells_every_outcome_apart(self):
        yes = {self.TRUST: True, self.UPLOAD: True}
        no_trust, no_upload = {self.TRUST: False}, {self.TRUST: True, self.UPLOAD: False}
        logged_out, unknown = {"auth": {"loggedIn": False}}, {"auth_text": "someone@example.invalid"}
        login = "claude auth login"
        cases = {
            "logged out": ({"exit": 1, "consent": {}, **logged_out}, [f'CLAUDE_CONFIG_DIR="$HOME/.claude-cloud" {login}']),
            "trust": ({"exit": 1, "consent": no_trust}, ["trust this folder", "Login is not the problem"]),
            "trust, login unknown": ({"exit": 1, "consent": no_trust, **unknown}, ["trust this folder"]),
            "upload": ({"exit": 1, "consent": no_upload}, ["no consent to the upload is recorded", "Error line"]),
            "client": ({"exit": 1, "consent": yes, "text": "Error: Not uploading"}, [str(self.upload), "does not help"]),
            "unknown": ({"exit": 1, "config_text": "{someone@example.invalid"}, ["does not know why"]),
            "unknown, exit 0": ({"exit": 0, "config_text": "{someone@example.invalid"}, ["could not confirm the consent"]),
        }
        messages = {}
        for name, (mode, parts) in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.home / ".claude-cloud", ignore_errors=True)
                self.mode(**mode)
                result, _ = self.run_setup()
                self.assertEqual(result["status"], "setup_required", result)
                for part in parts: self.assertIn(part, result["message"])
                self.assertEqual(login in result["message"], name == "logged out")
                self.assertEqual("ogin is not the problem" in result["message"], name == "trust")
                messages[name] = result["message"]
                status = self.calls("auth")[-1]
                self.assertEqual((status["argv"], status["tty"]), (["auth", "status", "--json"], False))
        self.assertEqual(len(set(messages.values())), len(cases))

        same = {  # further ways into the outcomes above
            "trust": [{"exit": 0, "consent": no_trust}, {"exit": 0, "consent": {}},
                      {"exit": 0, "config_text": "{}"}, {"exit": 1, "consent": {self.UPLOAD: True}}],
            "upload": [{"exit": 0, "consent": no_upload}, {"exit": 7, "consent": {self.TRUST: True}},
                       {"exit": 1, "consent": no_upload, **unknown}],
            "logged out": [{"exit": 1, "consent": yes, **logged_out}, {"exit": 0, "config_text": "[", **logged_out},
                           {"exit": 0, "consent": no_trust, **logged_out}],
            "client": [{"exit": 7, "consent": yes}],
            "unknown": [{"exit": 1, "record": False}, {"exit": 1, "consent": yes, **unknown},
                        {"exit": 1, "consent": yes, "auth": {"loggedIn": "no"}},
                        {"exit": 1, "consent": yes, "auth_text": "[]"}],
            "unknown, exit 0": [{"exit": 0, "record": False}, {"exit": 0, "consent": {**yes, self.UPLOAD: 1}},
                                {"exit": 0, "consent": {**yes, self.TRUST: "true"}},
                                *({"exit": 0, "config_text": text} for text in (
                                    "", "[]", "null", '{"projects": []}', '{"projects": null}',
                                    json.dumps({"projects": {str(self.upload): "x"}})))],
        }
        for name, modes in same.items():
            for mode in modes:
                with self.subTest(name, mode=mode):
                    shutil.rmtree(self.home / ".claude-cloud", ignore_errors=True)
                    self.mode(**mode)
                    result, _ = self.run_setup()
                    self.assertEqual((result["status"], result["message"]), ("setup_required", messages[name]))

    def test_setup_does_not_wait_long_for_the_login_state_and_never_writes_the_config_file(self):
        self.mode(exit=1, consent={self.TRUST: True, self.UPLOAD: True}, auth_hang=True)
        runner = ("-c", f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer; "
                        "cloud_writer.STATUS_SECONDS = 1; raise SystemExit(cloud_writer.main())")
        started = time.monotonic()
        result, _ = self.run_setup(*runner)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(result["status"], "setup_required")
        self.assertIn("does not know why", result["message"])
        config = self.home / ".claude-cloud/.claude.json"
        config.chmod(0o400)
        before = config.read_bytes(), config.stat().st_mtime_ns
        self.mode(exit=0, record=False)
        self.assertEqual(self.run_setup()[0]["status"], "setup_done")
        self.assertEqual((config.read_bytes(), config.stat().st_mtime_ns), before)

    def test_setup_without_the_client_on_path_stops(self):
        (self.bin / "claude").unlink()
        result, _ = self.run_setup()
        self.assertEqual((result["status"], result["message"]),
                         ("setup_required", "the claude executable is not on PATH"))

    # --- place of the upload directory -------------------------------------------------------

    def everything(self):
        """Return every path of the fixture, except the cache files macOS /usr/bin/git may make in TMPDIR."""
        return {str(path) for path in self.base.rglob("*") if not path.name.startswith("xcrun_db")}

    def test_everything_covers_the_job_records_and_ignores_only_the_xcrun_cache(self):
        before = self.everything()
        self.job.parent.mkdir(parents=True)
        for name in ("xcrun_db-AbC", "my_xcrun_db"): (self.tmp / name).touch()
        records = self.job.parents[2]
        self.assertEqual(self.everything() - before, {str(path) for path in (
            records, records / "cloud", self.job.parent, self.tmp / "my_xcrun_db")})

    def assert_place_refused(self, *parts, absent=()):
        """Setup and run both stop before any claude process and create nothing."""
        for name, start in (("setup", lambda: self.run_setup()[0]), ("run", self.run_cloud)):
            with self.subTest(command=name):
                before = self.everything()
                result = start()
                self.assertEqual(result["status"], "invalid_request", result)
                self.assertFalse((self.fake / "calls.jsonl").exists())
                self.assertEqual(self.everything(), before)
                self.assertIsNone(self.state())
                for part in parts: self.assertIn(part, result["message"])
                for part in absent: self.assertNotIn(part, result["message"])
        return result

    def assert_place_used(self, path):
        """Setup and run both start the client in path."""
        self.assertEqual(self.run_setup()[0]["status"], "setup_done")
        self.assertEqual(self.calls()[-1]["cwd"], str(path))
        self.assertEqual(self.run_cloud(prompt=str(path))["status"], "applied")
        self.assertEqual(self.calls()[-1]["cwd"], str(path))
        git(self.worktree, "checkout", "-q", "--", ".")

    def test_default_upload_directory_is_private_and_outside_config_directories_and_repositories(self):
        for name, start in (("setup", lambda: self.run_setup()[0]), ("run", self.run_cloud)):
            with self.subTest(command=name):
                self.assertIn(start()["status"], ("setup_done", "applied"))
                self.assertEqual(self.calls()[-1]["cwd"], str(self.upload))
                for path in (self.upload, self.upload.parent):
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
                self.assertEqual(sorted(path.name for path in self.upload.parent.iterdir()), ["repo", "repo.lock"])
                self.assertFalse((self.home / ".claude-cloud/af-upload").exists())
                shutil.rmtree(self.home / ".local")
        for folder in (".claude", ".claude-cloud"):
            self.assertNotIn(self.home / folder, self.upload.parents)
        self.assertFalse(any((parent / ".git").exists() for parent in self.upload.parents))

    def test_the_old_upload_directory_is_left_alone(self):
        old = self.home / ".claude-cloud/af-upload/repo"
        old.mkdir(parents=True, mode=0o755)
        (old / "mine.txt").write_text("mine")
        def look():
            return {str(path): (path.stat().st_mode, path.stat().st_mtime_ns, path.is_file() and path.read_bytes())
                    for path in (old.parent, *old.parent.rglob("*"))}
        before = look()
        self.assertEqual(len(before), 3)
        self.assertEqual(self.run_setup()[0]["status"], "setup_done")
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertEqual(look(), before)

    def test_a_lock_file_that_is_a_symlink_is_refused(self):
        (self.home / ".claude").mkdir()
        (self.base / "file").touch()
        chosen = self.base / "chosen/up"
        for upload in (self.upload, chosen):
            upload.parent.mkdir(parents=True)
            if upload == chosen: self.env["AF_CLOUD_UPLOAD_DIR"] = str(chosen)
            lock = upload.with_name(f"{upload.name}.lock")
            for target in (self.home / ".claude/new", self.base / "file", self.base / "nowhere/new", lock):
                with self.subTest(upload=str(upload), target=str(target)):
                    lock.symlink_to(target)
                    self.assert_place_refused(str(lock), "remove the symlink or choose another path")
                    lock.unlink()

    def test_a_lock_file_that_becomes_a_symlink_after_the_check_is_not_followed(self):
        (self.home / ".claude").mkdir()
        target, lock = self.home / ".claude/new", self.upload.parent / "repo.lock"
        runner = ("-c", f"""if True:
            import os, sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer
            real = cloud_writer.lock
            def lock(path, *rest):
                if path.name == "repo.lock": os.symlink({str(target)!r}, path)
                return real(path, *rest)
            cloud_writer.lock = lock
            raise SystemExit(cloud_writer.main())""")
        for name, start in (("setup", lambda: self.run_setup(*runner)[0]),
                            ("run", lambda: self.run_cloud(runner=runner))):
            with self.subTest(command=name):
                result = start()
                lock.unlink()
                self.assertEqual(result["status"], "invalid_request", result)
                self.assertIn(str(lock), result["message"])
                self.assertIn("remove the symlink or choose another path", result["message"])
                self.assertFalse(target.exists())
                self.assertEqual((self.calls(), self.state()), ([], None))

    def test_a_config_directory_that_is_a_symlink_loop_is_refused(self):
        (self.base / "one").symlink_to(self.base / "two")
        (self.base / "two").symlink_to(self.base / "one")
        for name in (".claude", ".claude-cloud"):
            folder = self.home / name
            for target in (folder, self.base / "one", self.base / "one/below"):
                folder.symlink_to(target)
                for path in (None, self.base / "fine/up", folder / "up"):
                    with self.subTest(folder=name, target=str(target), path=str(path)):
                        self.env.pop("AF_CLOUD_UPLOAD_DIR", None)
                        if path: self.env["AF_CLOUD_UPLOAD_DIR"] = str(path)
                        self.assert_place_refused(str(folder), "symlink cannot be followed and must be repaired",
                                                  absent=["AF_CLOUD_UPLOAD_DIR"])
                folder.unlink()

    def test_a_dangling_config_directory_is_allowed(self):
        (self.home / ".claude").symlink_to(self.base / "nowhere")
        self.assert_place_used(self.upload)
        shutil.rmtree(self.home / ".claude-cloud")
        (self.home / ".claude-cloud").symlink_to(self.base / "nowhere-either")
        self.mode(record=False)
        self.run_cloud(prompt="again")  # the fake client cannot write its transcript there, but it was started
        self.assertEqual((len(self.calls()), self.state()), (3, "submitted"))

    def test_upload_directory_that_touches_a_config_directory_is_refused(self):
        for name in (".claude", ".claude-cloud"):
            folder = self.home / name
            for exists in (False, True):
                if exists: folder.mkdir(exist_ok=True)
                for path in (folder, folder / "a/up", self.home, Path("/"), self.home / name.upper() / "up",
                             f"/{folder}/up", f"{self.home}/missing/../{name}/up"):
                    with self.subTest(path=str(path), exists=exists):
                        self.env["AF_CLOUD_UPLOAD_DIR"] = str(path)
                        self.assert_place_refused(str(Path(path)), "Claude Code refuses to upload from its own "
                                                  "configuration directory", "unset AF_CLOUD_UPLOAD_DIR")

    def test_symlinks_around_a_config_directory_are_followed(self):
        real = self.base / "dotfiles"
        real.mkdir()
        cloud = self.home / ".claude-cloud"
        (self.base / "through").symlink_to(cloud)  # what it names does not exist yet
        (self.base / "final").symlink_to(cloud / "new")
        for path in ("through/a/up", "final"):
            with self.subTest(path=path):
                self.env["AF_CLOUD_UPLOAD_DIR"] = str(self.base / path)
                resolved = cloud / ("a/up" if path != "final" else "new")
                self.assert_place_refused(str(self.base / path), str(resolved), str(cloud))
        for target in (real, self.base / "not-there-yet"):
            cloud.symlink_to(target)
            for path in (target, target / "up", self.home, cloud):
                with self.subTest(target=target.name, path=str(path)):
                    self.env["AF_CLOUD_UPLOAD_DIR"] = str(path)
                    folder = self.home / ".claude" if path == self.home else cloud  # HOME holds both
                    self.assert_place_refused(str(path), f"conflicts with {folder}:")
            cloud.unlink()
        cloud.mkdir()
        (cloud / "out").symlink_to(real)  # the lock file would be made beside this entry
        self.env["AF_CLOUD_UPLOAD_DIR"] = str(cloud / "out")
        self.assert_place_refused(str(cloud))

    def test_another_unicode_form_of_a_config_directory_is_refused(self):
        home = self.base / unicodedata.normalize("NFC", "hömé")
        home.mkdir()
        self.env.update(HOME=str(home), AF_CLOUD_UPLOAD_DIR=unicodedata.normalize("NFD", str(home / ".claude/up")))
        self.assert_place_refused()

    def test_upload_directory_in_another_repository_is_refused(self):
        project, bare = self.base / "project", self.base / "bare.git"
        git(self.base, "init", "-q", "--bare", str(bare))
        (self.base / "link").symlink_to(project / "src")
        (project / "out").symlink_to(self.base / "no-hooks")
        for path, folder in ((project / "up", project), (project / "a/b/up", project), (self.worktree / "up", self.worktree),
                             (project / ".git/up", project), (bare / "up", bare), (bare / "refs/a/up", bare),
                             (self.base / "link/up", project), (project / "out", project)):
            with self.subTest(path=str(path)):
                self.env["AF_CLOUD_UPLOAD_DIR"] = str(path)
                self.assert_place_refused(str(path), str(folder), "could mix the two", "unset AF_CLOUD_UPLOAD_DIR")

    def test_what_counts_as_a_git_directory(self):
        admin, other = self.base / "admin", self.base / "other"
        git(self.base / "project", "worktree", "add", "-q", "--detach", str(other))
        shutil.move(self.base / "project/.git/worktrees/other", admin)
        (admin / "commondir").write_text(f"{self.base / 'project/.git'}\n")
        (other / ".git").write_text(f"gitdir: {admin}\n")
        self.assertEqual(git(other, "rev-parse", "--absolute-git-dir"), str(admin))  # git itself accepts it
        self.assertFalse((admin / "objects").exists())
        self.env["AF_CLOUD_UPLOAD_DIR"] = str(admin / "a/up")
        self.assert_place_refused(str(admin), "could mix the two")

        for number, (files, folders) in enumerate((
                (("HEAD", "objects", "refs"), ()), (("HEAD", "objects"), ("refs",)), (("HEAD", "refs"), ("objects",)),
                (("HEAD",), ("commondir",)), (("commondir",), ("objects", "refs")))):
            with self.subTest(files=files, folders=folders):
                plain = self.base / f"plain{number}"
                plain.mkdir()
                for name in files: (plain / name).write_text("mine\n")
                for name in folders: (plain / name).mkdir()
                self.env["AF_CLOUD_UPLOAD_DIR"] = str(plain / "up")
                self.assert_place_used(plain / "up")

    def test_a_refused_path_leaves_no_job_directory(self):
        for path in (self.job.parent, self.job.parent / "up"):
            with self.subTest(path=str(path)):
                self.env["AF_CLOUD_UPLOAD_DIR"] = str(path)
                self.assert_place_refused(str(path), "could mix the two")
                self.assertFalse(self.job.parents[2].exists())

    def test_an_existing_job_record_decides_before_a_refused_path(self):
        self.assertEqual(self.run_cloud()["status"], "applied")
        git(self.worktree, "checkout", "-q", "--", ".")
        self.env["AF_CLOUD_UPLOAD_DIR"] = str(self.home / ".claude/up")
        logins = len(self.calls("auth"))
        for state, prompt, status in (
                ("applied", "do it", "already_applied"), ("submitted", "other", "pending_job"),
                ("submitting", "do it", "submission_unknown"), ("applying", "do it", "apply_failed"),
                ("applied", "other", "invalid_request")):  # the check under the lock
            with self.subTest(state=state, prompt=prompt):
                self.record(state=state)
                self.assertEqual(self.run_cloud(prompt=prompt)["status"], status)
                self.assertEqual((self.state(), len(self.calls()), len(self.calls("auth"))), (state, 1, logins))
        self.assertFalse((self.home / ".claude").exists())

    def test_the_default_place_is_refused_when_home_is_a_repository(self):
        git(self.home, "init", "-q")
        result = self.assert_place_refused(str(self.upload), str(self.home), "set AF_CLOUD_UPLOAD_DIR to")
        self.assertNotIn("unset", result["message"])

    def test_a_symlink_loop_or_an_unreadable_parent_is_a_clean_stop(self):
        (self.base / "one").symlink_to(self.base / "two")
        (self.base / "two").symlink_to(self.base / "one")
        locked = self.base / "locked"
        locked.mkdir(mode=0)
        self.addCleanup(locked.chmod, 0o700)
        for path in ("one", "one/up", "locked/up", "locked/a/up"):
            if path.startswith("locked") and os.geteuid() == 0: continue
            with self.subTest(path=path):
                self.env["AF_CLOUD_UPLOAD_DIR"] = str(self.base / path)
                self.assert_place_refused(str(self.base / path))

    def test_an_allowed_upload_directory_is_used_as_the_system_spells_it(self):
        (self.home / "Real").mkdir()
        (self.base / "link").symlink_to(self.home / "Real")
        paths = [self.base / "link/up", f"{self.home}/.claude/missing/../../Real/up"]
        if (self.home / "REAL").exists(): paths.append(self.home / "REAL/up")  # the file system ignores case
        for path in paths:
            with self.subTest(path=str(path)):
                self.env["AF_CLOUD_UPLOAD_DIR"] = str(path)
                self.assertEqual(self.run_setup()[0]["status"], "setup_done")
                self.assertEqual(self.calls()[-1]["cwd"], str(self.home / "Real/up"))
                self.assertFalse((self.home / ".claude").exists())

    def test_a_submitted_job_resumes_with_a_refused_upload_directory(self):
        self.mode(fetch="running")
        self.assertEqual(self.run_cloud(runner=self.out_of_time())["status"], "timeout")
        self.mode()
        for path in ("relative", str(self.home / ".claude-cloud/up")):
            with self.subTest(path=path):
                self.env["AF_CLOUD_UPLOAD_DIR"] = path
                result = self.run_cloud()
                self.assertEqual((result["status"], len(self.calls())), ("applied", 1), result)
                git(self.worktree, "checkout", "-q", "--", ".")
                self.record(state="submitted")


class QuotaTests(CloudFixture):
    def test_nothing_is_sent_without_one_healthy_quota_row(self):
        row = self.quota_row
        window = lambda name, used: {"name": name, "used": used}
        five, seven = window("5 hours", 1), window("7 days", 1)
        for name, rows in (
                ("5 hours at the ceiling", [row(five=90)]), ("7 days over the ceiling", [row(seven=95.5)]),
                ("no row", []), ("another login", [row(user=f"other@example.invalid · {TEAM}")]),
                ("same name, other domain", [row(user=f"someone@other.invalid · {TEAM}")]),
                ("another team", [row(user="someone@example.invalid · Other Crew")]),
                ("longer team", [row(user=f"{USER} · Other Crew")]), ("team in other case", [row(user=USER.lower())]),
                ("no team", [row(user="someone@example.invalid")]),
                ("empty team", [row(user="someone@example.invalid · ")]), ("user is not text", [row(user=[USER])]),
                ("another provider", [row(provider="codex")]), ("two rows", [row(), row()]),
                ("no 5 hours", [row(windows=[seven])]), ("no 7 days", [row(windows=[five])]),
                ("a window twice", [row(windows=[five, five, seven])]), ("no windows", [row(windows=None)]),
                ("used as text", [row(five="10")]), ("used as bool", [row(seven=True)]), ("used null", [row(five=None)]),
                ("used NaN", [row(five=float("nan"))]), ("used negative", [row(five=-1)]),
                ("no used", [row(windows=[{"name": "5 hours"}, seven])]),
                ("readError", [row(readError="failed")]), ("error", [row(error="failed")]),
                ("balance", [row(five=100, balance=50, holds=False)])):
            with self.subTest(name=name):
                self.quota(*rows)
                result = self.assert_stop("quota_unavailable", 0)
                self.assertIn("nothing was sent", result["message"])

    def test_nothing_is_sent_when_the_login_names_no_team(self):
        for team, user in ((None, "someone@example.invalid"), ("", "someone@example.invalid"),
                           ("", "someone@example.invalid · "), (5, "someone@example.invalid · 5")):
            with self.subTest(team=team, user=user):
                self.mode(auth={"orgName": team})
                self.quota(self.quota_row(user=user))
                self.assert_stop("quota_unavailable", 0)
        with self.subTest("missing"):
            self.mode(auth_text=json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                                            "email": "someone@example.invalid"}))
            self.quota(self.quota_row(user="someone@example.invalid"))
            self.assert_stop("quota_unavailable", 0)

    def test_nothing_is_sent_on_a_quota_without_a_recent_time(self):
        no_time = self.quota_row()
        del no_time["readAt"]
        rows = {"missing": no_time}
        for name, value in (("null", None), ("number", time.time()), ("garbage", "just now"), ("empty", ""),
                            ("no offset", ago(0)[:-6]), ("future", ago(-60)), ("old", ago(301))):
            rows[name] = self.quota_row(readAt=value)
        for name, row in rows.items():
            for deferred in ({}, {"readDeferred": True}):
                with self.subTest(name=name, **deferred):
                    self.quota({**row, **deferred})
                    self.assert_stop("quota_unavailable", 0)

    def test_the_task_is_sent_with_one_recent_row_of_the_login_and_its_team(self):
        row = self.quota_row
        for name, rows in (  # built just before each run, so no readAt ages during the runs before it
                ("beside other accounts", lambda: [row(provider="codex"), row(user="someone@example.invalid · Other Crew"),
                                                   row()]),
                ("deferred", lambda: [row(readDeferred=True)]), ("almost 5 minutes", lambda: [row(readAt=ago(270))]),
                ("Z", lambda: [row(readAt=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))])):
            with self.subTest(name=name):
                self.quota(*rows())
                sent = len(self.calls())
                self.assertEqual((self.run_cloud()["status"], len(self.calls())), ("applied", sent + 1))
                for path in (*self.job.parent.rglob("*"), *self.upload.parent.rglob("*")):
                    if path.is_file():
                        self.assertNotIn(TEAM.encode(), path.read_bytes(), path)
                        self.assertNotIn(b"someone@example.invalid", path.read_bytes(), path)
                git(self.worktree, "checkout", "-q", "--", ".")
                self.job.unlink()

    def test_the_age_limit_is_exact_and_the_clock_is_read_once(self):
        now = datetime(2026, 12, 26, 13, 35, tzinfo=timezone.utc)
        for read_at, accepted in (
                ("2026-12-26T21:35:00+08:00", True), ("2026-12-26T21:33:33.478313+08:00", True),
                ("2026-12-26T21:30:00+08:00", True), ("2026-12-26T21:29:59.999999+08:00", False),
                ("2026-12-26T21:35:00.000001+08:00", False), ("2026-12-26T13:33:33Z", True),
                ("2026-12-26T13:33:33.47831Z", True), ("2026-12-26T13:33:33.478313123Z", True),
                ("2026-12-26T13:33:33.478Z", True), ("2026-12-26T13:33:33.478313-00:00", True),
                ("2026-12-26T13:35:00.000000000Z", True), ("2026-12-26T13:34:59.999999999Z", True),
                ("2026-12-26T13:35:00.000000999Z", False), ("2026-12-26T13:35:00.000000001Z", False),
                ("2026-12-26T13:30:00.000000001Z", True), ("2026-12-26T13:29:59.999999999Z", False),
                ("2026-12-26T13:34:00+00:60", False), ("2026-12-26T13:34:00+24:00", False),
                ("2026-12-26T13:34:00+0000", False), ("2026-12-26T13:34:00+00:00:01", False),
                ("2026-12-26 13:34:00Z", False), ("2026-12-26T13:34Z", False), ("2026-12-26T13:34:00Z\n", False),
                ("2026-12-26T13:34:00.Z", False), ("2026-12-26T13:34:00", False), ("2026-12-26T13:34:60Z", False)):
            with self.subTest(read_at=read_at), \
                    mock.patch.object(cloud_writer, "fetch_quotas", return_value=[self.quota_row(readAt=read_at)]), \
                    mock.patch.object(cloud_writer, "datetime", wraps=datetime) as clock:
                clock.now.return_value = now
                if accepted: cloud_writer.check_quota("someone@example.invalid", TEAM, 90)
                else:
                    with self.assertRaises(cloud_writer.Stop):
                        cloud_writer.check_quota("someone@example.invalid", TEAM, 90)
                self.assertEqual(clock.now.call_count, 1)

    def test_nothing_is_sent_when_the_quota_source_cannot_be_read(self):
        for text in ("{", "[]", '{"data": {}}'):
            with self.subTest(text=text):
                (self.base / "quota.json").write_text(text)
                self.assert_stop("quota_unavailable", 0)
        self.env["AF_QUOTA_URL"] = "http://127.0.0.1:1/"
        self.assert_stop("quota_unavailable", 0)

    def test_login_and_quota_are_checked_again_after_the_scans(self):
        login = {"email": "someone@other.invalid"}
        both = [self.quota_row(), self.quota_row(user=f"someone@other.invalid \u00b7 {TEAM}")]
        segments = self.base / "segments.json"
        segments.write_text(json.dumps([ONE]))
        mode, quota = self.fake / "mode.json", self.base / "quota.json"
        for name, path, value, status in (
                ("another login", mode, {"auth": login}, "account_mismatch"),
                ("another team", mode, {"auth": {"orgName": "Other Crew"}}, "account_mismatch"),
                ("logged out", mode, {"auth": {"loggedIn": False}}, "login_expired"),
                ("stale", quota, {"data": [self.quota_row(readAt=ago(301))]}, "quota_unavailable"),
                ("over the ceiling", quota, {"data": [self.quota_row(five=95)]}, "quota_unavailable")):
            for extra in ((), (f"--segments={segments}",)):
                with self.subTest(name=name, extra=extra):
                    self.mode()
                    self.quota(*both)
                    runner = self.patched("real = cloud_writer.scan\n"
                                          "def scan(repo, work, what, deadline):\n"
                                          "    real(repo, work, what, deadline)\n"
                                          f"    if what == 'prompt': open({str(path)!r}, 'w').write({json.dumps(value)!r})\n"
                                          "cloud_writer.scan = scan")
                    result = self.run_cloud(runner=runner, extra=extra)
                    self.assertEqual((result["status"], self.calls()), (status, []), result)
                    self.assertEqual([path.name for path in self.job.parent.iterdir()], ["lock"])

    def test_the_ceiling_is_an_option(self):
        self.quota(self.quota_row(five=50))
        self.assert_stop("quota_unavailable", 0, extra=("--quota-ceiling", "50"))
        for value in ("0", "101", "nan", "x"):
            self.assertEqual(self.run_cloud(extra=("--quota-ceiling", value))["status"], "invalid_request")
        self.assertEqual(self.run_cloud(extra=("--quota-ceiling", "51"))["status"], "applied")

    def test_a_submitted_job_is_fetched_without_a_quota_check(self):
        self.mode(fetch="fail")
        self.assertEqual(self.run_cloud()["status"], "fetch_failed")
        self.quota()
        self.mode(auth={"orgName": None})
        self.assertEqual((self.run_cloud()["status"], len(self.calls())), ("applied", 1))


WAITING_PI = """
import os, sys, time
from pathlib import Path
fake = Path(os.environ["HOME"]) / "fake"
(fake / f"ran-{os.getpid()}").touch()
if "review" in sys.argv: sys.exit(0)
if "empty" in sys.argv: sys.exit(75)  # the first account has no quota left
lock = os.stat(LOCK)
for number in range(256):
    try: found = os.fstat(number)
    except OSError: continue
    if (found.st_dev, found.st_ino) == (lock.st_dev, lock.st_ino): (fake / "leaked").touch()
(fake / f"started-{os.getpid()}").touch()
(fake / "started").touch()
end = time.monotonic() + 120
while not (fake / "go").exists():
    if time.monotonic() > end: sys.exit("nobody released this writer")
    time.sleep(0.02)
sys.exit(int((fake / "go").read_text()))
"""


class OneWriterTests(CloudFixture):
    """Two local writers, or a local writer and a cloud run, of one flow never work at the same time."""

    def start(self, command, **options):
        process = subprocess.Popen(command, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, **options)
        self.addCleanup(self.release, process)
        return process

    def release(self, process):
        """Let a waiting process go on and reap it, whatever the test did."""
        if process.poll() is None: (self.fake / "go").write_text("1")
        try:
            process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()

    def test_waiting_for_a_process_that_ended_or_never_gets_ready_fails(self):
        ended = self.start([sys.executable, "-c", "raise SystemExit('the reason')"])
        with self.assertRaisesRegex(AssertionError, "the reason"): self.wait_for(lambda: False, ended)
        with self.assertRaisesRegex(AssertionError, "waited too long"): self.wait_for(lambda: False, seconds=0.05)

    def test_cloud_commands_are_busy_until_a_local_writer_has_ended(self):
        self.start_flow(WAITING_PI.replace("LOCK", repr(str(self.job.with_name("lock")))), "empty", "full")
        for code in (0, 9):
            with self.subTest(code=code):
                before = self.dispatches()
                writer = self.start(self.dispatch_command())
                try:
                    self.wait_for((self.fake / "started").exists, writer)  # its second attempt, after a failover
                    second = self.start(self.dispatch_command())
                    self.wait_for(lambda: second.poll() is not None or len(list(self.fake.glob("ran-*"))) > 2)
                    self.assertEqual((second.poll(), len(list(self.fake.glob("ran-*"))), self.dispatches()),
                                     (2, 2, before + 1))
                    refusal = second.communicate(timeout=60)[1].decode()
                    self.assertIn("a cloud run or another local writer of this flow is active: wait for it, or stop "
                                  "it first", refusal)
                    self.assertNotIn("cloud_writer.py handover", refusal)
                    review = self.dispatch("small_review", "--writer-company", "Other")
                    self.assertEqual((review.returncode, len(list(self.fake.glob("ran-*")))), (0, 3), review.stderr)
                    for result in (self.run_cloud(), self.handover()):
                        self.assertEqual(result["status"], "busy", result)
                        self.assertIn("a cloud run or a local writer", result["message"])
                    self.assertEqual((self.calls("auth"), self.state()), ([], None))
                    self.assertIsNone(writer.poll())
                    (self.fake / "go").write_text(str(code))
                    out, err = writer.communicate(timeout=60)
                    self.assertEqual((writer.returncode, len(json.loads(out)["attempts"])), (code, 2), err)
                    self.assertEqual(self.handover()["status"], "invalid_request")  # not busy
                    accepted = self.dispatch()  # "go" is there, so this one does not wait
                    self.assertEqual((accepted.returncode, len(list(self.fake.glob("ran-*"))), self.dispatches()),
                                     (code, 5, before + 2), accepted.stderr)
                finally:
                    self.release(writer)
                    for pattern in ("go", "started*", "ran-*"):
                        for path in self.fake.glob(pattern): path.unlink()
        self.assertFalse((self.fake / "leaked").exists())
        self.assertEqual(stat.S_IMODE(self.job.parent.stat().st_mode), 0o700)
        self.assertEqual(self.run_cloud()["status"], "applied")

    def test_a_symlink_in_place_of_a_job_folder_is_refused_by_all_three(self):
        self.start_flow("raise SystemExit(0)")
        folder, target = self.job.parent, self.base / "target"
        def look():
            return {str(path): (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
                    for path in (target, *target.rglob("*"))}
        for level in (folder, folder.parent, folder.parents[1]):
            with self.subTest(level=level.name):
                folder.mkdir(parents=True, exist_ok=True)
                level.rename(target)
                target.chmod(0o755)
                level.symlink_to(target)
                before = look()
                for result in (self.run_cloud(), self.handover()):
                    self.assertEqual(result["status"], "invalid_request", result)
                    self.assertIn(f"{level} is not a real directory", result["message"])
                refused = self.dispatch()
                self.assertEqual(refused.returncode, 2, refused.stderr)
                self.assertIn(f"{level} is not a real directory", refused.stderr)
                self.assertNotIn("cloud_writer.py handover", refused.stderr)  # it would stop at the same symlink
                self.assertEqual((look(), self.calls("auth")), (before, []))
                level.unlink()
                target.rename(level)
        self.assertEqual((self.dispatch().returncode, self.run_cloud()["status"]), (0, "applied"))

    def test_the_lock_is_released_after_a_local_writer_timed_out(self):
        self.start_flow(WAITING_PI.replace("LOCK", repr(str(self.job.with_name("lock")))))
        late = self.fake / "late"
        writer = self.start(self.timed_out_dispatch_command(late))
        self.wait_for((self.fake / "started").exists, writer)
        self.assertEqual(self.handover()["status"], "busy")
        late.touch()
        writer.communicate(timeout=60)
        self.assertEqual((writer.returncode, self.handover()["status"]), (124, "invalid_request"))

    def running(self, process_id):
        """Say whether a process still runs; a dead one that nobody has reaped yet does not."""
        shown = subprocess.run(["ps", "-o", "stat=", "-p", str(process_id)], capture_output=True, text=True).stdout
        return bool(shown.strip()) and not shown.startswith("Z")

    def killed_dispatch(self, pi, closed=""):
        """Start pi as the writer, kill its dispatch with SIGKILL, check that the flow stays locked while pi runs and
        gets free once it has ended. The shell redirections in closed close descriptors of that dispatch."""
        self.start_flow(pi.replace("LOCK", repr(str(self.job.with_name("lock")))))
        killed = self.start(["/bin/sh", "-c", f'exec "$@" {closed}', "sh", *self.dispatch_command()])
        started = [killed]
        try:
            self.wait_for((self.fake / "started").exists, killed)
            writers = [int(path.name.partition("-")[2]) for path in self.fake.glob("started-*")]
            killed.kill()
            killed.communicate(timeout=60)
            self.assertEqual((killed.returncode, [*map(self.running, writers)]), (-signal.SIGKILL, [True]))
            second = self.start(self.dispatch_command())
            started.append(second)
            self.wait_for(lambda: second.poll() is not None or len(list(self.fake.glob("ran-*"))) > 1)
            self.assertEqual((second.poll(), len(list(self.fake.glob("ran-*"))), self.dispatches()), (2, 1, 1))
            self.assertEqual([self.run_cloud()["status"], self.handover()["status"]], ["busy", "busy"])
            self.assertTrue(self.running(writers[0]))
            (self.fake / "go").write_text("0")
            self.wait_for(lambda: not self.running(writers[0]))
            self.wait_for(lambda: self.handover()["status"] != "busy", seconds=20)
            self.assertFalse((self.fake / "leaked").exists())
        finally:
            (self.fake / "go").write_text("0")
            for process in started: self.release(process)  # from here on no further writer starts
            for path in self.fake.glob("ran-*"):
                self.wait_for(lambda: not self.running(path.name.partition("-")[2]))

    def test_a_killed_dispatch_keeps_the_lock_until_its_writer_has_ended(self):
        self.killed_dispatch(WAITING_PI)
        accepted = self.dispatch()
        self.assertEqual((accepted.returncode, len(list(self.fake.glob("ran-*"))), self.dispatches()), (0, 2, 2),
                         accepted.stderr)

    def test_a_dispatch_started_without_stdin_keeps_the_lock_when_killed(self):
        self.killed_dispatch(WAITING_PI, "0<&-")

    def test_a_dispatch_started_without_stdout_keeps_the_lock_when_killed(self):
        self.killed_dispatch(WAITING_PI, "1>&-")

    def test_a_dispatch_started_without_stderr_keeps_the_lock_when_killed(self):
        self.killed_dispatch(WAITING_PI, "2>&-")

    def test_a_dispatch_started_without_any_standard_descriptor_keeps_the_lock_when_killed(self):
        self.killed_dispatch(WAITING_PI, "0<&- 1>&- 2>&-")

    def test_a_process_the_writer_leaves_behind_does_not_keep_the_lock(self):
        def children():  # one of each writer: when this test fails, a second one may have run
            return [int(path.name.partition("-")[2]) for path in self.fake.glob("child-*")]
        try:
            self.killed_dispatch(WAITING_PI.replace("lock = os.stat", (
                "import subprocess\n"
                "child = subprocess.Popen(['/bin/sleep', '300'], close_fds=False, start_new_session=True)\n"
                "(fake / f'child-{child.pid}').touch()\nlock = os.stat")))
            self.assertEqual([*map(self.running, children())], [True])
        finally:
            for child in children():
                os.kill(child, signal.SIGKILL)
                self.wait_for(lambda: not self.running(child))

    def test_a_local_writer_ends_as_it_would_without_the_lock(self):
        ways = {"sys.exit(0)": 0, "sys.exit(7)": 7, **{f"os.kill(os.getpid(), {int(number)})": -number for number in (
            signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGKILL, signal.SIGUSR1)}}
        way, prompt = self.base / "way", "x" * 120_000
        self.start_flow("import os, signal, sys\nsignal.signal(signal.SIGINT, signal.SIG_DFL)\n"
                        f"exec(open({str(way)!r}).read())\n")
        for code, status in ways.items():  # none of them reads the prompt, which does not fit into a pipe
            with self.subTest(code=code):
                way.write_text(code)
                self.assertTrue(64 * 1024 < len(prompt) < 128 * 1024)  # a pipe on Linux and macOS; a Linux argument
                result = self.dispatch(prompt=prompt)
                self.assertEqual([entry["exit_status"] for entry in json.loads(result.stdout)["attempts"]], [status])
                self.assertEqual(self.handover()["status"], "invalid_request")  # not busy
        (self.bin / "pi").write_text("#!/no/such/interpreter\n")
        result = self.dispatch()
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertRegex(result.stderr, r"^af: \[Errno 2\] No such file or directory: '.*pi'\n$")

    def test_a_local_writer_starts_with_the_environment_and_signals_of_a_reviewer(self):
        self.start_flow("")  # a reviewer is started without the lock
        show = ("import signal as s; print([s.getsignal(number) for number in (1, 2, 13, 15)], "
                "s.pthread_sigmask(s.SIG_BLOCK, ()))")
        (self.bin / "pi").write_text(f"#!/bin/sh\n/usr/bin/env | /usr/bin/sort\n/bin/ls /dev/fd\npwd\n/bin/cat\n"
                                     f"exec '{sys.executable}' -c '{show}'\n")
        for name in ("LANG", "LC_ALL", "LC_CTYPE"): self.env.pop(name, None)
        self.env["ODD"] = os.fsdecode(b"\xff\n=")
        for ignored in ("USR1", "HUP INT TERM"):
            with self.subTest(ignored=ignored):
                shown = []
                for role in (("writer",), ("small_review", "--writer-company", "Other")):
                    command = self.dispatch_command(*role)
                    result = subprocess.run(["/bin/sh", "-c", f'trap "" {ignored}; exec "$@"', "sh", *command],
                                            env=self.env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    log = Path(json.loads(result.stdout)["attempts"][0]["log_paths"]["stdout"]).read_bytes()
                    self.assertIn(b"shared", log)
                    shown.append([line for line in log.splitlines() if b"ROLE" not in line and b"shared" not in line])
                self.assertEqual(shown[0], shown[1])

    def test_a_local_writer_that_timed_out_keeps_its_grace_time(self):
        self.start_flow("import os, signal, sys, time\nfrom pathlib import Path\n"
                        "fake = Path(os.environ['HOME'], 'fake')\n"
                        "def stop(*_):\n    time.sleep(0.05)\n    (fake / 'graceful').touch()\n    sys.exit(0)\n"
                        "signal.signal(signal.SIGTERM, stop)\n(fake / 'pid').write_text(str(os.getpid()))\n"
                        "(fake / 'ready').touch()\ntime.sleep(60)\n")
        result = subprocess.run(self.timed_out_dispatch_command(self.fake / "ready"), env=self.env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual((result.returncode, (self.fake / "graceful").exists()), (124, True), result.stderr)
        self.assertFalse(self.running(int((self.fake / "pid").read_text())))
        self.assertEqual(self.handover()["status"], "invalid_request")  # not busy

    def test_a_local_writer_is_refused_until_a_cloud_run_has_ended(self):
        self.start_flow("from pathlib import Path\nimport os\nPath(os.environ['HOME'], 'fake/pi-ran').touch()\n")
        waiting, go, ran = (self.fake / name for name in ("waiting", "go", "pi-ran"))
        runner = self.patched("from pathlib import Path\nimport time\n"
                              "real = cloud_writer.check_quota\n"
                              "def quota(*args):\n"
                              f"    Path({str(waiting)!r}).touch()\n"
                              "    end = time.monotonic() + 120\n"
                              f"    while not Path({str(go)!r}).exists() and time.monotonic() < end: time.sleep(0.02)\n"
                              "    real(*args)\n"
                              "cloud_writer.check_quota = quota")
        cloud = self.start(self.command(runner=runner))
        cloud.stdin.write(b"do it")
        cloud.stdin.close()
        cloud.stdin = None
        self.wait_for(waiting.exists, cloud)
        refused = self.dispatch()
        self.assertEqual((refused.returncode, ran.exists(), self.dispatches(), self.state()), (2, False, 0, None), refused.stderr)
        self.assertIn("a cloud run or another local writer of this flow is active", refused.stderr)
        go.touch()
        out, err = cloud.communicate(timeout=60)
        self.assertEqual(self.parsed(cloud.returncode, out.decode(), err.decode())["status"], "applied")
        accepted = self.dispatch()
        self.assertEqual((accepted.returncode, ran.exists(), self.dispatches()), (0, True, 1), accepted.stderr)


ONE, TWO = {"title": "First", "task": "make one"}, {"title": "Second", "task": "make two"}
THREE = {"title": "Third", "task": "make three"}
WORK = {"First": {"work": "echo 1 >> src/a.txt; echo new > src/new.txt"},
        "Second": {"work": "[[ $(<src/a.txt) == *1* ]]; echo 2 >> src/a.txt; echo more >> src/new.txt"}}


class SegmentTests(CloudFixture):
    def setUp(self):
        super().setUp()
        self.plan = self.job.with_name("plan.json")
        self.head = git(self.worktree, "rev-parse", "HEAD")
        self.start = self.index()
        self.mode(segments=WORK)

    def run_plan(self, *segments, **options):
        path = self.base / "segments.json"
        path.write_text(json.dumps(segments or (ONE, TWO)))
        return self.run_cloud(extra=(f"--segments={path}",), **options)

    def second(self, **changes):
        """Let the second segment behave differently; the first one works."""
        self.mode(segments={**WORK, "Second": {**WORK["Second"], **changes}})

    def done(self):
        return json.loads(self.plan.read_text())["done"]

    def refs(self):
        listed = git(self.worktree, "for-each-ref", "--format=%(refname) %(objectname)", "refs/af/cloud")
        return dict(line.split(" ") for line in listed.splitlines())

    def assert_untouched_history(self):
        """HEAD, branch and index are as at the start and every commit is reachable through a ref."""
        self.assertEqual((git(self.worktree, "rev-parse", "HEAD"), git(self.worktree, "symbolic-ref", "HEAD"), self.index()),
                         (self.head, f"refs/heads/af/{FLOW}", self.start))
        lost = git(self.worktree, "fsck", "--unreachable", "--no-reflogs", "--no-progress")
        self.assertNotIn("unreachable commit", lost)
        for entry in self.done(): self.assertIn(entry["checkpoint"], self.refs().values())

    def assert_result(self, text="one\n1\n2\n", new="new\nmore\n"):
        self.assertEqual(((self.worktree / "src/a.txt").read_text(), (self.worktree / "src/new.txt").read_text()), (text, new))

    def test_segments_run_in_order_and_each_upload_holds_the_result_before_it(self):
        result = self.run_plan(exclude=("other.txt",))
        self.assertEqual((result["status"], result["files"]), ("applied", ["src/a.txt", "src/new.txt"]), result)
        self.assert_result()
        self.assert_untouched_history()
        self.assertEqual([entry["title"] for entry in self.done()], ["First", "Second"])
        self.assertEqual(sorted(self.refs()), [f"refs/af/cloud/{FLOW}/1", f"refs/af/cloud/{FLOW}/2"])
        for commit in self.refs().values():
            self.assertEqual(git(self.worktree, "rev-parse", f"{commit}^@"), self.head)
        clones = [self.fake / "cloud" / name for name in self.sessions()]
        self.assertEqual([git(clone, "rev-list", "--all", "--count") for clone in clones], ["1", "1"])
        expected = self.tree(self.worktree, self.done()[0]["checkpoint"])
        self.assertIn("other.txt", expected)
        del expected["other.txt"]
        self.assertEqual(self.tree(clones[1]), expected)
        self.assertEqual(git(clones[1], "show", "HEAD:src/a.txt"), "one\n1")
        self.assertEqual((len(self.calls()), len(self.scans())), (2, 4))
        prompts = [call["argv"][-1] for call in self.calls()]
        for prompt, inside, outside in ((prompts[0], "make one", "make two"), (prompts[1], "make two", "make one")):
            self.assertIn("do it", prompt)
            self.assertIn(inside, prompt)
            self.assertNotIn(outside, prompt)
        again = self.run_plan(exclude=("other.txt",))
        self.assertEqual((again["status"], len(self.calls())), ("already_applied", 2))
        self.assert_result()

    def test_a_segment_whose_head_moved_right_before_applied_is_not_done(self):
        result = self.run_plan(runner=CloudWriterTests.before_applied(self, CloudWriterTests.PERSON_COMMITS))
        self.assertEqual((result["status"], self.state(), self.done()), ("head_moved", "submitted", []), result)
        git(self.worktree, "checkout", "-q", "-B", f"af/{FLOW}", self.head)
        self.assertEqual((self.run_plan()["status"], len(self.calls())), ("applied", 2))
        self.assert_result()

    def sessions(self):
        return [path.stem for path in sorted((self.fake / "cloud").glob("*.prompt"), key=lambda path: path.stat().st_mtime_ns)]

    def test_a_secret_made_by_the_first_segment_is_not_sent_with_the_second(self):
        self.mode(segments={**WORK, "First": {"work": "echo SECRET-'TOKEN' > src/new.txt"}})
        self.assertEqual(self.run_plan()["status"], "secrets_found")
        self.assertEqual((len(self.calls()), len(self.done())), (1, 1))

    def test_quota_is_checked_before_every_segment(self):
        self.mode(segments={**WORK, "First": {"work": WORK["First"]["work"] + f"; echo '{{\"data\": []}}' > '{self.base}/quota.json'"}})
        result = self.run_plan()
        self.assertEqual((result["status"], len(self.calls()), len(self.done())), ("quota_unavailable", 1, 1), result)
        self.assertEqual(result["files"], ["src/a.txt", "src/new.txt"])
        self.quota(self.quota_row())
        self.assertEqual((self.run_plan()["status"], len(self.calls())), ("applied", 2))
        self.assert_result()

    def test_a_stop_before_anything_was_sent_does_not_bind_the_flow(self):
        self.quota()
        self.assertEqual(self.run_plan()["status"], "quota_unavailable")
        self.quota(self.quota_row())
        self.mode(segments={"First": {"submit": "trust"}})
        self.assertEqual(self.run_plan()["status"], "setup_required")
        self.assertFalse(self.plan.exists() or self.job.exists())
        self.assertEqual(self.handover()["status"], "invalid_request")

    def test_another_plan_or_a_single_task_is_refused_while_one_is_unfinished(self):
        self.second(fetch="fail")
        self.assertEqual(self.run_plan()["status"], "fetch_failed")
        before = self.fingerprint()
        for run in (lambda: self.run_plan(ONE), lambda: self.run_plan(prompt="other"), self.run_cloud):
            self.assertEqual(run()["status"], "pending_job")
        self.assertEqual((self.fingerprint(), len(self.calls())), (before, 2))
        self.job.unlink()
        self.assertEqual(self.run_cloud()["status"], "pending_job")

    def test_a_damaged_plan_never_submits(self):
        self.job.parent.mkdir(parents=True)
        good = {"request": "r", "head": self.head, "segments": [ONE], "done": []}
        for text in ("{", "[]", "{}", *(json.dumps({**good, **change}) for change in (
                {"done": [{}]}, {"segments": []}, {"head": 1}, {"done": [{"title": "First"}] * 2}))):
            with self.subTest(text=text):
                self.plan.write_text(text)
                self.assertEqual([self.run_plan()["status"], self.run_cloud()["status"], self.handover()["status"]],
                                 ["pending_job"] * 3)
        self.assertEqual(self.calls(), [])

    def test_an_oversized_later_segment_stops_the_plan_before_anything_is_sent(self):
        # The task alone is under the limit: only the complete prompt is over it.
        big = {**TWO, "task": "x" * (cloud_writer.MAX_PROMPT_BYTES - 1000)}
        result = self.run_plan(ONE, big)
        self.assertEqual((result["status"], len(self.calls())), ("too_large", 0), result)
        self.assertIn("segment 2", result["message"])
        self.assertEqual((self.plan.exists(), self.job.exists(), self.refs()), (False, False, {}))
        self.assertEqual(git(self.worktree, "status", "--porcelain"), "")
        self.assertEqual(self.run_plan()["status"], "applied")  # shortened, the flow goes on

    def test_the_size_check_of_a_plan_and_of_a_submission_agree_to_the_byte(self):
        self.assertEqual(self.run_plan(exclude=("other.txt",))["status"], "applied")
        sizes = [len(call["argv"][-1].encode()) for call in self.calls()]
        git(self.worktree, "checkout", "-q", "--", ".")
        (self.worktree / "src/new.txt").unlink()
        shutil.rmtree(self.job.parent)
        for limit, expected in ((max(sizes) - 1, ("too_large", 2)), (max(sizes), ("applied", 4))):
            with self.subTest(limit=limit):
                result = self.run_plan(exclude=("other.txt",),
                                       runner=self.patched(f"cloud_writer.MAX_PROMPT_BYTES = {limit}"))
                self.assertEqual((result["status"], len(self.calls())), expected, result)

    def test_bad_segment_files_are_refused(self):
        for text in ("", "{}", "[]", "[1]", '[{"title": "a"}]', '[{"title": "a", "task": "b", "x": 1}]',
                     '[{"title": "", "task": "b"}]', '[{"title": "a", "task": " "}]', '[{"title": "a", "task": 1}]',
                     '[{"title": "a\\nb", "task": "b"}]', '[{"title": "a\\n", "task": "b"}]',
                     '[{"title": "a\\r\\n", "task": "b"}]', '[{"title": "a\\u2028", "task": "b"}]', '[{"title": "a", "task": "\\u0000"}]',
                     '[{"title": "a", "task": "\\ud800"}]'):
            with self.subTest(text=text):
                (self.base / "bad.json").write_text(text)
                self.assertEqual(self.run_cloud(extra=(f"--segments={self.base}/bad.json",))["status"], "invalid_request")
        self.assertEqual(self.run_cloud(extra=(f"--segments={self.base}/none.json",))["status"], "invalid_request")
        self.assertEqual(self.calls("auth"), [])

    def test_a_run_interrupted_after_the_second_submission_resumes_that_session(self):
        self.second(fetch="running")
        self.assertEqual(self.run_plan(runner=self.out_of_time())["status"], "timeout")
        session = self.record()["session"]
        self.second()
        result = self.run_plan()
        self.assertEqual((result["status"], result["session"], len(self.calls())), ("applied", session, 2), result)
        self.assert_result()
        self.assert_untouched_history()

    def crash_before_done(self, number):
        """Return a runner that dies after the job is `applied` and before the plan counts that segment as done."""
        return ("-c", f"import os, sys; sys.path.insert(0, {str(ROOT / 'lib')!r}); import cloud_writer\n"
                      "real = cloud_writer.save_plan\n"
                      "def save(directory, plan):\n"
                      f"    if len(plan['done']) == {number}: os._exit(9)\n"
                      "    real(directory, plan)\n"
                      "cloud_writer.save_plan = save\n"
                      "raise SystemExit(cloud_writer.main())")

    def crash(self, number):
        path = self.base / "segments.json"
        path.write_text(json.dumps([ONE, TWO]))
        done = subprocess.run(self.command(runner=self.crash_before_done(number), extra=(f"--segments={path}",)),
                              input=b"do it", env=self.env, capture_output=True, timeout=60)
        self.assertEqual((done.returncode, self.state(), len(self.done())), (9, "applied", number - 1), done.stderr)

    def kill_before_submitting(self, *segments):
        """SIGKILL the run after its plan is on disk and before the job record says `submitting`."""
        path = self.base / "segments.json"
        path.write_text(json.dumps(segments or (ONE, TWO)))
        before = self.state(), len(self.calls())
        runner = self.patched("real = cloud_writer.Job.save\n"
                              "def save(job, **changes):\n"
                              "    if changes['state'] == 'submitting': os.kill(os.getpid(), 9)\n"
                              "    real(job, **changes)\n"
                              "cloud_writer.Job.save = save")
        done = subprocess.run(self.command(runner=runner, extra=(f"--segments={path}",)), input=b"do it", env=self.env,
                              capture_output=True, timeout=60)
        self.assertEqual((done.returncode, (self.state(), len(self.calls()))), (-9, before), done.stderr)

    def live(self):
        return cloud_writer.cloud_work_is_live(self.job.parent)

    def test_a_plan_that_was_never_sent_does_not_bind_the_flow(self):
        for name, run in (("the same plan", self.run_plan), ("another plan", lambda: self.run_plan(ONE)),
                          ("another prompt", lambda: self.run_plan(prompt="other")), ("a single task", self.run_cloud)):
            with self.subTest(name=name):
                self.kill_before_submitting()
                self.assertEqual((self.done(), self.live()), ([], False))
                handover = self.handover()
                self.assertEqual((handover["status"], self.state()), ("invalid_request", None), handover)
                self.assertIn("no unfinished cloud work", handover["message"])
                self.assertEqual(run()["status"], "applied")
                git(self.worktree, "checkout", "-q", "--", ".")
                (self.worktree / "src/new.txt").unlink(missing_ok=True)
                shutil.rmtree(self.job.parent)

    def test_an_older_single_job_beside_a_plan_that_was_never_sent_keeps_its_meaning(self):
        self.assertEqual(self.run_cloud()["status"], "applied")
        git(self.worktree, "checkout", "-q", "--", ".")
        self.kill_before_submitting()
        self.assertEqual((self.state(), self.live(), self.handover()["status"]), ("applied", False, "invalid_request"))
        self.assertEqual((self.run_cloud()["status"], len(self.calls())), ("already_applied", 1))
        self.mode(fetch="fail")
        self.assertEqual((self.run_cloud(prompt="other")["status"], self.live()), ("fetch_failed", True))
        self.assertEqual((self.run_plan()["status"], len(self.calls())), ("pending_job", 2))
        first = self.handover()
        self.assertEqual((first["status"], self.state()), ("handed_over", "void"))
        self.assertIn("the whole task", first["handover"])
        self.assertNotIn("make one", first["handover"])
        self.assertEqual(self.handover(), first)

    def test_a_plan_with_a_finished_segment_binds_after_a_kill_before_the_next_submission(self):
        self.mode(segments={**WORK, "First": {"work": WORK["First"]["work"] + f"; echo '{{\"data\": []}}' > '{self.base}/quota.json'"}})
        self.assertEqual(self.run_plan()["status"], "quota_unavailable")
        self.quota(self.quota_row())
        self.kill_before_submitting()
        for moved in (False, True):
            if moved: self.job.unlink()
            self.assertEqual((self.live(), self.run_cloud()["status"]), (True, "pending_job"))
        self.assertEqual((self.run_plan()["status"], len(self.calls())), ("applied", 2))
        self.assert_result()

    def test_a_first_segment_that_was_submitted_binds_the_flow(self):
        self.mode(segments={"First": {"fetch": "fail"}})
        self.assertEqual(self.run_plan()["status"], "fetch_failed")
        for state in ("submitted", "submitting"):
            self.record(state=state)
            self.assertEqual((self.done(), self.live()), ([], True))
        self.assertEqual(self.run_plan(ONE)["status"], "submission_unknown")
        self.record(state="submitted")
        self.assertEqual((self.run_plan(ONE)["status"], self.run_cloud()["status"]), ("pending_job",) * 2)
        first = self.handover()
        self.assertEqual(first["status"], "handed_over")
        self.assertIn("make one", first["handover"])
        self.assertEqual(self.handover(), first)

    def third(self, **changes):
        self.mode(segments={**WORK, "Third": {"work": "echo 3 > src/third.txt", **changes}})

    def test_a_finished_plan_counts_until_the_next_one_was_sent(self):
        self.third()
        self.assertEqual(self.run_plan(ONE)["status"], "applied")
        for segments in ((THREE,), (THREE, TWO)):  # also a second plan that was never sent
            self.kill_before_submitting(*segments)
            self.assertEqual((self.run_plan(ONE)["status"], len(self.calls())), ("already_applied", 1))
            self.assertEqual((self.live(), self.handover()["status"]), (False, "invalid_request"))
        self.assertEqual((self.run_plan(THREE)["status"], len(self.calls())), ("applied", 2))
        self.assertEqual([entry["title"] for entry in self.done()], ["Third"])
        self.assertEqual(sorted(path.name for path in self.job.parent.glob("plan*")), ["plan.json"])

    def test_a_finished_plan_counts_after_the_next_one_needed_a_consent(self):
        self.third(submit="trust")
        self.assertEqual(self.run_plan(ONE)["status"], "applied")
        self.assertEqual(self.run_plan(THREE)["status"], "setup_required")
        self.assertEqual((self.run_plan(ONE)["status"], len(self.calls())), ("already_applied", 2))
        self.third()
        self.assertEqual((self.run_plan(THREE)["status"], len(self.calls())), ("applied", 3))
        self.assertEqual(sorted(path.name for path in self.job.parent.glob("plan*")), ["plan.json"])

    def previous(self):
        return sorted(path.name for path in self.job.parent.glob("*.previous.json"))

    def test_a_finished_job_counts_after_the_next_one_needed_a_consent(self):
        for name, following in (("plan", lambda: self.run_plan(THREE)), ("single", lambda: self.run_cloud(prompt="other"))):
            with self.subTest(following=name):
                self.mode()
                self.assertEqual(self.run_cloud()["status"], "applied")
                record, sent = self.job.read_bytes(), len(self.calls())
                self.mode(submit="trust")
                self.assertEqual(following()["status"], "setup_required")
                self.assertEqual((self.job.read_bytes() if self.job.exists() else None, self.previous()), (record, []))
                self.mode()
                self.assertEqual((self.run_cloud()["status"], len(self.calls())), ("already_applied", sent + 1))
                self.assertEqual((self.live(), self.handover()["status"]), (False, "invalid_request"))
                git(self.worktree, "checkout", "-q", "--", ".")
                shutil.rmtree(self.job.parent)

    def test_a_finished_job_counts_after_a_kill_at_any_step_of_the_next_one(self):
        kill = "os.kill(os.getpid(), 9)"
        consent = "def submit(*args): raise cloud_writer.Consent\ncloud_writer.submit = submit\n"
        steps = {"before the client": f"cloud_writer.submit = lambda *args: {kill}",
                 "before the consent is undone": f"{consent}cloud_writer.Job.forget = lambda job: {kill}",
                 "while the consent is undone": f"{consent}real = cloud_writer.Job.forget\n"
                                                f"cloud_writer.Job.forget = lambda job: (real(job), {kill})"}
        path = self.base / "segments.json"
        jobs = {"plan": lambda: self.run_plan(ONE), "single": self.run_cloud}
        later = {"plan": lambda: self.run_plan(THREE), "single": lambda: self.run_cloud(prompt="other")}
        for first, second, step in ((a, b, c) for a in jobs for b in later for c in steps):
            with self.subTest(first=first, second=second, step=step):
                self.third()
                self.assertEqual(jobs[first]()["status"], "applied")
                sent = len(self.calls())
                path.write_text(json.dumps([THREE]))
                killed = subprocess.run(self.command(runner=self.patched(steps[step]), extra=(
                    (f"--segments={path}",) if second == "plan" else ())), input=b"other" if second == "single" else b"do it",
                    env=self.env, capture_output=True, timeout=60)
                self.assertEqual(killed.returncode, -9, killed.stderr)
                if self.state() == "submitting":
                    self.assertEqual(jobs[first]()["status"], "submission_unknown")
                    self.job.unlink()  # what the message says once a person has looked
                self.assertEqual((jobs[first]()["status"], len(self.calls()), self.live()), ("already_applied", sent, False))
                self.mode(work="echo b > src/b.txt")
                self.assertEqual((later[second]()["status"], len(self.calls()), self.previous()), ("applied", sent + 1, []))
                git(self.worktree, "checkout", "-q", "--", ".")
                git(self.worktree, "clean", "-qfd")
                shutil.rmtree(self.job.parent)

    def test_the_kept_record_goes_when_a_killed_run_is_resumed(self):
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.mode(work="echo b > src/b.txt")
        killed = subprocess.run(self.command(runner=self.patched(
            "real = cloud_writer.Job.save\n"
            "def save(job, **changes):\n"
            "    real(job, **changes)\n"
            "    if changes.get('session'): os.kill(os.getpid(), 9)\n"
            "cloud_writer.Job.save = save")), input=b"other", env=self.env, capture_output=True, timeout=60)
        self.assertEqual((killed.returncode, self.state(), self.previous()), (-9, "submitted", ["job.previous.json"]))
        self.assertEqual((self.run_cloud(prompt="other")["status"], len(self.calls()), self.previous()), ("applied", 2, []))

    def test_a_damaged_kept_record_stops_and_is_named(self):
        kept = self.job.with_name("job.previous.json")
        kept.parent.mkdir(parents=True)
        for text in ("{", '{"state": "applying"}'):
            kept.write_text(text)
            for result in (self.run_cloud(), self.handover()):
                self.assertEqual(result["status"], "submission_unknown")
                self.assertIn(str(kept), result["message"])
            self.assertEqual((self.live(), self.calls("auth")), (True, []))

    def test_a_plan_moved_away_does_not_come_back(self):
        self.third()
        self.assertEqual(self.run_plan(THREE)["status"], "applied")
        self.kill_before_submitting(ONE)
        message = self.run_plan(THREE)["message"]
        for path in (self.job, self.job.with_name("job.previous.json"), self.plan):
            self.assertIn(str(path), message)
            path.unlink()
        (self.worktree / "src/third.txt").unlink()
        self.kill_before_submitting(THREE)
        self.assertEqual((self.run_plan(THREE)["status"], len(self.calls())), ("applied", 2))

    def test_a_finished_plan_does_not_hide_another_live_job(self):
        self.assertEqual(self.run_plan(ONE)["status"], "applied")
        self.mode(fetch="fail", work="echo b > src/b.txt")
        self.assertEqual(self.run_cloud(prompt="other")["status"], "fetch_failed")
        before = self.job.read_bytes()
        self.assertEqual(self.run_plan(ONE)["status"], "pending_job")
        self.assertEqual((self.job.read_bytes(), len(self.calls())), (before, 2))
        self.mode(work="echo b > src/b.txt")
        self.assertEqual((self.run_cloud(prompt="other")["status"], len(self.calls())), ("applied", 2))

    def test_a_plan_with_a_line_break_after_a_title_is_damaged(self):
        old = {**ONE, "title": "First\n"}
        self.job.parent.mkdir(parents=True)
        self.plan.write_text(json.dumps({"request": "r", "head": self.head, "segments": [old, TWO], "done": [
            {"title": "First\n", "checkpoint": self.head, "patch_sha256": "p", "files": []}]}))
        before = self.plan.read_bytes()
        for result in (self.handover(), self.run_plan()):
            self.assertEqual(result["status"], "pending_job")
            self.assertIn("damaged", result["message"])
        self.assertEqual((self.live(), self.state(), self.plan.read_bytes()), (True, None, before))

    def test_a_run_counts_as_live_before_its_first_record(self):
        seen = self.base / "seen"
        runner = self.patched("def quota(*args):\n"
                              "    try:\n"
                              f"        with cloud_writer.no_cloud_work(cloud_writer.Path({str(self.job.parent)!r})): live = 'no'\n"
                              "    except cloud_writer.Stop as stop: live = stop.status\n"
                              f"    open({str(seen)!r}, 'w').write(live)\n"
                              "    raise cloud_writer.Stop('quota_unavailable', 'stop')\n"
                              "cloud_writer.check_quota = quota")
        self.assertEqual(self.run_cloud(runner=runner)["status"], "quota_unavailable")
        self.assertEqual((seen.read_text(), self.state(), self.live()), ("busy", None, False))

    def test_a_segment_applied_but_not_recorded_is_only_recorded(self):
        for number in (1, 2):
            with self.subTest(number=number):
                self.crash(number)
                self.assertEqual(len(self.calls()), number)
        polls = len(self.calls("poll"))
        self.assertEqual(self.run_plan()["status"], "applied")
        self.assertEqual((len(self.calls()), len(self.calls("poll")), len(self.done())), (2, polls, 2))
        self.assert_result()
        self.assert_untouched_history()
        self.assertEqual(self.run_plan()["status"], "already_applied")

    def test_a_segment_applied_but_not_recorded_is_compared_with_the_worktree_first(self):
        self.crash(1)
        self.crash(2)
        records = self.job.read_bytes(), self.plan.read_bytes()
        new = self.worktree / "src/new.txt"
        def edit(): new.write_text("edited\n")
        def branch(): git(self.worktree, "checkout", "-q", "-b", "elsewhere")
        def commit(): git(self.worktree, "commit", "-q", "--allow-empty", "-m", "person")
        for change, undo, status in (
                (edit, lambda: new.write_text("new\nmore\n"), "worktree_conflict"),
                (branch, lambda: git(self.worktree, "checkout", "-q", f"af/{FLOW}"), "head_moved"),
                (commit, lambda: git(self.worktree, "reset", "-q", "--soft", self.head), "pending_job")):
            with self.subTest(change=change.__name__):
                change()
                self.assertEqual(self.run_plan()["status"], status)
                self.assertEqual((self.job.read_bytes(), self.plan.read_bytes(), len(self.calls())), (*records, 2))
                undo()
        self.assertEqual((self.run_plan()["status"], len(self.calls()), len(self.done())), ("applied", 2, 2))

    def test_a_signal_after_the_checkpoint_commit_leaves_no_commit_without_a_ref(self):
        runner = CloudWriterTests.around_git(self, "commit-tree", after="'-p' in args and os.kill(os.getpid(), 15)")
        self.assertEqual(self.run_plan(runner=runner)["status"], "interrupted")
        self.assert_untouched_history()
        self.assertEqual((self.run_plan()["status"], len(self.calls())), ("applied", 2))
        self.assert_untouched_history()

    def test_a_kill_after_the_checkpoint_commit_is_repaired_by_a_rerun(self):
        path = self.base / "segments.json"
        path.write_text(json.dumps([ONE, TWO]))
        runner = CloudWriterTests.around_git(self, "commit-tree", after="'-p' in args and os.kill(os.getpid(), 9)")
        killed = subprocess.run(self.command(runner=runner, extra=(f"--segments={path}",)), input=b"do it",
                                env=self.env, capture_output=True, timeout=60)
        self.assertEqual((killed.returncode, self.state(), self.refs()), (-9, "submitted", {}), killed.stderr)
        self.assertEqual((self.worktree / "src/a.txt").read_text(), "one\n")
        self.assertEqual((self.run_plan()["status"], len(self.calls())), ("applied", 2))
        self.assert_result()
        self.assert_untouched_history()

    def test_a_handover_records_a_segment_that_was_only_applied(self):
        self.crash(1)
        result = self.handover()
        self.assertEqual((result["status"], len(self.done())), ("handed_over", 1))
        self.assertIn("make two", result["handover"])
        self.assertNotIn("make one", result["handover"])

    def test_a_handover_checks_a_segment_that_was_only_applied_before_it_records_it(self):
        new = self.worktree / "src/new.txt"
        for number, text in ((1, "new\n"), (2, "new\nmore\n")):  # 2 is the last one
            self.crash(number)
            records = self.job.read_bytes(), self.plan.read_bytes()
            for change, undo, status in (
                    (lambda: new.write_text("edited\n"), lambda: new.write_text(text), "worktree_conflict"),
                    (lambda: git(self.worktree, "checkout", "-q", "-B", "elsewhere"),
                     lambda: git(self.worktree, "checkout", "-q", f"af/{FLOW}"), "head_moved")):
                with self.subTest(number=number, status=status):
                    change()
                    self.assertEqual(self.handover()["status"], status)
                    self.assertEqual((self.job.read_bytes(), self.plan.read_bytes(), self.live()), (*records, True))
                    undo()
        self.assertEqual((self.handover()["status"], len(self.done()), self.live()), ("invalid_request", 2, False))

    def test_nothing_is_left_to_hand_over_when_the_last_segment_was_applied(self):
        self.crash(1)
        self.crash(2)
        self.assertEqual(self.handover()["status"], "invalid_request")
        self.assertEqual((self.state(), len(self.done())), ("applied", 2))

    def test_files_of_finished_segments_must_stay_as_they_were_applied(self):
        self.second(fetch="fail")
        self.assertEqual(self.run_plan()["status"], "fetch_failed")
        self.second()
        (self.worktree / "src/new.txt").write_text("edited\n")
        before = self.fingerprint()
        self.assertEqual(self.run_plan()["status"], "worktree_conflict")
        self.assertEqual(self.handover()["status"], "worktree_conflict")
        self.assertEqual((self.fingerprint(), self.state()), (before, "submitted"))
        (self.worktree / "src/new.txt").write_text("new\n")
        git(self.worktree, "add", "src/a.txt")
        self.assertEqual(self.run_plan()["status"], "worktree_conflict")
        git(self.worktree, "reset", "-q")
        self.assertEqual(self.run_plan()["status"], "applied")
        self.assert_result()

    def test_a_failed_apply_of_the_second_segment_keeps_the_first_and_can_be_resumed(self):
        self.second(fetch="fail")
        self.assertEqual(self.run_plan()["status"], "fetch_failed")
        self.second()
        broken = CloudWriterTests.broken_after_apply(self, "matches")
        self.assertEqual(self.run_plan(runner=broken)["status"], "apply_failed")
        self.assertEqual((self.state(), len(self.done())), ("submitted", 1))
        self.assert_result("one\n1\n", "new\n")
        self.assertEqual(self.run_plan()["status"], "applied")
        self.assertEqual((len(self.calls()), len(self.refs())), (2, 2))
        self.assert_result()
        self.assert_untouched_history()

    def test_a_deleted_file_may_become_a_folder_in_the_next_segment(self):
        self.mode(segments={"First": {"work": "rm src/old.txt; echo 1 >> src/a.txt"},
                            "Second": {"work": "mkdir src/old.txt; echo x > src/old.txt/x; git checkout -q HEAD -- src/a.txt"}})
        self.assertEqual(self.run_plan()["status"], "applied")
        self.assertEqual((self.worktree / "src/old.txt/x").read_text(), "x\n")
        self.assert_untouched_history()

    def test_other_content_staged_at_a_deleted_path_is_in_the_way(self):
        for name, path, first, second in (
                ("file to folder", "src/old.txt", "rm src/old.txt", "mkdir src/old.txt; echo x > src/old.txt/x"),
                ("folder to file", "src/locked/keep.txt", "rm src/locked/keep.txt", "echo f > src/locked")):
            with self.subTest(name=name):
                self.mode(segments={"First": {"work": first}, "Second": {"fetch": "fail"}})
                self.assertEqual(self.run_plan()["status"], "fetch_failed")
                self.mode(segments={"Second": {"work": second}})
                other = git(self.worktree, "rev-parse", "HEAD:other.txt")
                same = git(self.worktree, "rev-parse", f"HEAD:{path}")
                for entry in (f"100644,{other},{path}", f"100755,{same},{path}"):
                    git(self.worktree, "update-index", "--cacheinfo", entry)
                    before = self.fingerprint()
                    self.assertEqual((self.run_plan()["status"], self.state()), ("worktree_conflict", "submitted"))
                    self.assertEqual(self.fingerprint(), before)
                git(self.worktree, "reset", "-q")
                self.assertEqual(self.run_plan()["status"], "applied")
                shutil.rmtree(self.worktree / "src")
                git(self.worktree, "checkout", "-q", "--", ".")
                shutil.rmtree(self.job.parent)

    def plan_of(self, *work):
        """Run one segment per command; the last one stays submitted. Every earlier one must have been applied."""
        names = [f"Step {number}" for number in range(len(work) + 1)]
        self.mode(segments={**{name: {"work": text} for name, text in zip(names, work)}, names[-1]: {"fetch": "fail"}})
        result = self.run_plan(*({"title": name, "task": "x"} for name in names))
        self.assertEqual((result["status"], len(self.done())), ("fetch_failed", len(work)), result)

    def assert_conflict(self, change, undo):
        change()
        self.assertEqual((self.handover()["status"], self.state()), ("worktree_conflict", "submitted"))
        undo()

    def test_a_file_that_became_a_folder_does_not_stop_later_segments_or_a_handover(self):
        self.plan_of("rm src/old.txt", "mkdir src/old.txt; echo x > src/old.txt/x", "echo 3 > src/third.txt")
        folder, moved = self.worktree / "src/old.txt", self.base / "moved"
        def link():
            folder.rename(moved)
            folder.symlink_to(moved)
        def unlink():
            folder.unlink()
            moved.rename(folder)
        self.assert_conflict(link, unlink)
        self.assertEqual(self.handover()["status"], "handed_over")

    def test_a_folder_that_became_a_file_does_not_stop_later_segments_or_a_handover(self):
        self.plan_of("echo x >> src/locked/keep.txt", "rm src/locked/keep.txt", "echo f > src/locked", "echo 3 > src/third.txt")
        path, moved = self.worktree / "src/locked", self.base / "moved"
        def link():
            path.rename(moved)
            path.symlink_to(moved)
        def back():
            path.unlink()
            moved.rename(path)
        self.assert_conflict(link, back)
        self.assert_conflict(lambda: path.write_text("edited\n"), lambda: path.write_text("f\n"))
        def folder():
            path.unlink()
            path.mkdir()
        def file():
            path.rmdir()
            path.write_text("f\n")
        self.assert_conflict(folder, file)
        self.assertEqual(self.handover()["status"], "handed_over")

    def test_an_unexpected_folder_in_place_of_a_deleted_file_is_a_conflict(self):
        self.plan_of("rm src/old.txt")
        self.assert_conflict((self.worktree / "src/old.txt").mkdir, (self.worktree / "src/old.txt").rmdir)
        self.assertEqual(self.handover()["status"], "handed_over")

    def test_a_signal_during_an_apply_stops_before_the_next_segment(self):
        runner = CloudWriterTests.around_git(self, "apply", before="os.kill(os.getpid(), 15)")
        result = self.run_plan(runner=runner)
        self.assertEqual((result["status"], len(self.calls()), len(self.done())), ("interrupted", 1, 1), result)
        self.assert_result("one\n1\n", "new\n")
        self.assertEqual(self.run_plan()["status"], "applied")
        self.assert_result()

    def test_a_later_plan_keeps_the_checkpoints_of_the_one_before(self):
        self.assertEqual(self.run_plan(ONE)["status"], "applied")
        old = self.refs()
        git(self.worktree, "add", "src")
        git(self.worktree, "commit", "-qm", "step")
        self.assertEqual(self.run_plan(TWO)["status"], "applied")
        self.assertEqual((len(self.refs()), {**self.refs(), **old}), (2, self.refs()))

    def test_a_record_without_the_new_fields_is_resumed(self):
        self.mode(fetch="fail")
        self.assertEqual(self.run_cloud()["status"], "fetch_failed")
        record = self.record()
        self.assertEqual(record.pop("source"), self.head)
        self.job.write_text(json.dumps(record))
        self.mode()
        self.assertEqual((self.run_cloud()["status"], len(self.calls())), ("applied", 1))
        self.assertEqual(self.refs(), {})

    # --- handover ----------------------------------------------------------------------------

    def test_a_voided_job_never_fetches_its_late_result(self):
        self.second(fetch="running")
        self.assertEqual(self.run_plan(runner=self.out_of_time())["status"], "timeout")
        first = self.handover()
        self.assertEqual((first["status"], self.state()), ("handed_over", "void"), first)
        self.assertEqual(first["files"], ["src/a.txt", "src/new.txt"])
        text = first["handover"]
        for part in ("First", '"src/new.txt"', "Second", "make two", "lost"): self.assertIn(part, text)
        self.second()  # the late result is there now
        before, calls = self.fingerprint(), [len(self.calls(kind)) for kind in ("auth", "cloud", "poll")]
        for run in (self.run_plan, self.run_cloud, lambda: self.run_plan(TWO)):
            self.assertEqual(run()["status"], "voided")
        self.assertEqual((self.fingerprint(), [len(self.calls(kind)) for kind in ("auth", "cloud", "poll")]),
                         (before, calls))
        (self.worktree / "src/a.txt").write_text("the local writer goes on\n")
        git(self.worktree, "commit", "-qam", "local work")
        self.assertEqual(self.handover(), first)

    def test_a_single_task_can_be_handed_over(self):
        for state in ("submitting", "submitted"):
            with self.subTest(state=state):
                self.mode(fetch="fail")
                if not self.job.exists(): self.assertEqual(self.run_cloud()["status"], "fetch_failed")
                self.record(state=state)
                self.assertEqual((self.handover()["status"], self.run_cloud()["status"]), ("handed_over", "voided"))

    def test_handover_refusals(self):
        self.assertEqual(self.handover()["status"], "invalid_request")
        self.assertFalse(self.job.parent.exists())
        self.assertEqual(self.run_cloud()["status"], "applied")
        self.assertEqual(self.handover()["status"], "invalid_request")
        self.record(state="applying")
        self.assertEqual((self.handover()["status"], self.state()), ("apply_failed", "applying"))
        self.record(state="submitted")
        git(self.worktree, "checkout", "-q", "-b", "elsewhere")
        self.assertEqual((self.handover()["status"], self.state()), ("head_moved", "submitted"))
        git(self.worktree, "checkout", "-q", f"af/{FLOW}")
        with open(self.job.with_name("lock")) as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual((self.handover()["status"], self.state()), ("busy", "submitted"))
        self.job.write_text("{")
        self.assertEqual((self.handover()["status"], self.job.read_text()), ("submission_unknown", "{"))

    def test_a_local_writer_of_another_account_finishes_after_the_cloud_quota_ends(self):
        self.start_flow("import sys\nfrom pathlib import Path\n"
                        "text = sys.stdin.read()\n"
                        "finished, _, rest = text.partition('Next step:\\n')\n"
                        "if ('shared\\n' not in finished or '\\n1. First; files: \"src/a.txt\", \"src/new.txt\"\\n' not in finished\n"
                        "        or not rest.startswith('2. Second\\nmake two\\n')):\n"
                        "    sys.exit('the prompt does not say what is finished and what is next')\n"
                        "for name, line in (('src/a.txt', '2'), ('src/new.txt', 'more')):\n"
                        "    with open(name, 'a') as file: file.write(line + '\\n')\n")
        segments = self.base / "segments.json"
        segments.write_text(json.dumps([ONE, TWO]))
        self.second(api_error="You've hit your usage limit")
        cloud = self.dispatch("writer_cloud", "--segments", segments, "--allow-files", "src/")
        self.assertEqual(json.loads(cloud.stdout)["cloud"]["status"], "quota_exhausted", cloud.stderr)
        self.assert_result("one\n1\n", "new\n")
        refused = self.dispatch()
        self.assertEqual((refused.returncode, "handover" in refused.stderr), (2, True), refused.stderr)
        handover = self.handover()
        self.assertEqual(handover["status"], "handed_over")
        local = self.dispatch(prompt="shared\n\n" + handover["handover"])
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assert_result()  # the first segment is there once: it was not done again
        final = subprocess.run(["bash", "-c", 'test "$(cat src/a.txt)" = "$(printf "one\\n1\\n2")" && '
                                              'test "$(cat src/new.txt)" = "$(printf "new\\nmore")"'], cwd=self.worktree)
        self.assertEqual((final.returncode, len(self.calls())), (0, 2))
        self.assert_untouched_history()


if __name__ == "__main__":
    unittest.main()
