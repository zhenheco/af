"""Run one writer task in a Claude cloud session and apply its patch to a flow worktree.

Everything the cloud returns is untrusted data. Three things must never happen: a secret or more than one
commit is uploaded, a path outside the allow list or half a patch reaches the worktree, a task is sent twice.
"""

import argparse
import base64
import contextlib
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

from worktree import validate_flow_id

EXIT_CODES = {"applied": 0, "setup_done": 0, **{status: code for code, status in enumerate((
    "invalid_request", "setup_required", "account_mismatch", "login_expired", "quota_exhausted", "secrets_found",
    "scan_failed", "too_large", "submission_unknown", "pending_job", "busy", "timeout", "fetch_failed",
    "transcript_missing", "cloud_error", "no_export", "integrity_failed", "scope_violation", "head_moved",
    "worktree_conflict", "apply_failed", "snapshot_failed", "interrupted", "internal_error",
    "already_applied"), 20)}}

MAX_BUNDLE_BYTES = 100_000_000
MAX_PROMPT_BYTES = 100_000  # one argument may hold 128 KiB on Linux
MAX_PATCH_BYTES = 50_000_000
MAX_CHUNKS = 10
CHUNK_CHARS = 20_000  # cloud command output over 30,000 characters is truncated
SUBMIT_SECONDS = 300
CALL_SECONDS = 300
STATUS_SECONDS = 20
MAX_FETCH_FAILURES = 5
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
- This copy is commit {head} of the project without these paths (an entry ending in / covers everything below it):
{excluded}
- Do not create or change those paths. Run only the tests the task names. Report a failure caused by a missing
  file as a missing file; do not change, skip or weaken any test to get past it.
