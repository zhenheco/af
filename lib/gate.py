"""Test, commit, and merge-decision gates for flow worktrees."""

import base64
import contextlib
import errno
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timezone
from urllib.parse import quote, unquote, unquote_plus, urlsplit

from config import load_recorded_config
from dispatch import stop_group
from related import FILES_PLACEHOLDER, quoted, select, split_files_command, unproven
from loop import append_decision, decision_target, flow_head, has_reflection, log_decision
from state import add_flow_args, edit_flow, evidence_directory, read_record, state_path
from workflows import SAFE_EVENTS, workflow_events
from worktree import (chosen_remote, commit_of, common_dir, fetch_branch, fetch_default_branch, flow_remotes, git, git_bytes,
                      primary_checkout, remove_flow, repository_root)

SECRET_PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("named-secret", re.compile(r"(?i)\b(?:api[_-]?key|client[_-]?secret|access[_-]?token)\b\s*[:=]\s*[\"']?[A-Za-z0-9/+_=-]{24,}")),
]

# Longest time in seconds for one scan of evidence or of pull request text; it is interrupted then and counts as refused.
SCAN_SECONDS = 10
STOP_GRACE_SECONDS = 5  # for tests to clean up after a timeout or a signal to af, and then for the rest of their output
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
# Only for evidence. Adding these to SECRET_PATTERNS would change `gate commit`. They find simple forms and can miss others.
# The first part of a JWT is not searched whole: a text of many eyJ would take quadratic time.
JWT = re.compile(r"[A-Za-z0-9_-]\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]")
AUTHORIZATION = re.compile(r"""(?i)(\bauthorization[\\"']*\s*[:=][\s\\"']*)?\b(bearer|basic)[ \t]+([a-z0-9._~+/=-]+)""")
REDACTED = re.compile(r"(?i)[*•….x\s-]*|(?:<[a-z _-]*>|\[[a-z _-]*\]|\$?\{+[a-z _-]*\}+|redacted|hidden|masked|removed|filtered|deleted)"
                      r"|null|none|nil|undefined|true|false|\$[a-z_]\w*|\$\{[a-z_]\w*\}|(?-i:process\.env\.[A-Z0-9_]+)")
# Words that follow Bearer or Basic in prose, and names such as YOUR_ACCESS_TOKEN that stand for a value.
AUTHORIZATION_WORD = re.compile(r"(?i)(?:(?:your|my|the|access|refresh|id|api|auth)[_-]?)*(?:tokens?|key)\.?"
                                r"|auth|authentication|authorization|credentials?|headers?|scheme")
# Compared by the end of the name, in lower case and without separators, so DB_PASSWORD and X-Goog-Security-Token count
# and max_tokens or token_type do not.
CREDENTIAL_NAME = re.compile(r"(?:password(?:confirm(?:ation)?)?|passwd|pwd|passphrase|passcode|(?:db|user|smtp)pass|token|secret"
                             r"|(?:api|secret|access|private|auth|account|encryption|signing)key|secretkeybase|signature|sess(?:ion)?id)[0-9]*\Z"
                             r"|\A(?:sig|sid|session|csrf|xsrf|jwt)\Z")
# name=value, or a name whose value is quoted, as in JSON. The backslashes before the quotes allow JSON inside a JSON string,
# where \n or \u0026 (&) can stand right before a name.
FIELD = re.compile(r"""(?<![\w%-])(?:(?<=\\)(?:u0026|[nrt]))?([\w%-]+)(?:\]?=(?![=>])"""
                   r"""|(?:\\*["']\]?\s*(?:=>|:=|[:=])\s*|\]?[ \t]*(?:=>|:=|[:=])[ \t]*)(?=\\*["']))""")
# The closing quote may be missing in cut-off output. A list, an object or a placeholder with spaces is no value.
FIELD_VALUE = re.compile(r"""(\\*["'])((?:(?!\1)[^\n]){1,500})|([<\[{][^\s"'<>\[\]{},:]{1,500}[>\]}]|[^\s"'\\&;,<\[{][^\s"'\\&;,#]{0,500})""")
# Names that only count in a link: passes for protected preview deployments, headers given as a parameter,
# and short names that in the steps are mostly ordinary words.
LINK_NAME = re.compile(r"(?:bypass|vercelshare|authorization)\Z|\A(?:(?:set)?cookies?|auth|code|key|pass|resourcekey)\Z")
LINK_USER = re.compile(r":(?:\\?/){2}[^\s/?#&]*@")
SCHEME = re.compile(r"(?i)bearer|basic|token|api-?key|key|digest|negotiate|ntlm|hawk|oauth|dpop|hmac|signature|aws4-hmac-sha256")
AUTHORIZATION_HEADER = re.compile(r"""(?i)authorization[\\"']*[ \t]*(?:=>|[:=])[ \t\\"'`]*"""
                                  r"""(?=([^\s"'`\\,;]{1,500})(?:[ \t]+([^\s"'`\\,;]{1,500}))?([^\n]{0,1000}))""")
AUTHORIZATION_PARAMETER = re.compile(r"""([\w-]+)=\\*"?([^\s"',\\]*)""")
PLAIN_PARAMETER = re.compile(r"(?i)username|credential|realm|uri|algorithm|qop|nc|nonce|opaque|charset|signedheaders|headers|version|keyid|id|ts|created|expires"
                             r"|oauth_(?:version|nonce|timestamp|signature_method)")
AUTHORIZATION_STATUS = re.compile(r"(?i)(?:is|was|not|expired|missing|invalid|valid|required|accepted|rejected|failed|revoked|refreshed|ok|sent|added|removed|found)\W*")

def git_paths(repo, *args):
    output = git(repo, *args).stdout
    return [path for path in output.split("\0") if path]

