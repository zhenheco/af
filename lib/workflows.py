"""Which events start a GitHub Actions workflow file, read without a YAML parser."""

import re

# Events that no pull request and no push starts: by hand, on the default branch only, or from another workflow, whose own
# file is judged too. Everything else, known or not, may start CI.
# GitHub docs, "Events that trigger workflows", checked 2027-01-01.
SAFE_EVENTS = frozenset({"workflow_dispatch", "schedule", "repository_dispatch", "workflow_call"})

TOP_KEYS = "name|run-name|on|permissions|env|defaults|concurrency|jobs"
COMMENT = r"(?: +#.*)? *"
NAME = r"[A-Za-z_][A-Za-z0-9_-]*"
EVENT = rf"""(?:{NAME}|"{NAME}"|'{NAME}')"""
TOP_LINE = re.compile(rf"""(["']?)({TOP_KEYS})\1:((?: .*)?)""")
ONE_EVENT = re.compile(rf" +({EVENT}){COMMENT}")
FLOW_LIST = re.compile(rf" +\[ *({EVENT} *(?:, *{EVENT} *)*)\]{COMMENT}")
LIST_ITEM = re.compile(rf"( *)- +({EVENT}){COMMENT}")
EVENT_KEY = re.compile(rf"( *)({EVENT}):(?: .*)?")
# A longer line is refused before an expression reads it; lines that none reads (comments, text below other keys) may be longer.
MAX_LINE = 2000

# An event's own settings are skipped, but only lines that cannot leave a quote or bracket open: YAML lets such a value run
# on over lines at column 0, and the real `on` with it. Other text is refused, also in a block scalar.
QUOTED = r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*')"""
# A plain value never ends in a blank: the blanks after it belong to what follows, or both would try each of them.
PLAIN = r"""(?:[^\s"'\[\]{}&*!|>%@`?#,:-]|-(?=\S))(?: *(?!(?<= )#|:(?: |$))[^ ])*"""
FLOW_ITEM = rf""" *(?:{QUOTED} *|[^\s\[\]{{}},"'#][^\[\]{{}},"'#]*)?"""
VALUE = rf"(?:{QUOTED}|{PLAIN}|\[{FLOW_ITEM}(?:,{FLOW_ITEM})*\]|\{{ *\}}|[|>][0-9+-]*)"
SETTING = re.compile(rf" *(?:- +)*(?:-|(?:{QUOTED}|{PLAIN}) *:(?: +{VALUE})?|{VALUE}){COMMENT}")

def workflow_events(data):
    """The events in `on` of a workflow file (bytes), in file order; ValueError unless they are certain."""
    text = data.decode("utf-8").replace("\r\n", "\n")
    if re.search("[\0-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ufeff]", text): raise ValueError("control character")
    if re.search(r"^ *\t", text, re.M): raise ValueError("tab in the indentation")
    section, seen, marker, value = None, set(), False, None
    lines = []  # what follows `on:` up to the next top-level key
    for line in text.split("\n"):
        if line.lstrip(" ")[:1] in ("", "#"): continue
        if len(line) > MAX_LINE and (section == "on" or not line.startswith(" ")):
            raise ValueError(f"line longer than {MAX_LINE} characters")
        if line.startswith(" ") or line.startswith("- "):
            # An indented first line could be the real root, and everything at column 0 something else.
            if section is None or (section != "on" and line[0] == "-"): raise ValueError("unexpected line outside a key")
            if section == "on": lines.append(line)
        elif key := TOP_LINE.fullmatch(line):
            section = key[2]
            if section in seen: raise ValueError(f"duplicate key {section}")
            seen.add(section)
            if section == "on": value = key[3]
        elif re.fullmatch(rf"---{COMMENT}", line) and not seen and not marker: marker = True
        else: raise ValueError("unexpected line at column 0")
    if value is None: raise ValueError("no `on`")
    if "\t" in value or any("\t" in line for line in lines): raise ValueError("tab in `on`")
    events = [name.strip("\"'") for name in written_events(value, lines)]
    if any(name.lower() == "null" for name in events): raise ValueError("null event")
    return events

def written_events(value, lines):
    if not re.fullmatch(COMMENT, value):
        if lines: raise ValueError("`on` goes on after its first line")
        if one := ONE_EVENT.fullmatch(value): return [one[1]]
        if several := FLOW_LIST.fullmatch(value): return re.findall(EVENT, several[1])
        raise ValueError("`on` is not an event name or a one-line list of them")
    if not lines: raise ValueError("`on` is empty")
    is_list = lines[0].lstrip(" ").startswith("-")
    pattern, indent, events = LIST_ITEM if is_list else EVENT_KEY, len(lines[0]) - len(lines[0].lstrip(" ")), []
    for line in lines:
        event = pattern.fullmatch(line)
        if event and len(event[1]) == indent: events.append(event[2])
        elif is_list or len(line) - len(line.lstrip(" ")) <= indent: raise ValueError("unexpected line in `on`")
        if not is_list and not SETTING.fullmatch(line): raise ValueError("unclear settings of an event in `on`")
    return events
