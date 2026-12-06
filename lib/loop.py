"""Autonomous-loop gates: per-issue repair caps, decision log, and reflection."""

import fcntl
import json
from pathlib import Path
import sys

from config import load_recorded_config
from state import evidence_directory, locked, now, read_record, state_path, write_record
from worktree import FLOW_ID_RE, git

EXIT_ESCALATE = 5
HEADER = "ts\tkind\tresult\treason\thead\n"

def clean(text):
    return str(text).replace("\t", " ").replace("\r", " ").replace("\n", " ")

def flow_head(repo, flow_id):
    found = git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/af/{flow_id}", check=False)
    return found.stdout.strip() if found.returncode == 0 else ""

def decision_target(repo, flow_id):
    """(evidence directory, branch head) for the flow, or None with a stderr warning when it cannot be resolved."""
    try:
        if not state_path(repo, flow_id).is_file():
            raise RuntimeError(f"no flow record for {flow_id}")
        return evidence_directory(repo, flow_id), flow_head(repo, flow_id)
    except (RuntimeError, ValueError) as exc:
        print(f"af: warning: decision not logged: {exc}", file=sys.stderr)
        return None

def append_decision(target, kind, result, reason):
    if target is None: return
    directory, head = target
    directory.mkdir(parents=True, exist_ok=True)
    row = "\t".join(clean(field) for field in (now(), kind, result, reason, head))
    with (directory / "decisions.tsv").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)  # header check and row append under one lock
        if stream.seek(0, 2) == 0: stream.write(HEADER)
        stream.write(row + "\n")

def log_decision(repo, flow_id, kind, result, reason):
    """Append one row to the flow's decisions.tsv; warns on stderr when the flow cannot be resolved."""
    append_decision(decision_target(repo, flow_id), kind, result, reason)

def has_reflection(directory):
    lessons = directory / "lessons.md"
    return lessons.is_file() and any(line.startswith("Lesson: ") and line[8:].strip()
                                     for line in lessons.read_text(encoding="utf-8", errors="replace").splitlines())

def add_target_args(parser):
    parser.add_argument("--worktree", "--repo", dest="worktree", required=True)
    parser.add_argument("--flow-id", required=True)
    return parser

def add_repair_parser(commands):
    parser = add_target_args(commands.add_parser("repair", help="record one repair attempt for a review finding"))
    parser.add_argument("--issue", required=True)
    parser.add_argument("--escalated-by")
    parser.add_argument("--diagnosis")

def add_decision_parser(commands):
    parser = add_target_args(commands.add_parser("decision", help="log a host decision for the flow"))
    parser.add_argument("--what", required=True)
    parser.add_argument("--why", required=True)

def add_reflect_parser(commands):
    parser = add_target_args(commands.add_parser("reflect", help="record the flow's lessons before merging"))
    parser.add_argument("--lesson", required=True)
    parser.add_argument("--proposal", action="append", default=[])

def emit(data, status=0):
    print(json.dumps(data, ensure_ascii=False))
    return status

def repair(args):
    if not FLOW_ID_RE.fullmatch(args.issue):
        raise ValueError(f"invalid issue key: {args.issue!r} (use letters, digits, '.', '_' or '-')")
    if args.escalated_by is not None:
        if not args.escalated_by.strip():
            raise ValueError("--escalated-by must name the diagnosing model")
        if not args.diagnosis:
            raise ValueError("--escalated-by requires --diagnosis pointing to the diagnosis file")
        diagnosis = Path(args.diagnosis).resolve()
        evidence = evidence_directory(args.worktree, args.flow_id).resolve()
        if not diagnosis.is_relative_to(evidence):
            raise ValueError(f"--diagnosis must be inside the flow evidence directory {evidence}")
        if not diagnosis.is_file():
            raise ValueError(f"--diagnosis file does not exist: {diagnosis}")
    path = state_path(args.worktree, args.flow_id)
    with locked(path):
        record = read_record(path)
        if record.get("status") != "active":
            raise ValueError(f"flow {args.flow_id} is {record.get('status')}, not active: repairs are refused")
        config = load_recorded_config(record, args.worktree)
        limit, cap = config.get("max_repair_attempts", 3), config.get("max_escalations", 1)
        entry = record.get("repairs", {}).get(args.issue, {"attempts": 0, "escalations": []})
        escalations = entry["escalations"]
        used = entry["attempts"] - (escalations[-1]["at_attempt"] if escalations else 0)
        if args.escalated_by is not None and used < limit:
            raise ValueError(f"issue {args.issue}: {limit - used} repair attempts remain; escalate only after the cap")
        if args.escalated_by is not None or used >= limit:
            if len(escalations) >= cap:
                output, status, result = {"blocked": True, "issue": args.issue, "reason": (
                    f"issue {args.issue} failed {entry['attempts']} repairs after {len(escalations)} "
                    "escalation(s): needs the owner")}, EXIT_ESCALATE, "blocked"
            elif args.escalated_by is None:
                output, status, result = {"escalate": True, "issue": args.issue, "reason": (
                    f"issue {args.issue} failed {entry['attempts']} repairs: run an independent diagnosis agent "
                    "or a stronger model, then call af repair --escalated-by")}, EXIT_ESCALATE, "escalate"
            else:
                escalations.append({"by": args.escalated_by, "diagnosis": str(diagnosis), "at": now(),
                                    "at_attempt": entry["attempts"]})
                used, status = 0, 0
        else:
            status = 0
        if status == 0:
            entry["attempts"] += 1
            used += 1
            record.setdefault("repairs", {})[args.issue] = entry
            record["updated_at"] = now()
            write_record(path, record)
            output = {"issue": args.issue, "attempt": entry["attempts"], "remaining": limit - used,
                      "escalate": limit - used <= 0}
            result = f"attempt {entry['attempts']}"
    reason = args.issue if args.escalated_by is None else f"{args.issue} escalated by {args.escalated_by}"
    log_decision(args.worktree, args.flow_id, "repair", result, reason)
    return emit(output, status)

def decision(args):
    read_record(state_path(args.worktree, args.flow_id))
    log_decision(args.worktree, args.flow_id, "host", args.what, args.why)
    return emit({"flow_id": args.flow_id, "kind": "host", "what": clean(args.what), "why": clean(args.why)})

def reflect(args):
    record = read_record(state_path(args.worktree, args.flow_id))
    config = load_recorded_config(record, args.worktree)
    lesson = clean(args.lesson).strip()
    if not lesson:
        raise ValueError("--lesson must not be empty")
    # clean() keeps each entry on one line so text cannot start a new markdown section
    section = f"\n## {now()} {args.flow_id}\n\nLesson: {lesson}\n"
    if args.proposal:
        section += "\nProposals:\n" + "".join(f"- {clean(proposal)}\n" for proposal in args.proposal)
    local = evidence_directory(args.worktree, args.flow_id) / "lessons.md"
    shared = Path(config.get("lessons_path", "~/.config/af/lessons.md")).expanduser()
    for target in (shared, local):  # shared first: a failed shared write leaves no local reflection
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as stream:
            stream.write(section)
    return emit({"flow_id": args.flow_id, "lessons": [str(local), str(shared)]})