"""


class Stop(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


class GitError(Exception):
    def __init__(self, command, stderr):
        super().__init__(f"git {command} failed")
        self.stderr = stderr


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
    if result.returncode: raise GitError(args[0], result.stderr)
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

@contextlib.contextmanager
def lock(path, message, other=""):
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
        yield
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

class Job:
    def __init__(self, directory):
        self.path = directory / "job.json"
        self.record = {}

    def load(self):
        """Read the record; anything unreadable counts as a submission nobody can account for."""
        try:
            text = self.path.read_bytes()
        except FileNotFoundError:
            return
        try:
            record = json.loads(text)
            state = record["state"]
            known = state in ("submitting", "applying") or (
                state == "applied" and isinstance(record["request"], str)) or (
                state == "submitted" and SESSION_RE.fullmatch(record["session"])
                and all(isinstance(record[key], str) for key in ("nonce", "head", "base", "request")))
            excluded = record.get("excluded", [])
            known = known and isinstance(excluded, list) and all(isinstance(entry, str) for entry in excluded)
        except (ValueError, KeyError, TypeError):
            known = False
        self.record = record if known else {"state": "submitting"}

    @property
    def state(self):
        return self.record.get("state")

    def save(self, **changes):
        self.record = {**self.record, **changes}
        write_private(self.path, json.dumps(self.record, indent=1).encode())

    def forget(self):
        self.record = {}
        self.path.unlink(missing_ok=True)
        sync_directory(self.path.parent)


# --- account ---------------------------------------------------------------------------------

def check_account(account, deadline):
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
            f"https://claude.ai/code, then move {job.path} away")

def prepare_and_submit(args, root, prompt, entries, excluded, job, request, head, deadline):
    nonce = secrets.token_hex(8)
    try:
        with upload_slot() as repo, tempfile.TemporaryDirectory(prefix="af-cloud-") as temporary:
            work = Path(temporary)
            base = build_snapshot(root, repo, head, excluded)
            allow_list, exclude_list = ("\n".join(f"- {entry}" for entry in paths) for paths in (entries, excluded))
            rules = EXCLUDED_RULES.format(head=head, excluded=exclude_list) if excluded else ""
            full = PROMPT.format(task=prompt, allowed=allow_list, excluded=rules, base=base, nonce=nonce,
                                 size=CHUNK_CHARS, limit=MAX_CHUNKS)
            if len(full.encode()) > MAX_PROMPT_BYTES:
                raise Stop("too_large", f"the prompt is over {MAX_PROMPT_BYTES} bytes")
            check_size(repo, work)
            scan(repo, work, "snapshot", deadline)
            message = work / "prompt"
            message.mkdir()
            one_file_repository(message, "prompt.txt", full.encode())
            scan(message, work, "prompt", deadline)
            if time.monotonic() >= deadline: raise Stop("timeout", "no time left before the submission; nothing was sent")
            job.record = {}
            job.save(state="submitting", session=None, nonce=nonce, head=head, base=base, request=request,
                     excluded=excluded)
            try:
                submit(full, args.model, repo, job, deadline)
            except Consent:  # raised after the client is dead: nothing was sent
                job.forget()
                raise Stop("setup_required", "the client asked for a consent; run `python3 lib/cloud_writer.py setup` "
                                             "in a terminal once") from None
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
    tree = uploaded_tree(root, record["head"], record.get("excluded", []), env)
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

def record_before(root, changes):
    """Check that every touched path is clean and return what a rollback needs: files and directories."""
    index = {}
    for entry in git(root, "ls-files", "-s", "-z").split(b"\0")[:-1]:
        details, _, name = entry.partition(b"\t")
        index.setdefault(os.fsdecode(name), []).append(tuple(details.decode().split(" ")))
    index_parents = {parent for name in index for parent in parents(name)}
    files, folders = {}, {}
    for path, (old_mode, _, old_blob, _) in changes.items():
        for parent in parents(path): folders.setdefault(parent, directory_mode(root / parent))
        new = old_mode == "000000"
        staged = [] if new else [(old_mode, old_blob, "0")]
        in_the_way = new and (path in index_parents or any(parent in index for parent in parents(path)))
        clean = all(folders[parent] is not False for parent in parents(path))
        if clean: files[path] = read_file(root / path)
        if (not clean or in_the_way or index.get(path, []) != staged
                or not matches(root, path, files[path], old_mode, old_blob)):
            raise Stop("worktree_conflict", "a path the result touches is not clean in the worktree; nothing was changed")
    return files, folders

def written_files(root, changes, work):
    """Return {path: (bytes, executable)} exactly as git apply will write it, None for a path it deletes."""
    env = {"GIT_OBJECT_DIRECTORY": str(work / "objects")}
    return {path: None if new_mode == "000000" else (
                git(root, "cat-file", "--filters", f"--path={path}", new_blob, env=env), new_mode == "100755")
            for path, (_, new_mode, _, new_blob) in changes.items()}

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
            now = found and (found[0], bool(found[1] & 0o100))
            # git removes all old files before it writes the new ones; once it finished, only deleted paths are missing
            if now != written[path] and (now is not None or finished): continue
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

def verify_and_apply(root, flow_id, job, entries, patch_path):
    head = job.record["head"]
    check_head(root, flow_id, head)
    with tempfile.TemporaryDirectory(prefix="af-cloud-") as work:
        tree = scratch_tree(root, job.record, Path(work))
        changes = planned_changes(root, tree, patch_path, Path(work))
        check_scope(changes, entries, job.record.get("excluded", []))
        files, folders = record_before(root, changes)
        try:
            written = written_files(root, changes, Path(work))
            patch = checked_patch(root, tree, Path(work))
        except GitError:
            raise Stop("apply_failed", "the files of the result could not be prepared; nothing was changed") from None
        patch_path = patch_path.with_name("checked.patch")  # the received patch never reaches the worktree
        write_private(patch_path, patch)
        try:
            git(root, "apply", "--check", str(patch_path))
        except GitError:
            raise Stop("apply_failed", "the patch does not apply to the worktree; nothing was changed") from None

    for number in SIGNALS: signal.signal(number, signal.SIG_IGN)
    check_head(root, flow_id, head)
    job.save(state="applying")
    finished = False
    try:
        git(root, "apply", str(patch_path))
        finished = True
        done = all(matches(root, path, read_file(root / path), new_mode, new_blob)
                   for path, (_, new_mode, _, new_blob) in changes.items())
    except Exception:  # no kind of failure may leave half a patch behind
        done = False
    if not done:
        if not restore(root, files, folders, written, finished):
            raise Stop("apply_failed", f"the apply failed and so did the rollback: inspect {root}, then move "
                                       f"{job.path} away")
        job.save(state="submitted")
        raise Stop("apply_failed", "the apply failed and was rolled back; the same command later tries again")
    job.save(state="applied")
    return sorted(changes)


# --- commands --------------------------------------------------------------------------------

def run_job(args, result):
    if not (math.isfinite(args.timeout) and args.timeout > 0):
        raise Stop("invalid_request", "--timeout must be a positive number of seconds")
    deadline = time.monotonic() + args.timeout
    result["excluded"] = printable(args.exclude_files)
    entries = check_allow_list(args.allow_files)
    excluded = check_allow_list(args.exclude_files, "--exclude-files")
    if any(character in entry for entry in excluded for character in "*?"):
        raise Stop("invalid_request", "--exclude-files takes no wildcards: name each file, or a directory ending in /")
    result["excluded"] = excluded
    try:
        validate_flow_id(args.flow_id)
        prompt = sys.stdin.buffer.read().decode()
    except ValueError:  # also UnicodeDecodeError
        raise Stop("invalid_request", "the flow id or the encoding of the prompt is invalid") from None
    if not prompt.strip() or "\0" in prompt: raise Stop("invalid_request", "the prompt is empty or contains NUL")
    try:
        root = Path(git_text(args.worktree, "rev-parse", "--show-toplevel")).resolve()
        head = git_text(root, "rev-parse", "--verify", "HEAD^{commit}")
        common = Path(git_text(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    except GitError:
        raise Stop("invalid_request", "--worktree is not a git worktree with a commit") from None
    if root != Path(args.worktree).resolve(): raise Stop("invalid_request", "--worktree must be the worktree root")
    result["head"] = head
    # Only a list that is not empty counts: jobs of the version without it must still resume.
    request = sha256(json.dumps([prompt, entries, args.model, head, *([excluded] if excluded else [])]).encode())

    directory = common / ".af" / "cloud" / args.flow_id
    job = Job(directory)
    if not present(job.path): upload_directory()  # a refused path must not leave a job directory behind
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    result["job"] = str(job.path)
    with lock(directory / "lock", "another run of this flow's cloud job is active"):
        job.load()
        result["session"] = job.record.get("session")
        if "head" in job.record and not (job.state == "applied" and job.record["request"] != request):
            result.update(head=job.record["head"], excluded=printable(job.record.get("excluded", [])))
        if job.state == "submitting": raise Stop("submission_unknown", unknown_message(job))
        if job.state == "applying":
            raise Stop("apply_failed", f"a former run died while applying: inspect {root}, then move {job.path} away")
        if job.state == "applied" and job.record["request"] == request:
            raise Stop("already_applied", "the result of this identical request was already applied to the worktree; "
                                          f"nothing was sent or changed. To send it again, move {job.path} away")
        resumed = job.state == "submitted"
        if resumed and job.record["request"] != request:
            raise Stop("pending_job", "an unfinished cloud job has another prompt, allow list, exclude list, model or "
                                      f"HEAD; repeat that command, or move {job.path} away to drop it. Nothing was sent")
        check_head(root, args.flow_id, head)
        if excluded: check_excluded(tree_entries(root, head), entries, excluded)
        if not resumed: upload_directory()  # a resumed job needs no upload
        check_account(args.account, deadline)
        try:
            if not resumed: prepare_and_submit(args, root, prompt, entries, excluded, job, request, head, deadline)
        finally:
            result["session"] = job.record.get("session")
        lines = wait_for_result(job, directory, deadline, fresh=not resumed)
        patch = read_export(lines, job.record["nonce"], job.record["base"])
        result["patch_sha256"] = sha256(patch)
        patch_path = directory / "patch"
        write_private(patch_path, patch)
        paths = verify_and_apply(root, args.flow_id, job, entries, patch_path)
        result["files"] = [os.fsencode(path).decode(errors="replace") for path in paths]
    return "applied", "the result is in the worktree, uncommitted"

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
    job.set_defaults(handler=run_job)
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