def high_risk_paths(repo, patterns, base, head="HEAD"):
    # Before the check for patterns, so that a diff that fails is reported without any pattern too.
    changed = git_paths(repo, "diff", "--no-renames", "--name-only", "-z", f"{base}..{head}")
    if not patterns or not changed: return []
    with tempfile.TemporaryDirectory(prefix="af-high-risk-") as temp:
        git(temp, "init", "--template=", "-q")
        exclude = Path(temp) / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("".join(f"{pattern}\n" for pattern in patterns))
        global_excludes = Path(temp) / "global-excludes"
        global_excludes.touch()
        git(temp, "config", "core.excludesFile", str(global_excludes))
        result = subprocess.run(["git", "-C", temp, "check-ignore", "--no-index", "-z", "--stdin"],
                                input="\0".join(changed) + "\0", text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode not in (0, 1):
            raise RuntimeError(result.stderr.strip() or "git check-ignore failed")
        return sorted(path for path in result.stdout.split("\0") if path)

def check_test_files(repo, files):
    root = Path(repo).resolve()
    for raw in files:
        value = Path(raw)
        if raw.startswith("-") or value.is_absolute() or ".." in value.parts or not value.parts:
            raise ValueError(f"--files path must be relative to the repository, without '..' or a leading '-': {raw!r}")
        if not (root / value).is_file():
            raise ValueError(f"--files path is not an existing file: {raw!r}")
        if not (root / value).resolve().is_relative_to(root):
            raise ValueError(f"--files path is a symlink that leads outside the repository: {raw!r}")

def focused_command(repo, command, files):
    """tests.focused with {files} replaced by the quoted files; never falls back to the unfiltered command."""
    if not files:
        if FILES_PLACEHOLDER in command:
            raise ValueError("tests.focused contains {files}: name the test files with --files <test file>...")
        return command
    if FILES_PLACEHOLDER not in command:
        raise ValueError("tests.focused has no {files} placeholder, so --files cannot limit the run; "
                         "add {files} to tests.focused or drop --files")
    before, after = split_files_command(command, "tests.focused")
    check_test_files(repo, files)
    return before + quoted(files) + after

def read_output(stream, chunks):
    """Collect a stream until its end; only this thread closes it, so its descriptor is not reused under the read."""
    with stream:
        while chunk := os.read(stream.fileno(), 65536): chunks.append(chunk)

def run_command(repo, command, timeout, env=None):
    """(exit status, timed out, output) of a shell command run in repo; 124 when it timed out.

    A timeout, a signal to af or an error here stops the whole process group of the command."""
    received, previous, chunks, timed_out = [], {}, [], False
    try:
        for number in STOP_SIGNALS:
            handler = signal.getsignal(number)
            if handler in (signal.SIG_IGN, None): continue  # ignored (nohup) stays ignored
            previous[number] = handler
            # Only noted, so that no exception can hit between the start of the command and its cleanup.
            signal.signal(number, lambda caught, _: received.append(caught))
        process = subprocess.Popen(command, cwd=repo, shell=True, env=env, start_new_session=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + timeout
            reader = threading.Thread(target=read_output, args=(process.stdout, chunks), daemon=True)
            reader.start()
            while process.returncode is None and not received and not timed_out:
                if reader.is_alive():
                    reader.join(0.1)
                else:  # reaps the shell, and from then on nothing is signalled
                    with contextlib.suppress(subprocess.TimeoutExpired): process.wait(timeout=0.1)
                timed_out = process.returncode is None and time.monotonic() >= deadline
        finally:
            if process.returncode is None:
                # The tests are in their own session, so Ctrl-C reaches them only from here.
                stop_group(process.pid, STOP_GRACE_SECONDS, signal.SIGINT if signal.SIGINT in received[:1] else signal.SIGTERM)
                process.wait()
        reader.join(STOP_GRACE_SECONDS)  # ends with the output; a process that left the group may hold the pipe for ever
    finally:
        for number, handler in previous.items(): signal.signal(number, handler)
        if received: raise KeyboardInterrupt if received[0] == signal.SIGINT else SystemExit(128 + received[0])
    # Bytes, because tests may print anything and a decoding error would lose their result.
    return 124 if timed_out else process.returncode, timed_out, b"".join(tuple(chunks)).decode(errors="replace")

def run_test_suite(repo, config, suite, files, begin):
    """Run one configured suite; begin(command) is called once the command is final and before it runs."""
    if files and suite != "focused":
        raise ValueError(f"--files works only with --suite focused, not --suite {suite}, which always runs whole")
    if suite == "local":
        command, field = config.get("ci_evidence", {}).get("local_test"), "ci_evidence.local_test"
    else:
        command, field = config.get("tests", {}).get(suite), f"tests.{suite}"
    if not command: raise RuntimeError(f"{field} is not configured")
    if suite == "focused": command = focused_command(repo, command, files)
    begin(command)
    started = time.monotonic()
    code, timed_out, output = run_command(repo, command, float(config.get("test_timeout_minutes", 30)) * 60)
    return code, {"suite": suite, "command": command, **({"files": files} if files else {}), "exit_status": code,
                  "passed": code == 0, "timed_out": timed_out}, {
                      "duration_seconds": round(time.monotonic() - started, 3),
                      "output_tail": output.splitlines()[-200:]}

def run_related_suite(repo, config, base, begin):
    """Run only the tests related to the changes since base; whenever that is not provably enough, tests.full."""
    full, custom = config.get("tests", {}).get("full"), config.get("tests", {}).get("related")
    if not full: raise RuntimeError("tests.full is not configured")
    if custom and FILES_PLACEHOLDER in custom: split_files_command(custom, "tests.related")
    begin(custom or full)
    started, timeout = time.monotonic(), float(config.get("test_timeout_minutes", 30)) * 60
    commands, output, code, timed_out = [], "", 0, False
    def run(command, env=None, shown=None, cwd=repo):
        nonlocal output, code, timed_out
        commands.append(shown or command)
        code, timed_out, text = run_command(cwd, command, max(1, started + timeout - time.monotonic()), env)
        output += text
    with tempfile.TemporaryDirectory(prefix="af-related-") as reports:
        plan = select(repo, base, custom, reports)
        for step in plan["steps"]:
            run(step["run"], {**os.environ, "AF_RELATED_REPORT": str(step["report"])}, step["command"], step["cwd"])
            if code: break
            plan["fallback"] = unproven(repo, step)
            if step.get("failed"):
                code, plan["fallback"] = 1, None
                output += f"\naf: {step['tool']} exited 0, but its report has a failed test\n"
                break
            if plan["fallback"]: break
        if plan["fallback"]: run(full)
    return code, {"suite": "related", "command": " && ".join(commands), "changed_files": plan["changed_files"],
                  "selected_tests": sorted(test for step in plan["steps"] for test in step["selected"]),
                  "fallback": plan["fallback"], "exit_status": code, "passed": code == 0, "timed_out": timed_out}, {
                      "duration_seconds": round(time.monotonic() - started, 3),
                      "output_tail": output.splitlines()[-200:]}

def new_record(repo, flow_id):
    """Path for a test record stamped now; names sort by time."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return evidence_directory(repo, flow_id) / f"gate-test-{stamp}.json"

def write_record(path, evidence):
    """Replace the record in one step, so a reader never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f".{path.name}.tmp")
    try:
        draft.write_text(json.dumps(evidence, indent=2) + "\n")
        os.replace(draft, path)
    finally:
        draft.unlink(missing_ok=True)

def finish_record(repo, flow_id, begun, result, run, head, clean):
    """Turn the unfinished record into the result."""
    evidence = {"command": result["command"], "scope": result["suite"],
                **{key: result[key] for key in ("files", "changed_files", "selected_tests", "fallback") if key in result},
                "exit_status": result["exit_status"],
                "timed_out": result["timed_out"], "passed": result["passed"], "clean_checkout": clean, **run, "head": head}
    # A failure counts from its end, so it also clears a pass recorded while it was running.
    path = new_record(repo, flow_id) if run_failed(evidence) else begun
    write_record(path, evidence)
    if path != begun: begun.unlink(missing_ok=True)

def read_run(path):
    """A test record, or None when it cannot be read."""
    try:
        run = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return run if isinstance(run, dict) else None

def run_failed(run):
    """Whether a record is of a failed, interrupted or unreadable run; uncommitted files alone are no failure."""
    return run is None or run.get("exit_status") != 0 or bool(run.get("timed_out"))

def latest_pass(root, flow_id, scope, command, head):
    """Whether `command` passed as `scope` on a clean checkout of `head`, with no failed run of any suite there since."""
    for path in sorted(evidence_directory(root, flow_id).glob("gate-test-*.json"), reverse=True):
        run = read_run(path)
        if run_failed(run) and (run is None or run.get("head", head) == head): return False
        # Records of an older af carry no clean_checkout, so they ask for one more run.
        if (run.get("scope") == scope and run.get("command") == command and run.get("head") == head
                and run.get("passed") is True and run.get("clean_checkout") is True): return True
    return False

def test_problem(root, args, config, head):
    """Why the local test runs that --tests needs do not prove `head`, or None."""
    if args.tests == "pass":
        if latest_pass(root, args.flow_id, "full", config.get("tests", {}).get("full"), head): return None
        return f"no passing full-suite test run at the tip {head[:12]}: run af gate test --suite full after the last commit"
    local_test = config.get("ci_evidence", {}).get("local_test")
    if not local_test or latest_pass(root, args.flow_id, "local", local_test, head): return None
    return f"no passing local_test run at the flow head {head[:12]}: run af gate test --suite local"

def safe_commit_paths(repo, requested):
    root = Path(repo).resolve()
    changed = set(git_paths(root, "diff", "--no-renames", "--name-only", "-z")
                  + git_paths(root, "diff", "--cached", "--no-renames", "--name-only", "-z")
                  + git_paths(root, "ls-files", "--others", "-z"))
    if not requested: raise ValueError("--paths must list at least one changed path")
    result = []
    for raw in requested:
        value = Path(raw)
        if value.is_absolute() or ".." in value.parts or not value.parts:
            raise ValueError(f"commit path must stay inside the worktree: {raw}")
        relative = value.as_posix()
        if relative not in changed:
            raise ValueError(f"commit path is not changed: {relative}")
        candidate = root
        for part in value.parts:
            candidate /= part
            if candidate.is_symlink():
                target = Path(os.readlink(candidate))
                if target.is_absolute():
                    raise ValueError(f"unsafe symlink target for commit path: {relative}")
        try:
            candidate.resolve(strict=False).relative_to(root)
        except ValueError as exc:
            raise ValueError(f"symlink target escapes the worktree: {relative}") from exc
        result.append(relative)
    return list(dict.fromkeys(result))

def index_snapshot(repo):
    value = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.strip()
    path = Path(value)
    if not path.is_absolute():
        path = (Path(repo) / path).resolve()
    return path, path.read_bytes() if path.exists() else None

def restore_index(snapshot):
    path, content = snapshot
    if content is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(content)

def scan_text(text, where):
    for label, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            raise RuntimeError(f"secret pattern {label} found in {where}")

class ScanLimit(RuntimeError):
    """A scan that took too long or could not be limited, so it says nothing about the text."""

class NoScanTimer(ScanLimit):
    """No timer can be set here, so the same scan fails again whatever the text is."""

def within_limit(where, check, *args):
    """check(*args), interrupted after SCAN_SECONDS; a clock read afterwards would not stop a pattern that backtracks forever."""
    armed = True
    def stop(*_):
        if armed: raise ScanLimit(f"the scan of {where} took longer than {SCAN_SECONDS} seconds, so it counts as refused")
    try:
        handler = signal.signal(signal.SIGALRM, stop)
    except (AttributeError, ValueError):  # no SIGALRM on this system, or not the main thread
        raise NoScanTimer(f"cannot limit the time of the scan of {where}, so it was not scanned and counts as refused") from None
    started, timer = time.monotonic(), (0, 0)
    try:
        try:
            timer = signal.setitimer(signal.ITIMER_REAL, SCAN_SECONDS, SCAN_SECONDS)
            return check(*args)
        finally:
            armed = False  # an alarm from here on must not keep the rest from being restored
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler or signal.SIG_DFL)
        if timer[0]: signal.setitimer(signal.ITIMER_REAL, max(timer[0] - (time.monotonic() - started), 0.001), timer[1])

def is_redacted(value):
    value = unquote(value)
    return any(pattern.fullmatch(text) for text in (value, value.rstrip(").,:!?]}>")) for pattern in (REDACTED, AUTHORIZATION_WORD))

def is_opaque(value):
    return re.search(r"[A-Za-z]{20}", value) is not None or len(value) >= 8 and re.search(r"[0-9]|[a-z][A-Z]", value) is not None

def is_credential(header, scheme, value):
    if REDACTED.fullmatch(value) or AUTHORIZATION_WORD.fullmatch(value): return False
    if header: return True
    if scheme.lower() == "basic":  # only base64 of user:password, because "basic" is an ordinary word
        try:
            decoded = base64.b64decode(value + "=" * (-len(value) % 4), validate=True).decode()
        except ValueError:
            return False
        return ":" in decoded and decoded.isprintable()
    return is_opaque(value)

def normalised(name):
    return re.sub(r"[\W_]", "", unquote_plus(name)).lower()

def names_credential(name):
    return bool(CREDENTIAL_NAME.search(normalised(name)) or re.search(r"(?i)[-_.]si[dg]\Z", name))

def is_secret_field(text, field):
    if not names_credential(field[1]): return False
    # Only the values of credential names are read here, so a value that holds another field is still searched.
    found = FIELD_VALUE.match(text, field.end())
    if not found or is_redacted(value := found[2] or found[3]): return False
    return not (field[1] in ("PWD", "OLDPWD") and value.startswith("/"))  # the shell's working directories

