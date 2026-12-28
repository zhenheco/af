"""Pick the tests related to a flow's changes for `af gate test --suite related`; when unsure, ask for the full suite."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess

FILES_PLACEHOLDER = "{files}"
SELECT_TIMEOUT = 300

class Fallback(Exception):
    """The related tests cannot be told apart, so the full suite must run; the message is the reason."""

SHELL_TOKEN = re.compile(r"""(?P<space>[ \t]+)
    |(?P<redirect>\d*(?:&>>?|<>|>[>|&]?|<&?))
    |(?P<separator>\n|;;?|&&?|\|[|&]?|[()])
    |(?P<word>(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|`[^`]*`|[^\s;&|()<>\\'"`])+)
    |(?P<bad>.)""", re.S | re.X)
RESERVED_WORDS = {"!", "{", "if", "then", "else", "elif", "while", "until", "do"}
# Commands that run their own first argument: the options af knows, without and with a value. Any other option is refused.
WRAPPERS = {name: (set(flags.split()), set(valued.split())) for name, flags, valued in (
    ("env", "-i --ignore-environment", "-u --unset -C --chdir"), ("exec", "-c -l", "-a"), ("command", "-p", ""),
    ("nohup", "", ""), ("builtin", "", ""), ("time", "-p", ""), ("nice", "", "-n --adjustment"),
    ("timeout", "--foreground --preserve-status -v --verbose", "-s --signal -k --kill-after"),
    ("sudo", "-E -n -H", "-u --user -g --group"), ("xargs", "-0 -r -t", "-n -P -I"))}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}

def names_are_arguments(before):
    """Whether a word placed right after this shell text is an argument of a command, not a command or a redirect target."""
    words, outer, redirect, joined = [], [], False, None
    for token in SHELL_TOKEN.finditer(before):
        kind, text, start = token.lastgroup, token.group(), token.start()
        if kind == "bad": return False
        if kind == "redirect": redirect = True
        elif kind == "word":
            if redirect: redirect = False
            elif words and start == joined: words[-1] += text  # the rest of a word such as $(date)x
            else: words.append(text)
        elif text == "(":
            outer.append(words if before[max(start - 1, 0):start] in ("$", "<", ">") else None)
            words, redirect = [], False
        elif kind == "separator":
            if redirect: return False
            words = []
            if text == ")":
                words, joined = (outer.pop() if outer else None) or [], token.end()
    if redirect or any(saved is not None for saved in outer): return False
    words = ["".join(shlex.split(word)) for word in words]
    while words:
        name = Path(words[0]).name
        if re.match(r"\w+\+?=", words[0]) or words[0] in RESERVED_WORDS: words.pop(0)
        elif name in WRAPPERS:
            words.pop(0)
            while words and words[0].startswith("-"):
                option, (flags, valued) = words.pop(0), WRAPPERS[name]
                if option == "--": break
                if option in valued: words = words[1:]
                elif option not in flags and (option.split("=")[0] if option.startswith("--") else option[:2]) not in valued:
                    return False
            if name == "timeout": words = words[1:]  # the duration
        else: break
    if not words or name == "eval": return False
    if name in SHELLS:  # `sh -c {files}` would run a file name as a script
        script = next((at for at, word in enumerate(words) if re.fullmatch(r"-\w*c\w*", word)), None)
        if script is not None and all(word.startswith("-") for word in words[script + 1:]): return False
    return True

def split_files_command(command, field):
    """Text around the {files} word of a configured command; refuses places where a file name could be run or ignored."""
    before, after = command.split(FILES_PLACEHOLDER, 1)
    text = re.sub(r"\\(.)", lambda pair: "" if pair[1] == "\n" else pair[0], before, flags=re.S)  # joined lines
    try:
        # Backticks and heredocs could execute a file name; after a comment the names would be ignored.
        usable = (text.count("`") % 2 == 0 and "#" not in text and "<<" not in text and text[-1:].isspace()
                  and shlex.split(text + "x")[-1] == "x" and names_are_arguments(text))
    except ValueError:  # an open quote
        usable = False
    if not usable or FILES_PLACEHOLDER in after or not (after[:1] or " ").isspace():
        raise ValueError(f"{{files}} must appear once in {field}, as its own unquoted word after the command, "
                         "with no '#' or '<<' before it, and never as the command itself or a redirect target")
    return before, after

def quoted(files):
    return " ".join(shlex.quote(path) for path in files)

def output_of(args, cwd):
    # Bytes, because text mode would turn a carriage return in a file name into a newline.
    result = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, timeout=SELECT_TIMEOUT)
    if result.returncode:
        message = (result.stderr.strip() or result.stdout.strip()).decode(errors="replace")
        lines = (message or f"exit {result.returncode}").splitlines()
        raise Fallback(f"{Path(args[0]).name} could not list the tests: {' '.join(lines[:3])}")
    return result.stdout.decode()

def git_list(repo, *args):
    return [item for item in output_of(["git", *args, "-z"], repo).split("\0") if item]

# --- what changed ---

def changes(repo, base):
    """Everything between the flow start and the files on disk: committed, uncommitted and untracked."""
    fields = iter(git_list(repo, "diff", "--no-ext-diff", "--ignore-submodules=none", "--name-status", "-M", base))
    found = []
    for status in fields:
        entry = {"status": status[0], "path": next(fields)}
        if status[0] in "RC": entry = {"status": status[0], "path": next(fields), "from": entry["path"]}
        found.append(entry)
    found += [{"status": "?", "path": path} for path in git_list(repo, "ls-files", "--others", "--exclude-standard")]
    return sorted(found, key=lambda entry: entry["path"])

TEST_FILE = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?$|_test\.(dart|py|go)$|^test_.*\.py$|Test\.php$")
TEST_DIRECTORIES = {"test", "tests", "__tests__", "__mocks__", "fixtures", "__fixtures__", "testing", "test-utils"}
TEST_SUPPORT = re.compile(r"^(vitest|jest|tests?)[._-]?(setup|utils?|helpers?)\b|^setup[._-]?(tests?|vitest|jest)\b", re.I)
LOCK_FILE = re.compile(r"\.lockb?$|^(package-lock|npm-shrinkwrap)\.json$|^pnpm-lock\.yaml$|^go\.sum$")
SETTING_FILE = re.compile(r"\.(json5?|jsonc|ya?ml|toml|ini|cfg|conf|properties|gradle|kts|plist|xml|env)$"
                          r"|\.(config|conf)\.[cm]?[jt]s$|\.workspace\.[cm]?[jt]s$|rc\.[cm]?js$|^(Makefile|Dockerfile)", re.I)
MIGRATION = re.compile(r"(^|/)(migrations?|migrate)/|\.(sql|prisma)$", re.I)
GENERATED = re.compile(r"\.(g|freezed|mocks|gr|config)\.dart$|\.(generated|gen)\.[^/]+$|(^|/)(__generated__|generated)/", re.I)
GENERATED_HEADER = re.compile(r"do not (edit|modify)|@generated|code generated|auto-?generated", re.I)

def needs_full(repo, entry):
    """Why this change cannot be narrowed to related tests, or None."""
    status, path = entry["status"], Path(entry["path"])
    if status == "D": return "deleted, so its former tests cannot be found"
    if status == "R": return f"renamed from {entry['from']}, so its former tests cannot be found"
    full = Path(repo) / path
    if status not in "AM?" or full.is_symlink() or not full.is_file():
        return "not a regular file change"
    if LOCK_FILE.search(path.name): return "lock file"
    if any(part.startswith(".") for part in path.parts) or SETTING_FILE.search(path.name):
        return "configuration or data file"
    if MIGRATION.search(path.as_posix()): return "database migration"
    with open(full, errors="replace") as text:
        head = "".join(text.readline(2000) for _ in range(10))
    if GENERATED.search(path.as_posix()) or GENERATED_HEADER.search(head): return "generated file"
    if not TEST_FILE.search(path.name) and (TEST_DIRECTORIES & set(path.parts[:-1]) or TEST_SUPPORT.search(path.name)):
        return "shared test code"
    return None

# --- packages ---

JS_FILE = re.compile(r"\.([cm]?[jt]sx?|vue|svelte)$")
MANIFESTS = ("package.json", "pubspec.yaml")

def package_of(repo, path):
    for directory in (Path(repo) / path).parents:
        if any((directory / name).is_file() for name in MANIFESTS): return directory
        if directory == Path(repo): break
    raise Fallback(f"{path}: no package.json or pubspec.yaml above it, so the test tool is unknown")

def dart_name(package):
    match = re.search(r"^name:\s*['\"]?([\w-]+)", (package / "pubspec.yaml").read_text(), re.M)
    if not match: raise Fallback(f"{package.name}/pubspec.yaml: no package name")
    return match.group(1)

def package_names(package):
    """Every name other code may use for this package; a Dart package can have a package.json as well."""
    names = [dart_name(package)] if (package / "pubspec.yaml").is_file() else []
    if (package / "package.json").is_file(): names.append(json.loads((package / "package.json").read_text()).get("name"))
    return [name for name in names if name]

TEST_RUNNER = re.compile(r"\b(vitest|jest|playwright|cypress|mocha|ava|tap|karma|jasmine)\b|\b(node\b.*--test|(bun|deno) test)\b")
RUNNER_CONFIG = re.compile(r"^(vitest|jest|playwright|cypress|karma|ava)\.(config|conf|workspace)\.|^\.mocharc\.|^jasmine\.json$")

def has_own_tests(owner, names):
    """Any sign of tests in a package, given its files; af would rather run too much than miss one."""
    if (owner / "pubspec.yaml").is_file(): return True
    manifest = json.loads((owner / "package.json").read_text())
    # `pnpm -r test` only runs each package's own tests.
    scripts = {name: script for name, script in manifest.get("scripts", {}).items() if script != "pnpm -r test"}
    return ("jest" in manifest or any("test" in name.lower() or TEST_RUNNER.search(script) for name, script in scripts.items())
            or any(TEST_FILE.search(path.name) or RUNNER_CONFIG.search(path.name) or "__tests__" in path.parts for path in names))

def check_isolated(repo, package, files):
    """Tests in another package may cover this one; af reads one package's import graph only."""
    owners = {Path(repo) / Path(name).parent for name in files if Path(name).name in MANIFESTS} - {package}
    if not owners: return
    def owner_of(path):  # the nearest manifest decides, so a nested package is not part of this one
        return next((above for above in (path, *path.parents) if above == package or above in owners), None)
    in_package = lambda path: owner_of(path) == package
    owned = {}
    for name in files: owned.setdefault(owner_of(Path(repo) / name), []).append(Path(name))
    for owner in owners:
        place = "enclosing" if owner in package.parents else "nested" if package in owner.parents else None
        if place and has_own_tests(owner, owned.get(owner, [])):
            raise Fallback(f"{place} package {owner.relative_to(repo)} has its own tests")
    names = package_names(package)
    inside = package.relative_to(repo).as_posix()
    by_name = re.compile(rf"['\"\s](package:)?({'|'.join(map(re.escape, names))})(?=['\"/:\s])") if names else None
    for path in files:
        full = Path(repo) / path
        # A manifest file above the package still counts; a file inside it does not.
        if in_package(full) or LOCK_FILE.search(full.name) or not full.is_file(): continue
        if path.startswith(".github/"): continue  # CI runs the packages; no local test runs CI
        is_test = re.search(r"[._](test|spec)\.", full.name) or TEST_DIRECTORIES & set(Path(path).parts[:-1])
        if not (is_test or JS_FILE.search(path) or full.suffix in (".dart", ".json", ".yaml", ".yml")): continue
        text = full.read_text(errors="replace")
        targets = re.findall(r"['\"`\s:(=](\.\.?/[^'\"`\s$*]*)|['\"`](\.\.)['\"`]", text)
        by_path = any(in_package(Path(os.path.normpath(full.parent / (target or bare)))) for target, bare in targets)
        if by_path or is_test and inside in text or by_name and by_name.search(text):
            raise Fallback(f"{path} refers to package {package.relative_to(repo)}, so its tests may cover the change")

