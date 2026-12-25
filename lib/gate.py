"""Test, commit, and merge-decision gates for flow worktrees."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

from config import load_recorded_config
from loop import append_decision, decision_target, flow_head, has_reflection, log_decision
from state import add_flow_args, edit_flow, evidence_directory, read_record, state_path
from worktree import common_dir, git, primary_checkout, remove_flow, repository_root

SECRET_PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("named-secret", re.compile(r"(?i)\b(?:api[_-]?key|client[_-]?secret|access[_-]?token)\b\s*[:=]\s*[\"']?[A-Za-z0-9/+_=-]{24,}")),
]

def git_paths(repo, *args):
    output = git(repo, *args).stdout
    return [path for path in output.split("\0") if path]

def high_risk_paths(repo, patterns, base, head="HEAD"):
    changed = git_paths(repo, "diff", "--no-renames", "--name-only", "-z", f"{base}..{head}")
    if not changed or not patterns: return []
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

FILES_PLACEHOLDER = "{files}"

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
    before, after = command.split(FILES_PLACEHOLDER, 1)
    try:
        shlex.split(before)
        # Quotes, backticks and heredocs could execute a file name; after a comment the names would be ignored.
        usable = bool(before.strip()) and before.count("`") % 2 == 0 and "#" not in before and "<<" not in before
    except ValueError:  # an open quote
        usable = False
    if (not usable or FILES_PLACEHOLDER in after or not (before[-1:] or " ").isspace()
            or not (after[:1] or " ").isspace()):
        raise ValueError("{files} must appear once in tests.focused, as its own unquoted word after the command, "
                         "with no '#' or '<<' before it")
    check_test_files(repo, files)
    return before + " ".join(shlex.quote(path) for path in files) + after

def run_test_suite(repo, config, suite, files=None):
    if files and suite != "focused":
        raise ValueError(f"--files works only with --suite focused, not --suite {suite}, which always runs whole")
    if suite == "local":
        command, field = config.get("ci_evidence", {}).get("local_test"), "ci_evidence.local_test"
    else:
        command, field = config.get("tests", {}).get(suite), f"tests.{suite}"
    if not command: raise RuntimeError(f"{field} is not configured")
    if suite == "focused": command = focused_command(repo, command, files)
    timeout = float(config.get("test_timeout_minutes", 30)) * 60
    started = time.monotonic()
    try:
        result = subprocess.run(command, cwd=repo, shell=True, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        code, timed_out, output = result.returncode, False, result.stdout
    except subprocess.TimeoutExpired as exc:
        code, timed_out, output = 124, True, exc.output or ""
    if isinstance(output, bytes): output = output.decode(errors="replace")
    return code, {"suite": suite, "command": command, **({"files": files} if files else {}), "exit_status": code,
                  "passed": code == 0, "timed_out": timed_out}, {
                      "duration_seconds": round(time.monotonic() - started, 3),
                      "output_tail": output.splitlines()[-200:]}

def write_test_evidence(repo, flow_id, result, run, head):
    directory = evidence_directory(repo, flow_id)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    evidence = {"command": result["command"], "scope": result["suite"],
                **({"files": result["files"]} if "files" in result else {}), "exit_status": result["exit_status"],
                "timed_out": result["timed_out"], "passed": result["passed"], **run, "head": head}
    (directory / f"gate-test-{stamp}.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")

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

def scan_added_lines(repo):
    patch = git(repo, "--literal-pathspecs", "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv",
                "--unified=0").stdout
    added = "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))
    for label, pattern in SECRET_PATTERNS:
        if pattern.search(added):
            raise RuntimeError(f"secret pattern {label} found in added lines")
    return "regex"

def scan_staged(repo):
    executable = shutil.which("gitleaks")
    if not executable: return scan_added_lines(repo)
    result = subprocess.run([executable, "protect", "--staged"], cwd=repo, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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

def add_gate_parser(commands):
    parser = commands.add_parser("gate", help="run test, commit, and merge gates")
    actions = parser.add_subparsers(dest="gate_action", required=True)
    for name in ("test", "decide", "merge"):
        action = add_flow_args(actions.add_parser(name))
        if name == "test":
            action.add_argument("--suite", choices=("focused", "full", "local"), required=True,
                                help="local runs ci_evidence.local_test, the tests PR CI does not run")
            action.add_argument("--files", nargs="+", action="extend", metavar="FILE",
                                help="with --suite focused: run only these test files, relative to the repository root "
                                     "(replaces {files} in tests.focused)")
        else:
            action.add_argument("--tests", choices=("pass", "fail", "pending", "ci"), required=True,
                                help="ci: af itself checks the PR's CI at the flow head (needs ci_evidence in the config)")
            action.add_argument("--reviews", choices=("pass", "fail", "pending"), required=True)
        if name == "merge":
            action.add_argument("--owner-approved", action="store_true",
                                help="the owner approved merging an ask decision or a diff that touches owner_approval_paths")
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

def flow_remotes(root, worktree):
    """{remote name: checkout that has it}; a remote may be only in one checkout's per-worktree config."""
    try:
        checkouts = (worktree, primary_checkout(root))
    except RuntimeError:
        checkouts = (worktree,)
    remotes = {}
    for path in checkouts:
        for name in git(path, "remote").stdout.split(): remotes.setdefault(name, path)
    return remotes