def is_authorization(scheme, value, rest):
    """Whether what follows an Authorization header name is a credential and not prose."""
    known = SCHEME.fullmatch(scheme)
    if not known:
        if is_redacted(scheme): return False
        if is_opaque(scheme) or not value and has_letter_and_digit(scheme): return True
    if not value or re.match(r"\$\{|\$\(|\{\{|%[s(]", value): return False
    if (parameter := re.match(r"([\w-]+)=(?!=)", value)) and (PLAIN_PARAMETER.fullmatch(parameter[1]) or not is_opaque(parameter[1])):
        return any(not PLAIN_PARAMETER.fullmatch(name) and not is_redacted(content)
                   for name, content in AUTHORIZATION_PARAMETER.findall(value + rest))
    if is_redacted(value) or AUTHORIZATION_STATUS.fullmatch(value): return False
    # Without a digit only a known scheme with nothing but one word after it is a header.
    return has_letter_and_digit(value) or is_opaque(value) or known is not None and not re.match(r"[ \t]+\w", rest)

def has_letter_and_digit(value):
    return re.search(r"[A-Za-z]", value) is not None and re.search(r"[0-9]", value) is not None

def evidence_secret(text):
    """The kind of credential in the text, or None."""
    if JWT.search(text): return "jwt"
    if (any(is_credential(*match.groups()) for match in AUTHORIZATION.finditer(text))
            or any(is_authorization(*match.groups()) for match in AUTHORIZATION_HEADER.finditer(text))): return "authorization"
    return "credential-field" if any(is_secret_field(text, match) for match in FIELD.finditer(text)) else None

def scan_evidence_text(text, where):
    def scan():
        scan_text(text, where)
        # A URL inside a URL is percent-encoded.
        found = evidence_secret(text) or (evidence_secret(plain) if (plain := unquote(text)) != text else None)
        if found: raise RuntimeError(f"secret pattern {found} found in {where}")
    within_limit(where, scan)

def scan_added_lines(repo):
    patch = git(repo, "--literal-pathspecs", "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv",
                "--unified=0").stdout
    added = "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))
    scan_text(added, "added lines")
    return "regex"

def scan_staged(repo, timeout=None):
    executable = shutil.which("gitleaks")
    if not executable: return scan_added_lines(repo)
    try:
        result = subprocess.run([executable, "protect", "--staged"], cwd=repo, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"gitleaks took longer than {timeout} seconds, so the scan counts as refused") from None
    if result.returncode:
        raise RuntimeError("gitleaks found a secret or could not scan the staged changes")
    return "gitleaks"

def commit_paths(repo, flow_id, paths, message):
    expected = f"af/{flow_id}"
    branch = git(repo, "branch", "--show-current").stdout.strip()
    if branch != expected:
        raise RuntimeError(f"gate commit requires branch {expected}")
    snapshot = index_snapshot(repo)
    try:
        chosen = safe_commit_paths(repo, paths)
        result = git(repo, "--literal-pathspecs", "add", "-A", "--", *chosen, check=False)
        if result.returncode: raise RuntimeError(result.stderr.strip() or "git add failed")
        staged = set(git_paths(repo, "diff", "--cached", "--no-renames", "--name-only", "-z"))
        if staged != set(chosen):
            raise RuntimeError("staged paths must match --paths; clear unrelated staged changes first")
        scanner = scan_staged(repo)
        commit = git(repo, "commit", "-m", message, check=False)
        if commit.returncode:
            raise RuntimeError(commit.stderr.strip() or "git commit failed")
        sha = git(repo, "rev-parse", "HEAD").stdout.strip()
        return {"commit": sha, "paths": chosen, "secret_scan": scanner}
    except Exception:
        restore_index(snapshot)
        raise

def flow_context(repo, flow_id):
    record = read_record(state_path(repo, flow_id))
    if not record.get("config_path"):
        raise RuntimeError(f"flow {flow_id} has no recorded config path")
    path = Path(record.get("worktree_path", "")).resolve()
    if not path.is_dir() or Path(git(path, "rev-parse", "--show-toplevel").stdout.strip()).resolve() != path:
        raise RuntimeError(f"flow worktree is unavailable: {path}")
    if git(path, "branch", "--show-current").stdout.strip() != f"af/{flow_id}":
        raise RuntimeError(f"flow worktree is not on branch af/{flow_id}")
    if common_dir(path) != common_dir(repo):
        raise RuntimeError(f"flow worktree belongs to another repository: {path}")
    return record, path

def dirty(worktree):
    return bool(git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout)

def checkout(worktree):
    """[branch ref, commit] the worktree has checked out."""
    return [git(worktree, *query, check=False).stdout.strip()
            for query in (("symbolic-ref", "--quiet", "HEAD"), ("rev-parse", "HEAD"))]

def open_regular(path):
    # O_NONBLOCK: opening a FIFO without a writer would wait forever.
    stream = open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    if stat.S_ISREG(os.fstat(stream.fileno()).st_mode): return stream
    stream.close()
    raise OSError(0, "not a regular file")

def file_sha256(path):
    digest = hashlib.sha256()
    with open_regular(path) as stream:
        for block in iter(lambda: stream.read(1 << 20), b""): digest.update(block)
    return digest.hexdigest()

def write_private(path, content):
    """Create a file that only its owner can read, whatever the umask is and from its first moment on."""
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)  # the umask may have removed more
        stream.write(content)

def open_input(source, label):
    # Messages name the option, not the path or the content: either could hold a secret.
    try:
        return open_regular(source)
    except OSError as exc:
        raise RuntimeError(f"{label} must be an existing regular file, not a symlink ({exc.strerror})") from None

def media_suffix(path):
    """File name suffix for an image or video, recognised by its leading bytes; None for anything else."""
    with open_regular(path) as stream: start = stream.read(64)
    if start.startswith(b"\x89PNG\r\n\x1a\n"): return "png"
    if start.startswith(b"\xff\xd8\xff"): return "jpg"
    if start.startswith((b"GIF87a", b"GIF89a")): return "gif"
    if start[:4] == b"RIFF" and start[8:12] == b"WEBP": return "webp"
    if start[4:8] == b"ftyp":
        if len(start) < 12 or start[8:12] in (b"M4A ", b"M4B ", b"M4P "): return None  # cut off, or audio only
        return {b"qt  ": "mov", b"heic": "heic", b"heix": "heic", b"mif1": "heic", b"avif": "avif"}.get(start[8:12], "mp4")
    if start.startswith(b"\x1a\x45\xdf\xa3"): return "webm" if b"webm" in start else "mkv"
    return None

def is_steps_text(content):
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    # Letters, digits, punctuation or symbols; the listed ones have no glyph.
    return "\0" not in text and any(unicodedata.category(char)[0] in "LNPS" and char not in "\u115f\u1160\u2800\u3164\uffa0" for char in text)

def is_host(host):
    """Whether this is an IP address or a host name, international ones included; may raise ValueError instead."""
    if ":" in host: return "%" not in host and bool(ipaddress.IPv6Address(host))
    name = host.encode("idna").decode()
    labels = name.removesuffix(".").split(".")
    if labels[-1].isdigit(): ipaddress.IPv4Address(name)
    return len(name) <= 253 and all(re.fullmatch(r"(?!-)[A-Za-z0-9_-]{1,63}(?<!-)", label) for label in labels)

def check_link(link):
    """Refuse a link that is not a plain web address or that carries a credential, without repeating it."""
    try:
        parts = urlsplit(link)
        valid = (parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc and is_host(parts.hostname)
                 and ("[" in parts.netloc) == (":" in parts.hostname) and link.isprintable() and " " not in link and (parts.port or True))
    except ValueError:  # its text would repeat the link
        valid = False
    if not valid:
        raise ValueError("the evidence link must be an http or https URL with a valid host, without whitespace, "
                         "control characters or user:password@")
    scan_evidence_text(link, "the evidence link")
    for text in (link, unquote(link)):  # a URL inside a URL is percent-encoded
        # Fragments can hold a route with its own query, so every separator starts a parameter.
        fields = [part.partition(sign)[::2] for part in re.split(r"[?#&;]", text)[1:] for sign in "=:"]
        if LINK_USER.search(text) or any(value and (names_credential(name) or LINK_NAME.search(normalised(name))) for name, value in fields):
            raise ValueError("the evidence link has a credential in it, such as a query or fragment parameter: "
                             "use a link that is safe to publish")

def scan_evidence(worktree, steps, link):
    scan_evidence_text(steps.decode(), "the --steps file")
    if not shutil.which("gitleaks"): return
    with tempfile.TemporaryDirectory(prefix="af-evidence-scan-") as temp:
        git(temp, "init", "--template=", "-q")
        write_private(Path(temp) / "steps.txt", steps)
        (Path(temp) / "link.txt").write_text(link + "\n")
        git(temp, "add", "-f", "--", "steps.txt", "link.txt")
        for name in (".gitleaks.toml", ".gitleaksignore"):
            if (worktree / name).is_file(): shutil.copyfile(worktree / name, Path(temp) / name)
        scan_staged(temp, SCAN_SECONDS)