# --- vitest and jest ---

RUN_SCRIPT = re.compile(r"(vitest(?: run)?|jest)((?: --(?:run|passWithNoTests|runInBand|silent|verbose))*)")
OTHER_SETUP = re.compile(r"(^|\s)(--config|-c|--root|-r|--dir|--projects?|--environment|--rootDir)\b|(^|\s)\w+=")
READS_FILES = re.compile(r"['\"](node:)?(fs|fs/promises|child_process|worker_threads)['\"]|import\.meta\.glob|\?(raw|url)\b"
                         r"|\b(import|require)\((?!\s*['\"][^'\"]*['\"]\s*[,)])|\bBun\.|\bDeno\.")

def js_runner(repo, package):
    """(tool, its executable, the flags of the package's own test script)."""
    where = f"{(package / 'package.json').relative_to(repo)}"
    manifest = json.loads((package / "package.json").read_text())
    scripts = manifest.get("scripts", {})
    dependencies = {**manifest.get("dependencies", {}), **manifest.get("devDependencies", {})}
    mentions = {name: script for name, script in scripts.items() if re.search(r"\b(vitest|jest)\b", script)}
    match = RUN_SCRIPT.fullmatch(scripts.get("test", ""))
    if not match: raise Fallback(f"{where}: its test script is not a plain vitest or jest run")
    tool = match.group(1).split()[0]
    if {"vitest", "jest"} <= set(dependencies) or any(not re.search(rf"\b{tool}\b", script) for script in mentions.values()):
        raise Fallback(f"{where}: more than one test tool")
    for name, script in mentions.items():
        if OTHER_SETUP.search(script): raise Fallback(f"{where}: script {name} runs {tool} with another setup")
    for directory in (package, *package.parents):
        binary = directory / "node_modules" / ".bin" / tool
        if binary.exists(): return tool, binary, [flag for flag in match.group(2).split() if flag != "--run"]
        if directory == Path(repo): break
    raise Fallback(f"{where}: {tool} is not installed")

