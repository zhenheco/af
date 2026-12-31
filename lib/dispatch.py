"""Run workers with logged output and quota-only safe failover."""

import argparse
import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from cloud_writer import Stop, no_cloud_work, read_segments
from config import load_recorded_config
from selection import REVIEW_ROLES, choose
from state import locked, now, read_record, state_path, write_record
from worktree import common_dir, git, validate_flow_id

WRITER_ROLE = ("ROLE: You are the WRITER, started non-interactively for this worktree. Implement directly here; "
               "do not dispatch another writer; do not ask the user; leave changes uncommitted; never push.")
REVIEWER_ROLE = ("ROLE: You are the REVIEWER, started non-interactively for this worktree. Review the requested "
                 "changes only; do not edit files; do not commit; do not push; do not ask the user.")
CLOUD_WRITER = Path(__file__).with_name("cloud_writer.py")
HOLDER = Path(__file__).with_name("holder.py")
CLOUD_GRACE_SECONDS = 300  # cloud_writer.py owns the deadline; killing it earlier could interrupt an apply
BUILTIN_QUOTA_PATTERNS = ("usage limit", "quota will reset", "rate limit exceeded",
                          "429 too many requests", "insufficient_quota", "quota exceeded")

def validate_worktree(path, flow_id):
    root = Path(git(path, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    if root != Path(path).resolve(): raise RuntimeError("dispatch requires the worktree root")
    validate_flow_id(flow_id)
    branch = git(path, "branch", "--show-current").stdout.strip()
    if branch != f"af/{flow_id}":
        raise RuntimeError(f"dispatch requires flow worktree branch af/{flow_id}")
    return root

def worker_prompt(role, config, prompt):
    preamble = REVIEWER_ROLE if role in REVIEW_ROLES else WRITER_ROLE
    return f"{preamble}\n\n{prompt}"

def create_log_paths(root, flow_id, role, attempt):
    folder = common_dir(root) / ".af" / "logs" / flow_id
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", role).strip(".-") or "worker"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    while True:
        stem = f"{name}-{attempt}-{stamp}-{os.getpid()}-{secrets.token_hex(4)}"
        paths = {"stdout": folder / f"{stem}.out.log", "stderr": folder / f"{stem}.err.log"}
        created = []
        try:
            # Exclusive creation: no other dispatch process can share or truncate these files.
            for path in paths.values():
                open(path, "x").close()
                created.append(path)
        except FileExistsError:
            for path in created:  # remove only what this call created before retrying
                path.unlink()
            continue
        return {key: str(path) for key, path in paths.items()}

def resolve_api_key(candidate, worktree, environment, paths):
    try:
        result = subprocess.run(candidate["api_key_command"], shell=True, cwd=worktree,
                                capture_output=True, text=True, env=environment, timeout=60)
        status, key = result.returncode, result.stdout.strip() if result.returncode == 0 else ""
    except subprocess.TimeoutExpired:
        status, key = "timeout", ""
    if key:
        return key, None
    text = f"api_key_command failed (exit {status})\n"
    Path(paths["stdout"]).touch()
    Path(paths["stderr"]).write_text(text)
    return None, (1, text, False)

def start_below_holder(command, lock, env, **options):
    """Start the command below holder.py, which keeps the lock when dispatch is killed. Raise what Popen would."""
    ours, theirs = socket.socketpair()
    with ours:
        with theirs:
            process = subprocess.Popen([sys.executable, "-I", str(HOLDER), str(theirs.fileno()), *command], env=env,
                                       pass_fds=(lock, theirs.fileno()), **options)
        # Python changes the environment it starts with (LC_CTYPE), and arguments, visible in ps, may not hold a key.
        exact = {os.fsencode(name).decode("latin-1"): os.fsencode(value).decode("latin-1")
                 for name, value in (os.environ if env is None else env).items()}
        failure = b""
        with contextlib.suppress(OSError):  # the holder died: its exit status counts
            ours.sendall(json.dumps(exact).encode())
            ours.shutdown(socket.SHUT_WR)
            failure = ours.makefile("rb").read()
    if failure:
        process.communicate()
        raise OSError(*json.loads(failure))
    return process

def invoke(candidate, worktree, prompt, timeout, paths, flow_id=None, allow_files=(), exclude_files=(),
           cloud_options=(), lock=None):
    environment = gemini_home = None
    if candidate["via"] in ("pi", "claude") and "env_allow" in candidate:
        allowed_environment = {
            "PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
            "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS",
            *candidate["env_allow"],
        }
        environment = {name: value for name, value in os.environ.items()
                       if name in allowed_environment}
    if candidate["via"] == "pi":
        command = ["pi", "--print", "--provider", candidate["provider"], "--model", candidate["model"]]
        if "tools" in candidate:
            command.extend(["--tools", ",".join(candidate["tools"]), "--no-mcp"])
    elif candidate["via"] == "claude":
        command = ["claude", "-p", "--model", candidate["model"]]
        if "base_url" in candidate:
            key, failure = resolve_api_key(candidate, worktree, environment, paths)
            if failure:
                return failure
            command[1:1] = ["--bare", "--setting-sources", ""]
            environment = dict(environment) if environment is not None else dict(os.environ)
            environment["ANTHROPIC_BASE_URL"] = candidate["base_url"]
            environment["ANTHROPIC_API_KEY"] = key
            environment.pop("ANTHROPIC_AUTH_TOKEN", None)
        if "tools" in candidate:
            command.extend(["--tools", ",".join(candidate["tools"]),
                            "--permission-mode", "acceptEdits", "--strict-mcp-config"])
        elif "base_url" in candidate:
            command.extend(["--permission-mode", "acceptEdits"])
    elif candidate["via"] == "gemini":
        # Read-only (plan mode): for review roles. --skip-trust: the CLI refuses an untrusted folder.
        command = ["gemini", "--skip-trust", "--approval-mode", "plan", "-m", candidate["model"], "-p", ""]
        if "api_key_command" in candidate:
            key, failure = resolve_api_key(candidate, worktree, environment, paths)
            if failure:
                return failure
            # Isolated home: the user's own settings (oauth) would otherwise win over GEMINI_API_KEY.
            gemini_home = tempfile.mkdtemp(prefix="af-gemini-")
            try:
                settings = Path(gemini_home, ".gemini", "settings.json")
                settings.parent.mkdir()
                settings.write_text(json.dumps({"security": {"auth": {"selectedType": "gemini-api-key"}}}))
            except BaseException:  # the later try/finally does not cover this setup
                shutil.rmtree(gemini_home, ignore_errors=True)
                raise
            environment = dict(environment) if environment is not None else dict(os.environ)
            environment["GEMINI_CLI_HOME"] = gemini_home
            environment["GEMINI_API_KEY"] = key
    elif candidate["via"] == "claude-cloud":
        # One option=X per path: a path may start with "-".
        command = [sys.executable, str(CLOUD_WRITER), "run", "--worktree", str(worktree), "--flow-id", flow_id,
                   "--model", candidate["model"], "--account", candidate["account"], "--timeout", str(timeout), *cloud_options,
                   *(f"--allow-files={path}" for path in allow_files),
                   *(f"--exclude-files={path}" for path in exclude_files)]
        timeout += CLOUD_GRACE_SECONDS
    else:
        command = ["codex", "exec", "-p", candidate["profile"], "-s", "workspace-write",
                   "-C", str(worktree), "-"]

    try:
        with Path(paths["stdout"]).open("w") as stdout, Path(paths["stderr"]).open("w") as stderr:
            options = {"cwd": worktree, "stdin": subprocess.PIPE, "text": True, "stdout": stdout, "stderr": stderr,
                       "start_new_session": True, "env": environment}
            process = (subprocess.Popen(command, **options) if lock is None
                       else start_below_holder(command, lock, **options))
            timed_out = False
            try:
                process.communicate(input=prompt, timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_group(process.pid, 0.25)
            process.communicate()
    finally:
        if gemini_home:
            shutil.rmtree(gemini_home, ignore_errors=True)

    stderr_text = Path(paths["stderr"]).read_text(errors="replace")
    return (124 if timed_out else process.returncode), stderr_text, timed_out

def cloud_result(path):
    lines = [line for line in Path(path).read_text(errors="replace").splitlines() if line.strip()]
    try:
        result = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    return result if isinstance(result, dict) else None

def signal_group(process_id, signal_number):
    try:
        os.killpg(process_id, signal_number)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Only macOS answers EPERM for a zombie-only group (Linux succeeds); elsewhere EPERM is real, so no probe.
        if sys.platform != "darwin" or group_has_live_member(process_id):
            raise

def stop_group(process_id, grace, first=signal.SIGTERM):
    """End a process group: `first`, up to `grace` seconds for all its live members, then SIGKILL.

    The caller must not have reaped the leader: until then the system cannot give the group id to other processes."""
    signal_group(process_id, first)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and group_has_live_member(process_id):
        time.sleep(0.1)
    signal_group(process_id, signal.SIGKILL)  # always: the look at the members can miss one forked meanwhile

def group_has_live_member(process_group):
    # Fails closed: if ps cannot answer, report a live member. Limit: a snapshot, so a member forked after it is missed.
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pgid=,stat="], check=True, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5).stdout
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return True
    rows = [fields for fields in (line.split() for line in listing.splitlines()) if len(fields) == 2]
    # ps -A always lists at least itself; Apple ps can exit 0 with empty stdout when sysctl fails.
    # Zombies (state Z) and members trying to exit (flag E after the state, seen as "?E") are not live.
    return not rows or any(group == str(process_group) and not stat.startswith("Z") and "E" not in stat[1:]
                           for group, stat in rows)

def quota_stop(exit_status, stderr, config, prompt):
    settings = config.get("quota_stop", {})
    if exit_status in settings.get("exit_statuses", [75]):
        return True
    stderr = stderr.replace(prompt, "")
    lines = [line for line in stderr.splitlines() if line.strip()]
    builtin_stderr = "\n".join(lines[-20:])
    builtins_match = any(re.search(pattern, builtin_stderr, re.IGNORECASE)
                         for pattern in BUILTIN_QUOTA_PATTERNS)
    return builtins_match or any(re.search(pattern, stderr, re.IGNORECASE)
                                 for pattern in settings.get("patterns", []))

def head_and_status(worktree):
    head = git(worktree, "rev-parse", "HEAD").stdout.strip()
    status = git(worktree, "status", "--porcelain=v1", "-z", "--ignored").stdout
    return head, status

def emit(output, status):
    if output.get("attempts"):
        output["report_path"] = output["attempts"][-1]["log_paths"]["stdout"]
    print(json.dumps(output, ensure_ascii=False))
    return status

def normalize_worker_commits(worktree, start, current):
    if start == current: return []
    commits = git(worktree, "rev-list", "--reverse", f"{start}..{current}").stdout.splitlines()
    git(worktree, "reset", "--soft", start)
    return commits or [current]

def add_dispatch_parser(commands):
    parser = commands.add_parser("dispatch", help="run one configured worker")
    parser.add_argument("--worktree")
    parser.add_argument("--repo")
    parser.add_argument("--config", help=argparse.SUPPRESS)
    parser.add_argument("--flow-id", required=True)
    parser.add_argument("--role", required=True)
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--writer-company")
    parser.add_argument("--allow-files", nargs="+", action="extend", metavar="PATH",
                        help="writer_cloud only: files (or directories ending in /) the result may touch")
    parser.add_argument("--exclude-files", nargs="+", action="extend", metavar="PATH",
                        help="writer_cloud only: files (or directories ending in /) of HEAD that are not uploaded")
    parser.add_argument("--segments", metavar="FILE",
                        help='writer_cloud only: JSON list of {"title", "task"}, run one after the other')

EXIT_BUDGET = 77  # distinct from 2, 75, 76 and 124 used by dispatch
# Exit statuses af gives its own meaning (2 error/blocked, 3 owner, 4 waiting_for_ci, 5 escalate,
# 75 waiting_for_quota, 76 blocked failover, 77 budget, 124 timeout). A worker exiting with one
# of these is reported as 1 so it never reads as an af outcome; attempts[].exit_status keeps it.
RESERVED_EXIT_STATUSES = frozenset({2, 3, 4, 5, 75, 76, EXIT_BUDGET, 124})

def count_dispatch(worktree, flow_id, limit):
    """Count one dispatch in the flow record, or return the refusal when the budget is spent."""
    path = state_path(worktree, flow_id)
    with locked(path):
        record = read_record(path)
        used = record.get("dispatches", 0)
        if used >= limit:
            return {"budget_exhausted": True, "flow_id": flow_id, "dispatches": used, "max_dispatches": limit,
                    "reason": "the flow used its dispatch budget: stop and report to the owner"}
        record.update({"dispatches": used + 1, "updated_at": now()})
        write_record(path, record)
    return None

def refund_dispatch(worktree, flow_id):
    """Give back the dispatch counted for a call that only waited on quota and launched no work."""
    path = state_path(worktree, flow_id)
    with locked(path):
        record = read_record(path)
        record.update({"dispatches": max(record.get("dispatches", 0) - 1, 0), "updated_at": now()})
        write_record(path, record)

def refuse_beside_cloud_work(worktree, flow_id, held):
    """A local writer must not edit files that another writer or a cloud result may still change. Keep both out until
    held ends, and return the descriptor of the lock."""
    try:
        return held.enter_context(no_cloud_work(common_dir(worktree) / ".af" / "cloud" / flow_id))
    except OSError as error:  # a lock that cannot be opened counts as held
        raise RuntimeError("af cannot tell whether a cloud run or another writer of this flow is active: "
                           f"{error}") from None
    except Stop as stop:
        if stop.status != "pending_job": raise RuntimeError(stop.message) from None
        command = shlex.join(["python3", str(CLOUD_WRITER), "handover", "--worktree", str(worktree), "--flow-id", flow_id])
        raise RuntimeError("this flow has unfinished cloud work; continue it with role writer_cloud, or hand it over to "
                           f"a local writer first. Command: {command}") from None

def run_dispatch(args):
    if args.config is not None:
        raise RuntimeError("dispatch does not accept --config; it uses the config recorded by `af state start` for this flow")
    if args.worktree is not None and args.repo is not None:
        if Path(args.worktree).resolve() != Path(args.repo).resolve():
            raise RuntimeError(f"dispatch got both --worktree and --repo with different values ({args.worktree} vs {args.repo}); pass only one")
        worktree_arg = args.worktree
    elif args.worktree is not None:
        worktree_arg = args.worktree
    elif args.repo is not None:
        worktree_arg = args.repo
    else:
        raise RuntimeError("dispatch requires --worktree (or its alias --repo)")

    if args.role == "writer_cloud" and not args.allow_files:
        raise RuntimeError("role writer_cloud requires --allow-files PATH [PATH ...]")
    if args.role != "writer_cloud" and args.allow_files:
        raise RuntimeError("--allow-files is refused for this role: only writer_cloud enforces it")
    if args.role != "writer_cloud" and args.exclude_files:
        raise RuntimeError("--exclude-files is refused for this role: only writer_cloud uploads a copy")
    cloud_options = []
    if args.segments is not None:
        if args.role != "writer_cloud":
            raise RuntimeError("--segments is refused for this role: only writer_cloud runs segments")
        try:
            read_segments(args.segments)
        except Stop as error:
            raise RuntimeError(error.message) from None
        cloud_options.append(f"--segments={Path(args.segments).resolve()}")  # the script runs in the worktree
    worktree = validate_worktree(worktree_arg, args.flow_id)
    record = read_record(state_path(worktree, args.flow_id))
    config = load_recorded_config(record, worktree)

    if "quota_ceiling_percent" in config:
        cloud_options[:0] = ["--quota-ceiling", str(config["quota_ceiling_percent"])]
    lock = None
    with contextlib.ExitStack() as held:
        if args.role != "writer_cloud" and args.role not in REVIEW_ROLES:
            # Started with 0, 1 or 2 closed, the lock would get that number and Popen would put a stream of the writer
            # over it: fill the free ones first.
            while (number := os.open(os.devnull, os.O_RDWR)) < 3: pass
            os.close(number)
            lock = refuse_beside_cloud_work(worktree, args.flow_id, held)
        return run_candidates(args, worktree, config, cloud_options, lock)

def run_candidates(args, worktree, config, cloud_options, lock):
    selection = choose(args.role, config, args.writer_company)
    if selection.get("quota_ceiling_reached"):
        return emit({"status": "waiting_for_quota", "role": args.role,
                     "retry_after_minutes": config.get("quota_retry_minutes", 15),
                     "attempts": [], **selection}, 75)
    if not selection["selected"]:
        return emit({"status": "error", "attempts": [], **selection}, 2)
    # only writer/implementer dispatches spend max_dispatches; review roles never count
    counted = args.role not in REVIEW_ROLES
    exhausted = counted and count_dispatch(worktree, args.flow_id, config.get("max_dispatches", 40))
    if exhausted:
        return emit(exhausted, EXIT_BUDGET)

    prompt = worker_prompt(args.role, config, args.prompt)
    candidates = list(selection["candidates"])
    attempts = []
    normalized = []
    timeout = float(config.get("worker_timeout_minutes", 60)) * 60

    while candidates:
        candidate = candidates.pop(0)
        if candidate["via"] == "host":
            return emit({"via": "host", "role": args.role, "model": candidate["model"],
                         "company": candidate["company"], "agent": candidate.get("agent"),
                         "worktree": str(worktree),
                         "prompt": prompt,
                         "instructions": "start a fresh subagent with this model in this worktree and give it the prompt",
                         "attempts": attempts}, 0)
        start, before = head_and_status(worktree)
        paths = create_log_paths(worktree, args.flow_id, args.role, len(attempts) + 1)
        cloud = candidate["via"] == "claude-cloud"
        exit_status, stderr, timed_out = invoke(candidate, worktree, prompt, timeout, paths,
                                                args.flow_id, args.allow_files or (), args.exclude_files or (),
                                                cloud_options, lock)
        current, after = head_and_status(worktree)
        # cloud_writer.py never commits: a commit made while it waited is somebody else's.
        new_commits = [] if cloud else normalize_worker_commits(worktree, start, current)
        normalized.extend(new_commits)
        changed = current != start or after != before
        attempt = {"via": candidate["via"], "company": candidate["company"],
                   "exit_status": exit_status, "timed_out": timed_out,
                   "log_paths": paths}
        attempts.append(attempt)

        output = {"role": args.role, "attempts": attempts, "review": selection["review"],
                  "worker_commits_normalized": normalized}
        if cloud: output["cloud"] = cloud_result(paths["stdout"])
        if timed_out:
            output.update({"timed_out": True, "worktree_changed": changed})
            return emit(output, 124)
        if exit_status == 0: return emit(output, 0)
        # A cloud stop may have a session running: never fail over, wait for quota or refund.
        if cloud or not quota_stop(exit_status, stderr, config, prompt):
            return emit(output, 1 if exit_status in RESERVED_EXIT_STATUSES else exit_status)
        if changed:
            output.update({"status": "blocked",
                           "message": "quota stop followed by worktree changes; refusing failover",
                           "worktree_changed": True})
            return emit(output, 76)

    if counted: refund_dispatch(worktree, args.flow_id)
    return emit({"status": "waiting_for_quota", "role": args.role,
                 "retry_after_minutes": config.get("quota_retry_minutes", 15),
                 "attempts": attempts, "review": selection["review"],
                 "worker_commits_normalized": normalized}, 75)