def record_visual_evidence(root, args):
    """Store proof that the screen was operated at the flow head: all of it or nothing."""
    record, worktree = flow_context(root, args.flow_id)
    if "visual_evidence" not in load_recorded_config(record, root):
        raise RuntimeError("visual_evidence is not configured for this repository")
    head = flow_head(root, args.flow_id)
    def check_checkout():
        if checkout(worktree) != [f"refs/heads/af/{args.flow_id}", head]:
            raise RuntimeError("the flow branch or checkout moved: operate the screen again at the new head")
        if dirty(worktree):
            raise RuntimeError("the flow worktree has uncommitted or untracked files: commit first, "
                               "and keep the evidence files outside the worktree")
    check_checkout()
    check_link(args.link)
    created = datetime.now(timezone.utc)
    final = evidence_directory(root, args.flow_id) / f"visual-evidence-{created.strftime('%Y%m%dT%H%M%S%fZ')}"
    final.parent.mkdir(parents=True, exist_ok=True)
    # The leading dot keeps a draft that a killed process leaves behind from being read as evidence.
    draft = Path(tempfile.mkdtemp(prefix=".visual-evidence-", dir=final.parent))
    try:
        files = []
        for number, source in enumerate(args.media, 1):
            label, copy = f"--media file {number}", draft / f"media-{number}"
            with open_input(source, label) as stream, copy.open("xb") as target: shutil.copyfileobj(stream, target)
            if not copy.stat().st_size: raise RuntimeError(f"{label} is empty")
            suffix = media_suffix(copy)
            if not suffix:
                raise RuntimeError(f"{label} is not a PNG, JPEG, GIF, WebP, MP4, MOV, HEIC, AVIF, Matroska or WebM file")
            copy = copy.rename(copy.with_suffix(f".{suffix}"))
            files.append({"name": copy.name, "kind": "media", "sha256": file_sha256(copy)})
        with open_input(args.steps, "--steps file") as stream: content = stream.read()
        if not is_steps_text(content):
            raise RuntimeError("--steps file must be UTF-8 text that is not blank and has no NUL byte")
        # A killed process must not leave unscanned steps in the evidence directory, so they enter it after the scan.
        scan_evidence(worktree, content, args.link)
        write_private(draft / "steps.txt", content)
        files.append({"name": "steps.txt", "kind": "steps", "sha256": hashlib.sha256(content).hexdigest()})
        write_record(draft / "record.json", {"head": head, "created_at": created.isoformat(), "link": args.link, "files": files})
        check_checkout()
        os.rename(draft, final)
    finally:
        shutil.rmtree(draft, ignore_errors=True)
    return {"head": head, "link": args.link, "path": str(final), "files": files}

class Unreadable(Exception):
    """Evidence that is there but cannot be read. Neither OSError nor RuntimeError, so that it is never taken for damage."""

# The file is gone or is no regular file, which is no question of access.
NO_ACCESS_PROBLEM = {0, None, errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENAMETOOLONG, errno.ENXIO, errno.EOPNOTSUPP}

def raise_unreadable(exc, path, file=False):
    """Raise Unreadable when the error means that evidence cannot be read; `file`: only a regular file counts as evidence."""
    if exc.errno in NO_ACCESS_PROBLEM: return
    path = exc.filename or path
    if file:
        with contextlib.suppress(OSError):
            if not stat.S_ISREG(os.lstat(path).st_mode): return
    raise Unreadable(f"the visual evidence cannot be read: {path} ({exc.strerror}): "
                     "make it readable for you, then run the same gate command again") from None

def visual_record_intact(directory, record):
    try:
        check_link(record["link"])
        files = record["files"]
        if datetime.fromisoformat(record["created_at"]).utcoffset() is None or directory.is_symlink(): return False
        names = [item["name"] for item in files]
        media = [item["name"] for item in files if item["kind"] == "media"]
        if (not media or len(set(names)) != len(names)
                or [item["name"] for item in files if item["kind"] != "media"] != ["steps.txt"]
                or any(item["kind"] not in ("media", "steps") for item in files)):
            return False
        for name in media:
            found = re.fullmatch(r"media-[0-9]+\.([a-z0-9]+)", name)
            if not found or media_suffix(directory / name) != found[1]: return False
        if any(file_sha256(directory / item["name"]) != item["sha256"] for item in files if item["kind"] == "media"): return False
        with open_regular(directory / "steps.txt") as stream: steps = stream.read()
        return [hashlib.sha256(steps).hexdigest()] == [item["sha256"] for item in files if item["kind"] == "steps"] and is_steps_text(steps)
    except ScanLimit:
        raise
    except OSError as exc:
        raise_unreadable(exc, directory, file=True)
        return False
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
        return False

FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
VISUAL_RECORD = re.compile(r"visual-evidence-[0-9]{8}T[0-9]{12}Z")

def visual_records(root, flow_id):
    """Record directories, newest first."""
    directory = evidence_directory(root, flow_id)
    def is_directory(path):
        try:
            return stat.S_ISDIR(os.stat(path).st_mode)
        except OSError as exc:  # Path.is_dir() may hide that a record cannot be read
            raise_unreadable(exc, path)
            return False
    try:
        paths = sorted(directory.iterdir(), reverse=True)  # glob() would hide it too
    except OSError as exc:
        raise_unreadable(exc, directory)
        return []
    return [path for path in paths if VISUAL_RECORD.fullmatch(path.name) and is_directory(path)]

def evidence_state(root, flow_id):
    """Identity, size and times of every record directory and its files, without following links; None when one vanished.

    Raises Unreadable, so that evidence that cannot be read never equals a verified state."""
    def state(path):
        found = os.lstat(path)
        return str(path), found.st_dev, found.st_ino, found.st_mode, found.st_size, found.st_mtime_ns, found.st_ctime_ns
    try:
        return [state(path) for record in visual_records(root, flow_id) for path in (record, *sorted(record.iterdir()))]
    except OSError as exc:
        raise_unreadable(exc, evidence_directory(root, flow_id))
        return None

def visual_evidence(root, worktree, flow_id, head):
    """(proof from the newest record at `head`, why there is none and the command to run, state of the records it was read from)."""
    again = (f"operate the screen at {head[:12]}, then run af gate evidence --repo {shlex.quote(str(worktree))} "
             f"--flow-id {flow_id} --media FILE [FILE ...] --steps FILE --link URL")
    # Hashing large files takes time: a record published or changed meanwhile was not what was checked.
    for _ in range(3):
        try:
            state = evidence_state(root, flow_id)
            answer = newest_visual_evidence(visual_records(root, flow_id), head, again)
            if state is not None and evidence_state(root, flow_id) == state: return *answer, state
        except Unreadable as exc:
            return None, str(exc), None
    return None, f"the visual evidence keeps changing while it is checked: wait for af gate evidence to finish, or {again}", None

def newest_visual_evidence(records, head, again):
    damaged = f"the visual evidence is damaged: {again}"
    other = None
    for directory in records:
        try:
            with open_regular(directory / "record.json") as stream: record = json.loads(stream.read().decode())
        except (OSError, RecursionError, ValueError) as exc:
            if isinstance(exc, OSError): raise_unreadable(exc, directory / "record.json", file=True)
            record = None
        # A damaged record may be the newest one of this head, so an older one does not replace it.
        if not isinstance(record, dict) or not isinstance(record.get("head"), str) or not FULL_SHA.fullmatch(record["head"]): return None, damaged
        if record["head"] == head:
            try:
                if not visual_record_intact(directory, record): return None, damaged
            except NoScanTimer as exc:
                return None, (f"the stored evidence link could not be checked: {exc}; "
                              "run af gate from its command line on a system with SIGALRM, such as macOS or Linux")
            except ScanLimit as exc:
                return None, (f"the stored evidence link could not be checked: {exc}; run the same gate command again; "
                              f"if it happens again, record the evidence again with another link: {again}")
            return {"head": head, "link": record["link"], "path": str(directory)}, None
        other = other or record["head"]
    if other:
        return None, (f"visual evidence is recorded for another head ({other[:12]}); "
                      f"new commits need operating and recording again: {again}")
    return None, f"screen files changed, but no visual evidence is recorded: {again}"

def add_gate_parser(commands):
    parser = commands.add_parser("gate", help="run test, commit, and merge gates")
    actions = parser.add_subparsers(dest="gate_action", required=True)
    for name in ("test", "decide", "merge"):
        action = add_flow_args(actions.add_parser(name))
        if name == "test":
            action.add_argument("--suite", choices=("focused", "related", "full", "local"), required=True,
                                help="related runs the tests af finds for the flow's changes, or tests.full when unsure; "
                                     "local runs ci_evidence.local_test, the tests PR CI does not run")
            action.add_argument("--files", nargs="+", action="extend", metavar="FILE",
                                help="with --suite focused: run only these test files, relative to the repository root "
                                     "(replaces {files} in tests.focused)")
        else:
            action.add_argument("--tests", choices=("pass", "fail", "pending", "ci"), required=True,
                                help="ci: af itself checks the PR's CI at the flow head (needs ci_evidence in the config)")
            action.add_argument("--reviews", choices=("pass", "fail", "pending"), required=True)
            action.add_argument("--reviewed-head", metavar="SHA",
                                help="the commit the reviews covered, as stated by the host; must be the full SHA of the flow head, and is "
                                     "required when tests or CI failed at an earlier head")
        if name == "merge":
            action.add_argument("--owner-approved", action="store_true",
                                help="the owner approved merging an ask decision or a diff that touches owner_approval_paths")
    evidence = add_flow_args(actions.add_parser(
        "evidence", help="record proof that the changed screen was operated at the flow head (needs visual_evidence in the config)"))
    evidence.add_argument("--media", nargs="+", action="extend", metavar="FILE", required=True,
                          help="screenshots or videos; af does not scan them for secrets, so look at them first")
    evidence.add_argument("--steps", metavar="FILE", required=True, help="text output of the operated steps")
    evidence.add_argument("--link", metavar="URL", required=True, help="where reviewers can see the evidence; gate merge needs it in the PR")
    commit = add_flow_args(actions.add_parser("commit"))
    commit.add_argument("--paths", nargs="+", required=True)
    commit.add_argument("--message", required=True)

def emit(result, status=0):
    print(json.dumps(result, ensure_ascii=False))
    return status

OWNER_STATUS = 3
OFF_ORIGIN = ("base_sha is not on origin's default branch: the PR would carry unpushed commits; "
              "run git fetch origin or start the flow from origin's default branch")
DECISION_STATUS = {"merge": 0, "ask": 0, "blocked": 2, "owner": OWNER_STATUS}