def vitest_tests(package, changed, readers, reports):
    output = reports / "vitest-related.json"
    output_of(["node", str(Path(__file__).with_name("related_vitest.mjs")), str(package), str(output),
               json.dumps({"changed": [str(path) for path in changed], "readers": [str(path) for path in readers]})], package)
    found = json.loads(output.read_text())
    return {path: found["related"][str(path)] for path in changed}, found["readers"]

def jest_tests(repo, package, binary, changed, readers):
    config = json.loads(output_of([str(binary), "--showConfig"], package))
    text = json.dumps(config, ensure_ascii=False)
    # The configuration may name a file through a symlinked directory; the changed paths are already resolved.
    named = {os.path.realpath(name) for name in re.findall(r'"(/[^"]+)"', text)}
    for path in changed:
        if str(path) in named or str(path) in text: raise Fallback(f"{path.relative_to(repo)}: used by the jest configuration")
    # jest does not follow what its setup files load, so setup code may only load installed packages.
    for setup in map(Path, sorted(name for name in named if re.search(r"\.[cm]?[jt]sx?$", name))):
        if "node_modules" in setup.parts or not setup.is_relative_to(repo) or not setup.is_file(): continue
        for target in re.findall(r"(?:from|import|require\(|import\()\s*['\"]([^'\"]+)", setup.read_text(errors="replace")):
            parts = target.split("/")
            root = "/".join(parts[:2] if target.startswith("@") else parts[:1])
            installed = (not target.startswith((".", "/"))
                         and any((above / "node_modules" / root).exists() for above in (package, *package.parents)))
            if not target.startswith("node:") and not installed:
                raise Fallback(f"jest setup file {setup.relative_to(repo)} loads project code ({target})")
    def listed(files):
        if not files: return []
        # --listTests prints one path per line, whatever the order of the flags.
        lines = output_of([str(binary), "--listTests", "--findRelatedTests", *map(str, files)], package).splitlines()
        return [line for line in lines if line.startswith("/")]
    return {path: listed([path]) for path in changed}, listed(readers)

