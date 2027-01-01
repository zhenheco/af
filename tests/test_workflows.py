"""Table tests of the reader that says which events start a workflow file."""

import contextlib
from pathlib import Path
import signal
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

JOBS = "jobs:\n  build:\n    runs-on: x\n    steps:\n      - run: |\n          echo \"on: push\n"


class WorkflowEventTests(unittest.TestCase):
    def events(self, text):
        from workflows import workflow_events
        return workflow_events(text if isinstance(text, bytes) else text.encode())

    def assert_unreadable(self, cases):
        for label, text in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                self.events(text)

    def test_reads_every_accepted_spelling(self):
        manual, both = ["workflow_dispatch"], ["workflow_dispatch", "push"]
        cases = {
            "plain": ("on: workflow_dispatch\n", manual),
            "no newline at the end": ("on: push", ["push"]),
            "double quoted": ('on: "workflow_dispatch"\n', manual),
            "single quoted": ("on: 'workflow_dispatch'   # by hand\n", manual),
            "quoted keys": ("'on': workflow_dispatch\n\"name\": x\n", manual),
            "flow list": ("on: [workflow_dispatch, \"push\"]  # two\n", both),
            "flow list, spaces and single item": ("on:   [ 'workflow_dispatch' ]\n", manual),
            "indented list": ("on: # events\n\n  # first\n  - workflow_dispatch # a\n\n  - 'push'\n", both),
            "list at column 0": ("on:\n- workflow_dispatch\n# c\n- push\n", both),
            "mapping": ("on:\n  workflow_dispatch:\n  push:\n    branches: [main]\n", both),
            "mapping, quoted keys and values": ("on:\n    'workflow_dispatch': {}\n    \"push\": # c\n        tags: ['v*', \"x\"]\n", both),
            "mapping with settings": (
                "on:\n  workflow_dispatch:\n    inputs:\n      a:\n        description: \"Don't \\\"x\\\"\" # it's\n"
                "        default: 'it''s'\n      b:\n        description: Don't \"do\n        options:\n        - a\n        - \"b\"\n"
                "      c:\n        description: |-\n          Some text\n          more: text\n"
                "# comment at column 0 with an open \" quote\n  schedule:\n    - cron: '0 0 * * *'\n    - cron: 1 0 * * *  # note: x\n",
                ["workflow_dispatch", "schedule"]),
            "marker, comments and other keys": (
                "# c\n\n--- # start\nname: CI\nrun-name: a\npermissions: {}\nenv:\n  A: b\non: workflow_dispatch\n"
                "defaults:\n  run:\n    shell: sh\nconcurrency: x\n", manual),
            "crlf": ("name: x\r\non:\r\n  workflow_dispatch:\r\n\r\n  push:\r\n", both),
            "any event name": ("on: [brand_new]\n", ["brand_new"]),
        }
        for label, (text, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.events(text), expected)
                if text.endswith("\n"): self.assertEqual(self.events(text + JOBS), expected)

    def test_refuses_spellings_of_on_that_are_not_certain(self):
        self.assert_unreadable({
            "missing": "name: x\n" + JOBS,
            "empty": "on:\n" + JOBS,
            "only a comment": "on: # push\n" + JOBS,
            "null": "on: null\n", "tilde": "on: ~\n", "empty string": "on: ''\n", "empty list": "on: []\n",
            "empty list item": "on: [a,,b]\n", "empty block item": "on:\n  - push\n  -\n",
            "no space": "on:push\n", "space before the colon": "on : push\n",
            "anchor": "on: &a push\n", "alias": "on: *a\n", "tag": "on: !!str push\n",
            "anchored list": "on: &a\n  - push\n", "flow mapping": "on: {push: }\n",
            "flow mapping in a list": "on: [{push: }]\n", "nested list": "on: [[push]]\n",
            "multi-line flow list": "on: [workflow_dispatch,\n  push]\n", "flow list on the next line": "on:\n  [push]\n",
            "literal": "on: |\n  push\n", "folded": "on: >\n  push\n",
            "escape in a name": 'on: "pu\\x73h"\n', "escape in a key": 'on:\n  workflow_dispatch:\n  "pu\\x73h":\n',
            "scalar on the next line": "on:\n  push\n", "scalar with a second line": "on: workflow_dispatch\n  push\n",
            "list and a second value": "on: [workflow_dispatch]\n  push:\n",
            "inline and a list at column 0": "on: workflow_dispatch\n- push\n",
            "list item with a second line": "on:\n  - workflow_dispatch\n    push\n",
            "list with a mapping": "on:\n  - workflow_dispatch:\n", "list then mapping": "on:\n  - workflow_dispatch\n  push:\n",
            "mapping then list": "on:\n  workflow_dispatch:\n  - push\n",
            "mapping then list at column 0": "on:\n  workflow_dispatch:\n- push\n",
            "uneven list": "on:\n  - workflow_dispatch\n - push\n",
            "less indented key": "on:\n    workflow_dispatch:\n  push:\n",
            "merge key": "on:\n  workflow_dispatch:\n  <<: *more\n", "complex key": "on:\n  workflow_dispatch:\n  ? push\n",
            "spaced key": "on:\n  workflow_dispatch:\n  push :\n", "comment without a space": "on: push#x\n",
            "trailing text": "on: 'workflow_dispatch' push\n", "expression": "on: ${{ x }}\n",
            "tab after the key": "on:\tpush\n", "no-break space": "on:\n  workflow_dispatch:\n\u00a0 push:\n",
        })

    def test_refuses_other_top_level_lines_and_characters(self):
        manual = "on: workflow_dispatch\n"
        self.assert_unreadable({
            "unknown key": manual + "foo: x\n", "true": "true: push\n", "capitals": manual + "On: push\n",
            "merge": manual + "<<: *a\n", "question mark": "? on\n: push\n", "directive": "%YAML 1.2\n---\n" + manual,
            "second document": manual + "---\non: push\n", "document end": manual + "...\n",
            "two markers": "---\n---\n" + manual, "text after the marker": "--- {on: push}\n" + manual,
            "flow root": "{\non: workflow_dispatch\n}\n", "indented flow root": " {\n" + manual,
            "indented root": "  on: push\n", "indented line first": "  x: y\n" + manual,
            "duplicate on": manual + "on: push\n", "duplicate on, quoted": manual + "'on': push\n",
            "duplicate other key": "name: a\nname: b\n" + manual, "escaped key": manual + '"\\x6fn": push\n',
            "list under another key": manual + "env:\n- a\n", "closing brace": "env: {\n}\n" + manual,
            "not utf-8": b"on: workflow_dispatch\nname: \xff\n", "utf-16": "on: push\n".encode("utf-16"),
            "tab indentation": manual + "jobs:\n\tbuild: x\n", "tab after spaces": manual + "jobs:\n  \tbuild: x\n",
            "nul": manual + "name: \0\n", "escape character": manual + "name: \x1b\n", "delete": manual + "name: \x7f\n",
            "lone carriage return": manual + "name: x\ron: push\n", "form feed": manual + "name: \f\n",
            "next line": manual + "name: x\u0085on: push\n", "line separator": manual + "name: x\u2028on: push\n",
            "paragraph separator": manual + "name: x\u2029on: push\n", "byte order mark": manual + "name: \ufeff\n",
            "symlink": "../shared/ci.yml", "readme": "# Workflows\n\nSome text\n", "no content": "",
        })

    def test_an_open_quote_or_bracket_in_the_settings_cannot_hide_a_trigger(self):
        """Parsers let a quoted or flow value run over a column-0 line, so `on` can go on after what looks like its end."""
        for label, opened, closed in (
                ("double", 'description: "x', 'env: "'), ("single", "description: 'x", "env: '"),
                ("list", "options: [a,", "env: ]"), ("mapping", "a: {b: c,", "env: }"),
                ("list item", "- 'x", "env: '"), ("nested item", "- - \"x", 'env: "'),
                ("after a tag", 'description: !!str "x', 'env: "'), ("after an anchor", 'description: &a "x', 'env: "'),
                ("quoted key", '"x', 'env: ":'), ("spaced key", 'two words: "x', 'env: "'),
                ("tab", 'description:\t"x', 'env: "'), ("complex key", '? "x', 'env: "'),
                ("quote in a list", "options: [it's, \"a', b]", 'env: "]'),
                ("after an escape", 'description: "x\\"', 'env: "')):
            with self.subTest(label), self.assertRaises(ValueError):
                self.events(f"on:\n  workflow_dispatch:\n    inputs:\n      a:\n        {opened}\n{closed}\n  push:\n{JOBS}")
        with self.assertRaises(ValueError):
            self.events(f"on:\n  workflow_dispatch: \"x\nenv: \"\n  push:\n{JOBS}")

    def hostile_lines(self, size):
        """(label, what follows `on:`) with one line of about size characters that makes some expression backtrack."""
        gap, many = " " * size, lambda text: text * (size // len(text))
        settings = {
            "plain, blanks": f"hello{gap}world", "plain, many blank runs": many("a  ") + "b", "plain, blanks at the end": f"a{gap}",
            "plain key, blanks": f"a{gap}: x: y", "plain key, blanks, long value": f"a{gap[1:size // 2]}: {many('b ')[size // 2:]}: c",
            "plain value, blanks": f"a: b{gap}c: d", "plain, colons": "a" + many(":b") + ": ", "plain, blanks and colons": many("a :b") + ": x: y",
            "plain, hashes": many("a#") + ": x: y", "comment, blanks": f"a: |{gap}x", "comment, hashes": "a: 'b'" + many(" #") + '"',
            "double quoted, open": '"' + many("a"), "double quoted, escapes": '"' + many('\\"'), "double quoted, text after": '"' + many("a ") + '" x',
            "single quoted, pairs": "'" + many("''") + "x", "single quoted, text after": "'" + many("''") + "' x",
            "quoted key, blanks": f"'a'{gap}x", "quoted key, open value": "'a': \"" + many("\\\\"),
            "flow items": "a: [" + many("b, ") + "{", "flow items, empty": "a: [" + many(",") + "x\"",
            "flow items, blanks": f"a: [b{gap},{gap}'c'{gap}x]", "flow items, quoted": "a: [" + many("'b' ,") + "' ]",
            "flow items, text after": "a: [" + many("b ,") + "] x", "flow mapping, blanks": f"a: {{{gap}x",
            "dashes": many("- ") + "x: y: z", "dashes only": many("- "), "dashes, blanks": f"- -{gap}- -{gap}?", "dashes in a word": many("-") + " x: y: z",
            "block scalar": "a: |" + many("1") + "x", "indentation": f"{gap}?",
        }
        cases = [(label, f"\n  push:\n    {line}") for label, line in settings.items()]
        name = "a" * size
        return cases + [
            ("one event", f" {name}?"), ("one event, blanks", f"{gap}push{gap}x"), ("only blanks", f"{gap}?"),
            ("flow list", " [" + many("a, ") + "?]"), ("flow list, blanks", f"{gap}[{gap}a{gap},{gap}b{gap}?"),
            ("flow list, text after", " [" + many("a,") + f"a]{gap}x"), ("list item", f"\n  - {name}?"),
            ("list item, blanks", f"\n  -{gap}push{gap}x"), ("event key", f"\n  {name}?"), ("event key, quoted", f"\n  '{name}"),
            ("event key, blanks", f"\n  push:{gap}x{gap}y: z"), ("top line", f" push\nname:{gap}x\nenv{gap}:"),
            ("marker", f" push\n---{gap}x")]

    @contextlib.contextmanager
    def within(self, seconds):
        """Fail as soon as the time is over: an expression that is not linear could run for hours."""
        def stop(*_): self.fail(f"not finished after {seconds} seconds")
        previous = signal.signal(signal.SIGALRM, stop)
        signal.alarm(seconds)
        try:
            yield
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def test_no_expression_needs_more_than_linear_time(self):
        """Without the limit, so that every expression sees the whole line."""
        import workflows
        with mock.patch.object(workflows, "MAX_LINE", 10 ** 9, create=True):
            for label, text in self.hostile_lines(300_000):
                with self.subTest(label), self.within(5), contextlib.suppress(ValueError): self.events(f"on:{text}\n")

    def test_refuses_a_longer_line_only_where_expressions_read_it(self):
        from workflows import MAX_LINE
        for label, text in self.hostile_lines(300_000):
            with self.subTest(label), self.assertRaisesRegex(ValueError, "longer than"): self.events(f"on:{text}\n")
        for label, start, end in (("in `on`", "on:\n  push:\n", "    a: "), ("inline", "", "on: push # "),
                                  ("top-level key", "on: push\n", "name: "), ("marker", "", "--- # ")):
            with self.subTest(label):
                line = end + "x" * (MAX_LINE - len(end))
                rest = "" if "on:" in start + end else "\non: push"
                self.assertEqual(self.events(f"{start}{line}{rest}\n"), ["push"])
                with self.assertRaisesRegex(ValueError, "longer than"): self.events(f"{start}{line}x{rest}\n")
        long = "x" * 300_000
        self.assertEqual(self.events(f"# {long}\non:\n  # {long}\n  push:\n{JOBS}          {long}\n"), ["push"])

    def test_many_lines_just_below_the_limit_are_read_in_linear_time(self):
        from workflows import MAX_LINE
        gap = " " * (MAX_LINE - 40)
        for label, line in (("blanks", f"hello{gap}world"), ("blanks before a colon", f"a{gap}: b"), ("value", f"a: b{gap}c"),
                            ("quotes", "'" + "''" * (len(gap) // 2) + "'"), ("list", "a: [" + "b ," * (len(gap) // 3) + "]"),
                            ("dashes", "- " * (len(gap) // 2) + "x")):
            with self.subTest(label), self.within(10):
                text = "on:\n  push:\n" + f"    {line}\n" * (4_000_000 // MAX_LINE)
                self.assertEqual(self.events(text), ["push"])

    def test_only_events_that_no_pull_request_or_push_starts_are_safe(self):
        from workflows import SAFE_EVENTS
        self.assertEqual(set(SAFE_EVENTS), {"workflow_dispatch", "schedule", "repository_dispatch", "workflow_call"})


if __name__ == "__main__":
    unittest.main()
