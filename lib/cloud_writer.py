"""Run one writer task in a Claude cloud session and apply its patch to a flow worktree.

Everything the cloud returns is untrusted data. Three things must never happen: a secret or more than one
commit is uploaded, a path outside the allow list or half a patch reaches the worktree, a task is sent twice.
"""

import argparse
import base64
import contextlib
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import functools
import hashlib
import json
import math
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unicodedata
import uuid
import zlib

from selection import fetch_quotas
from worktree import validate_flow_id

EXIT_CODES = {"applied": 0, "setup_done": 0, "handed_over": 0, **{status: code for code, status in enumerate((
    "invalid_request", "setup_required", "account_mismatch", "login_expired", "quota_exhausted", "secrets_found",
    "scan_failed", "too_large", "submission_unknown", "pending_job", "busy", "timeout", "fetch_failed",
    "transcript_missing", "cloud_error", "no_export", "integrity_failed", "scope_violation", "head_moved",
    "worktree_conflict", "apply_failed", "snapshot_failed", "interrupted", "internal_error",
    "already_applied", "quota_unavailable", "voided"), 20)}}

MAX_BUNDLE_BYTES = 100_000_000
MAX_PROMPT_BYTES = 100_000  # one argument may hold 128 KiB on Linux
MAX_PATCH_BYTES = 50_000_000
MAX_CHUNKS = 10
NONCE_BYTES = 8
CHUNK_CHARS = 20_000  # cloud command output over 30,000 characters is truncated
SUBMIT_SECONDS = 300
CALL_SECONDS = 300
STATUS_SECONDS = 20
MAX_FETCH_FAILURES = 5
QUOTA_WINDOWS = ("5 hours", "7 days")
QUOTA_MAX_AGE = timedelta(minutes=5)
READ_AT_RE = re.compile(r"(\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):\d\d:\d\d)(?:\.(\d{1,6})(\d*))?"
                        r"(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.ASCII)  # RFC 3339
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
MARKER = "af-cloud-upload"
IDENTITY = {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER") for key, value in (
    ("NAME", "af"), ("EMAIL", "af@localhost"), ("DATE", "2000-01-01T00:00:00Z"))}
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_LFS_SKIP_SMUDGE": "1",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
GIT_OPTIONS = [part for option in (
    "core.hooksPath=/dev/null", "core.fsmonitor=false", "core.protectHFS=true", "core.protectNTFS=true",
    "apply.whitespace=nowarn", "apply.ignoreWhitespace=no",
    "i18n.commitEncoding=UTF-8")  # the snapshot commit must be the same in every repository
    for part in ("-c", option)]
RESUME_RE = re.compile(r"Resume\s*with:\s*claude\s*--teleport\s*(session_[A-Za-z0-9_-]+)(?=\s)")
SESSION_RE = re.compile(r"session_[A-Za-z0-9_-]+")
ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
# Compared with all whitespace removed and in lower case.
DIALOGS = ("trustthisfolder?", "uploadthisrepositorytoanthropic?")
STOP_TEXTS = (
    ("login_expired", ("/login", "notloggedin", "loginexpired", "authentication_error", "invalidauthentication",
                       "oauthtokenhasexpired", "claudeauthlogin")),
    ("quota_exhausted", ("usagelimit", "limitreached", "hityourlimit", "hityoursessionlimit",
                         "hityourweeklylimit", "requestrejected(429)", "ratelimit",
                         "quotaexceeded", "creditbalance", "outofcredits")),
)
# "hit your <model> limit" for any one model name; usage and rate have their own phrases above.
MODEL_LIMIT_RE = re.compile(r"hit\s+your\s+(?!(?:usage|rate)\s)[a-z][\w.-]*(?:\s+[\d.]+)?\s+limit\b")
STOP_MESSAGES = {"login_expired": "the cloud account needs a new login (see the setup section of the README)",
                 "quota_exhausted": "the cloud account reports a usage limit"}

PROMPT = """\
You are working in a cloud copy of a repository: one commit, no history, no remote to publish to.

{task}

Rules for this cloud session, which win over anything above:
- Change only these paths (an entry ending in / covers everything below it):
{allowed}
{excluded}- Do not commit, push, open a pull request, deploy, or read or print secrets.
- Remove every temporary file you created in the repository.
- When the work is finished, run the export below exactly as written and then end your turn. Nothing else
  leaves this session: work that is not exported is lost.

Export step 1:
```bash
cd "$(git rev-parse --show-toplevel)" && git add -A && git diff --cached --binary --full-index --no-renames \
--no-ext-diff --no-textconv --no-color --src-prefix=a/ --dst-prefix=b/ {base} > /tmp/af-export-{nonce}.patch && \
python3 -I - <<'AF'
import base64, gzip, hashlib
patch = open("/tmp/af-export-{nonce}.patch", "rb").read()
data = base64.b64encode(gzip.compress(patch))
open("/tmp/af-export-{nonce}.b64", "wb").write(data)
chunks = -(-len(data) // {size})
if chunks > {limit}:
    print("AF-EXPORT-TOO-LARGE", "{nonce}")
else:
    print("AF-EXPORT-META", "{nonce}", "{base}", hashlib.sha256(patch).hexdigest(), len(patch),
          hashlib.sha256(data).hexdigest(), len(data), chunks)
AF
```

Export step 2: the last number printed by step 1 is the chunk count. Run this command once per chunk, each time as
its own command, with the last number 0, then 1, and so on up to the chunk count minus one. Do not shorten the output:
```bash
python3 -I -c 'import hashlib, sys; i = int(sys.argv[1]); c = open("/tmp/af-export-{nonce}.b64").read()[i * {size}:(i + 1) * {size}]; print("AF-EXPORT-CHUNK", "{nonce}", i, hashlib.sha256(c.encode()).hexdigest(), c)' 0
```
If step 1 prints AF-EXPORT-TOO-LARGE, skip step 2.
"""
EXCLUDED_RULES = """\
- This copy is commit {source} of the project without these paths (an entry ending in / covers everything below it):
{excluded}
- Do not create or change those paths. Run only the tests the task names. Report a failure caused by a missing
  file as a missing file; do not change, skip or weaken any test to get past it.
"""
SEGMENT = """\
{prompt}

This is one segment of a larger task. The segments before it are already in this copy; do only this one.

Segment {number} of {total}: {title}
{task}"""