def js_step(repo, package, changed, files, reports):
    tool, binary, flags = js_runner(repo, package)
    for path in changed:
        if not JS_FILE.search(path.name): raise Fallback(f"{path.relative_to(repo)}: cannot be traced by imports")
    readers = [Path(repo) / name for name in files if JS_FILE.search(name) and (Path(repo) / name).is_file()
               and (Path(repo) / name).is_relative_to(package) and not SETTING_FILE.search(Path(name).name)
               and READS_FILES.search((Path(repo) / name).read_text(errors="replace"))]
    if tool == "vitest": related, always = vitest_tests(package, changed, readers, reports)
    else: related, always = jest_tests(repo, package, binary, changed, readers)
    tests, direct = chosen(repo, package, related, always)
    report = reports / f"{len(list(reports.iterdir()))}-{tool}.json"
    mode = (["run", *flags, "--reporter=default", "--reporter=json", f"--outputFile.json={report}"] if tool == "vitest"
            else [*flags, "--json", f"--outputFile={report}", "--runTestsByPath"])
    return step(repo, package, [os.path.relpath(binary, package), *mode], tests, direct, tool, report)

# --- Dart and Flutter ---

DART_LINK = re.compile(r"""(['"])([^'"\n$]+\.dart)\1""")
DART_READS_FILES = re.compile(r"\b(File|Directory|Link|Process|Isolate)\s*[.(]")

