"""Create and safely remove af flow worktrees: owned siblings or a reused linked worktree."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

FLOW_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")

def git(repo, *args, check=True):
    result = subprocess.run(["git", "-C", str(repo), *args], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode: raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result

def git_output(repo, *args, check=True):
    return git(repo, *args, check=check).stdout.strip()

def repository_root(repo):
    return Path(git(repo, "rev-parse", "--show-toplevel").stdout.strip()).resolve()

def common_dir(repo):
    path = git_output(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(path).resolve()

def primary_checkout(repo):
    # The first `git worktree list` entry is the main worktree, wherever its git dir lives.
    first = git_output(repo, "worktree", "list", "--porcelain").split("\n\n")[0].splitlines()
    path = Path(first[0].partition(" ")[2]).resolve()
    # With --separate-git-dir git reports the git dir itself, so the main working tree cannot be located.
    if "bare" in first or path == common_dir(repo):
        raise RuntimeError("af worktrees require a main working tree that git can locate (not bare, not a separate git dir)")
    return path

def flow_path(repo, flow_id):
    return repo.parent / f"{repo.name}-{flow_id}"

def validate_flow_id(flow_id):
    if not FLOW_ID_RE.fullmatch(flow_id): raise ValueError("flow id must contain only letters, numbers, dot, dash, or underscore")

def add_worktree_parser(commands):
    parser = commands.add_parser("worktree", help="manage flow-owned worktrees")
    actions = parser.add_subparsers(dest="worktree_action", required=True)
    for name in ("create", "remove"):
        action = actions.add_parser(name)
        action.add_argument("--repo", required=True)
        action.add_argument("--flow-id", required=True)
        if name == "remove":
            action.add_argument("--force", action="store_true")
        else:
            action.add_argument("--reuse-current", action="store_true",
                                help="switch this clean linked worktree to af/<id> instead of adding a sibling")
            action.add_argument("--base", metavar="REV",
                                help="start exactly at this commit of --repo, without asking the remote "
                                     "(default: the remote's default branch, freshly fetched)")

REUSED_KEY = "afReusedFrom"

def reused_from(repo, branch):
    """Return the branch a reused flow came from ("" if detached), or None for sibling flows."""
    result = git(repo, "config", "--get", f"branch.{branch}.{REUSED_KEY}", check=False)
    return result.stdout.strip() if result.returncode == 0 else None

def active_flow_at(root):
    for path in sorted((common_dir(root) / ".af" / "flows").glob("*.json")):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (isinstance(record, dict) and record.get("status") == "active"
                and Path(record.get("worktree_path", "")).resolve() == root):
            return record.get("flow_id", path.stem)
    return None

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

def chosen_remote(remotes):
    if "origin" not in remotes and len(remotes) > 1:
        raise RuntimeError("several remotes and none is named origin")
    return "origin" if "origin" in remotes else next(iter(remotes))

def fetch_default_branch(remotes, remote):
    """Ask the remote for its default branch and fetch it: (branch name, tracking ref)."""
    # Ask the remote: the local refs/remotes/<remote>/HEAD can be missing or stale.
    found = re.search(r"^ref: refs/heads/(\S+)\tHEAD$",
                      network_git(remotes[remote], remote, "ls-remote", "--symref", remote, "HEAD"), re.M)
    if not found: raise RuntimeError(f"{remote} does not report a default branch")
    return found[1], fetch_branch(remotes, remote, found[1])

def fetch_branch(remotes, remote, branch):
    """Fetch one branch of the remote and return its tracking ref."""
    tracking = f"refs/remotes/{remote}/{branch}"
    # --refmap= : a configured mirror refspec would otherwise also move local branches.
    network_git(remotes[remote], remote, "fetch", "--no-tags", "--refmap=", remote, f"+refs/heads/{branch}:{tracking}")
    return tracking

def commit_of(repo, rev):
    """The full SHA of a commit, or "" when rev names none."""
    return git_output(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}", check=False)

def last_fetched_default(repo, remote):
    tracking = git_output(repo, "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD", check=False)
    return tracking if tracking.startswith(f"refs/remotes/{remote}/") and commit_of(repo, tracking) else None

def choose_start(repo, repo_arg, base, reuse):
    """Where a new flow starts: (SHA, its name for base_from, (remote, default branch) or None, warnings)."""
    remotes = flow_remotes(repo, repo)
    remote = tracking = problem = None
    state = "last fetched; may be old"
    if remotes:
        try:
            remote = chosen_remote(remotes)
            tracking = last_fetched_default(repo, remote)
            if base is None:
                tracking, state = fetch_default_branch(remotes, remote)[1], "fetched"
        except (RuntimeError, ValueError) as exc:
            problem = " ".join(str(exc).split())
    upstream = (remote, tracking.removeprefix(f"refs/remotes/{remote}/")) if tracking else None
    if base is not None:
        start = commit_of(repo_arg, base)
        if not start: raise RuntimeError(f"--base {base!r} is not a commit in {repo_arg}")
        return start, f"--base {base}", upstream, []

    def short(sha): return git_output(repo, "rev-parse", "--short", sha)
    head = commit_of(repo, "HEAD")
    branch = git_output(repo, "branch", "--show-current")
    start, name = head, f"HEAD of {branch}" if branch else "HEAD (detached)"
    warnings, own, remote_name = [], 0, None
    if tracking:
        head_name, remote_start = name, commit_of(repo, tracking)
        remote_name = f"{tracking.removeprefix('refs/remotes/')} ({state})"
        own = int(git_output(repo, "rev-list", "--count", f"{remote_start}..{head}")) if head else 0
        # A reused worktree's own commits are the session's work, so they stay in the flow.
        if not (reuse and own): start, name = remote_start, remote_name
    if not start:
        raise RuntimeError(f"{repo} has no commits yet: make a first commit" + (f" (remote not usable: {problem})" if problem else ""))
    at = f"the flow starts at {name} {short(start)}"
    if problem: warnings.append(f"cannot use the remote's default branch: {problem}; {at}")
    if own:
        # --base is resolved in the --repo path, where HEAD may be another worktree's.
        rev = "HEAD" if repository_root(repo_arg) == repo else short(head)
        warnings.append(f"{head_name} has {own} commit(s) not in {remote_name}; {at}"
                        + ("" if reuse else f" without them; --base {rev} starts from them"))
    # The gate checks base_sha against the local origin/HEAD, which goes stale when the remote renames its default branch.
    known = commit_of(repo, "refs/remotes/origin/HEAD") if name == remote_name and remote == "origin" and state == "fetched" else ""
    if known and git(repo, "merge-base", "--is-ancestor", start, known, check=False).returncode:
        warnings.append(f"the local refs/remotes/origin/HEAD is outdated and af gate decide would block this flow; {at}; "
                        "fix it with: git remote set-head origin --auto")
    return start, name, upstream, warnings

def set_base_branch(repo, branch, remote, name):
    # Not --set-upstream-to: it fails when the fetch refspec does not cover the branch (single-branch clones).
    git(repo, "config", "--replace-all", f"branch.{branch}.remote", remote)
    git(repo, "config", "--replace-all", f"branch.{branch}.merge", f"refs/heads/{name}")

def warn(warnings):
    for warning in warnings: print(f"af: warning: {warning}", file=sys.stderr)

def reuse_current(repo_arg, flow_id, base=None):
    root = repository_root(repo_arg)
    branch = f"af/{flow_id}"
    if root != Path(repo_arg).resolve() or Path(git_output(root, "rev-parse", "--absolute-git-dir")).resolve() == common_dir(root):
        raise RuntimeError("--reuse-current requires the top level of a linked worktree, not the primary checkout")
    if git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout:
        raise RuntimeError("--reuse-current requires a clean worktree; commit or move other changes first")
    original = git_output(root, "branch", "--show-current")
    holder = active_flow_at(root)
    if original.startswith("af/") or holder:
        raise RuntimeError(f"worktree is held by active flow {holder or original[3:]}; "
                           "create a sibling worktree for parallel writers")
    if git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
        raise RuntimeError(f"branch already exists: {branch}")
    base_sha, base_from, base_branch, warnings = choose_start(root, repo_arg, base, reuse=True)
    if (not original and git(root, "merge-base", "--is-ancestor", "HEAD", base_sha, check=False).returncode
            and not git_output(root, "for-each-ref", "--count=1", "--contains", "HEAD",
                               "refs/heads", "refs/tags", "refs/remotes")):
        # Switching away would leave these commits only in the reflog or a temporary ref such as refs/stash.
        raise RuntimeError(f"detached HEAD {git_output(root, 'rev-parse', '--short', 'HEAD')} has commits on no branch, "
                           "tag or remote branch; run git branch <name> first")
    upstream = git_output(root, "rev-parse", "--symbolic-full-name", f"{original}@{{upstream}}",
                          check=False) if original and not base_branch else ""
    # Never let the start commit overwrite an ignored file such as .env; git refuses and nothing changes.
    git(root, "switch", "-q", "--no-track", "--no-overwrite-ignore", "-c", branch, base_sha)
    git(root, "config", f"branch.{branch}.{REUSED_KEY}", original)
    if base_branch:
        set_base_branch(root, branch, *base_branch)
    elif upstream:
        git(root, "branch", "--set-upstream-to", upstream, branch)
    warn(warnings)
    print(json.dumps({"flow_id": flow_id, "branch": branch, "path": str(root), "base_sha": base_sha, "base_from": base_from,
                      "reused": True, "original_branch": original or None}))

def create(repo_arg, flow_id, reuse=False, base=None):
    validate_flow_id(flow_id)
    if reuse:
        return reuse_current(repo_arg, flow_id, base)
    repo = primary_checkout(repo_arg)
    branch = f"af/{flow_id}"
    target = flow_path(repo, flow_id)
    if target.exists(): raise RuntimeError(f"refusing to overwrite existing path: {target}")
    if git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
        raise RuntimeError(f"branch already exists: {branch}")

    base_sha, base_from, base_branch, warnings = choose_start(repo, repo_arg, base, reuse=False)
    current = git_output(repo, "branch", "--show-current")
    git(repo, "worktree", "add", "--no-track", "-b", branch, str(target), base_sha)
    if base_branch or current:
        set_base_branch(repo, branch, *(base_branch or (".", current)))
    warn(warnings)
    print(json.dumps({"flow_id": flow_id, "branch": branch, "path": str(target), "base_sha": base_sha, "base_from": base_from}))

def merged_pull_request(target, branch, tip):
    """True only when GitHub reports this branch's PR merged at exactly the given tip."""
    try:
        result = subprocess.run(["gh", "pr", "view", branch, "--json", "state,headRefOid"], cwd=target,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        report = json.loads(result.stdout) if result.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return (isinstance(report, dict) and report.get("state") == "MERGED"
            and report.get("headRefOid") == tip)

def merged_branch_pull_request(repo, branch):
    """True only when GitHub reports a MERGED pull request whose head branch is exactly this one."""
    try:
        result = subprocess.run(["gh", "pr", "view", branch, "--json", "state,headRefName"], cwd=repo,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        report = json.loads(result.stdout) if result.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return (isinstance(report, dict) and report.get("state") == "MERGED"
            and report.get("headRefName") == branch)

def merge_proof(repo, target, branch, tip):
    """Return how the tip is proven merged: "ancestor", "pull-request", or None."""
    # A pushed branch (push -u) tracks a branch of its own name on some remote (or "."); that copy proves
    # nothing about being merged. Read the tracking config: the tracking ref's name depends on fetch refspecs.
    # @{upstream} uses the first value, --get the last: judge every value, and trust none when there are several.
    merges = git(repo, "config", "--get-all", f"branch.{branch}.merge", check=False).stdout.split()
    own_copy = len(merges) > 1 or f"refs/heads/{branch}" in merges
    base = git(repo, "rev-parse", "--verify", f"{branch}@{{upstream}}", check=False)
    if (not own_copy and base.returncode == 0
            and git(repo, "merge-base", "--is-ancestor", tip,
                    base.stdout.strip(), check=False).returncode == 0):
        return "ancestor"
    return "pull-request" if merged_pull_request(target, branch, tip) else None

def delete_remote_branch(repo, branch, tip):
    """Delete origin's copy of a merged flow branch (repos without delete_branch_on_merge); never raises."""
    try:
        if "origin" not in git(repo, "remote").stdout.split(): return "no remote"
        ref = f"refs/heads/{branch}"
        listed = git(repo, "ls-remote", "--heads", "origin", ref, check=False)
        if listed.returncode: return f"kept: {listed.stderr.strip() or 'cannot list origin'}"
        remote = next((line.split("\t")[0] for line in listed.stdout.splitlines() if line.endswith(f"\t{ref}")), None)
        if remote is None: return "absent"
        if remote != tip: return f"kept: origin has {branch} at {remote[:12]}, not the merged tip {tip[:12]}"
        # The lease turns a push that lands after the check above into a rejection, not a lost commit.
        deleted = git(repo, "push", f"--force-with-lease={ref}:{tip}", "origin", f":{ref}", check=False)
        return "deleted" if deleted.returncode == 0 else f"kept: {deleted.stderr.strip() or 'push failed'}"
    except (OSError, RuntimeError) as exc:
        return f"kept: {exc}"

def local_squash_proven(repo, flow_id, record, tip):
    # The recorded squash proves the tip only while its commit is still on the flow's base branch.
    squash = record.get("local_merge") or {}
    base = git(repo, "config", "--get", f"branch.af/{flow_id}.merge", check=False).stdout.strip()
    return bool(tip and base and squash.get("tip") == tip and squash.get("commit")
                and git(repo, "merge-base", "--is-ancestor", squash["commit"], base, check=False).returncode == 0)

def git_bytes(cwd, *args):
    result = subprocess.run(["git", "-C", str(cwd), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError("cannot check worktree files: "
                           + (result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed"))
    return result.stdout

def has_ignored(target):
    """Up to 3 paths git worktree remove would delete: ignored ones, plus any change inside an initialized submodule
    (--force skips git's submodule protection)."""
    # The parent's status never lists files inside a submodule, so each one is asked on its own.
    listed = git_bytes(target, "submodule", "foreach", "--quiet", "--recursive", 'printf "%s\\0" "$displaypath"')
    found = []
    for prefix in [b""] + [path + b"/" for path in listed.split(b"\0") if path]:
        status = git_bytes(target / prefix.decode(errors="surrogateescape"), "status", "--porcelain=v1", "-z", "--ignored=matching",
                           "--untracked-files=all")  # explicit: status.showUntrackedFiles=no makes --ignored fail
        found += [(prefix + entry[3:]).decode(errors="replace") for entry in status.split(b"\0")
                  if entry.startswith(b"!! ") or (prefix and entry)]
    return found[:3]

def remove_flow(repo_arg, flow_id, force=False, merged_tip=None):
    validate_flow_id(flow_id)
    repo = primary_checkout(repo_arg)
    branch = f"af/{flow_id}"
    original = reused_from(repo, branch)
    record_path = common_dir(repo) / ".af" / "flows" / f"{flow_id}.json"
    record = json.loads(record_path.read_text()) if record_path.exists() else {}
    if record_path.exists() and bool(record.get("reused")) != (original is not None):
        # Guessing wrong would run git worktree remove on a session-owned worktree.
        raise RuntimeError(f"flow record and branch config disagree on whether {branch} reused its worktree; "
                           "resolve it by hand")
    output = git_output(repo, "worktree", "list", "--porcelain")
    entries = [dict(line.partition(" ")[::2] for line in block.splitlines() if line)
               for block in output.split("\n\n")]
    if original is None:
        # The recorded path covers worktrees created outside <repo>-<flow>, such as Orca workspaces.
        recorded = record.get("worktree_path")
        target = Path(recorded) if isinstance(recorded, str) and recorded else flow_path(repo, flow_id)
        entry = next((item for item in entries if Path(item.get("worktree", "")).resolve() == target.resolve()), None)
    else:
        entry = next((item for item in entries if item.get("branch") == f"refs/heads/{branch}"), None)
        target = Path(entry["worktree"]) if entry else None
    if not entry or entry.get("branch") != f"refs/heads/{branch}":
        raise RuntimeError(f"flow worktree not found on {branch}: {target}")

    dirty = git_bytes(target, "status", "--porcelain=v1", "-z", "--untracked-files=all")  # bytes: names may not be UTF-8
    if dirty and (not force or original is not None):
        # A reused worktree belongs to the session, so even --force never discards its changes.
        raise RuntimeError("refusing to remove a flow worktree with tracked changes or untracked non-ignored files; review it"
                           + ("" if original is not None else " or use --force"))
    # Read the tip once: the proof, the local delete and the remote lease are all bound to this SHA.
    tip = git_output(repo, "rev-parse", f"refs/heads/{branch}")
    # A caller that just squashed the tip itself (local merge) proves exactly that SHA, nothing later.
    if merged_tip and tip != merged_tip:
        raise RuntimeError(f"{branch} moved past the merged tip {merged_tip[:12]}; review it")
    # af gate merge records the tip it squashed locally, so a later af cleanup can retry with the same proof.
    squashed = merged_tip or local_squash_proven(repo, flow_id, record, tip)
    proof = "local-squash" if squashed else None if force else merge_proof(repo, target, branch, tip)
    if not force and not proof:
        raise RuntimeError("flow branch is not merged into its base and no merged pull request has the same head; "
                           "use --force after reviewing it")

    if original is None:
        ignored = has_ignored(target)
        if ignored:
            raise RuntimeError(f"has ignored files (e.g. .env); remove manually: {', '.join(ignored)}")
        git(repo, "worktree", "remove", *(["--force"] if force else []), str(target))
    else:
        # Never let the restored branch overwrite an ignored file such as .env; git refuses and the worktree stays.
        git(target, "switch", "-q", "--no-overwrite-ignore", *([original] if original else ["--detach", tip]))
    # Compare-and-delete: fails if the ref moved, so a tip advanced after the proof is never lost.
    if git(repo, "update-ref", "-d", f"refs/heads/{branch}", tip, check=False).returncode:
        raise RuntimeError(f"{branch} moved after its merge was proven; review it")
    git(repo, "config", "--remove-section", f"branch.{branch}", check=False)
    # Only a removal backed by a merge proof may touch the remote.
    remote = ("kept: --force removals never touch the remote" if force
              else "kept: local squash never touches the remote" if proof == "local-squash"
              else delete_remote_branch(repo, branch, tip))
    return {"flow_id": flow_id, "removed": True, "branch": branch, "path": str(target),
            "reused": original is not None, "remote_branch": remote}

def remove(repo_arg, flow_id, force=False):
    print(json.dumps(remove_flow(repo_arg, flow_id, force)))

def run_worktree(args):
    if args.worktree_action == "create":
        create(args.repo, args.flow_id, args.reuse_current, args.base)
    else:
        remove(args.repo, args.flow_id, args.force)
