"""Archive and delete old completed or stopped flows, their logs, and their evidence."""

from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat

from config import load_config
from state import edit_flow, flow_records_directory, now, read_record
from worktree import (common_dir, flow_path, git, git_bytes, git_output, local_squash_proven, merged_branch_pull_request, merged_pull_request,
                      primary_checkout, remove_flow, reused_from, validate_flow_id)

def record_age(record, now):
    try:
        updated = datetime.fromisoformat(record["updated_at"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return now - updated.astimezone(timezone.utc)

def archive_location(repo, retention):
    configured = retention.get("archive_dir")
    if not configured: return None
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = common_dir(repo) / ".af" / path
    digest = hashlib.sha256(str(common_dir(repo)).encode()).hexdigest()[:12]
    name = f"{Path(repo).resolve().name}-{digest}"
    return path.resolve() / name

def cleanup_records(repo, config, keep=()):
    now = datetime.now(timezone.utc)
    retention = config.get("record_retention", {})
    archive_days = retention.get("archive_after_days", 30)
    delete_days = retention.get("delete_after_days", 180)
    flows = flow_records_directory(repo)
    logs = common_dir(repo) / ".af" / "logs"
    evidence = common_dir(repo) / ".af" / "evidence"
    archive = archive_location(repo, retention)
    moved, deleted = [], []
    sources = [(path, False) for path in sorted(flows.glob("*.json"))]
    if archive and archive.is_dir():
        sources.extend((path, True) for path in sorted(archive.glob("*.json")))

    for path, archived in sources:
        try:
            record = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        try:
            validate_flow_id(path.stem)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("flow_id") != path.stem:
            continue
        age = record_age(record, now)
        if age is None or record.get("status") not in ("complete", "stopped") or path.stem in keep:
            continue

        log_path = (archive / f"{path.stem}.logs" if archived else logs / path.stem)
        evidence_path = (archive / f"{path.stem}.evidence" if archived else evidence / path.stem)
        if delete_days is not None and age >= timedelta(days=delete_days):
            for directory in (log_path, evidence_path):
                if directory.is_dir(): shutil.rmtree(directory)
            path.unlink()
            deleted.append(path.stem)
            continue
        if archived or archive is None or archive_days is None or age < timedelta(days=archive_days):
            continue

        archive.mkdir(parents=True, exist_ok=True)
        destination = archive / path.name
        if destination.exists():
            raise RuntimeError(f"archive record already exists: {destination}")
        saved_logs = archive / f"{path.stem}.logs"
        if log_path.exists():
            shutil.move(str(log_path), saved_logs)
        if evidence_path.exists():
            shutil.move(str(evidence_path), archive / f"{path.stem}.evidence")
        destination.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        path.unlink()
        moved.append(path.stem)
    return {"moved": moved, "deleted": deleted}

def flow_worktree(repo, flow_id, record=None):
    """The worktree remove_flow would act on for this flow, or None when none is registered on its branch."""
    branch = f"af/{flow_id}"
    original = reused_from(repo, branch)
    entries = [dict(line.partition(" ")[::2] for line in block.splitlines() if line)
               for block in git_output(repo, "worktree", "list", "--porcelain").split("\n\n")]
    if original is None:
        recorded = record.get("worktree_path") if isinstance(record, dict) else None
        # Same target as remove_flow: the recorded path (Orca workspaces), else the <repo>-<flow> sibling.
        target = Path(recorded) if isinstance(recorded, str) and recorded else flow_path(Path(repo), flow_id)
        entry = next((item for item in entries if Path(item.get("worktree", "")).resolve() == target.resolve()), None)
    else:
        entry = next((item for item in entries if item.get("branch") == f"refs/heads/{branch}"), None)
        target = Path(entry["worktree"]) if entry else None
    return target if entry and entry.get("branch") == f"refs/heads/{branch}" else None

def worktree_listed(repo, flow_id, record=None):
    """True when any registered worktree is the flow's sibling path, the record's own worktree path, or sits on its branch."""
    targets = {flow_path(Path(repo), flow_id).resolve()}
    recorded = record.get("worktree_path") if isinstance(record, dict) else None
    if isinstance(recorded, str) and recorded:  # a --reuse-current flow lives at a non-sibling path
        targets.add(Path(recorded).resolve())
    branch = f"refs/heads/af/{flow_id}"
    for block in git_output(repo, "worktree", "list", "--porcelain").split("\n\n"):
        entry = dict(line.partition(" ")[::2] for line in block.splitlines() if line)
        if Path(entry.get("worktree", "")).resolve() in targets or entry.get("branch") == branch:
            return True
    return False

class _Keep(Exception):
    """Raised inside the record lock so a flow that must stay as it is is not rewritten."""

def closing_blocker(repo, flow_id, record, tip):
    """None when the flow may be closed now; otherwise why not ('' = leave it silently, nothing to report).

    Every closing condition lives here and is evaluated with the record lock held, right before the write."""
    if record.get("status") != "active": return ""
    found = git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/af/{flow_id}", check=False)
    if tip is None:  # branch gone: closable only while no worktree of the flow is registered
        if found.returncode != 1: return ""
        return "merged, but its worktree still exists; review it" if worktree_listed(repo, flow_id, record) else None
    if found.stdout.strip() != tip: return ""
    target = flow_worktree(repo, flow_id, record)
    if target is None:
        # A worktree registered but not on the flow branch (e.g. detached): report it; none registered: nothing to review.
        return "merged, but its worktree is not on the flow branch; review it" if worktree_listed(repo, flow_id, record) else ""
    try:  # bytes: names may not be UTF-8; a corrupt index skips this flow, the sweep goes on
        status = git_bytes(target, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    except RuntimeError as exc:
        return f"merged, but its worktree status cannot be read; review it: {exc}"
    if status:
        return "merged, but its worktree has changes; review it"
    if git(target, "rev-parse", "HEAD", check=False).stdout.strip() != tip:
        return "merged, but its worktree HEAD differs from the merged tip; review it"
    return None

def close_active_flow(repo, flow_id, tip=None):
    """Mark a flow proven merged as complete; None when closed, else the reason it was not ('' = silent).

    Closing is only a record edit: nothing is deleted here, removal stays with the completed-flow path.
    Remaining window by nature: a change made after the in-lock check and before the record is written."""
    try:
        with edit_flow(repo, flow_id) as (_, record):
            blocker = closing_blocker(repo, flow_id, record, tip)
            if blocker is not None: raise _Keep(blocker)
            record.update({"status": "complete", "closed_by_cleanup_at": now()})
    except _Keep as keep:
        return str(keep)
    return None

def cleanup_worktrees(repo):
    removed, skipped, closed = [], [], []
    for path in sorted(flow_records_directory(repo).glob("*.json")):
        try:
            record = json.loads(path.read_text())
            validate_flow_id(path.stem)
        except (OSError, ValueError):
            continue
        # Active flows are closed only on a merge proof; stopped flows keep their old handling.
        status = record.get("status") if isinstance(record, dict) else None
        if status not in ("complete", "active"):
            continue
        if record.get("flow_id") != path.stem:
            skipped.append({"flow_id": path.stem, "reason": "flow record id does not match its filename"})
            continue
        lookup = git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/af/{path.stem}", check=False)
        # Exit 1 means the branch is gone because an earlier run removed it; other failures are errors.
        if lookup.returncode == 1:
            if status == "active" and merged_branch_pull_request(repo, f"af/{path.stem}"):
                blocker = close_active_flow(repo, path.stem)
                if blocker is None:
                    closed.append(path.stem)
                elif blocker:
                    skipped.append({"flow_id": path.stem, "reason": blocker})
            continue
        if lookup.returncode:
            if status == "complete":
                skipped.append({"flow_id": path.stem, "reason": lookup.stderr.strip() or "cannot read flow branch"})
            continue
        if status == "active":
            # Ancestry proves nothing for a live flow (a fresh branch sits at its base): require a MERGED PR at the tip.
            tip = git(repo, "rev-parse", f"refs/heads/af/{path.stem}", check=False).stdout.strip()
            squashed = local_squash_proven(repo, path.stem, record, tip)  # af gate merge without a remote
            if not tip or not (squashed or merged_pull_request(repo, f"af/{path.stem}", tip)):
                continue
            # Same worktree and clean rule as remove_flow, decided under the record lock after the proof.
            blocker = close_active_flow(repo, path.stem, tip)
            if blocker is not None:
                if blocker: skipped.append({"flow_id": path.stem, "reason": blocker})
                continue
            closed.append(path.stem)
        try:
            remove_flow(repo, path.stem)
        except RuntimeError as exc:
            # A merged flow that cannot be removed (for example a dirty worktree) stays as it is, reported to the owner.
            skipped.append({"flow_id": path.stem, "reason": str(exc)})
            continue
        removed.append(path.stem)
    return {"removed": removed, "skipped": skipped, "closed": closed}

CLOUD_LOCK_HELD = "the cloud lock is held by another process"

def remove_cloud_lock(repo, flow_id):
    """Remove the flow's cloud folder when it holds nothing but the empty, unheld lock of a local writer dispatch.

    Return None when removed, else the reason it was kept ('' = nothing worth reporting)."""
    opened = []
    def open_at(path, flags, parent=None):
        opened.append(os.open(path, flags | os.O_CLOEXEC, dir_fd=parent))
        return opened[-1]
    try:
        parent = open_at(common_dir(repo), os.O_RDONLY | os.O_DIRECTORY)
        # Every step goes through the directory opened before it, so a symlink is never followed.
        for name in (".af", "cloud", flow_id):
            cloud, parent = parent, open_at(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, parent)
        if os.listdir(parent) != ["lock"]: return ""
        found = os.stat("lock", dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(found.st_mode) or found.st_size: return "the cloud lock is not an empty regular file"
        lock = open_at("lock", os.O_RDWR | os.O_NOFOLLOW, parent)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return CLOUD_LOCK_HELD
        locked = os.fstat(lock)
        if (locked.st_size or os.listdir(parent) != ["lock"]
                or not os.path.samestat(locked, os.stat("lock", dir_fd=parent, follow_symlinks=False))):
            return "the cloud folder changed during cleanup"
        os.unlink("lock", dir_fd=parent)
        os.rmdir(flow_id, dir_fd=cloud)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"cannot remove the cloud lock folder: {exc}"
    finally:
        for descriptor in reversed(opened): os.close(descriptor)
    return None

def cleanup_cloud_locks(repo):
    removed, skipped = [], []
    for path in sorted(flow_records_directory(repo).glob("*.json")):
        try:
            validate_flow_id(path.stem)
            record = read_record(path)
        except (OSError, ValueError, RuntimeError):
            continue
        if record.get("status") != "complete": continue
        reason = remove_cloud_lock(repo, path.stem)
        if reason is None:
            removed.append(path.stem)
        elif reason:
            skipped.append({"flow_id": path.stem, "reason": reason})
    return {"removed": removed, "skipped": skipped}

def add_cleanup_parser(commands):
    parser = commands.add_parser("cleanup", help="archive and expire completed flows")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--config")
    parser.add_argument("--worktrees", action="store_true",
                        help="also remove worktrees and branches of completed flows proven merged; an active flow with a MERGED pull request and a clean worktree is closed first, then removed the same way")

def run_cleanup(args):
    config, _ = load_config(args.config, cwd=args.repo, require=bool(args.config))
    if args.worktrees:
        # Work from the primary checkout: --repo may be a flow worktree that this run removes.
        args.repo = str(primary_checkout(args.repo))
    worktrees = cleanup_worktrees(args.repo) if args.worktrees else None
    # Before cleanup_records: it may archive or delete the record that proves the flow closed.
    cloud_locks = cleanup_cloud_locks(args.repo)
    # Keep records of skipped flows so a later run can retry their removal.
    kept = {item["flow_id"] for item in cloud_locks["skipped"] if item["reason"] == CLOUD_LOCK_HELD}
    if worktrees:
        kept.update(item["flow_id"] for item in worktrees["skipped"])
    result = cleanup_records(args.repo, config, kept)
    if worktrees is not None:
        result["worktrees"] = worktrees
    if cloud_locks["removed"] or cloud_locks["skipped"]:
        result["cloud_locks"] = cloud_locks
    print(json.dumps(result, ensure_ascii=False))