def dart_links(package, name):
    """Files each Dart file names: import, export, part, part of, and every branch of a conditional import."""
    links = {}
    for directory, folders, names in os.walk(package):
        folders[:] = [folder for folder in folders if not folder.startswith(".") and folder != "build"]
        for path in (Path(directory) / item for item in names if item.endswith(".dart")):
            targets = set()
            for _, target in DART_LINK.findall(path.read_text(errors="replace")):
                own = f"package:{name}/"
                if target.startswith(own): targets.add(package / "lib" / target[len(own):])
                elif ":" not in target: targets.add(Path(os.path.normpath(path.parent / target)))
            links[path] = targets
    return links

def dart_step(repo, package, changed, reports):
    manifest = (package / "pubspec.yaml").read_text()
    tool = ("flutter" if re.search(r"^\s+flutter_test:", manifest, re.M)
            else "dart" if re.search(r"^\s+test:", manifest, re.M) else None)
    if not tool: raise Fallback(f"{(package / 'pubspec.yaml').relative_to(repo)}: neither flutter_test nor test")
    if not shutil.which(tool): raise Fallback(f"{tool} is not installed")
    for path in changed:
        if path.suffix != ".dart": raise Fallback(f"{path.relative_to(repo)}: cannot be traced by imports")
    links, users = dart_links(package, dart_name(package)), {}
    for path, targets in links.items():
        for target in targets: users.setdefault(target, set()).add(path)
    def tests_using(path):
        seen, queue = {path}, [path]
        while queue:
            for user in users.get(queue.pop(), set()) - seen:
                seen.add(user)
                queue.append(user)
        return [item for item in seen if item.name.endswith("_test.dart") and item.is_relative_to(package / "test")]
    readers = [path for path in links if DART_READS_FILES.search(path.read_text(errors="replace"))]
    tests, direct = chosen(repo, package, {path: tests_using(path) for path in changed},
                           [test for reader in readers for test in tests_using(reader)])
    report = reports / f"{len(list(reports.iterdir()))}-{tool}.json"
    return step(repo, package, [tool, "test", "--file-reporter", f"json:{report}"], tests, direct, tool, report)

# --- the plan and its proof ---

def chosen(repo, package, related, always):
    for path, tests in related.items():
        if not tests: raise Fallback(f"{path.relative_to(repo)}: no related test found")
    relative = lambda tests: {os.path.relpath(os.path.realpath(test), package) for test in tests}
    direct = {str(path.relative_to(repo)): relative(tests) for path, tests in related.items()}
    tests = sorted(relative(always).union(*direct.values()))
    if any(test.startswith(("-", "..")) for test in tests): raise Fallback("a related test has an unusable path")
    return tests, direct

def step(repo, package, args, tests, direct, tool, report):
    inside = os.path.relpath(package, repo)
    command = quoted([*args, *tests])
    # "command" is what a person would type; af runs "run" in "cwd", because a shell's cd follows CDPATH.
    return {"command": command if inside == "." else f"cd {shlex.quote(inside)} && {command}", "tool": tool,
            "run": command, "cwd": package,
            "package": package, "report": report, "tests": tests, "direct": direct,
            "selected": [os.path.normpath(os.path.join(inside, test)) for test in tests]}