def network_git(repo, remote, *args):
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], text=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired as exc:
        # A killed fetch keeps nothing, so a plain retry would time out again.
        raise RuntimeError(f"git {args[0]} failed: {exc}; run git fetch {remote} by hand in {repo} and retry") from exc
    except OSError as exc:
        raise RuntimeError(f"git {args[0]} failed: {exc}") from exc
    if result.returncode: raise RuntimeError(result.stderr.strip() or f"git {args[0]} failed")
    return result.stdout

def change_base(root, worktree, flow_id, recorded, head):
    """Where the flow's changes start: base_sha, or with a remote the merge-base with its default branch."""
    recorded = git(worktree, "rev-parse", "--verify", f"{recorded}^{{commit}}").stdout.strip()
    remotes = flow_remotes(root, worktree)
    if not remotes: return recorded
    if "origin" not in remotes and len(remotes) > 1:
        raise RuntimeError("several remotes and none is named origin")
    remote = "origin" if "origin" in remotes else next(iter(remotes))
    # Ask the remote: the local refs/remotes/<remote>/HEAD can be missing or stale.
    found = re.search(r"^ref: refs/heads/(\S+)\tHEAD$",
                      network_git(remotes[remote], remote, "ls-remote", "--symref", remote, "HEAD"), re.M)
    if not found: raise RuntimeError(f"{remote} does not report a default branch")
    default, tracking = found[1], f"refs/remotes/{remote}/{found[1]}"
    network_git(remotes[remote], remote, "fetch", "--no-tags", remote, f"+refs/heads/{default}:{tracking}")
    merged = git(worktree, "merge-base", "--all", head, tracking, check=False)
    if merged.returncode > 1: raise RuntimeError(merged.stderr.strip() or "git merge-base failed")
    bases = merged.stdout.split()
    if not bases: raise RuntimeError(f"af/{flow_id} and {remote}'s {default} have no common ancestor")
    if len(bases) > 1:
        raise RuntimeError(f"af/{flow_id} and {remote}'s {default} have several merge bases: "
                           f"merge {default} into af/{flow_id} and retry")
    return bases[0]

def evaluate(root, args, tip=None):
    """Return (decision result, exit status, flow worktree or None); shared by gate decide and gate merge."""
    head = tip or flow_head(root, args.flow_id)
    shas = {"head": head} if head else {}
    def blocked(reason, worktree):
        return {"decision": "blocked", "reasons": [reason], **shas}, 2, worktree
    try:
        record, worktree = flow_context(root, args.flow_id)
        config = load_recorded_config(record, root)
    except (RuntimeError, ValueError) as exc:
        return blocked(f"cannot load required config: {exc}", None)

    if git(worktree, "status", "--porcelain=v1", "-z").stdout:
        return blocked("uncommitted changes: run af gate commit first", worktree)
    try:
        if not head: raise RuntimeError(f"af/{args.flow_id} does not exist")
        base = change_base(root, worktree, args.flow_id, record.get("base_sha"), head)
    except (RuntimeError, ValueError) as exc:
        return blocked(f"cannot compute the change base: {exc}", worktree)
    shas["base"] = base
    try:
        high = high_risk_paths(worktree, config.get("high_risk_paths", []), base, head)
        owner = high_risk_paths(worktree, config.get("owner_approval_paths", []), base, head)
    except (RuntimeError, ValueError) as exc:
        return blocked(f"cannot check changed paths: {exc}", worktree)
    if args.tests not in ("pass", "ci") or args.reviews != "pass":
        decision, reasons = "blocked", ["tests and reviews must pass"]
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
            evidence["ci_evidence"] = ci_evidence(root, worktree, args.flow_id, config, head)
        except RuntimeError as exc:
            decision, reasons = "blocked", [f"no CI evidence for the tests: {exc}"]
    return ({"decision": decision, "reasons": reasons, "high_risk_paths": high, "owner_approval_paths": owner,
             **evidence, **shas}, DECISION_STATUS[decision], worktree)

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
    except ValueError as exc:
        raise RuntimeError(f"gh {' '.join(args[:2])} returned invalid JSON: {exc}") from exc