class Stop(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


class GitError(Exception):
    def __init__(self, command, stderr, code=None):
        super().__init__(f"git {command} failed")
        self.stderr, self.code = stderr, code


class Consent(Exception):
    """The client asked for a consent only a person may give."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Stop("invalid_request", "invalid arguments; see --help")


# --- helpers ---------------------------------------------------------------------------------

def sha256(data):
    return hashlib.sha256(data).hexdigest()

def git_environment(extra=None):
    kept = {name: value for name, value in os.environ.items() if not name.startswith(("GIT_", "GITLEAKS_"))}
    return {**kept, **GIT_ENV, **(extra or {})}

def git(cwd, *args, stdin=b"", env=None):
    result = subprocess.run(["git", *GIT_OPTIONS, "-C", str(cwd), *args], input=stdin, capture_output=True,
                            env=git_environment(env))
    if result.returncode: raise GitError(args[0], result.stderr, result.returncode)
    return result.stdout

def git_text(cwd, *args, **options):
    return os.fsdecode(git(cwd, *args, **options)).strip()

def kill_group(pid):
    for kill in (os.killpg, os.kill):  # the group does not exist until the child has called setsid
        try:
            return kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:  # macOS answers EPERM for a group of zombies
            return None

def run(command, cwd, env, timeout):
    """Run in an own process group, killed on timeout or interruption. Files, not pipes: no orphan can block us."""
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                   start_new_session=True)
        try:
            code = process.wait(timeout=max(timeout, 0.01))
        except BaseException:
            kill_group(process.pid)
            process.wait()
            raise
        texts = []
        for stream in (stdout, stderr):
            stream.seek(0)
            texts.append(stream.read().decode(errors="replace"))
        return code, *texts

def write_private(path, data):
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    sync_directory(path.parent)

def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

def linked_lock(path, other=""):
    return Stop("invalid_request", *printable([f"the lock file {path} is a symlink, which af does not follow: "
                                               f"remove the symlink{other}"]))

BUSY = "a cloud run or a local writer of this flow is active: wait for it, or stop it first"

@contextlib.contextmanager
def lock(path, message, other=""):
    """Hold the lock and yield its descriptor. A process that inherits it keeps the lock until it has closed it, too."""
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        if error.errno != errno.ELOOP: raise
        raise linked_lock(path, other) from None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("busy", message) from None
        # Cleanup may have unlinked the file between open and flock.
        try:
            if not os.path.samestat(os.fstat(descriptor), os.stat(path, follow_symlinks=False)):
                raise Stop("busy", message)
        except OSError:
            raise Stop("busy", message) from None
        yield descriptor
    finally:
        os.close(descriptor)

def squeeze(text):
    return "".join(ANSI_RE.sub(" ", text).split()).lower()

def classify(text, prompt=""):
    """Return login_expired, quota_exhausted or None. A phrase the task itself uses proves nothing."""
    limits = tuple(map(squeeze, MODEL_LIMIT_RE.findall(ANSI_RE.sub(" ", text).lower())))
    text, prompt = squeeze(text), squeeze(prompt)
    for status, phrases in STOP_TEXTS:
        if status == "quota_exhausted": phrases += limits
        if any(phrase in text and phrase not in prompt for phrase in phrases): return status
    return None

def home():
    path = os.environ.get("HOME", "")
    if not os.path.isabs(path): raise Stop("invalid_request", "HOME must be an absolute path")
    return Path(path)

def config_dir():
    return home() / ".claude-cloud"

def client_environment():
    names = ("HOME", "PATH", "USER", "LANG", "LC_ALL", "TERM", "TMPDIR")
    return {"TERM": "xterm-256color", **{name: os.environ[name] for name in names if name in os.environ},
            "CLAUDE_CONFIG_DIR": str(config_dir())}


# --- allow list and excluded paths -----------------------------------------------------------

def safe_components(path):
    return all(part not in ("", ".", "..") and part.lower() != ".git" for part in path.split("/"))

def check_allow_list(entries, option="--allow-files"):
    for entry in entries:
        try:
            entry.encode()
        except UnicodeEncodeError:
            raise Stop("invalid_request", f"{option} entries must be UTF-8") from None
        if "\0" in entry or "\n" in entry or not safe_components(entry.removesuffix("/")):
            raise Stop("invalid_request", f"{option} takes repo-relative files, or directories ending in /, "
                                          "without empty, '.', '..' or .git components")
    return sorted(set(entries))

def covered(path, entries):
    return any(path.startswith(entry) if entry.endswith("/") else path == entry for entry in entries)

def allowed(path, entries):
    return safe_components(path) and covered(path, entries)

@functools.lru_cache(maxsize=None)
def folded(path):
    def fold(part): return unicodedata.normalize("NFD", unicodedata.normalize("NFD", part).casefold())
    return tuple(map(fold, path.removesuffix("/").split("/")))

def overlaps(one, other):
    """Say whether one path is the other or lies below it, for a file system that ignores case and Unicode form."""
    one, other = folded(one), folded(other)
    shared = min(len(one), len(other))
    return one[:shared] == other[:shared]

def tree_entries(repo, tree):
    """Return {path: "mode type object"} of every file in a tree."""
    entries = {}
    for entry in git(repo, "ls-tree", "-r", "-z", "--full-tree", tree).split(b"\0")[:-1]:
        details, _, name = entry.partition(b"\t")
        entries[os.fsdecode(name)] = details.decode()
    return entries

def check_excluded(tree, entries, excluded):
    """Refuse a list that does not name exactly which paths of HEAD, given as tree_entries, stay here."""
    for entry in excluded:
        if any(overlaps(entry, other) for other in entries):
            raise Stop("invalid_request", f"--exclude-files {entry} overlaps an --allow-files entry")
        if tree.get(entry, "").startswith("120000 "):
            raise Stop("invalid_request", f"--exclude-files {entry} is a symlink in HEAD")
        module = next((path for path in parents(entry) if tree.get(path, "").startswith("160000 ")), None)
        if module:
            raise Stop("invalid_request", f"--exclude-files {entry} is not a path of HEAD: a submodule is one entry in "
                                          "HEAD, its files are not part of this repo and are not uploaded; name it as "
                                          f"`{module}`, without a trailing /; --allow-files must "
                                          "then not contain the submodule or a path below it")
        if not any(covered(path, [entry]) for path in tree):
            raise Stop("invalid_request", f"--exclude-files {entry} is not in HEAD; the spelling must be exact and a "
                                          "directory must end in /")
    if any(overlaps(path, entry) and not covered(path, excluded) for entry in excluded for path in tree):
        raise Stop("invalid_request", "--exclude-files is ambiguous: HEAD has another path that differs from an entry "
                                      "only in case or Unicode form")

def printable(entries):
    return [entry.encode(errors="replace").decode() for entry in entries]


# --- job record ------------------------------------------------------------------------------

def is_text_list(value):
    return isinstance(value, list) and all(isinstance(entry, str) for entry in value)

class Job:
    def __init__(self, directory):
        self.path = self.file = directory / "job.json"  # file: where the record is, so that a message names it
        self.kept = directory / "job.previous.json"  # the finished job, until the next one has a session
        self.spare = directory / "job.spare.json"  # the way back from applied; no record, nothing reads it
        self.record = {}

    def load(self):
        """Read the record, without one the kept record; anything unreadable counts as a submission nobody can account
        for."""
        self.file = self.path if present(self.path) else self.kept
        try:
            text = self.file.read_bytes()
        except FileNotFoundError:
            return
        try:
            record = json.loads(text)
            state = record["state"]
            known = state in ("submitting", "applying", "void") or (
                state == "applied" and isinstance(record["request"], str)) or (
                state == "submitted" and SESSION_RE.fullmatch(record["session"])
                and all(isinstance(record[key], str) for key in ("nonce", "head", "base", "request")))
            known = known and all(is_text_list(record.get(key, [])) for key in ("excluded", "files")) and all(
                isinstance(record.get(key, ""), str) for key in ("source", "checkpoint", "patch_sha256"))
            known = known and (state == "applied" or self.file == self.path)
        except (ValueError, KeyError, TypeError):
            known = False
        self.record = record if known else {"state": "submitting"}

    @property
    def state(self):
        return self.record.get("state")

    def save(self, **changes):
        self.record = {**self.record, **changes}
        self.file = self.path
        write_private(self.path, json.dumps(self.record, indent=1).encode())

    def keep(self):
        """Keep the record of a finished job while the next submission may still turn out to be none."""
        if self.state == "applied": write_private(self.kept, json.dumps(self.record, indent=1).encode())

    def prepare_unapply(self):
        write_private(self.spare, json.dumps(self.record, indent=1).encode())

    def unapply(self):
        """Go back from applied to the record prepare_unapply wrote, by a rename alone: the disk may be full."""
        os.replace(self.spare, self.path)
        self.record = {**self.record, "state": "applying"}
        sync_directory(self.path.parent)

    def forget(self):
        """Drop a submission that did not happen: the finished job before it counts again."""
        self.record = {}
        if present(self.kept): os.replace(self.kept, self.path)
        else: self.path.unlink(missing_ok=True)
        sync_directory(self.path.parent)


# --- segments --------------------------------------------------------------------------------

def valid_segments(segments):
    def text(value):
        return isinstance(value, str) and bool(value.strip()) and "\0" not in value and value.encode() is not None
    try:
        return isinstance(segments, list) and bool(segments) and all(
            isinstance(segment, dict) and segment.keys() == {"title", "task"} and all(map(text, segment.values()))
            and segment["title"].splitlines() == [segment["title"]] for segment in segments)
    except UnicodeEncodeError:
        return False

def read_segments(path):
    try:
        segments = json.loads(Path(path).read_bytes())
    except (OSError, ValueError, RecursionError):
        segments = None
    if not valid_segments(segments):
        raise Stop("invalid_request", '--segments must name a readable JSON file: a list of {"title", "task"}, both '
                                      "non-empty text, the title on one line")
    return segments

def save_plan(directory, plan, name="plan.json"):
    write_private(directory / name, json.dumps(plan, indent=1).encode())

PREVIOUS_PLAN = "plan.previous.json"

def load_plan(directory, name="plan.json"):
    """Return the plan or None; one that cannot be read may hold finished work, so it stops everything."""
    path = directory / name
    try:
        plan = json.loads(path.read_bytes())
        done, segments = plan["done"], plan["segments"]
        if (all(isinstance(plan[key], str) for key in ("request", "head")) and valid_segments(segments)
                and isinstance(done, list) and len(done) <= len(segments)
                and all(entry["title"] == segment["title"] and is_text_list(entry["files"])
                        and all(isinstance(entry[key], str) for key in ("checkpoint", "patch_sha256"))
                        for entry, segment in zip(done, segments))):
            return plan
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    raise Stop("pending_job", f"the segment plan is damaged: inspect it, then move {path} away. Nothing was sent")

def unfinished(plan):
    return bool(plan) and len(plan["done"]) < len(plan["segments"])

def step_requests(plan):
    return [sha256(json.dumps([plan["request"], number]).encode()) for number in range(len(plan["segments"]))]

def binding_plan(directory, job):
    """Return the plan. One that was never sent does not count, but the finished one it was to replace still does: a
    kill can leave a plan whose first segment has no job record."""
    plan = load_plan(directory)
    if plan and not plan["done"] and job.record.get("request") != step_requests(plan)[0]:
        return load_plan(directory, PREVIOUS_PLAN)
    return plan

def with_applied(job, plan):
    """Return the plan with its current segment done if the job record says it was applied, else None."""
    if not unfinished(plan) or job.state != "applied": return None
    number = len(plan["done"])
    if job.record["request"] != step_requests(plan)[number]: return None
    return {**plan, "done": [*plan["done"], {"title": plan["segments"][number]["title"], **{
        key: job.record[key] for key in ("checkpoint", "patch_sha256", "files")}}]}

def record_done(directory, job, plan):
    """Save the current segment as done if it was applied; return the plan as it is then."""
    applied = with_applied(job, plan)
    if applied: save_plan(directory, applied)
    return applied or plan

def shown_files(plan):
    names = {path for entry in plan["done"] for path in entry["files"]}
    return [os.fsencode(path).decode(errors="replace") for path in sorted(names)]

def is_live(job, plan):
    return job.state in ("submitting", "submitted", "applying") or (job.state != "void" and unfinished(plan))

def cloud_work_is_live(directory):
    """Say whether the records name cloud work that a local writer has to wait for."""
    job = Job(directory)
    job.load()
    if job.state == "void": return False
    try:
        return is_live(job, binding_plan(directory, job))
    except Stop:
        return True

def real_job_directory(directory, create=True):
    """Stop when .af, its cloud folder or the flow's folder in it is a symlink or anything else but a directory: two
    flows could share one record. Return whether all three are there, which create makes sure of."""
    for path in (directory.parents[1], directory.parent, directory):
        if create:
            with contextlib.suppress(FileExistsError): path.mkdir(mode=0o700 if path == directory else 0o777)
        mode = directory_mode(path)
        if mode is None: return False
        if mode is False:
            raise Stop("invalid_request", *printable([f"{path} is not a real directory, and af does not follow a "
                                                       "symlink there: move it away"]))
    return True

@contextlib.contextmanager
def no_cloud_work(directory):
    """Keep cloud runs, handovers and other local writers of the flow out while a local writer works; stop when there
    is cloud work. Yield the descriptor of the lock."""
    real_job_directory(directory)
    with lock(directory / "lock", "a cloud run or another local writer of this flow is active: wait for it, or stop it "
                                  "first") as descriptor:
        if cloud_work_is_live(directory): raise Stop("pending_job", "the flow has unfinished cloud work")
        yield descriptor


# --- account ---------------------------------------------------------------------------------

def check_account(account, deadline):
    """Return the email and the team name of the login, the name unchecked. Both stay in memory: never print or
    store them."""
    with tempfile.TemporaryDirectory(prefix="af-cloud-") as empty:
        try:
            _, stdout, _ = run(["claude", "auth", "status", "--json"], empty, client_environment(),
                               min(60, deadline - time.monotonic()))
        except FileNotFoundError:
            raise Stop("setup_required", "the claude executable is not on PATH") from None
        except subprocess.TimeoutExpired:
            raise Stop("timeout", "claude auth status did not answer in time") from None
    try:
        status = json.loads(stdout)
    except ValueError:
        status = None
    if not isinstance(status, dict): raise Stop("account_mismatch", "claude auth status gave no readable answer")
    if status.get("loggedIn") is not True: raise Stop("login_expired", STOP_MESSAGES["login_expired"])
    email = status.get("email")
    if (status.get("authMethod") != "claude.ai" or status.get("apiProvider") != "firstParty"
            or not isinstance(email, str) or email.rpartition("@")[0] != account):
        raise Stop("account_mismatch", "the cloud login is not the configured account on a claude.ai subscription")
    return email, status.get("orgName")

def check_quota(email, team, ceiling):
    """Stop unless magpie recently saw exactly this login and team below the ceiling in both windows. Unlike the
    selection of local candidates, unknown means no here, and purchased credits do not count."""
    def refuse(reason):
        raise Stop("quota_unavailable", f"{reason}; nothing was sent")
    if not isinstance(team, str) or not team: refuse("claude auth status names no team for the cloud login")
    try:
        rows = [row for row in fetch_quotas() if isinstance(row, dict) and row.get("provider") == "claude"
                and isinstance(row.get("user"), str) and row["user"].partition(" \u00b7 ")[::2] == (email, team)]
    except Stop:  # a signal
        raise
    except Exception:
        refuse("the quota list could not be read")
    if len(rows) != 1:
        refuse(f"the quota list has {len(rows)} rows for the cloud account instead of one; the account must be in magpie")
    row, = rows
    if any(row.get(key) not in (None, False) for key in ("readError", "error")):
        refuse("the quota of the cloud account could not be read just now")
    now = datetime.now(timezone.utc)
    try:  # before Python 3.11 fromisoformat knows no Z and only 3 or 6 digits of a second
        seconds, digits, beyond, offset = READ_AT_RE.fullmatch(row.get("readAt")).groups(default="")
        age = now - datetime.fromisoformat(f"{seconds}.{digits:0<6}{offset.replace('Z', '+00:00')}")
    except (AttributeError, TypeError, ValueError):
        refuse("the quota list does not say when the quota of the cloud account was read")
    # Digits beyond microseconds are cut, so the true age is a little less: 0 would be a time in the future.
    if not timedelta(microseconds=bool(beyond.strip("0"))) <= age <= QUOTA_MAX_AGE:
        refuse("the quota of the cloud account was not read within the last 5 minutes")
    windows = row.get("windows") if isinstance(row.get("windows"), list) else []
    for name in QUOTA_WINDOWS:
        used = [window.get("used") for window in windows if isinstance(window, dict) and window.get("name") == name]
        if len(used) != 1 or isinstance(used[0], bool) or not isinstance(used[0], (int, float)) or not used[0] >= 0:
            refuse(f"the quota list has no usable value for the {name} window of the cloud account")
        if used[0] >= ceiling:
            refuse(f"the cloud account has used {used[0]}% of its {name} window; the ceiling is {ceiling:g}%")


# --- snapshot --------------------------------------------------------------------------------

def present(path):
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True

def check_config_loops():
    """Stop when a symlink loop hides where a config folder is; realpath does not report it."""
    for folder in (home() / ".claude", config_dir()):
        try:
            os.stat(folder)
        except OSError as error:  # a missing folder or a dangling symlink is fine
            if error.errno != errno.ELOOP: continue
            raise Stop("invalid_request", *printable([f"the config folder {folder} cannot be checked: its symlink "
                                                      "cannot be followed and must be repaired"])) from None

def is_git_directory(folder):
    """Also true for the administrative directory of a linked worktree, which has no objects of its own."""
    return present(folder / "HEAD") and ((folder / "commondir").is_file() or all(
        (folder / name).is_dir() for name in ("objects", "refs")))

OTHER_PLACE = " or choose another path with AF_CLOUD_UPLOAD_DIR"

def lock_path(upload):
    return upload.with_name(f"{upload.name}.lock")

def upload_conflict(place):
    """Return (folder, reason) when a resolved path may not hold the upload, else None."""
    for folder in (home() / ".claude", config_dir()):
        entry = os.path.join(os.path.realpath(home()), folder.name)
        if any(overlaps(place, real) for real in (entry, os.path.realpath(folder))):
            return folder, "Claude Code refuses to upload from its own configuration directory or a folder around it"
    for folder in Path(place).parents:
        if present(folder / ".git") or is_git_directory(folder):
            return folder, "that is another git repository, and a folder in another repository could mix the two"
    return None

def upload_directory():
    """Return the upload path with its parents resolved; stop when the client or git would not keep it apart."""
    configured = os.environ.get("AF_CLOUD_UPLOAD_DIR")
    path = Path(configured) if configured else home() / ".local/share/af/cloud-upload/repo"
    if not path.is_absolute(): raise Stop("invalid_request", "AF_CLOUD_UPLOAD_DIR must be an absolute path")
    check_config_loops()
    shown, target = configured or str(path), os.path.realpath(path)
    # The lock file is made beside this entry, also when the entry itself is a symlink to somewhere else.
    entry = target if path.name in ("", "..") else os.path.join(os.path.realpath(path.parent), path.name)
    advice = ("unset AF_CLOUD_UPLOAD_DIR or set it" if configured else "set AF_CLOUD_UPLOAD_DIR") + (
        " to an absolute path outside ~/.claude, ~/.claude-cloud and every git repository")
    try:
        with contextlib.suppress(FileNotFoundError, NotADirectoryError): os.stat(path)  # finds symlink loops
        conflict = upload_conflict(target) or upload_conflict(entry)
    except OSError:
        raise Stop("invalid_request", *printable([f"the upload directory {shown} cannot be checked: a folder in it is "
                                                  f"not readable or a symlink points to itself; {advice}"])) from None
    if conflict:
        folder, reason = conflict
        resolved = f" (which is {target})" if target != shown else ""
        raise Stop("invalid_request", *printable([f"the upload directory {shown}{resolved} conflicts with {folder}: "
                                                  f"{reason}; {advice}"]))
    if lock_path(Path(entry)).is_symlink(): raise linked_lock(lock_path(Path(entry)), OTHER_PLACE)
    return Path(entry)

def clear_upload(path):
    """Empty the directory if this script filled it. The marker goes last, so a crash here can be cleaned later."""
    marker = path / ".git" / MARKER
    if path.is_symlink() or not path.is_dir():
        raise Stop("snapshot_failed", f"{path} is not a real directory")
    if not any(path.iterdir()): return
    if (path / ".git").is_symlink() or marker.is_symlink() or not marker.is_file():
        raise Stop("snapshot_failed", f"{path} holds files af did not put there; move them away")
    for folder, kept in ((path, path / ".git"), (path / ".git", marker)):
        for entry in folder.iterdir():
            if entry == kept: continue
            if entry.is_dir() and not entry.is_symlink(): shutil.rmtree(entry)
            else: entry.unlink()
    marker.unlink()
    (path / ".git").rmdir()

@contextlib.contextmanager
def upload_slot():
    """Hold the one consented upload path, empty at both ends."""
    path = upload_directory()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(lock_path(path), "another cloud submission is using the upload directory", OTHER_PLACE):
        if not path.is_symlink(): path.mkdir(mode=0o700, exist_ok=True)
        clear_upload(path)
        path.chmod(0o700)
        try:
            yield path
        finally:
            clear_upload(path)

def new_repository(path, object_format="sha1"):
    (path / ".git").mkdir()
    (path / ".git" / MARKER).touch()
    git(path, "init", "-q", "--template=", f"--object-format={object_format}", "--initial-branch=main")

def snapshot_commit(repo, tree, env=None):
    return git_text(repo, "commit-tree", tree, "-m", "Snapshot", env={**IDENTITY, **(env or {})})

def commit_tree(repo, tree):
    commit = snapshot_commit(repo, tree)
    git(repo, "update-ref", "refs/heads/main", commit, env=IDENTITY)
    return commit

def one_file_repository(path, name, data):
    new_repository(path)
    blob = git_text(path, "hash-object", "-w", "--stdin", stdin=data)
    return commit_tree(path, git_text(path, "mktree", stdin=f"100644 blob {blob}\t{name}\n".encode()))

def uploaded_tree(repo, head, excluded, env=None):
    """Fill the index with head minus the excluded paths; return that tree."""
    git(repo, "read-tree", head, env=env)
    if not excluded: return git_text(repo, "rev-parse", f"{head}^{{tree}}")
    left_out = [os.fsencode(path) + b"\0" for path in tree_entries(repo, head) if covered(path, excluded)]
    git(repo, "update-index", "-z", "--force-remove", "--stdin", stdin=b"".join(left_out), env=env)
    return git_text(repo, "write-tree", env=env)

def build_snapshot(source, path, head, excluded):
    """Fill path with one parentless commit whose tree is head's without the excluded paths; return the commit."""
    new_repository(path, git_text(source, "rev-parse", "--show-object-format"))
    alternates = path / ".git/objects/info/alternates"
    alternates.parent.mkdir(exist_ok=True)
    alternates.write_bytes(git(source, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
    tree = uploaded_tree(path, head, excluded)
    commit = commit_tree(path, tree)
    git(path, "repack", "-q", "-a", "-d")
    alternates.unlink()
    git(path, "reset", "-q", "--hard", env=IDENTITY)

    reachable = {line.split()[0] for line in git(path, "rev-list", "--objects", "--all").splitlines()}
    present = set(git(path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split())
    if (git_text(path, "rev-list", "--all", "--parents") != commit or git(path, "remote")
            or git_text(path, "rev-parse", "HEAD", "HEAD^{tree}").split() != [commit, tree]
            or reachable != present or git(path, "status", "--porcelain", "--ignored")):
        raise Stop("snapshot_failed", "the snapshot is not one clean commit equal to HEAD")
    expected = {name: entry for name, entry in tree_entries(source, head).items() if not covered(name, excluded)}
    if tree_entries(path, "HEAD") != expected:
        raise Stop("snapshot_failed", "the snapshot is not HEAD without the excluded paths")
    return commit

def check_size(repo, work):
    bundle = work / "size.bundle"
    git(repo, "bundle", "create", "-q", str(bundle), "HEAD")
    size = bundle.stat().st_size
    bundle.unlink()
    if size > MAX_BUNDLE_BYTES:
        raise Stop("too_large", f"the snapshot is {size} bytes compressed; the limit is {MAX_BUNDLE_BYTES}")

def scan(repo, work, what, deadline):
    """Strict gitleaks run over the only commit of repo; nothing inside the repo can switch it off."""
    folder = Path(tempfile.mkdtemp(dir=work))
    bare, config, report, empty = (folder / name for name in ("bare", "config.toml", "report.json", "empty"))
    git(folder, "clone", "-q", "--bare", "--template=", str(repo), str(bare))
    (bare / "info").mkdir(exist_ok=True)
    (bare / "info/attributes").write_text("* !diff\n")
    config.write_text("[extend]\nuseDefault = true\n")
    empty.mkdir()  # gitleaks also reads ignore files from its current directory
    command = ["gitleaks", "git", str(bare), "--config", str(config), "--ignore-gitleaks-allow", "--log-opts=--all",
               "--redact", "--no-banner", "--no-color", "--exit-code", "42", "--report-format", "json",
               "--report-path", str(report)]
    try:
        code, stdout, stderr = run(command, empty, git_environment(), deadline - time.monotonic())
        findings = json.loads(report.read_bytes())
    except FileNotFoundError:
        raise Stop("scan_failed", f"gitleaks is missing or wrote no report for the {what}") from None
    except (subprocess.TimeoutExpired, ValueError, OSError):
        raise Stop("scan_failed", f"the gitleaks run over the {what} did not finish with a readable report") from None
    # gitleaks exits 0 after "0 commits scanned." when its own git call failed.
    counts = re.findall(r"(\d+) commits scanned", ANSI_RE.sub("", f"{stdout}\n{stderr}"))
    if code not in (0, 42) or counts != ["1"] or not isinstance(findings, list) or bool(findings) != (code == 42):
        raise Stop("scan_failed", f"the gitleaks run over the {what} cannot be trusted")
    if findings: raise Stop("secrets_found", f"gitleaks reports {len(findings)} finding(s) in the {what}; nothing was sent")
    shutil.rmtree(folder)


# --- submission ------------------------------------------------------------------------------

def start_client(command, cwd, env):
    """Fork the client on a new terminal; the caller has SIGNALS blocked."""
    pid, terminal = pty.fork()
    if pid: return pid, terminal
    try:
        for number in SIGNALS: signal.signal(number, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 400, 0, 0))  # wide: no line may wrap
        os.chdir(cwd)
        os.execvpe(command[0], command, env)
    finally:
        os._exit(127)

def submit(prompt, model, repo, job, deadline):
    """Start the client once and record the session as soon as it is printed."""
    pid = terminal = session = None
    output = b""
    end = min(deadline, time.monotonic() + SUBMIT_SECONDS)
    quoted = squeeze(prompt)
    dialogs = [phrase for phrase in DIALOGS if phrase not in quoted]
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        try:
            pid, terminal = start_client(["claude", "--model", model, "--cloud", prompt], repo, client_environment())
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)
        closed = False
        while not closed and time.monotonic() < end:
            if not select.select([terminal], [], [], min(1, max(end - time.monotonic(), 0)))[0]: continue
            try:
                data = os.read(terminal, 65536)
            except OSError:  # Linux: the last client process closed the terminal
                data = b""
            closed = not data
            output += data
            # Whitespace must follow an id, so one cut by the read buffer is never recorded.
            text = ANSI_RE.sub(" ", output.decode(errors="replace")) + ("\n" if closed else "")
            found = set(RESUME_RE.findall(text))
            if len(found) > 1:
                job.save(state="submitting", session=None)
                raise Stop("submission_unknown", unknown_message(job))
            if found and not session:
                session, = found
                job.save(state="submitted", session=session)
                end = min(deadline, time.monotonic() + 30)  # the client only has to exit now
            if not session and "createdcloudsession" not in squeeze(text) and any(
                    phrase in squeeze(text) for phrase in dialogs):
                raise Consent
    finally:
        if pid:
            kill_group(pid)
            if terminal is not None: os.close(terminal)  # before waiting: macOS drains the terminal on exit
            os.waitpid(pid, 0)
    if not session:
        status = classify(output.decode(errors="replace"), prompt) or "submission_unknown"
        raise Stop(status, f"{STOP_MESSAGES[status]}; {unknown_message(job)}" if status in STOP_MESSAGES
                   else unknown_message(job))

def unknown_message(job):
    return ("it is not known whether a cloud session was created, so af will not submit again: check "
            f"https://claude.ai/code, then move {job.file} away")

def full_prompt(task, entries, excluded, source, base, nonce, name="the prompt"):
    """Return the complete text for one session, or stop when it is over the limit."""
    allow_list, exclude_list = ("\n".join(f"- {entry}" for entry in paths) for paths in (entries, excluded))
    rules = EXCLUDED_RULES.format(source=source, excluded=exclude_list) if excluded else ""
    full = PROMPT.format(task=task, allowed=allow_list, excluded=rules, base=base, nonce=nonce,
                         size=CHUNK_CHARS, limit=MAX_CHUNKS)
    if len(full.encode()) > MAX_PROMPT_BYTES: raise Stop("too_large", f"{name} is over {MAX_PROMPT_BYTES} bytes")
    return full

def prepare_and_submit(args, root, prompt, entries, excluded, job, plan, request, head, source, login, deadline):
    nonce = secrets.token_hex(NONCE_BYTES)
    try:
        with upload_slot() as repo, tempfile.TemporaryDirectory(prefix="af-cloud-") as temporary:
            work = Path(temporary)
            base = build_snapshot(root, repo, source, excluded)
            full = full_prompt(prompt, entries, excluded, source, base, nonce)
            check_size(repo, work)
            scan(repo, work, "snapshot", deadline)
            message = work / "prompt"
            message.mkdir()
            one_file_repository(message, "prompt.txt", full.encode())
            scan(message, work, "prompt", deadline)
            if check_account(args.account, deadline) != login:  # the scans take time: look again
                raise Stop("account_mismatch", "the cloud login changed during the scans; nothing was sent")
            check_quota(*login, args.quota_ceiling)
            if time.monotonic() >= deadline: raise Stop("timeout", "no time left before the submission; nothing was sent")
            directory, starts = job.path.parent, bool(plan) and not plan["done"]
            if starts:
                finished = binding_plan(directory, job)
                if finished: save_plan(directory, finished, PREVIOUS_PLAN)
                else: (directory / PREVIOUS_PLAN).unlink(missing_ok=True)  # of a plan somebody moved away
            if plan: save_plan(directory, plan)  # first, so no submitted segment is without its plan
            job.keep()
            job.record = {}
            job.save(state="submitting", session=None, nonce=nonce, head=head, source=source, base=base,
                     request=request, excluded=excluded)
            try:
                submit(full, args.model, repo, job, deadline)
            except Consent:  # raised after the client is dead: nothing was sent
                job.forget()
                if starts and finished: os.replace(directory / PREVIOUS_PLAN, directory / "plan.json")
                elif starts: (directory / "plan.json").unlink()
                raise Stop("setup_required", "the client asked for a consent; run `python3 lib/cloud_writer.py setup` "
                                             "in a terminal once") from None
            if starts: (directory / PREVIOUS_PLAN).unlink(missing_ok=True)
    except (GitError, OSError) as error:
        if job.state in ("submitting", "submitted"): raise
        raise Stop("snapshot_failed", f"the snapshot could not be built: {type(error).__name__}") from None


# --- waiting ---------------------------------------------------------------------------------

def fetch_transcript(job, directory, deadline):
    """Fetch the transcript once. Return its text, or None when the call failed and may be repeated."""
    session = job.record["session"]
    projects = config_dir() / "projects"
    name = f"af-cloud-poll-{secrets.token_hex(8)}"
    with tempfile.TemporaryDirectory(prefix="af-cloud-") as temporary:
        empty = Path(temporary, name)
        empty.mkdir()
        local = None
        try:
            code, stdout, stderr = run(
                ["claude", "--setting-sources", "user", "--teleport", session, "-p", "/cost", "--output-format", "json"],
                empty, client_environment(), min(CALL_SECONDS, deadline - time.monotonic()))
            if code:
                if "sessionnotfound" in squeeze(stderr):
                    raise Stop("fetch_failed", "the cloud session was not found under this account")
                status = classify(stderr)
                if status: raise Stop(status, STOP_MESSAGES[status])
                return None
            try:
                local = str(uuid.UUID(json.loads(stdout)["session_id"]))  # becomes part of a path
            except (ValueError, KeyError, TypeError, AttributeError):
                return None
            source = next(projects.glob(f"*/{local}.jsonl"), None)
            if source is None: raise Stop("transcript_missing", "the client reported success but wrote no transcript")
            data = source.read_bytes()
            write_private(directory / "transcript.jsonl", data)
            return data.decode(errors="replace")
        except subprocess.TimeoutExpired:
            return None
        finally:
            if local:
                for copy in projects.glob(f"*/{local}.jsonl"): copy.unlink()
            for folder in projects.glob(f"*{name}"): shutil.rmtree(folder, ignore_errors=True)

def message_text(content):
    if isinstance(content, str): return content
    if not isinstance(content, list): return ""
    return "\n".join(item["text"] for item in content if isinstance(item, dict) and isinstance(item.get("text"), str))

def transcript_lines(text):
    """Return the (type, line, message) of every main-chain message, skipping whatever is malformed."""
    found = []
    for raw in text.split("\n"):
        try:
            line = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(line, dict) and not line.get("isSidechain") and isinstance(line.get("message"), dict):
            found.append((line.get("type"), line, line["message"]))
    return found

def finished(lines, transcript):
    """Say whether the cloud ended its turn; stop when its last word is an API error."""
    for kind, line, message in reversed(lines):
        if kind != "assistant": continue
        text = message_text(message.get("content"))
        synthetic = message.get("model") == "<synthetic>"
        if synthetic and text.strip() == "No response requested.": continue  # written by each local fetch
        if synthetic or line.get("isApiErrorMessage"):
            status = classify(text) or "cloud_error"
            raise Stop(status, f"the cloud session ended with an API error; see {transcript}")
        return message.get("stop_reason") == "end_turn"
    return False

def wait_for_result(job, directory, deadline, fresh):
    try:
        interval = max(float(os.environ.get("AF_CLOUD_POLL_SECONDS", 30)), 0.01)
    except ValueError:
        raise Stop("invalid_request", "AF_CLOUD_POLL_SECONDS must be a number") from None
    failures = 0
    while True:
        if fresh: time.sleep(max(min(interval, deadline - time.monotonic()), 0))
        fresh = True
        if time.monotonic() >= deadline:
            raise Stop("timeout", "the cloud session is still running; the same command later fetches its result")
        text = fetch_transcript(job, directory, deadline)
        if text is None:
            failures += 1
            if failures == MAX_FETCH_FAILURES and time.monotonic() < deadline:
                raise Stop("fetch_failed", f"{failures} fetches in a row failed; the same command later tries again")
            continue
        failures = 0
        lines = transcript_lines(text)
        if finished(lines, directory / "transcript.jsonl"): return lines


# --- export ----------------------------------------------------------------------------------

def read_export(lines, nonce, base):
    """Return the patch bytes from the last export in the tool output of the transcript."""
    meta, chunks, damaged, too_large = None, {}, False, False
    for kind, _, message in lines:
        content = message.get("content")
        if kind != "user" or not isinstance(content, list): continue
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "tool_result": continue
            for row in message_text(item.get("content")).split("\n"):
                fields = row.strip().split(" ")
                if fields[1:2] != [nonce]: continue
                if not row.isascii(): damaged = True
                if fields[0] == "AF-EXPORT-TOO-LARGE":
                    too_large = True
                elif fields[0] == "AF-EXPORT-META":
                    meta, chunks, damaged, too_large = fields[2:], {}, False, False
                elif fields[0] == "AF-EXPORT-CHUNK" and meta:
                    index, body = fields[2:3], fields[3:]
                    if not index or len(body) != 2 or chunks.setdefault(index[0], body) != body: damaged = True
    if too_large: raise Stop("too_large", f"the result needs more than {MAX_CHUNKS} export chunks")
    if meta is None: raise Stop("no_export", "the cloud session ended without an export")

    bad = Stop("integrity_failed", "the exported result is incomplete or damaged")
    if damaged or len(meta) != 6 or not all(re.fullmatch(r"\d{1,9}", meta[i], re.ASCII) for i in (2, 4, 5)): raise bad
    patch_sha, patch_length, data_sha, data_length, count = (
        meta[1], int(meta[2]), meta[3], int(meta[4]), int(meta[5]))
    if meta[0] != base or not 1 <= count <= MAX_CHUNKS or set(chunks) != {str(i) for i in range(count)}: raise bad
    parts = [chunks[str(i)] for i in range(count)]
    data = "".join(part for _, part in parts).encode()
    if (any(sha256(part.encode()) != digest for digest, part in parts)
            or any(len(part) != CHUNK_CHARS for _, part in parts[:-1]) or not 0 < len(parts[-1][1]) <= CHUNK_CHARS
            or len(data) != data_length or sha256(data) != data_sha): raise bad
    try:
        inflater = zlib.decompressobj(wbits=31)
        patch = inflater.decompress(base64.b64decode(data, validate=True), MAX_PATCH_BYTES + 1)
    except (ValueError, zlib.error):
        raise bad from None
    if (len(patch) > MAX_PATCH_BYTES or not inflater.eof or inflater.unused_data
            or len(patch) != patch_length or sha256(patch) != patch_sha): raise bad
    if not patch: raise Stop("no_export", "the cloud session changed nothing")
    return patch


# --- verification and apply ------------------------------------------------------------------

def check_head(root, flow_id, head):
    try:
        actual = git_text(root, "rev-parse", "--verify", "HEAD^{commit}"), git_text(root, "symbolic-ref", "HEAD")
    except GitError:
        actual = None
    if actual != (head, f"refs/heads/af/{flow_id}"):
        raise Stop("head_moved", f"the worktree is not on af/{flow_id} at the commit of this job")

def scratch_tree(root, record, work):
    """Fill a scratch index with what was uploaded, rebuilt from the job record alone; return its tree."""
    objects = work / "objects"
    (objects / "info").mkdir(parents=True)
    (objects / "info/alternates").write_bytes(
        git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
    env = {"GIT_INDEX_FILE": str(work / "index"), "GIT_OBJECT_DIRECTORY": str(objects)}
    tree = uploaded_tree(root, record.get("source", record["head"]), record.get("excluded", []), env)
    if snapshot_commit(root, tree, env) != record["base"]:
        raise Stop("integrity_failed", "the job record does not describe the uploaded commit; nothing was changed")
    return tree

def planned_changes(root, tree, patch_path, work):
    """Let git apply the patch to the scratch index; return {path: (old mode, new mode, old blob, new blob)}."""
    env = {"GIT_INDEX_FILE": str(work / "index"), "GIT_OBJECT_DIRECTORY": str(work / "objects")}
    try:
        git(root, "apply", "--cached", str(patch_path), env=env)
    except GitError as error:
        if b"invalid path" in error.stderr or b"beyond a symbolic link" in error.stderr:
            raise Stop("scope_violation", "the patch names a path git refuses; nothing was changed") from None
        raise Stop("apply_failed", "the patch does not apply to the job's commit; nothing was changed") from None
    fields = git(root, "diff-index", "--cached", "--raw", "-z", "--no-abbrev", "--no-renames",
                 "--ignore-submodules=none", tree, env=env).split(b"\0")[:-1]
    changes = {}
    for entry, name in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, old_blob, new_blob, _ = entry.decode().lstrip(":").split(" ")
        changes[os.fsdecode(name)] = (old_mode, new_mode, old_blob, new_blob)
    if not changes: raise Stop("no_export", "the cloud session changed nothing")
    return changes

def checked_patch(root, tree, work):
    """Return the patch to the checked scratch index: unlike the received one it names no path but the changed ones."""
    env = {"GIT_INDEX_FILE": str(work / "index"), "GIT_OBJECT_DIRECTORY": str(work / "objects")}
    return git(root, "diff-index", "--cached", "--binary", "--full-index", "--no-renames", "--no-ext-diff",
               "--no-textconv", "--no-color", "--no-relative", "--unified=3", "--src-prefix=a/", "--dst-prefix=b/",
               "--ignore-submodules=none", tree, env=env)

def check_scope(changes, entries, excluded):
    if any(overlaps(path, entry) for path in changes for entry in excluded):
        raise Stop("scope_violation", "the result touches a path named in --exclude-files; nothing was changed")
    if any(not allowed(path, entries) for path in changes):
        raise Stop("scope_violation", "the result touches a path outside --allow-files; nothing was changed")
    if any(mode not in ("000000", "100644", "100755") for change in changes.values() for mode in change[:2]):
        raise Stop("scope_violation", "the result contains a symlink or submodule; nothing was changed")

def parents(path):
    parts = path.split("/")[:-1]
    return ["/".join(parts[:count]) for count in range(1, len(parts) + 1)]

def directory_mode(path):
    """Return the mode of a real directory, None when nothing is there, False for anything else."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return stat.S_IMODE(info.st_mode) if stat.S_ISDIR(info.st_mode) else False

def read_file(path):
    """Return (bytes, mode) of a regular file, None when nothing is there, False for anything else."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (path.read_bytes(), stat.S_IMODE(info.st_mode)) if stat.S_ISREG(info.st_mode) else False

def matches(root, path, found, mode, blob):
    """Say whether what read_file found is the given git entry."""
    if mode == "000000": return found is None
    return bool(found) and bool(found[1] & 0o100) == (mode == "100755") and (
        git_text(root, "hash-object", "--stdin", f"--path={path}", stdin=found[0]) == blob)

def index_entries(root):
    """Return {path: [(mode, blob, stage)]} of the index."""
    index = {}
    for entry in git(root, "ls-files", "-s", "-z").split(b"\0")[:-1]:
        details, _, name = entry.partition(b"\t")
        index.setdefault(os.fsdecode(name), []).append(tuple(details.decode().split(" ")))
    return index

def as_committed(committed, path):
    """Return what the index holds for a path that is as in committed, the tree_entries of HEAD."""
    mode, _, blob = committed.get(path, "  ").split(" ")
    return [(mode, blob, "0")] if mode else []

def record_before(root, changes, committed, source):
    """Check that every touched path is clean and return what a rollback needs: files and directories. Clean means
    the index is as committed (tree_entries of HEAD) and the file as in source, the entries of the last checkpoint.
    The third value is the index as it was."""
    index = index_entries(root)
    # A file an earlier segment deleted is still in the index; as committed it is not in the way.
    there = {name for name, staged in index.items() if name in source or staged != as_committed(committed, name)}
    there_parents = {parent for name in there for parent in parents(name)}
    files, folders = {}, {}
    for path, (old_mode, _, old_blob, _) in changes.items():
        for parent in parents(path): folders.setdefault(parent, directory_mode(root / parent))
        new = old_mode == "000000"
        in_the_way = new and (path in there_parents or any(parent in there for parent in parents(path)))
        clean = all(folders[parent] is not False for parent in parents(path))
        if clean: files[path] = read_file(root / path)
        if (not clean or in_the_way or index.get(path, []) != as_committed(committed, path)
                or not matches(root, path, files[path], old_mode, old_blob)):
            raise Stop("worktree_conflict", "a path the result touches is not clean in the worktree; nothing was changed")
    return files, folders, index

def check_finished(root, plan):
    """Stop unless the files of all finished segments are as the last of them left them."""
    if not plan["done"]: return
    checkpoint = plan["done"][-1]["checkpoint"]
    try:
        entries = tree_entries(root, checkpoint)
    except GitError:
        raise Stop("integrity_failed", f"the checkpoint {checkpoint} of the finished segments is missing") from None
    folders = {parent for path in entries for parent in parents(path)}
    def as_applied(path):
        mode, _, blob = entries.get(path, "000000 blob ").split(" ")
        for parent in parents(path):  # a later segment may have made a file of the folder of a deleted path
            if directory_mode(root / parent) is False: return parent in entries and bool(read_file(root / parent))
        found = read_file(root / path)
        if path in folders and directory_mode(root / path) is not False: return True  # or a folder of a deleted file
        return matches(root, path, found, mode, blob)
    for path in sorted({path for entry in plan["done"] for path in entry["files"]}):
        if not as_applied(path):
            raise Stop("worktree_conflict", "a file of a finished segment is no longer as it was applied; compare the "
                                            f"worktree with the checkpoint {checkpoint}. Nothing was changed")

def make_checkpoint(root, flow_id, head, source, entries, changes, patch_path, work):
    """Commit source plus the checked patch without touching HEAD, branch or index; return the commit, kept by a ref."""
    env = {"GIT_INDEX_FILE": str(work / "checkpoint-index")}
    expected = {**entries, **{path: f"{mode} blob {blob}" for path, (_, mode, _, blob) in changes.items()}}
    expected = {path: entry for path, entry in expected.items() if not entry.startswith("000000 ")}
    try:
        git(root, "read-tree", source, env=env)
        git(root, "apply", "--cached", str(patch_path), env=env)
        tree = git_text(root, "write-tree", env=env)
        if tree_entries(root, tree) != expected:
            raise Stop("integrity_failed", "the checkpoint is not the checked result; nothing was changed")
        # Fixed dates: a repeated attempt makes the same commit again and finds its ref.
        commit = git_text(root, "commit-tree", tree, "-p", head, "-m", "af cloud checkpoint", env=IDENTITY)
        prefix = f"refs/af/cloud/{flow_id}/"
        kept = dict(line.split(" ") for line in git_text(
            root, "for-each-ref", "--format=%(refname) %(objectname)", prefix).splitlines())
        if commit not in kept.values():
            number = max((int(name.removeprefix(prefix)) for name in kept), default=0) + 1
            git(root, "update-ref", f"{prefix}{number}", commit, "", env=IDENTITY)  # "": it must not exist yet
    except (GitError, ValueError):
        raise Stop("apply_failed", "the checkpoint commit could not be made; nothing was changed") from None
    return commit

def written_files(root, changes, work):
    """Return {path: (bytes, mode)} exactly as git apply will write it, None for a path it deletes."""
    env = {"GIT_OBJECT_DIRECTORY": str(work / "objects")}
    # A child tells the umask it inherits: os.umask could only read ours by changing it for a moment.
    umask = int(subprocess.run(["/bin/sh", "-c", "umask"], env={}, capture_output=True, check=True).stdout, 8)
    return {path: None if new_mode == "000000" else (
                git(root, "cat-file", "--filters", f"--path={path}", new_blob, env=env),
                (0o777 if new_mode == "100755" else 0o666) & ~umask)
            for path, (_, new_mode, _, new_blob) in changes.items()}

def still_uncommitted(root, committed, staged, paths):
    """Say whether HEAD's tree and the index (committed and staged before the apply) hold the paths as before. If not,
    or if they cannot be read, what the patch wrote may be part of somebody else's commit by now, on a disk that
    ignores case or Unicode form also under another spelling; one that is as before, or gone, does not matter."""
    try:
        index, now = index_entries(root), tree_entries(root, "HEAD")
    except Exception:
        return False
    touched = set(map(folded, paths))
    def as_before(name):
        before = [staged.get(name, []), as_committed(committed, name)] + ([] if name in paths else [[]])
        return index.get(name, []) in before and as_committed(now, name) in before
    return all(as_before(name) for name in {*paths, *index, *now} if folded(name) in touched)

def listings(root, folders):
    """Return {folder: names as the disk spells them} of the root, "", and the folders; None for one that is not there,
    False for one that cannot be read."""
    names = {}
    for folder in ("", *folders):
        try:
            names[folder] = set(os.listdir(root / folder))
        except FileNotFoundError:
            names[folder] = None
        except OSError:
            names[folder] = False
    return names

def holds(found, before, new, finished):
    """Say whether a file has the content the patch wrote, or the beginning of it if git stopped half way."""
    return bool(found and new) and (found[0] == new[0] or (
        finished is False and found[0] != (before and before[0]) and new[0].startswith(found[0])))

def undisturbed(root, files, folders, names, written, finished):
    """Say whether no touched path or parent has a spelling that is neither in names, the listings from before the
    apply, nor written by it, and no file with the content of the patch another mode than git gave it."""
    spelled = {folder: {} for folder in names}  # {folder: {name: whether the patch writes (True) or deletes there}}
    for path in files:
        for place in (*parents(path), path):
            folder, _, name = place.rpartition("/")
            spelled[folder].setdefault(name, set()).add(written[path] is not None)
    def as_expected(folder, now):
        before, here = names[folder], spelled[folder]
        if before is False or now is False: return False
        touched = set(map(folded, here))
        if now is None:  # not yet made by git, or removed by it because it became empty
            kinds = set().union(*here.values())
            return not (finished and True in kinds) and (
                before is None or False in kinds and all(folded(name) in touched for name in before))
        return all(name in (before or ()) or True in here.get(name, ()) or folded(name) not in touched for name in now)
    def mode_kept(path, before):
        found = read_file(root / path)
        return found == before or not holds(found, before, written[path], finished) or found[1] == written[path][1]
    try:
        return (all(as_expected(folder, now) for folder, now in listings(root, folders).items())
                and all(mode_kept(path, before) for path, before in files.items()))
    except Exception:
        return False

def restore(root, files, folders, written, finished):
    """Put back every touched path that holds what the patch wrote, or that git removed. Anything else was made by
    somebody else and stays. Return whether the worktree is verified to be as before."""
    def in_place(path):  # nothing behind a parent that was replaced, for example by a symlink, is ours
        return all(directory_mode(root / parent) is not False for parent in parents(path))
    try:
        missing = []
        for path, before in files.items():
            found = read_file(root / path)
            if found == before or not in_place(path): continue
            # git removes all old files before it writes the new ones; once it finished, only deleted paths are missing
            if not (holds(found, before, written[path], finished) and found[1] == written[path][1]
                    or found is None and not (finished and written[path])): continue
            with contextlib.suppress(OSError):
                if found: (root / path).unlink()
                if before is not None: missing.append(path)
        for folder in sorted(folders, key=len, reverse=True):
            if folders[folder] is None and directory_mode(root / folder) is not None and in_place(folder):
                with contextlib.suppress(OSError): (root / folder).rmdir()  # not empty: the check below reports it
        for folder in sorted(folders, key=len):  # git removes directories it empties
            if folders[folder] is not None and directory_mode(root / folder) is None and in_place(folder):
                with contextlib.suppress(OSError):
                    (root / folder).mkdir()
                    (root / folder).chmod(folders[folder])
        for path in missing:
            if not in_place(path): continue
            with contextlib.suppress(OSError), open(root / path, "xb") as stream:  # never over a file that appeared
                stream.write(files[path][0])
                os.fchmod(stream.fileno(), files[path][1])
        return (all(read_file(root / path) == before for path, before in files.items())
                and all(directory_mode(root / folder) == mode for folder, mode in folders.items()))
    except Exception:  # whatever went wrong, a person has to look
        return False

def verify_and_apply(root, flow_id, job, plan, entries, patch_path):
    head = job.record["head"]
    source = job.record.get("source", head)
    received = sha256(patch_path.read_bytes())
    check_head(root, flow_id, head)
    if plan: check_finished(root, plan)
    with tempfile.TemporaryDirectory(prefix="af-cloud-") as work:
        tree = scratch_tree(root, job.record, Path(work))
        changes = planned_changes(root, tree, patch_path, Path(work))
        check_scope(changes, entries, job.record.get("excluded", []))
        source_entries = tree_entries(root, source)
        committed = tree_entries(root, head)
        files, folders, staged = record_before(root, changes, committed, source_entries)
        names = listings(root, folders)
        try:
            written = written_files(root, changes, Path(work))
            patch = checked_patch(root, tree, Path(work))
        except (GitError, OSError, ValueError, subprocess.SubprocessError):
            raise Stop("apply_failed", "the files of the result could not be prepared; nothing was changed") from None
        patch_path = patch_path.with_name("checked.patch")  # the received patch never reaches the worktree
        write_private(patch_path, patch)
        try:
            git(root, "apply", "--check", str(patch_path))
        except GitError:
            raise Stop("apply_failed", "the patch does not apply to the worktree; nothing was changed") from None
        # From before the checkpoint commit, so that it gets its ref: a signal waits until this segment is recorded.
        signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        record = {"files": sorted(changes), "patch_sha256": received, "checkpoint": make_checkpoint(
            root, flow_id, head, source, source_entries, changes, patch_path, Path(work))} if plan else {}

    check_head(root, flow_id, head)
    job.save(state="applying", **record)
    def moved():
        try:
            check_head(root, flow_id, head)
        except Stop as stop:
            return stop
        except Exception:
            return Stop("apply_failed", "HEAD could not be checked; what was applied is rolled back. The same "
                                        "command later tries again")
    problem = moved()  # again: the save takes time
    if not problem:
        finished = done = False
        try:
            git(root, "apply", str(patch_path))
            finished = True
            done = all(matches(root, path, read_file(root / path), new_mode, new_blob)
                       for path, (_, new_mode, _, new_blob) in changes.items())
        except GitError as error:
            if error.code == 1 and not finished: finished = None  # git refused the patch and wrote nothing
        except Exception:  # no kind of failure may leave half a patch behind
            pass
        problem = moved() or (None if done else Stop(
            "apply_failed", "the apply failed and was rolled back; the same command later tries again"))
        if not problem:
            prepared = False
            try:
                job.prepare_unapply()
                prepared = True
                job.save(state="applied")
                problem = moved()  # the save takes time, too
            except Exception:
                problem = Stop("apply_failed", "the job record could not be written; what was applied is rolled back. "
                                               "The same command later tries again")
            if problem and prepared:  # a crash during the rollback must not look finished
                try:
                    job.unapply()
                except OSError:
                    raise Stop("apply_failed", "the result was applied but not accepted, and the job record could not "
                                               f"be set back, so no file was rolled back: inspect {root} and "
                                               f"{job.path}, which may still say applied") from None
            with contextlib.suppress(OSError): job.spare.unlink(missing_ok=True)
        if problem and not (still_uncommitted(root, committed, staged, files)
                            and undisturbed(root, files, folders, names, written, finished)
                            and restore(root, files, folders, written, finished)):
            raise Stop("apply_failed", f"the apply failed and so did the rollback: inspect {root}, then move "
                                       f"{job.path} away")
    if problem:
        job.save(state="submitted")
        raise problem
    return sorted(changes)


# --- commands --------------------------------------------------------------------------------

def find_worktree(args):
    """Return (root, HEAD commit, job directory) of the worktree named in args."""
    try:
        root = Path(git_text(args.worktree, "rev-parse", "--show-toplevel")).resolve()
        head = git_text(root, "rev-parse", "--verify", "HEAD^{commit}")
        common = Path(git_text(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    except GitError:
        raise Stop("invalid_request", "--worktree is not a git worktree with a commit") from None
    if root != Path(args.worktree).resolve(): raise Stop("invalid_request", "--worktree must be the worktree root")
    return root, head, common / ".af" / "cloud" / args.flow_id

def record_files(job, *others):
    return " and ".join(str(path) for path in (job.path, job.kept, *others) if present(path))

def applying_message(root, job):
    return f"a former run died while applying: inspect {root}, then move {job.path} away"

def run_step(args, root, prompt, entries, excluded, job, plan, request, head, deadline, result):
    """Bring one task from its current state to applied: the whole job, or the next segment of the plan."""
    directory = job.path.parent
    resumed = job.state == "submitted"
    if plan: check_finished(root, plan)
    check_head(root, args.flow_id, head)
    if excluded: check_excluded(tree_entries(root, head), entries, excluded)
    if not resumed: upload_directory()  # a resumed job needs no upload
    login = check_account(args.account, deadline)
    try:
        if not resumed:
            check_quota(*login, args.quota_ceiling)  # before the slow steps; repeated after them
            source = plan["done"][-1]["checkpoint"] if plan and plan["done"] else head
            prepare_and_submit(args, root, prompt, entries, excluded, job, plan, request, head, source, login,
                               deadline)
    finally:
        result["session"] = job.record.get("session")
    job.kept.unlink(missing_ok=True)  # also what a run left that was killed right after its submission
    lines = wait_for_result(job, directory, deadline, fresh=not resumed)
    patch = read_export(lines, job.record["nonce"], job.record["base"])
    result["patch_sha256"] = sha256(patch)
    patch_path = directory / "patch"
    write_private(patch_path, patch)
    return verify_and_apply(root, args.flow_id, job, plan, entries, patch_path)

def run_job(args, result):
    if not (math.isfinite(args.timeout) and args.timeout > 0):
        raise Stop("invalid_request", "--timeout must be a positive number of seconds")
    if not 0 < args.quota_ceiling <= 100:
        raise Stop("invalid_request", "--quota-ceiling must be above 0 and at most 100")
    deadline = time.monotonic() + args.timeout
    result["excluded"] = printable(args.exclude_files)
    entries = check_allow_list(args.allow_files)
    excluded = check_allow_list(args.exclude_files, "--exclude-files")
    if any(character in entry for entry in excluded for character in "*?"):
        raise Stop("invalid_request", "--exclude-files takes no wildcards: name each file, or a directory ending in /")
    result["excluded"] = excluded
    segments = read_segments(args.segments) if args.segments is not None else None
    try:
        validate_flow_id(args.flow_id)
        prompt = sys.stdin.buffer.read().decode()
    except ValueError:  # also UnicodeDecodeError
        raise Stop("invalid_request", "the flow id or the encoding of the prompt is invalid") from None
    if not prompt.strip() or "\0" in prompt: raise Stop("invalid_request", "the prompt is empty or contains NUL")
    root, head, directory = find_worktree(args)
    result["head"] = head
    wanted = None
    if segments:
        request = sha256(json.dumps([prompt, segments, entries, excluded, args.model, head]).encode())
        wanted = {"request": request, "head": head, "segments": segments, "done": []}
        requests = step_requests(wanted)
    else:
        # Only a list that is not empty counts: jobs of the version without it must still resume.
        requests = [sha256(json.dumps([prompt, entries, args.model, head, *([excluded] if excluded else [])]).encode())]

    real_job_directory(directory, create=False)
    job = Job(directory)
    if not present(job.path): upload_directory()  # a refused path must not leave a job directory behind
    real_job_directory(directory)
    directory.chmod(0o700)
    result["job"] = str(job.path)
    with lock(directory / "lock", BUSY):
        job.load()
        result["session"] = job.record.get("session")
        if "head" in job.record and not (job.state == "applied" and job.record["request"] not in requests):
            result.update(head=job.record["head"], excluded=printable(job.record.get("excluded", [])))
        if job.state == "void":
            raise Stop("voided", "the cloud work of this flow was handed over to a local writer; nothing was sent or "
                                 "fetched. `cloud_writer.py handover` prints the handover text again")
        if job.state == "submitting": raise Stop("submission_unknown", unknown_message(job))
        if job.state == "applying": raise Stop("apply_failed", applying_message(root, job))
        plan = binding_plan(directory, job)
        if unfinished(plan) and not (wanted and plan["request"] == wanted["request"]):
            raise Stop("pending_job", "an unfinished segment plan has another prompt, segment file, allow list, exclude "
                                      "list, model or HEAD; repeat that command, or hand it over. Nothing was sent")
        if not (wanted and plan and plan["request"] == wanted["request"]): plan = wanted
        # Before "already applied": a finished plan must not hide another job that is still running.
        if job.state == "submitted" and requests[len(plan["done"]) if plan else 0:][:1] != [job.record["request"]]:
            raise Stop("pending_job", "an unfinished cloud job has another prompt, allow list, exclude list, model or "
                                      f"HEAD; repeat that command, or move {job.path} away to drop it. Nothing was sent")
        recorded = with_applied(job, plan)
        if recorded:  # the record is from an earlier run: the files may have changed since
            check_head(root, args.flow_id, plan["head"])
            check_finished(root, recorded)
            plan = record_done(directory, job, plan)
        if plan: result["files"] = shown_files(plan)
        if plan and not unfinished(plan) and not recorded:
            raise Stop("already_applied", "all segments of this identical plan were already applied to the worktree; "
                                          "nothing was sent or changed. To send them again, move "
                                          f"{record_files(job, directory / 'plan.json')} away")
        if not plan and job.state == "applied" and job.record["request"] == requests[0]:
            raise Stop("already_applied", "the result of this identical request was already applied to the worktree; "
                                          f"nothing was sent or changed. To send it again, move {record_files(job)} away")
        if not plan:
            paths = run_step(args, root, prompt, entries, excluded, job, None, requests[0], head, deadline, result)
            result["files"] = [os.fsencode(path).decode(errors="replace") for path in paths]
        tasks = [SEGMENT.format(prompt=prompt, number=number, total=len(segments), **segment)
                 for number, segment in enumerate(segments or [], 1)]
        if plan and not plan["done"] and job.state != "submitted":  # nothing of the plan was sent yet
            for number, task in enumerate(tasks, 1):  # every commit id is as long as HEAD's, so the sizes are exact
                full_prompt(task, entries, excluded, head, head, "0" * (2 * NONCE_BYTES),
                            f"the prompt of segment {number}")
        while unfinished(plan):
            number = len(plan["done"])
            run_step(args, root, tasks[number], entries, excluded, job, plan, requests[number], head, deadline, result)
            plan = record_done(directory, job, plan)
            result["files"] = shown_files(plan)
            if unfinished(plan): signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)  # one that waited stops here
    return "applied", "the result is in the worktree, uncommitted"

def handover_text(plan):
    """Describe the work for a local writer. File names come from the cloud, so they are quoted."""
    lines = ["Continue the work of a cloud writer in this worktree. Its results below are in the files, uncommitted.", ""]
    done, segments = (plan["done"], plan["segments"]) if plan else ([], [])
    lines.append("Finished segments (keep them, do not redo them):")
    for number, entry in enumerate(done, 1):
        names = ", ".join(json.dumps(name, ensure_ascii=False) for name in printable(entry["files"]))
        lines.append(f"{number}. {entry['title']}; files: {names}")
    if not done: lines.append("none")
    lines += ["", "Next step:"]
    if plan:
        for number, segment in enumerate(segments[len(done):], len(done) + 1):
            if number == len(done) + 2: lines += ["", "Remaining segments after that:"]
            lines.append(f"{number}. {segment['title']}\n{segment['task']}")
    else:
        lines.append("the whole task; nothing of it was applied")
    lines += ["", "Changes the cloud session made but af did not fetch are treated as lost: do that work again from the "
                  "files as they are here."]
    return "\n".join(lines)

def run_handover(args, result):
    try:
        validate_flow_id(args.flow_id)
    except ValueError:
        raise Stop("invalid_request", "the flow id is invalid") from None
    root, _, directory = find_worktree(args)
    nothing = Stop("invalid_request", "this flow has no unfinished cloud work to hand over")
    if not real_job_directory(directory, create=False): raise nothing
    job = Job(directory)
    result["job"] = str(job.path)
    with lock(directory / "lock", BUSY):
        job.load()
        if job.state == "applying": raise Stop("apply_failed", applying_message(root, job))
        if job.state == "submitting" and "request" not in job.record:
            raise Stop("submission_unknown", f"the job record is damaged: inspect it, then move {job.file} away")
        plan = binding_plan(directory, job)
        if job.state != "void":
            applied = with_applied(job, plan)
            live = is_live(job, applied or plan)
            if not (live or applied): raise nothing
            # Not the commit: after one the run cannot continue, and this is the way out.
            if git(root, "rev-parse", "--symbolic-full-name", "HEAD").decode().strip() != f"refs/heads/af/{args.flow_id}":
                raise Stop("head_moved", f"the worktree is not on af/{args.flow_id}")
            if applied or unfinished(plan): check_finished(root, applied or plan)
            plan = record_done(directory, job, plan)  # only now: a conflict leaves both records as they are
            if not live: raise nothing
            job.save(state="void")  # before anything is printed: from here on no cloud result is taken
        if not unfinished(plan): plan = None  # an older, finished plan: the job was a single task
        result.update(session=job.record.get("session"), head=plan["head"] if plan else job.record.get("head"),
                      excluded=printable(job.record.get("excluded", [])), files=shown_files(plan) if plan else [],
                      handover=handover_text(plan))
    return "handed_over", ("the cloud job is void for good. Give the local writer the shared --prompt followed by the "
                           "text in `handover`")

def recorded_consent(path):
    """Return the client's own record of the two answers for path, None when it cannot be read as expected."""
    try:
        project = json.loads((config_dir() / ".claude.json").read_bytes()).get("projects", {}).get(path, {})
        answers = [project.get(name, False) for name in ("hasTrustDialogAccepted", "hasAgreedToCloudUpload")]
    except (OSError, ValueError, AttributeError, RecursionError):
        return None
    return answers if all(isinstance(answer, bool) for answer in answers) else None

def logged_in():
    """Return the client's login state, None when it is unknown. The answer holds the email, so it stays in memory."""
    try:
        with tempfile.TemporaryDirectory(prefix="af-cloud-") as empty:
            answer = subprocess.run(["claude", "auth", "status", "--json"], cwd=empty, env=client_environment(),
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=STATUS_SECONDS,
                                    start_new_session=True).stdout
        state = json.loads(answer)["loggedIn"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, RecursionError):
        return None
    return state if isinstance(state, bool) else None

def setup_problem(code, answers, login, path):
    """Say in plain words why setup did not succeed, and no more than af knows."""
    if login is False:
        return ("the cloud account is not logged in. Run `CLAUDE_CONFIG_DIR=\"$HOME/.claude-cloud\" claude auth login`, "
                "then run setup again")
    if answers and not answers[0]:
        return ("the first question (trust this folder) was not answered with yes. Run setup again and answer yes."
                + (" Login is not the problem" if login else ""))
    if answers and not answers[1]:
        return ("no consent to the upload is recorded. Either the second question was not answered with yes, or the "
                "client stopped before asking it. If an Error line is shown above, that is the reason. Otherwise run "
                "setup again and answer yes")
    if answers and login:
        return ("the login and both answers are fine, so doing them again does not help. The client itself stopped, for "
                f"example because it refuses the upload directory {path}. af does not read the screen and does not know "
                "the reason: read the Error line above")
    if code == 0:
        return ("the client ended normally, but af could not confirm the consent and does not know why. Read the "
                "client's last lines above")
    return "the client did not finish and af does not know why. Read the client's last lines above"

def run_setup(args, result):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise Stop("setup_required", "setup asks a person two questions: run it in a terminal")
    with upload_slot() as repo:
        one_file_repository(repo, "README.md", b"af cloud writer setup\n")
        git(repo, "reset", "-q", "--hard", env=IDENTITY)
        os.chdir(repo)
        path = os.getcwd()  # as the system spells it, which is how the client records it
        try:
            code = subprocess.run(["claude", "--cloud", "Reply with OK and stop."], cwd=repo,
                                  env=client_environment()).returncode
        except FileNotFoundError:
            raise Stop("setup_required", "the claude executable is not on PATH") from None
    answers = recorded_consent(path)
    if code or answers != [True, True]:
        raise Stop("setup_required", *printable([setup_problem(code, answers, logged_in(), path)]))
    return "setup_done", "the upload directory is trusted for this login"

def build_parser():
    parser = Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    job = commands.add_parser("run", help="submit the prompt on stdin, wait, verify and apply the result")
    job.add_argument("--worktree", required=True)
    job.add_argument("--flow-id", required=True)
    job.add_argument("--model", required=True)
    job.add_argument("--account", required=True, help="the part of the login email before the @")
    job.add_argument("--timeout", type=float, required=True, metavar="SECONDS")
    job.add_argument("--allow-files", nargs="+", action="extend", required=True, metavar="PATH")
    job.add_argument("--exclude-files", nargs="+", action="extend", default=[], metavar="PATH")
    job.add_argument("--segments", metavar="FILE", help='JSON list of {"title", "task"}, run one after the other')
    job.add_argument("--quota-ceiling", type=float, default=90, metavar="PERCENT")
    job.set_defaults(handler=run_job)
    handover = commands.add_parser("handover", help="void the cloud job and print what is left for a local writer")
    handover.add_argument("--worktree", required=True)
    handover.add_argument("--flow-id", required=True)
    handover.set_defaults(handler=run_handover)
    commands.add_parser("setup", help="give the two one-time consents in a terminal").set_defaults(handler=run_setup)
    return parser

def interrupt(number, frame):
    for other in SIGNALS: signal.signal(other, signal.SIG_IGN)  # a second signal must not break the cleanup
    raise Stop("interrupted", "stopped by a signal; the job record says where to continue")

def main():
    result = {"status": None, "message": None, "session": None, "job": None, "files": [], "patch_sha256": None,
              "head": None, "excluded": []}
    for number in SIGNALS: signal.signal(number, interrupt)
    try:
        args = build_parser().parse_args()
        result["status"], result["message"] = args.handler(args, result)
    except Stop as stop:
        result["status"], result["message"] = stop.status, stop.message
    except Exception as error:  # its text could quote cloud output or a path: name the type only
        result["status"], result["message"] = "internal_error", f"unexpected {type(error).__name__}"
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return EXIT_CODES[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