def select(repo, base, custom, reports):
    """{"changed_files", "steps", "fallback"}: the commands that run the related tests, or why the full suite must run."""
    repo, reports = Path(os.path.realpath(repo)), Path(reports)
    plan = {"changed_files": [], "steps": [], "fallback": None}
    try:
        plan["changed_files"] = changed = changes(repo, base)
        if not changed: raise Fallback("no changed files since the flow started")
        for entry in changed:
            reason = needs_full(repo, entry)
            if reason: raise Fallback(f"{entry['path']}: {reason}")
        paths = [entry["path"] for entry in changed]
        if custom:
            if FILES_PLACEHOLDER in custom:
                if any(path.startswith("-") for path in paths): raise Fallback("a changed file name starts with '-'")
                before, after = split_files_command(custom, "tests.related")
                custom = before + quoted(paths) + after
            plan["steps"] = [{"command": custom, "run": custom, "cwd": repo, "tool": "custom", "report": reports / "custom", "selected": []}]
            return plan
        files = git_list(repo, "ls-files", "--cached", "--others", "--exclude-standard")
        packages = {}
        for path in paths: packages.setdefault(package_of(repo, path), []).append(repo / path)
        steps = []
        for package, members in packages.items():
            check_isolated(repo, package, files)
            steps.append(dart_step(repo, package, members, reports) if (package / "pubspec.yaml").is_file()
                         else js_step(repo, package, members, files, reports))
        plan["steps"] = steps
    except Fallback as exc:
        plan["fallback"] = str(exc)
    except Exception as exc:  # any selector fault must end in the full suite, never in a smaller run
        plan["fallback"] = f"selection failed: {type(exc).__name__}: {exc}"
    return plan

def executed_tests(item):
    """{test file: did at least one of its tests run} from the tool's own report; item["failed"] when it has a failure."""
    ran = {}
    key = lambda path: os.path.relpath(os.path.realpath(os.path.join(item["package"], path)), item["package"])
    if item["tool"] in ("vitest", "jest"):
        report = json.loads(item["report"].read_text())
        success = report.get("success", True)
        if type(success) is not bool: raise ValueError("success is not a boolean")
        if not success: item["failed"] = True
        for result in report["testResults"]:
            statuses = [test["status"] for test in result["assertionResults"]]
            if result.get("status") == "failed" or "failed" in statuses: item["failed"] = True
            name = key(result["name"])
            ran[name] = ran.get(name, False) or "passed" in statuses or "failed" in statuses
        return ran
    suites, tests = {}, {}
    for line in item["report"].read_text().splitlines():
        event = json.loads(line)
        done = event.get("success", True) if event.get("type") == "done" else True
        if event.get("result") in ("failure", "error") or done is False: item["failed"] = True
        elif done is not True: raise ValueError("success is not a boolean")
        if event.get("type") == "suite":
            suites[event["suite"]["id"]] = key(event["suite"]["path"])
            ran.setdefault(suites[event["suite"]["id"]], False)
        elif event.get("type") == "testStart": tests[event["test"]["id"]] = event["test"]["suiteID"]
        elif (event.get("type") == "testDone" and event["hidden"] is False and event["skipped"] is False
              and event["result"] == "success"):
            ran[suites[tests[event["testID"]]]] = True
    return ran

def unproven(repo, item):
    """Why a step that exited 0 does not prove the related tests ran, or None."""
    if item["tool"] == "custom":
        try:
            named = item["report"].read_text().splitlines() if item["report"].is_file() else []
        except (OSError, ValueError):
            return "tests.related left no readable report"
        item["selected"] = [name for name in named if name.strip()]
        if not item["selected"]: return "tests.related named no test in the file $AF_RELATED_REPORT"
        for name in item["selected"]:
            outside = f"tests.related named {name}, which is outside the repository"
            if Path(name).is_absolute() or ".." in Path(name).parts: return outside
            try:
                target = Path(os.path.realpath(repo), name).resolve(strict=True)
                if not target.is_relative_to(os.path.realpath(repo)): return outside
                exists = target.is_file() and not name.endswith("/")
            except (OSError, ValueError, RuntimeError):  # missing, a NUL character, or a loop of links
                exists = False
            if not exists: return f"tests.related named {name}, which does not exist"
        return None
    try:
        ran = executed_tests(item)
    except Exception as exc:  # any surprise in the report means it proves nothing
        return f"{item['tool']} left no readable report: {type(exc).__name__}"
    absent = [test for test in item["tests"] if test not in ran]
    if absent: return f"{item['tool']} did not run {absent[0]}"
    for path, tests in item["direct"].items():
        if not any(ran[test] for test in tests): return f"{path}: its related tests ran no test"
    idle = [test for test in item["tests"] if not ran[test]]
    return f"{item['tool']} ran no test in {idle[0]}" if idle else None