def required_checks(worktree, base, repo="{owner}/{repo}"):
    """Names GitHub auto-merge waits for on the base branch (protection plus rulesets); raises when unreadable."""
    if not base: raise RuntimeError("cannot read required checks: the pull request has no base branch")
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
    names = set()
    legacy = shaped(protection.get("contexts"), list, "contexts")
    if not all(isinstance(name, str) for name in legacy):
        raise RuntimeError("cannot read required checks: unexpected contexts")
    checks = contexts(shaped(protection.get("checks"), list, "checks"), "checks")
    if protection.get("enforcement_level") != "off":
        names.update(legacy, checks)
    for rule in (rule for page in pages for rule in page):
        if not isinstance(rule, dict): raise RuntimeError("cannot read required checks: unexpected rule")
        if rule.get("type") == "required_status_checks":
            parameters = shaped(rule.get("parameters"), dict, "rule parameters")
            names.update(contexts(shaped(parameters.get("required_status_checks"), list, "rule checks"), "rule checks"))
    return names

PR_FIELDS = "id,number,url,state,headRefOid,baseRefName,statusCheckRollup"

def check_outcome(item):
    if "state" in item: return item["state"] or "unknown"
    if item.get("status") != "COMPLETED": return item.get("status") or "unknown"
    return item.get("conclusion") or "unknown"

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

def local_test_passed(root, flow_id, command, head):
    """Whether the latest recorded local suite run passed this command at head."""
    for path in sorted(evidence_directory(root, flow_id).glob("gate-test-*.json"), reverse=True):
        try:
            run = json.loads(path.read_text())
        except (OSError, ValueError):
            return False  # it could be a newer failed local run
        if not isinstance(run, dict): return False
        if run.get("scope") == "local":
            return (run.get("command") == command and run.get("head") == head
                    and run.get("exit_status") == 0 and run.get("passed") is True)
    return False

def ci_evidence(root, worktree, flow_id, config, head):
    """Proof that PR CI, plus the local_test CI does not cover, passed at head; raises RuntimeError without it."""
    settings = config.get("ci_evidence")
    if not settings: raise RuntimeError("ci_evidence is not configured for this repository")
    if not flow_remotes(root, worktree):
        raise RuntimeError("a merge without a Git remote needs the local full suite (--tests pass)")
    repo, local_test = settings["repo"], settings["local_test"]
    if local_test and not local_test_passed(root, flow_id, local_test, head):
        raise RuntimeError(f"no passing local_test run at the flow head {head[:12]}: run af gate test --suite local")
    pr = gh_json(worktree, "pr", "view", f"af/{flow_id}", "--json", PR_FIELDS)
    checks = passed_checks(worktree, repo, settings["checks"], pr, head)
    return {"repo": repo, "pr": pr["number"], "checks": checks, "local_test": local_test}

def ci_note(result):
    ci = result.get("ci_evidence")
    return [f"tests proven by CI on PR {ci['pr']}: {', '.join(ci['checks'])}"] if ci else []

def merge_flow(root, args):
    # One tip SHA for every check and the merge itself, so a branch moved mid-gate cannot slip through.
    tip = flow_head(root, args.flow_id)
    result, status, worktree = evaluate(root, args, tip)
    result.setdefault("high_risk_paths", [])
    result.setdefault("owner_approval_paths", [])
    if status == 2:
        return result, status
    if result["decision"] in ("ask", "owner") and not args.owner_approved:
        # ask and owner both need the owner's OK; only --owner-approved lets either merge.
        return {**result, "reasons": [*result["reasons"], "not merged: rerun af gate merge with --owner-approved "
                                      "after the owner approves"]}, OWNER_STATUS

    def blocked(reason):
        return {**result, "decision": "blocked", "reasons": [reason]}, 2

    # A remote in either the primary checkout's or the flow worktree's config means the PR path.
    if not flow_remotes(root, worktree):
        return merge_locally(root, args, result, tip)
    need_pr = "push the tested tip and open the PR first"
    view = run_gh(worktree, "pr", "view", f"af/{args.flow_id}", "--json", PR_FIELDS)
    try:
        pr = json.loads(view.stdout) if view.returncode == 0 else None
    except ValueError:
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
    if failing: return blocked(f"CI is failing: {', '.join(failing)}")
    # An empty rollup with workflow files means CI may not have registered on the PR yet.
    unregistered = not rollup and bool(git(worktree, "ls-tree", "-r", "--name-only", tip, "--",
                                           ".github/workflows/").stdout.strip())
    if pending or unregistered:
        def waiting(reason):
            return {**result, "merge": "waiting_for_ci", "reasons": [reason]}, 4
        # The rollup does not say which app produced a check, so a pending twin could hide behind a required name.
        names = [check_name(item) for item in rollup]
        twins = sorted({name for name in pending if names.count(name) > 1})
        if twins:
            return waiting(f"the same check name appears more than once and one is pending: {', '.join(twins)}")
        # GitHub auto-merge waits for required checks only; any other pending check could be skipped.
        try:
            required = required_checks(worktree, pr.get("baseRefName"))
        except RuntimeError as exc:
            return waiting(str(exc))
        unrequired = [name for name in pending if name not in required]
        if unrequired:
            return waiting(f"GitHub auto-merge would not wait for these non-required checks: {', '.join(unrequired)}")
        if unregistered and not required:
            return waiting("CI has not registered checks and none are required")
        enabled = run_gh(worktree, "api", "graphql", "-f", f"query={AUTO_MERGE_MUTATION}",
                         "-f", f"id={pr.get('id')}", "-f", f"oid={tip}")
        if enabled.returncode:
            return waiting(enabled.stderr.strip() or "could not enable auto-merge")
        return {**result, "merge": "auto"}, 0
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
        return {**result, "merge": "queued"}, 0
    return {**result, "merge": "merged", "cleanup": clean_up(root, args.flow_id)}, 0