def base_off_origin(worktree, base):
    """True when origin's default branch is known locally and base is not part of it (local refs only)."""
    if "origin" not in git(worktree, "remote").stdout.split(): return False
    default = git(worktree, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/HEAD^{commit}", check=False)
    return default.returncode == 0 and git(worktree, "merge-base", "--is-ancestor", str(base),
                                           default.stdout.strip(), check=False).returncode != 0

def change_base(remotes, worktree, flow_id, recorded, head):
    """Where the flow's changes start: base_sha, or with a remote the merge-base with its default branch."""
    recorded = git(worktree, "rev-parse", "--verify", f"{recorded}^{{commit}}").stdout.strip()
    if not remotes: return recorded
    remote = chosen_remote(remotes)
    default, tracking = fetch_default_branch(remotes, remote)
    merged = git(worktree, "merge-base", "--all", head, tracking, check=False)
    if merged.returncode > 1: raise RuntimeError(merged.stderr.strip() or "git merge-base failed")
    bases = merged.stdout.split()
    if not bases: raise RuntimeError(f"af/{flow_id} and {remote}'s {default} have no common ancestor")
    if len(bases) > 1:
        raise RuntimeError(f"af/{flow_id} and {remote}'s {default} have several merge bases: "
                           f"merge {default} into af/{flow_id} and retry")
    return bases[0]

def evaluate(root, args, tip=None):
    """Return (decision result, exit status, flow worktree or None, recheck); shared by gate decide and gate merge.

    recheck(verify=True) verifies the visual evidence again in full. recheck() is quick and local, neither hashes nor uses the
    network, and is the last thing gate merge does before it merges. Both say what changed since, or None."""
    head = tip or flow_head(root, args.flow_id)
    shas = {"head": head} if head else {}
    def blocked(reason, worktree):
        return {"decision": "blocked", "reasons": [reason], **shas}, 2, worktree, None
    try:
        record, worktree = flow_context(root, args.flow_id)
        config = load_recorded_config(record, root)
    except (RuntimeError, ValueError) as exc:
        return blocked(f"cannot load required config: {exc}", None)

    if git(worktree, "status", "--porcelain=v1", "-z").stdout:
        return blocked("uncommitted changes: run af gate commit first", worktree)
    try:
        if not head: raise RuntimeError(f"af/{args.flow_id} does not exist")
        remotes = flow_remotes(root, worktree)
        base = change_base(remotes, worktree, args.flow_id, record.get("base_sha"), head)
    except (RuntimeError, ValueError) as exc:
        return blocked(f"cannot compute the change base: {exc}", worktree)
    shas["base"] = base
    try:
        high = high_risk_paths(worktree, config.get("high_risk_paths", []), base, head)
        owner = high_risk_paths(worktree, config.get("owner_approval_paths", []), base, head)
        screens = high_risk_paths(worktree, config.get("visual_evidence", {}).get("paths", []), base, head)
    except (RuntimeError, ValueError) as exc:
        return blocked(f"cannot check changed paths: {exc}", worktree)
    if args.tests not in ("pass", "ci") or args.reviews != "pass":
        decision, reasons = "blocked", ["tests and reviews must pass"]
    elif args.tests == "pass" and (problem := test_problem(root, args, config, head)):
        decision, reasons = "blocked", [problem]
    elif base_off_origin(worktree, record.get("base_sha")):
        decision, reasons = "blocked", [OFF_ORIGIN]
    # flows started before the reflection gate carry no require_reflection field and are not blocked
    elif record.get("require_reflection", False) and not has_reflection(evidence_directory(root, args.flow_id)):
        decision, reasons = "blocked", ["no reflection recorded: run af reflect"]
    elif owner:
        decision, reasons = "owner", ["payment paths need the owner's approval before merging"]
    elif high:
        decision, reasons = "ask", ["high-risk paths require owner review"]
    elif not config.get("auto_merge", True):
        decision, reasons = "ask", ["auto_merge is disabled"]
    else:
        decision, reasons = "merge", []
    evidence = {}
    if args.tests == "ci" and decision != "blocked":
        try:
            evidence["ci_evidence"] = ci_evidence(root, worktree, args, config, head, remotes)
        except RuntimeError as exc:
            decision, reasons = "blocked", [f"no CI evidence for the tests: {exc}"]
    if problem := review_problem(root, args, head):
        decision, reasons = "blocked", [*(reasons if decision == "blocked" else []), problem]
    proof = verified = None
    if screens:
        evidence["visual_evidence_paths"] = screens
        proof, problem, verified = visual_evidence(root, worktree, args.flow_id, head)
        if proof: evidence["visual_evidence"] = proof
        else: decision, reasons = "blocked", [*(reasons if decision == "blocked" else []), problem]
    def recheck(verify=False):
        nonlocal verified
        if verify:
            if not screens: return None
            latest, problem, verified = visual_evidence(root, worktree, args.flow_id, head)
            return problem or (None if latest == proof else "visual evidence was recorded again: run af gate merge again")
        if flow_head(root, args.flow_id) != head: return f"af/{args.flow_id} moved after it was checked"
        try:
            if flow_remotes(root, worktree) != remotes: return "the Git remotes changed after they were checked"
        except RuntimeError as exc:
            return f"cannot read the Git remotes again: {exc}"
        if problem := test_problem(root, args, config, head) or review_problem(root, args, head): return problem
        try:
            if not screens or evidence_state(root, args.flow_id) == verified: return None
        except Unreadable as exc:
            return str(exc)
        return "the visual evidence changed after it was verified: run af gate merge again"
    return ({"decision": decision, "reasons": reasons, "high_risk_paths": high, "owner_approval_paths": owner,
             **evidence, **({"reviewed_head": head} if args.reviewed_head and decision != "blocked" else {}), **shas},
            DECISION_STATUS[decision], worktree, recheck)

FAILING_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
AUTO_MERGE_MUTATION = ("mutation($id: ID!, $oid: GitObjectID!) { enablePullRequestAutoMerge(input: "
                       "{pullRequestId: $id, mergeMethod: SQUASH, expectedHeadOid: $oid}) { pullRequest { number } } }")

def run_gh(worktree, *args):
    try:
        return subprocess.run(["gh", *args], cwd=worktree, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, 127, "", f"gh failed: {exc}")

def check_name(item):
    return item.get("name") or item.get("context") or "unnamed check"

def classify_checks(rollup):
    """Return (names of failing checks, names of pending checks)."""
    failing, pending = [], []
    for item in rollup:
        name = check_name(item)
        if "state" in item:
            if item["state"] in ("FAILURE", "ERROR"): failing.append(name)
            elif item["state"] in ("PENDING", "EXPECTED"): pending.append(name)
        elif item.get("conclusion") in FAILING_CONCLUSIONS: failing.append(name)
        elif item.get("status") != "COMPLETED": pending.append(name)
    return failing, pending

def gh_json(worktree, *args):
    result = run_gh(worktree, *args)
    if result.returncode: raise RuntimeError(result.stderr.strip() or f"gh {' '.join(args[:2])} failed")
    try:
        return json.loads(result.stdout)
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(f"gh {' '.join(args[:2])} returned invalid JSON: {exc}") from exc

def required_checks(worktree, base, repo="{owner}/{repo}"):
    """Names GitHub auto-merge waits for on the base branch (protection plus rulesets); raises when unreadable."""
    return base_branch_rules(worktree, base, repo)[0]

def base_branch_rules(worktree, base, repo="{owner}/{repo}"):
    """(required check names, the branch's SHA on GitHub or None, types of its rules); raises when the checks are unreadable."""
    if not base: raise RuntimeError("cannot read required checks: the pull request has no base branch")
    base = quote(base)  # gh api would replace {owner}, {repo} and {branch} in it
    branch = gh_json(worktree, "api", f"repos/{repo}/branches/{base}")
    # The rules endpoint returns 30 rules per page; --slurp wraps all pages in one outer array.
    pages = gh_json(worktree, "api", f"repos/{repo}/rules/branches/{base}", "--paginate", "--slurp")

    def shaped(value, kind, what, required=False):
        if value is None and not required: return kind()
        if not isinstance(value, kind): raise RuntimeError(f"cannot read required checks: unexpected {what}")
        return value

    def contexts(items, what):
        if not all(isinstance(item, dict) and isinstance(item.get("context"), str) for item in items):
            raise RuntimeError(f"cannot read required checks: unexpected {what}")
        return {item["context"] for item in items}

    shaped(branch, dict, "response shape", required=True)
    shaped(pages, list, "response shape", required=True)
    if not all(isinstance(page, list) for page in pages):
        raise RuntimeError("cannot read required checks: unexpected response shape")
    protection = shaped(shaped(branch.get("protection"), dict, "protection")
                        .get("required_status_checks"), dict, "required_status_checks")
    names, kinds = set(), []
    legacy = shaped(protection.get("contexts"), list, "contexts")
    if not all(isinstance(name, str) for name in legacy):
        raise RuntimeError("cannot read required checks: unexpected contexts")
    checks = contexts(shaped(protection.get("checks"), list, "checks"), "checks")
    if protection.get("enforcement_level") != "off":
        names.update(legacy, checks)
    for rule in (rule for page in pages for rule in page):
        if not isinstance(rule, dict): raise RuntimeError("cannot read required checks: unexpected rule")
        kinds.append(rule.get("type"))
        if rule.get("type") == "required_status_checks":
            parameters = shaped(rule.get("parameters"), dict, "rule parameters")
            names.update(contexts(shaped(parameters.get("required_status_checks"), list, "rule checks"), "rule checks"))
    commit = branch.get("commit")
    return names, commit.get("sha") if isinstance(commit, dict) else None, kinds

# Rules that demand a check without naming it.
UNNAMED_CHECK_RULES = ("workflows", "code_scanning", "code_quality")

def workflow_triggers(worktree, remotes, base, tip):
    """What the workflow files at the flow head, on the PR's base and on the default branch say about checks to come.

    None when there is no file at all, else (what could not be fetched or read from Git or None, why a pull request or push may
    start one or None, why none does, SHA of the fetched base or None)."""
    def why(exc): return " ".join(str(exc).split())
    remote, tips, failures, causes = chosen_remote(remotes), {}, [], []
    try:
        # GitHub runs pull_request_target from the default branch, whatever the base of the PR.
        default, tracking = fetch_default_branch(remotes, remote)
        tips[default] = commit_of(worktree, tracking)
    except (RuntimeError, ValueError) as exc:
        failures.append(f"cannot read the default branch: {why(exc)}")
    if base not in tips:
        try:
            tips[base] = commit_of(worktree, fetch_branch(remotes, remote, base))
        except (RuntimeError, ValueError) as exc:
            failures.append(f"cannot read branch {base}: {why(exc)}")
    sides = [("at the flow head", tip), *((f"on {name}", tips[name]) for name in sorted(tips, key=lambda name: name != base))]
    events, found = set(), False
    for side, sha in sides:
        try:
            entries = git_bytes(worktree, "ls-tree", "-r", "-z", sha, "--", ".github/workflows/").split(b"\0")[:-1]
        except RuntimeError as exc:
            failures.append(f"cannot read the workflow files {side}: {why(exc)}")
            continue
        for entry in entries:
            found = True
            details, _, path = entry.partition(b"\t")
            name = f"{path.decode(errors='replace')} {side}"
            try:
                _, kind, blob = details.decode().split()
                if kind == "commit": raise ValueError("it is a submodule")
                # A symlink's blob is its target, which does not read as a workflow.
                starts = workflow_events(git_bytes(worktree, "cat-file", "blob", blob))
            except RuntimeError as exc:
                failures.append(f"cannot read {name}: {why(exc)}")
                continue
            except ValueError as exc:
                causes.append(f"{name}: cannot read its `on`: {why(exc)}")
                continue
            events.update(starts)
            causes += [f"{name} starts on {event}" for event in starts if event not in SAFE_EVENTS]
    if not found and not failures: return None
    return (failures[0] if failures else None, causes[0] if causes else None,
            f"every workflow file {', '.join(side for side, _ in sides)} starts only by: {', '.join(sorted(events))}", tips.get(base))

PR_FIELDS = "id,number,url,state,headRefOid,baseRefName,statusCheckRollup"

def check_outcome(item):
    if "state" in item: return item["state"] or "unknown"
    if item.get("status") != "COMPLETED": return item.get("status") or "unknown"
    return item.get("conclusion") or "unknown"

def checks_without_success(rollup):
    """Every finished check that did not succeed, with its outcome; GitHub itself counts SKIPPED and NEUTRAL as passed."""
    return [f"{check_name(item)} ({check_outcome(item)})" for item in rollup
            if check_outcome(item) != "SUCCESS" and not classify_checks([item])[1]]

def passed_checks(worktree, repo, names, pr, head):
    """Names of the listed and GitHub-required checks when all of them succeeded on this PR at head; else raises."""
    rollup = pr.get("statusCheckRollup") or [] if isinstance(pr, dict) else None
    if not isinstance(rollup, list) or not all(isinstance(item, dict) for item in rollup):
        raise RuntimeError("unexpected pull request data from gh")
    number = pr.get("number")
    if str(pr.get("url")).casefold() != f"https://github.com/{repo}/pull/{number}".casefold():
        raise RuntimeError(f"the pull request {pr.get('url')} is not in {repo}")
    if pr.get("state") != "OPEN": raise RuntimeError(f"PR {number} is not open")
    if pr.get("headRefOid") != head: raise RuntimeError(f"PR {number} is not at the flow head {head[:12]}")
    names = sorted({*names, *required_checks(worktree, pr.get("baseRefName"), repo)})
    problems = []
    for name in names:
        # Several runs can share a name; every one of them must have succeeded.
        outcomes = {check_outcome(item) for item in rollup if check_name(item) == name} or {"missing"}
        problems += [f"{name} ({outcome})" for outcome in sorted(outcomes - {"SUCCESS"})]
    if problems: raise RuntimeError(f"checks without success on PR {number}: {', '.join(problems)}")
    return names

def ci_evidence(root, worktree, args, config, head, remotes):
    """Proof that PR CI, plus the local_test CI does not cover, passed at head; raises RuntimeError without it."""
    settings = config.get("ci_evidence")
    if not settings: raise RuntimeError("ci_evidence is not configured for this repository")
    if not remotes:
        raise RuntimeError("a merge without a Git remote needs the local full suite (--tests pass)")
    if problem := test_problem(root, args, config, head): raise RuntimeError(problem)
    repo = settings["repo"]
    pr = gh_json(worktree, "pr", "view", f"af/{args.flow_id}", "--json", PR_FIELDS)
    checks = passed_checks(worktree, repo, settings["checks"], pr, head)
    return {"repo": repo, "pr": pr["number"], "checks": checks, "local_test": settings["local_test"]}

LINK_TITLE = r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\((?:[^()\\]|\\.)*\))"""
# Link targets and URLs, leftmost first. `rest` is what makes an inline target malformed; it still belongs to it.
LINK_TOKEN = re.compile(
    r"(?is)(?P<inline>\]\()\s*(?:<([^<>\n]*)>|((?!<)(?:[^\s()\\]|\\\S|\((?:[^\s()\\]|\\\S)*\))*))"
    rf"(?:(?=[\s)]|\Z)(?:\s+{LINK_TITLE}\s*\))?|(?P<rest>\S+))"
    rf"|\]:\s*(?:<([^<>\n]*)>|((?!\[)\S+))(?:\s+{LINK_TITLE})?"  # reference definition
    r"""|(?<!\S)(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))"""
    r"|<([a-z][a-z0-9+.-]*:[^\s<>]*)>"
    r"|(?P<url>(?:(?:https?|ftp)://|www\.)(?:(?!\]\()[^\s<])*)")

HTML_COMMENT = re.compile(r"(?s)<!--.*?(?:-->|\Z)")
# An <a> tag with its text, up to the next <a> or </a>. A quote that is never closed ends the tag, so that no text is read twice.
HTML_ANCHOR = re.compile(r"""(?is)<a(?=[\s/>])((?:[^>"']|"[^"]*"|'[^']*')*)(?:(?:>|(?=["']))(?P<text>.*?)(?=</?a[\s/>]|\Z)|\Z)""")
HTML_ATTRIBUTE = re.compile(r"""([^\s"'>/=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+))?""")

def shown_anchor(anchor):
    """The anchor with only its href; its text shows any URL. Images, and brackets for the Markdown around it, stay."""
    if anchor["text"] is None: return anchor[0]  # no complete tag, so plain text
    href = next((value for name, value in HTML_ATTRIBUTE.findall(anchor[1]) if name.lower() == "href"), None)
    if href is None: return "<a>" + anchor["text"]
    return f"<a href={href}>" + "".join(re.findall(r"(?i)<(?:img|video)\s[^<>]*>|\\.|[\[\]]", anchor["text"]))

CLOSING = "，。、；：！？”’」』）】》〉"

def has_link(text, link):
    """Whether text holds exactly this link, not one that merely contains it. When in doubt it does not."""
    text = HTML_ANCHOR.sub(shown_anchor, HTML_COMMENT.sub("<>", text))  # GitHub hides comments
    # ASCII only: Chinese text or punctuation may follow a URL directly. A link that is not ASCII could go on with it.
    word = "A-Za-z0-9" if link.isascii() else r"\w"
    # Punctuation after the link ends a sentence, unless more of a URL follows it. GitHub keeps the wrapping characters
    # " > | ` { } ^ in a longer URL, as in 1|v2, so they are skipped like punctuation; * _ ~ may close markup only after one of them.
    # After ASCII punctuation or such markup, as in 1?版本=2 or 1.中文, any other character may continue the URL; only closing CJK punctuation may follow.
    # Other text may follow the link, also after a wrapping character, only as long as no part of a URL comes after it, as in 1中文版.png.
    mark, wrap = r".,:;!?')\]", '">|`{}^'
    ends = (rf"(?![{mark}]*[*_~])"
            rf"(?![{mark}{wrap}*_~]*[{word}/#@$&(\[+=%\\-])"
            rf"(?![{wrap}]*[{mark}*_~][{mark}{wrap}*_~]*(?:[{CLOSING}][{wrap}{CLOSING}]*[^\s<{mark}{wrap}{CLOSING}]|[^\s<{mark}{wrap}*_~{CLOSING}]))"
            rf"(?![{mark}{wrap}*_~]*[^\x00-\x7f][^\s<]*[A-Za-z0-9./?=&#%+@$:~\\_-])")
    def closed(run):
        # * _ ~ may be part of a URL, so they close markup only when the same run opened it right before the link.
        # _ before a letter of any language closes nothing.
        return rf"(?:{re.escape(run[::-1])}(?!(?<=_)\w))?"
    end = counted = 0
    opened, plain, labelled = [], [], False  # positions of open [ and of links in plain text
    def close():
        """The text of a Markdown link shows any URL, so a link in it proves nothing."""
        start = opened.pop()
        while plain and plain[-1] > start: plain.pop()
    def count(stop):
        nonlocal labelled
        for bracket in re.compile(r"\\.|[\[\]]").finditer(text, counted, stop):
            if bracket[0] == "[": opened.append(bracket.start())
            elif bracket[0] == "]" and opened:
                follows = text[bracket.end():bracket.end() + 1]
                # The label of a reference definition: the same label elsewhere is the text of that link.
                if follows == ":" and plain and plain[-1] > opened[-1]: labelled = True
                if follows in ("[", ":"): close()
                else: opened.pop()
    for token in LINK_TOKEN.finditer(text):
        gap, start, end = text[end:token.start()], token.start(), token.end()
        if token["url"] is None:  # a link target: it must be this link and nothing else
            if token["inline"]:
                # Without an open [ this is no link, but part of the URL or text before it.
                count(start)
                counted = end
                if not opened: continue
                close()
            if token["rest"] is None and link in token.groups(): return True
            continue
        if not text.startswith(link, start): continue
        run = gap[len(gap.rstrip("*_~")):]
        before = text[max(start - len(run) - 2, 0):start - len(run)]
        if re.search(r"""[A-Za-z0-9/=?&#%+@<]\Z|=["']\Z""", before): continue
        after = closed(run) + ends
        if before.endswith("("):
            outer = gap[:len(gap) - len(run) - 1]
            after = rf"{closed(run)}(?:\s|\){closed(outer[len(outer.rstrip('*_~')):])}(?![^\x00-\x7f{CLOSING}]){ends})"
        if re.compile(after).match(text, start + len(link)): plain.append(start)
    count(len(text))
    return bool(plain) and not labelled

def pr_link_problem(worktree, flow_id, pr, tip, link):
    """Why the PR being merged does not show the evidence link in its body or a comment, or None."""
    number = pr.get("number")
    try:
        answer = gh_json(worktree, "pr", "view", f"af/{flow_id}", "--json", "number,headRefOid,body,comments")
        # True == 1 in Python, so only the exact type proves the same number.
        if (not isinstance(answer, dict) or type(answer.get("number")) is not int or type(number) is not int
                or not isinstance(answer.get("comments"), list)):
            raise RuntimeError("unexpected pull request data from gh")
        texts = [answer.get("body"), *(item.get("body") if isinstance(item, dict) else None for item in answer["comments"])]
        if not all(isinstance(text, str) for text in texts): raise RuntimeError("unexpected pull request data from gh")
    except (RuntimeError, ValueError):
        # Fixed text: what gh or the parser says could repeat a secret from the pull request.
        return (f"cannot read the body and comments of PR {number} for the evidence link: "
                "gh pr view returned invalid JSON, unexpected data or an error")
    if answer["number"] != number or answer.get("headRefOid") != tip:
        return f"the evidence link was looked up on another pull request or head than PR {number} at {tip[:12]}"
    try:
        if within_limit(f"PR {number} for the evidence link", lambda: any(has_link(text, link) for text in texts)): return None
    except RuntimeError as exc:
        return str(exc)
    return (f"PR {number} does not show the evidence link: add it to the PR body or run "
            f"gh pr comment {number} --body {shlex.quote(link)}")

def evidence_notes(result):
    ci, reviewed, visual = result.get("ci_evidence"), result.get("reviewed_head"), result.get("visual_evidence")
    return ([f"visual evidence {visual['link']} in {visual['path']}"] if visual else []) + (
        [f"tests proven by CI on PR {ci['pr']}: {', '.join(ci['checks'])}"] if ci else []) + (
        [f"reviewed head (host statement) {reviewed}"] if reviewed else [])

def merge_flow(root, args):
    # One tip SHA for every check and the merge itself, so a branch moved mid-gate cannot slip through.
    tip = flow_head(root, args.flow_id)
    result, status, worktree, recheck = evaluate(root, args, tip)
    result.setdefault("high_risk_paths", [])
    result.setdefault("owner_approval_paths", [])
    if status == 2:
        return result, status
    if result["decision"] in ("ask", "owner") and not args.owner_approved:
        # ask and owner both need the owner's OK; only --owner-approved lets either merge.
        return {**result, "reasons": [*result["reasons"], "not merged: rerun af gate merge with --owner-approved "
                                      "after the owner approves"]}, OWNER_STATUS

    def blocked(*reasons):
        return {**result, "decision": "blocked", "reasons": list(reasons)}, 2
    def changed(verify=False):
        """A blocked answer when what evaluate accepted no longer holds, or None."""
        problem = recheck(verify)
        if not problem: return None
        for key in ("ci_evidence", "reviewed_head", "visual_evidence"): result.pop(key, None)
        return blocked(f"changed before the merge: {problem}")

    def unlinked():
        """A blocked answer when screen files changed and the PR does not show the evidence link, or None."""
        proof = result.get("visual_evidence")
        problem = pr_link_problem(worktree, args.flow_id, pr, tip, proof["link"]) if proof else None
        return blocked(problem) if problem else None

    # A remote in either the primary checkout's or the flow worktree's config means the PR path.
    remotes = flow_remotes(root, worktree)
    if not remotes:
        return merge_locally(root, args, result, tip, changed)
    need_pr = "push the tested tip and open the PR first"
    view = run_gh(worktree, "pr", "view", f"af/{args.flow_id}", "--json", PR_FIELDS)
    try:
        pr = json.loads(view.stdout) if view.returncode == 0 else None
    except (ValueError, RecursionError):
        pr = None
    rollup = pr.get("statusCheckRollup") or [] if isinstance(pr, dict) else None
    if (not isinstance(rollup, list) or not all(isinstance(item, dict) for item in rollup)
            or pr.get("state") != "OPEN" or pr.get("headRefOid") != tip):
        return blocked(f"no open pull request at the tested tip {tip[:12]}: {need_pr}")
    result = {**result, "pr": pr.get("number"), "url": pr.get("url")}

    proven = result.get("ci_evidence")
    if proven:
        # evaluate read the PR earlier; the data this merge acts on must still prove the same thing.
        try:
            checks = passed_checks(worktree, proven["repo"], proven["checks"], pr, tip)
            if pr["number"] != proven["pr"] or checks != proven["checks"]:
                raise RuntimeError("the pull request or its required checks differ")
        except RuntimeError as exc:
            del result["ci_evidence"]
            return blocked(f"CI evidence changed before the merge: {exc}")

    failing, pending = classify_checks(rollup)
    payment = bool(result["owner_approval_paths"])
    stops = [f"CI is failing: {', '.join(failing)}"] if failing else []
    if payment and (listed := checks_without_success(rollup)):
        stops.append(f"payment changes need every check to succeed: {', '.join(listed)}")
    if stops: return blocked(*stops)
    if stop := unlinked(): return stop
    # An empty rollup with workflow files means CI may not have registered on the PR yet.
    unregistered = None if rollup else workflow_triggers(worktree, remotes, pr.get("baseRefName"), tip)
    no_checks = {}
    if pending or unregistered:
        def waiting(reason, **extra):
            return {**result, **extra, "merge": "waiting_for_ci", "reasons": [reason]}, 4
        def waiting_payment(names):
            # GitHub counts a skipped required check as passed, so auto-merge could merge without it.
            return waiting(f"payment changes never use GitHub auto-merge; checks not finished: {', '.join(names)}; "
                           "run af gate merge again when they are finished")
        if payment and pending: return waiting_payment(pending)
        # The rollup does not say which app produced a check, so a pending twin could hide behind a required name.
        names = [check_name(item) for item in rollup]
        twins = sorted({name for name in pending if names.count(name) > 1})
        if twins:
            return waiting(f"the same check name appears more than once and one is pending: {', '.join(twins)}")
        # GitHub auto-merge waits for required checks only; any other pending check could be skipped.
        try:
            required, github_sha, kinds = base_branch_rules(worktree, pr.get("baseRefName"))
        except RuntimeError as exc:
            return waiting(str(exc))
        unrequired = [name for name in pending if name not in required]
        if unrequired:
            return waiting(f"GitHub auto-merge would not wait for these non-required checks: {', '.join(unrequired)}")
        failure, cause, manual, base_sha = unregistered or (None,) * 4
        if failure and required:
            return waiting(f"CI has not registered checks and the workflow files could not be read: {failure}",
                           pr_checks={"expected": True, "why": failure})
        if unregistered and not required:
            base, cause = pr["baseRefName"], failure or cause
            # The fetched branch proves something only when it is the one GitHub merges into; origin can be a fork.
            if not cause and github_sha != base_sha:
                cause = f"{base} was fetched at {base_sha[:12]}, but GitHub does not report it at that commit"
            if not cause and (rule := next((kind for kind in kinds if kind in UNNAMED_CHECK_RULES), None)):
                cause = f"{base} has a rule of type {rule}, which can demand checks"
            if not cause and not all(isinstance(kind, str) for kind in kinds):
                cause = f"{base} has a rule with no readable type"
            if not cause and "required_status_checks" in kinds:
                cause = f"{base} has a rule of type required_status_checks, but no check name could be read from it"
            if cause:
                return waiting("CI has not registered checks and none are required", pr_checks={"expected": True, "why": cause})
            no_checks = {"pr_checks": {"expected": False, "why": manual}}
        elif payment: return waiting_payment(sorted(required))
        else:
            if stop := changed(verify=True) or unlinked() or changed(): return stop
            enabled = run_gh(worktree, "api", "graphql", "-f", f"query={AUTO_MERGE_MUTATION}",
                             "-f", f"id={pr.get('id')}", "-f", f"oid={tip}")
            if enabled.returncode:
                return waiting(enabled.stderr.strip() or "could not enable auto-merge")
            return {**result, "merge": "auto"}, 0
    if stop := changed(verify=True) or unlinked() or changed(): return stop
    merged = run_gh(worktree, "pr", "merge", str(pr.get("number")), "--squash", "--match-head-commit", tip)
    if merged.returncode:
        return blocked(merged.stderr.strip() or "gh pr merge failed")
    # A merge queue accepts the request without merging yet; only GitHub saying MERGED counts.
    state = run_gh(worktree, "pr", "view", f"af/{args.flow_id}", "--json", "state")
    try:
        done = state.returncode == 0 and json.loads(state.stdout).get("state") == "MERGED"
    except (ValueError, AttributeError):
        done = False
    if not done:
        return {**result, **no_checks, "merge": "queued"}, 0
    return {**result, **no_checks, "merge": "merged", "cleanup": clean_up(root, args.flow_id)}, 0

def clean_up(root, flow_id, merged_tip=None):
    # The merge already happened: a refused or failed cleanup is reported, never raised, and `af cleanup --worktrees` retries it.
    try:
        removed = remove_flow(root, flow_id, merged_tip=merged_tip)
        return {"removed": True, "remote_branch": removed["remote_branch"]}
    except Exception as exc:
        return {"kept": str(exc) or type(exc).__name__}

# The two ways gate decide and gate merge word a failed check in decisions.tsv.
CI_FAILED = re.compile(r"CI is failing: |checks without success on PR \d+: .*\((?:"
                       + "|".join(sorted(FAILING_CONCLUSIONS | {"ERROR"})) + r")\)")

def failed_before(root, flow_id, head):
    """Whether af recorded a failed test run, or saw failing CI, at a flow head other than `head`."""
    directory = evidence_directory(root, flow_id)
    for path in directory.glob("gate-test-*.json"):
        run = read_run(path)
        if run_failed(run) and (run is None or run.get("head") != head): return True
    log = directory / "decisions.tsv"
    rows = log.read_text(encoding="utf-8", errors="replace").split("\n") if log.is_file() else []
    return any(len(row) == 5 and row[1] in ("gate-decide", "gate-merge") and row[4] != head and CI_FAILED.search(row[3])
               for row in (line.split("\t") for line in rows))

def review_problem(root, args, head):
    """Why the host has not stated that the reviews cover `head`, or None."""
    reviewed = args.reviewed_head
    again = f"review {head[:12]} as its tier requires, then rerun with --reviewed-head {head}"
    if reviewed is None:
        return f"tests failed at an earlier head of this flow: {again}" if failed_before(root, args.flow_id, head) else None
    # Exact, because a name or a short SHA may mean a different commit than the one reviewed.
    if reviewed == head: return None
    return f"--reviewed-head {reviewed!r} is not the flow head: {again}"

def merge_locally(root, args, result, tip, changed):
    """No remote, so no PR: squash af/<id> onto the clean primary checkout's base branch, then clean up."""
    def blocked(reason):
        return {**result, "decision": "blocked", "reasons": [reason]}, 2
    try:
        primary = primary_checkout(root)
    except RuntimeError as exc:
        return blocked(str(exc))
    # af worktree create records the base as the flow branch's upstream.
    base_ref = git(primary, "config", "--get", f"branch.af/{args.flow_id}.merge", check=False).stdout.strip()
    if not base_ref.startswith("refs/heads/"):
        return blocked(f"af/{args.flow_id} has no recorded base branch; merge it by hand")
    name = base_ref.removeprefix("refs/heads/")
    def on_base():
        return git(primary, "symbolic-ref", "--quiet", "HEAD", check=False).stdout.strip()
    current = on_base()
    if current != base_ref:
        return blocked(f"base checkout is on {current.removeprefix('refs/heads/') or 'a detached HEAD'}; "
                       f"the flow's base branch is {name}: switch the primary checkout to it")
    if git(primary, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout:
        return blocked("base checkout has uncommitted changes; commit or move them first")
    head = git(primary, "rev-parse", "HEAD").stdout.strip()
    base = read_record(state_path(root, args.flow_id)).get("base_sha")
    if head != base:
        return blocked(f"base branch moved: {name} is at {head[:12]}, the flow was tested on {str(base)[:12]}; "
                       "rebase af/<id> and test again")
    if git(primary, "merge-base", "--is-ancestor", base, tip, check=False).returncode:
        return blocked(f"af/{args.flow_id} does not contain {name} at {base[:12]}: rebase onto base and rerun tests")
    paths = [p for p in git(primary, "diff", "--no-renames", "--name-only", "-z", base, tip).stdout.split("\0") if p]
    # A changed path collides with an ignored file at the path, under it, or at any parent directory of it.
    parents = {"/".join(p.split("/")[:i]) for p in paths for i in range(1, p.count("/") + 1)}
    listed = paths and git(primary, "ls-files", "-z", "--others", "--ignored", "--exclude-standard",
                           "--", *paths, *parents).stdout.split("\0")
    ignored = [p for p in listed or [] if p and (p in parents or p in paths or any(p.startswith(f"{q}/") for q in paths))]
    if ignored:
        return blocked(f"merge would overwrite ignored files: {', '.join(ignored)}; move them first")
    subjects = git(primary, "log", "--reverse", "--format=%s", f"{base}..{tip}").stdout.splitlines()
    message = (git(primary, "log", "-1", "--format=%B", tip).stdout if len(subjects) == 1 else
               f"af/{args.flow_id}\n\n" + "".join(f"* {line}\n" for line in subjects))
    commit = git(primary, "commit-tree", f"{tip}^{{tree}}", "-p", base, "-m", message.strip()).stdout.strip()
    if on_base() != base_ref:
        return blocked(f"base checkout switched away from {name}; switch it back and merge again")
    if stop := changed(verify=True) or changed(): return stop
    # Compare-and-swap on the ref alone: nothing in the checkout changes unless the base still sits at base_sha.
    moved = git(primary, "update-ref", "-m", f"af gate merge af/{args.flow_id}", base_ref, commit, base, check=False)
    if moved.returncode:
        return blocked(f"could not move {name}: {moved.stderr.strip() or 'update-ref failed'}")
    if git(primary, "rev-parse", base_ref).stdout.strip() != commit:
        return blocked(f"{name} did not move to {commit[:12]}; check it by hand")
    merged = {**result, "merge": "merged", "commit": commit}
    try:
        with edit_flow(root, args.flow_id) as (_, record):
            record["local_merge"] = {"tip": tip, "commit": commit}
    except (OSError, RuntimeError, ValueError):
        pass  # the in-call proof below still holds; only an af cleanup retry would lack it
    # The ref moved, so the merge stands; from here a failure leaves the flow in place with the way to finish by hand.
    recover = (f"{name} is at {commit[:12]} but the files still show {base[:12]}: run git -C {primary} read-tree -u -m "
               f"{base} {commit} on {name}, then af cleanup --repo {primary} --worktrees")
    # shortcut: the checkout can still switch between this check and read-tree; git offers no lock spanning both.
    if on_base() != base_ref:
        return {**merged, "checkout": f"skipped: the base checkout switched away from {name}; {recover}"}, 1
    checkout = git(primary, "read-tree", "-u", "-m", base, commit, check=False)
    if checkout.returncode:
        return {**merged, "checkout": f"failed: {checkout.stderr.strip()}; {recover}"}, 1
    return {**merged, "cleanup": clean_up(root, args.flow_id, merged_tip=tip)}, 0

def log_evaluated(target, kind, outcome, reasons, result):
    """Log a decision at the head it was made for, which may no longer be the branch's."""
    if target: target = target[0], result.get("head") or target[1]
    append_decision(target, kind, outcome, "; ".join(reasons))

def log_evidence(root, flow_id, outcome, reason):
    """Log a `gate evidence` result; a failed write only warns, because the record or the refusal already stands."""
    try:
        log_decision(root, flow_id, "gate-evidence", outcome, reason)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"af: warning: decision not logged: {exc}", file=sys.stderr)

def run_gate(args):
    root = repository_root(args.repo)
    if args.gate_action == "commit":
        load_recorded_config(read_record(state_path(root, args.flow_id)), root)
        return emit(commit_paths(root, args.flow_id, args.paths, args.message))

    if args.gate_action == "decide":
        target = decision_target(root, args.flow_id)
        result, status, *_ = evaluate(root, args)
        log_evaluated(target, "gate-decide", result["decision"], [*result["reasons"], *evidence_notes(result)], result)
        return emit(result, status)
    if args.gate_action == "merge":
        target = decision_target(root, args.flow_id)  # resolve before merge_flow removes the worktree and branch
        result, status = merge_flow(root, args)
        # The row keeps the decision next to the merge outcome, so an approved ask never reads as a plain merge.
        log_evaluated(target, "gate-merge", result.get("merge", result["decision"]),
                      [f"decision {result['decision']}", *result.get("reasons", []), *evidence_notes(result)], result)
        return emit(result, status)
    if args.gate_action == "evidence":
        try:
            result = record_visual_evidence(root, args)
        except (OSError, RuntimeError, ValueError) as exc:
            log_evidence(root, args.flow_id, "fail", str(exc))
            raise
        log_evidence(root, args.flow_id, "pass", f"{len(args.media)} media and the steps in {result['path']}")
        return emit(result)

    try:
        record, worktree = flow_context(root, args.flow_id)
        config = load_recorded_config(record, root)
        start = flow_head(root, args.flow_id)
        expected = [f"refs/heads/af/{args.flow_id}", start]
        was_dirty, moved = dirty(worktree), checkout(worktree) != expected
        begun = new_record(root, args.flow_id)
        def begin(command):
            # Until the run ends, its record says it did not pass: a run that dies must not leave an older pass standing.
            try:
                write_record(begun, {"command": command, "scope": args.suite, "exit_status": None, "timed_out": False,
                                     "passed": False, "clean_checkout": False, "head": start})
            except OSError as exc:
                raise RuntimeError(f"cannot record the test run, so nothing ran: {exc}") from exc
        if args.suite == "related" and not args.files:
            code, result, run = run_related_suite(worktree, config, record["base_sha"], begin)
        else:
            code, result, run = run_test_suite(worktree, config, args.suite, args.files, begin)
        if moved or checkout(worktree) != expected or flow_head(root, args.flow_id) != start:
            # The result belongs to the start head; a branch or checkout moved mid-run never inherits a pass.
            result, code = {**result, "passed": False, "head_moved": True}, code or 2
        evidence, clean = result, not (was_dirty or dirty(worktree))
        if not clean:
            # Evidence is recorded against the commit, so files outside it never count as a pass there.
            # af runs suites on the writer's uncommitted work before `gate commit`, so the run keeps its own result.
            evidence = {**result, "passed": False, "dirty": True}
            result = {**result, "dirty": True}
        try:
            finish_record(root, args.flow_id, begun, evidence, run, start, clean and not result.get("head_moved", False))
        except OSError as exc:
            print(f"af: warning: the test result was not recorded, so it does not count: {exc}", file=sys.stderr)
        reason = (f"{args.suite} suite exited {code}" + (" (timed out)" if result["timed_out"] else "")
                  + (" (flow branch or checkout moved during the run)" if result.get("head_moved") else "")
                  + (" (worktree had uncommitted or untracked files)" if result.get("dirty") else ""))
    except (RuntimeError, ValueError) as exc:
        result = {"suite": args.suite, "passed": False, "timed_out": False, "error": str(exc)}
        code, reason = 2, str(exc)
    log_decision(root, args.flow_id, "gate-test", "pass" if result["passed"] else "fail", reason)
    return emit(result, code)