def clean_up(root, flow_id, merged_tip=None):
    # The merge already happened: a refused or failed cleanup is reported, never raised, and `af cleanup --worktrees` retries it.
    try:
        removed = remove_flow(root, flow_id, merged_tip=merged_tip)
        return {"removed": True, "remote_branch": removed["remote_branch"]}
    except Exception as exc:
        return {"kept": str(exc) or type(exc).__name__}

def tested_tip(root, flow_id):
    """Head of the latest gate test evidence when it was a passing full-suite run, else None."""
    runs = sorted(evidence_directory(root, flow_id).glob("gate-test-*.json"))
    try:
        last = json.loads(runs[-1].read_text()) if runs else {}
    except (OSError, ValueError):
        return None
    passed = last.get("scope") == "full" and last.get("exit_status") == 0 and last.get("passed") is True
    return last.get("head") if passed else None

def merge_locally(root, args, result, tip):
    """No remote, so no PR: squash af/<id> onto the clean primary checkout's base branch, then clean up."""
    def blocked(reason):
        return {**result, "decision": "blocked", "reasons": [reason]}, 2
    if not tip or tested_tip(root, args.flow_id) != tip:
        return blocked(f"no passing full-suite test run at the tip {tip[:12]}: run af gate test --suite full")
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

def run_gate(args):
    root = repository_root(args.repo)
    if args.gate_action == "commit":
        load_recorded_config(read_record(state_path(root, args.flow_id)), root)
        return emit(commit_paths(root, args.flow_id, args.paths, args.message))

    if args.gate_action == "decide":
        result, status, _ = evaluate(root, args)
        log_decision(root, args.flow_id, "gate-decide", result["decision"],
                     "; ".join([*result["reasons"], *ci_note(result)]))
        return emit(result, status)
    if args.gate_action == "merge":
        target = decision_target(root, args.flow_id)  # resolve before merge_flow removes the worktree and branch
        result, status = merge_flow(root, args)
        # The row keeps the decision next to the merge outcome, so an approved ask never reads as a plain merge.
        append_decision(target, "gate-merge", result.get("merge", result["decision"]),
                        "; ".join([f"decision {result['decision']}", *result.get("reasons", []),
                                   *ci_note(result)]))
        return emit(result, status)

    try:
        record, worktree = flow_context(root, args.flow_id)
        config = load_recorded_config(record, root)
        start = flow_head(root, args.flow_id)
        def dirty():
            return bool(git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout)
        was_dirty = dirty()
        code, result, run = run_test_suite(worktree, config, args.suite, args.files)
        if flow_head(root, args.flow_id) != start:
            # The result belongs to the start head; a branch moved mid-run never inherits a pass.
            result, code = {**result, "passed": False, "head_moved": True}, code or 2
        evidence = result
        if was_dirty or dirty():
            # Evidence is recorded against the commit, so files outside it never count as a pass there.
            # af runs suites on the writer's uncommitted work before `gate commit`, so the run keeps its own result.
            evidence = {**result, "passed": False, "dirty": True}
            result = {**result, "dirty": True}
        try:
            write_test_evidence(root, args.flow_id, evidence, run, start)
        except OSError as exc:
            print(f"af: warning: test evidence not written: {exc}", file=sys.stderr)
        reason = (f"{args.suite} suite exited {code}" + (" (timed out)" if result["timed_out"] else "")
                  + (" (flow branch moved during the run)" if result.get("head_moved") else "")
                  + (" (worktree had uncommitted or untracked files)" if result.get("dirty") else ""))
    except (RuntimeError, ValueError) as exc:
        result = {"suite": args.suite, "passed": False, "timed_out": False, "error": str(exc)}
        code, reason = 2, str(exc)
    log_decision(root, args.flow_id, "gate-test", "pass" if result["passed"] else "fail", reason)
    return emit(result, code)
